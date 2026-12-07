"""Optional semantic layer — a generic OpenAI-compatible LLM client.

Its job is the hard part of de-duplication: given the fresh candidates for a
run, ONE batched call does what keyword rules cannot —
  * semantic same-event de-dup across sources (merge three outlets' takes on the
    same TLG/Kokuyo board change into one), and
  * re-tag tickers + write an analyst-style 2-sentence Vietnamese summary.

Provider-agnostic. It speaks the OpenAI Chat Completions format, so it works
with any compatible endpoint by setting three env vars. Defaults target
**Google Gemini's free tier** (good Vietnamese, generous free quota):

  LLM_API_KEY   the key (REQUIRED to enable the layer).  GitHub secret.
  LLM_BASE_URL  OpenAI-compatible base, default Gemini:
                https://generativelanguage.googleapis.com/v1beta/openai
  LLM_MODEL     default "gemini-2.0-flash"
  LLM_MAX_ITEMS cap items sent per run (default 40)

Swap providers by changing those, e.g. Groq:
  LLM_BASE_URL=https://api.groq.com/openai/v1  LLM_MODEL=llama-3.3-70b-versatile
OpenAI:
  LLM_BASE_URL=https://api.openai.com/v1       LLM_MODEL=gpt-4o-mini

Everything is best-effort: no key, a bad response, a 4xx/5xx or a rate-limit
all fall back cleanly to the keyword engine + extractive summaries. The bot
never depends on it.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time

import requests

from .models import Article

log = logging.getLogger("llm")

DEFAULT_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"


def _base_url() -> str:
    return os.environ.get("LLM_BASE_URL", DEFAULT_BASE).rstrip("/")


def endpoint() -> str:
    # Allow a full endpoint override, else append the standard chat path.
    full = os.environ.get("LLM_ENDPOINT")
    return full if full else _base_url() + "/chat/completions"


MODEL = os.environ.get("LLM_MODEL", "gemini-flash-latest")
# Pinned known-good model, used only if the default returns 404 "unavailable".
FALLBACK_MODEL = os.environ.get("LLM_FALLBACK_MODEL", "gemini-3.8-flash")
MAX_ITEMS = int(os.environ.get("LLM_MAX_ITEMS", "40"))   # cap tokens/cost per run
JSON_MODE = os.environ.get("LLM_JSON_MODE", "1") not in ("0", "false", "False")
RETRIES = int(os.environ.get("LLM_RETRIES", "2"))        # extra tries on transient errors
TRANSIENT = {429, 500, 502, 503, 529}                    # free-tier capacity blips
TIMEOUT = 45


def token() -> str | None:
    # LLM_API_KEY is the canonical name; accept common provider aliases too.
    for name in ("LLM_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                 "GROQ_API_KEY", "OPENAI_API_KEY"):
        v = os.environ.get(name)
        if v:
            return v
    return None


def available() -> bool:
    return bool(token())


def _coverage_brief(coverage: dict) -> str:
    lines = []
    for tk, meta in coverage.get("tickers", {}).items():
        lines.append(f"- {tk}: {meta.get('name','')} ({meta.get('sector','')})")
    return "\n".join(lines)


def _build_messages(articles: list[Article], coverage: dict) -> list[dict]:
    brief = _coverage_brief(coverage)
    items = []
    for i, a in enumerate(articles):
        snippet = (a.body or a.summary_raw or "")[:500]
        items.append(
            f'{i}. TITLE: {a.title}\n   SOURCE: {a.source_name}\n'
            f'   HINT_TICKERS: {",".join(a.tickers)}\n   SNIPPET: {snippet}'
        )
    payload = "\n\n".join(items)

    system = (
        "Bạn là biên tập viên tin tức chứng khoán, phụ trách danh mục cổ phiếu "
        "sau (ngành Hàng không & Công nghiệp Việt Nam):\n" + brief + "\n\n"
        "Nhiệm vụ: với danh sách tin bên dưới, (1) GỘP các tin nói về CÙNG một "
        "sự kiện và chỉ giữ lại MỘT tin đại diện cho mỗi sự kiện (ưu tiên tin "
        "đầy đủ/uy tín hơn); (2) LOẠI các tin không thực sự liên quan đến bất kỳ "
        "mã nào trong danh mục; (3) với mỗi tin GIỮ LẠI, xác định danh sách mã "
        "liên quan (chỉ trong danh mục; có thể khác HINT) và viết TÓM TẮT 2 câu "
        "tiếng Việt, tập trung tác động tới doanh nghiệp/cổ phiếu. Hãy thận trọng: "
        "chỉ loại khi chắc chắn trùng lặp hoặc không liên quan."
    )
    user = (
        "DANH SÁCH TIN:\n" + payload + "\n\n"
        'Trả về DUY NHẤT một JSON object dạng: '
        '{"items":[{"keep":<index tin giữ lại>,"tickers":["ACV",...],'
        '"summary":"..."}]}. Mỗi sự kiện chỉ một phần tử. Không thêm giải thích.'
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _api_error(r) -> str:
    """Pull a human error message from an error response (OpenAI object or the
    Gemini-style list), else the raw text."""
    try:
        data = r.json()
        if isinstance(data, list) and data:
            data = data[0]
        if isinstance(data, dict):
            err = data.get("error", data)
            if isinstance(err, dict):
                return str(err.get("message", err))
            return str(err)
    except Exception:
        pass
    return r.text


def _parse(content: str) -> list[dict] | None:
    if not content:
        return None
    # strip code fences if any
    content = re.sub(r"^```(?:json)?|```$", "", content.strip(), flags=re.MULTILINE).strip()
    try:
        data = json.loads(content)
    except Exception:
        m = re.search(r"\{.*\}", content, re.DOTALL)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except Exception:
            return None
    items = data.get("items") if isinstance(data, dict) else None
    return items if isinstance(items, list) else None


def refine(articles: list[Article], coverage: dict) -> list[Article] | None:
    """Return the de-duplicated, summarised, re-tagged subset of `articles`,
    or None to signal 'fall back to the keyword path'."""
    if not available() or not articles:
        return None

    batch = articles[:MAX_ITEMS]
    valid_tickers = set(coverage.get("tickers", {}).keys())
    url = endpoint()
    headers = {
        "Authorization": f"Bearer {token()}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    def _call(model: str, json_mode: bool):
        body = {
            "model": model,
            "messages": _build_messages(batch, coverage),
            "temperature": 0.1,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        return requests.post(url, headers=headers, json=body, timeout=TIMEOUT)

    model = MODEL
    try:
        for attempt in range(RETRIES + 1):
            r = _call(model, JSON_MODE)
            # Some providers reject response_format with 400/422 — retry plain.
            if JSON_MODE and r.status_code in (400, 422):
                log.info("LLM rejected json_object (%s) -> retrying without it", r.status_code)
                r = _call(model, False)
            # A retired model returns 404 "no longer available" — retry once with
            # a pinned known-good model so a stale default self-heals.
            if r.status_code == 404 and model != FALLBACK_MODEL \
                    and "available" in r.text.lower():
                log.info("LLM model %s unavailable -> retrying with %s", model, FALLBACK_MODEL)
                model = FALLBACK_MODEL
                r = _call(model, JSON_MODE)
            # Transient capacity errors (free-tier 429/5xx) — brief backoff + retry.
            if r.status_code in TRANSIENT and attempt < RETRIES:
                wait = 3 * (attempt + 1)
                log.info("LLM transient %s -> retry %d/%d in %ds",
                         r.status_code, attempt + 1, RETRIES, wait)
                time.sleep(wait)
                continue
            break
    except Exception as exc:
        log.warning("LLM request error (%s) -> keyword fallback", exc)
        return None

    if r.status_code == 429:
        log.warning("LLM rate-limited (429) -> keyword fallback")
        return None
    if r.status_code in (401, 403):
        log.warning("LLM auth %s -> keyword fallback (check LLM_API_KEY)", r.status_code)
        return None
    if r.status_code >= 400:
        log.warning("LLM API error %s -> keyword fallback | model=%s msg=%r",
                    r.status_code, model, _api_error(r)[:200])
        return None

    ctype = r.headers.get("content-type", "")
    # Diagnostics: a non-JSON body is the usual reason the layer silently no-ops.
    # Surface exactly what came back so the Action log pinpoints the problem.
    if "json" not in ctype.lower():
        log.warning(
            "LLM non-JSON reply -> keyword fallback | status=%s ctype=%r "
            "endpoint=%s model=%s body[:200]=%r",
            r.status_code, ctype, url, model, r.text[:200],
        )
        return None
    try:
        content = r.json()["choices"][0]["message"]["content"]
    except Exception as exc:
        log.warning("LLM bad response shape (%s) -> keyword fallback | "
                    "status=%s body[:200]=%r", exc, r.status_code, r.text[:200])
        return None

    items = _parse(content)
    if items is None:
        log.warning("LLM returned unparseable JSON -> keyword fallback")
        return None

    kept: list[Article] = []
    seen_idx = set()
    for it in items:
        try:
            idx = int(it.get("keep"))
        except (TypeError, ValueError):
            continue
        if idx < 0 or idx >= len(batch) or idx in seen_idx:
            continue
        seen_idx.add(idx)
        art = batch[idx]
        tickers = [t for t in (it.get("tickers") or []) if t in valid_tickers]
        if tickers:
            art.tickers = tickers
        summary = (it.get("summary") or "").strip()
        if summary:
            art.final_summary = summary[:600]
        if art.tickers:               # keep only if still mapped to coverage
            kept.append(art)

    if not kept:
        log.warning("LLM kept 0 items -> keyword fallback")
        return None
    log.info("LLM semantic dedup: %d candidates -> %d unique stories (model=%s)",
             len(batch), len(kept), MODEL)
    return kept
