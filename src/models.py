"""Core data structures."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from . import textutil


@dataclass
class Article:
    title: str
    url: str
    source_id: str
    source_name: str
    source_weight: int = 3
    summary_raw: str = ""          # feed-provided description/snippet
    published: datetime | None = None
    body: str = ""                 # full text fetched from the page (optional)

    # Filled by the relevance engine:
    tickers: list[str] = field(default_factory=list)   # matched tickers, ranked
    reasons: dict[str, list[str]] = field(default_factory=dict)  # ticker -> hit terms
    score: float = 0.0
    event_cat: str = ""            # event category (for same-event dedup)
    final_summary: str = ""        # the summary pushed to Telegram

    @property
    def uid(self) -> str:
        return textutil.url_id(self.url)

    @property
    def canonical(self) -> str:
        return textutil.canonical_url(self.url)

    @property
    def fingerprint(self):
        return textutil.title_fingerprint(self.title)

    def match_text(self) -> str:
        """Everything we scan for keywords (title weighted separately in filter)."""
        return " ".join([self.title, self.summary_raw, self.body])
