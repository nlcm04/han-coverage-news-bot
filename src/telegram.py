"""Telegram delivery — one message per article, HTML formatted.

Minimal, informative layout (no icon clutter, no large link-preview card):

  <b>Headline</b>

  ACV · AST — khách quốc tế, sân bay Long Thành
  CafeF · 2 giờ trước

  <summary>

  Đọc bài gốc
"""
from __future__ import annotations

import html
import logging
import time
from datetime import datetime, timezone

import requests

from . import textutil
from .models import Article

log = logging.getLogger("telegram")

API = "https://api.telegram.org/bot{token}/sendMessage"


def _ago(published: datetime | None) -> str:
    if not published:
        return ""
    delta = datetime.now(timezone.utc) - published
    mins = int(delta.total_seconds() // 60)
    if mins < 1:
        return "vừa xong"
    if mins < 60:
        return f"{mins} phút trước"
    hrs = mins // 60
    if hrs < 24:
        return f"{hrs} giờ trước"
    return f"{hrs // 24} ngày trước"


def _why_terms(art: Article, limit: int = 4) -> list[str]:
    """Merged, de-duplicated *driver* terms across all matched tickers.
    Skips internal [..] tags and terms that just echo a ticker code
    (e.g. 'acv'), so only the informative drivers remain."""
    ticker_codes = {t.lower() for t in art.tickers}
    out: list[str] = []
    for t in art.tickers:
        for w in art.reasons.get(t, []):
            if w.startswith("["):
                continue
            if textutil.normalize(w) in ticker_codes:
                continue
            if w not in out:
                out.append(w)
    return out[:limit]


def render(art: Article) -> str:
    title = html.escape(art.title)
    tickers = " · ".join(art.tickers)

    # Line 1: headline. Line 2: tickers + why. Line 3: source · age.
    header = f"<b>{tickers}</b>"
    why = _why_terms(art)
    if why:
        header += f" — {html.escape(', '.join(why))}"

    meta = html.escape(art.source_name)
    ago = _ago(art.published)
    if ago:
        meta += f" · {ago}"

    lines = [f"<b>{title}</b>", "", header, meta]
    if art.final_summary:
        lines += ["", html.escape(art.final_summary)]
    lines += ["", f'<a href="{html.escape(art.url, quote=True)}">Đọc bài gốc</a>']

    return "\n".join(lines)[:4090]  # Telegram hard limit 4096


class Telegram:
    def __init__(self, token: str, chat_id: str, dry_run: bool = False):
        self.token = token
        self.chat_id = chat_id
        self.dry_run = dry_run
        self.session = requests.Session()

    def send(self, art: Article) -> bool:
        body = render(art)
        if self.dry_run:
            print("\n----- DRY RUN MESSAGE -----")
            print(body.replace("<b>", "").replace("</b>", ""))
            return True

        payload = {
            "chat_id": self.chat_id,
            "text": body,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,   # keep messages compact, no image cards
        }
        for attempt in range(4):
            try:
                r = self.session.post(API.format(token=self.token), data=payload, timeout=25)
                if r.status_code == 200:
                    return True
                if r.status_code == 429:
                    retry = r.json().get("parameters", {}).get("retry_after", 3)
                    log.warning("429 rate-limited; sleeping %ss", retry)
                    time.sleep(retry + 1)
                    continue
                log.error("Telegram %s: %s", r.status_code, r.text[:300])
                return False
            except Exception as exc:
                log.warning("send error (attempt %d): %s", attempt + 1, exc)
                time.sleep(2 * (attempt + 1))
        return False
