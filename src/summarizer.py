"""Produce a short Vietnamese summary for each article — fully self-contained,
no external model/API. Pure extractive: take the lead sentence plus the
sentences that carry the matched driver terms (the 'why it matters')."""
from __future__ import annotations

import re

from . import textutil
from .models import Article

_SENT_SPLIT = re.compile(r"(?<=[.!?…])\s+(?=[A-ZĐÀ-Ỹ0-9\"'“])")
MAX_SUMMARY_CHARS = 450


def _sentences(text: str) -> list[str]:
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return []
    parts = _SENT_SPLIT.split(text)
    return [p.strip() for p in parts if len(p.strip()) > 20]


def _dedupe(seq):
    seen, out = set(), []
    for s in seq:
        k = s[:60]
        if k not in seen:
            seen.add(k)
            out.append(s)
    return out


def summarize(art: Article) -> str:
    """Extractive summary: lead sentence + up to two sentences mentioning the
    driver terms that made this article relevant."""
    source = art.body or art.summary_raw or art.title
    sents = _sentences(source)
    if not sents:
        return (art.summary_raw or art.title)[:MAX_SUMMARY_CHARS]

    # Driver terms we matched -> prefer sentences that explain the 'why'.
    key_terms = set()
    for terms in art.reasons.values():
        for t in terms:
            if not t.startswith("["):          # skip internal tags
                key_terms.add(textutil.normalize(t))

    picked: list[str] = [sents[0]]             # always keep the lead
    for s in sents[1:]:
        sn = textutil.normalize(s)
        if any(k in sn for k in key_terms):
            picked.append(s)
        if len(picked) >= 3:
            break

    summary = " ".join(_dedupe(picked))
    if len(summary) > MAX_SUMMARY_CHARS:
        summary = summary[:MAX_SUMMARY_CHARS].rsplit(" ", 1)[0] + "…"
    return summary
