"""Telegram delivery — one message per article, HTML formatted.

Message layout:
  📰  <b>Headline</b>
  🏷️ Liên quan: ACV, AST
  🧭 ACV: sân bay Long Thành, khách quốc tế
  🗞️ Nguồn · 3 giờ trước

  <summary>

  🔗 Đọc bài
"""
from __future__ import annotations

import html
import logging
import time
from datetime import datetime, timezone

import requests

from .models import Article

log = logging.getLogger("telegram")

API = "https://api.telegram.org/bot{token}/sendMessage"
TICKER_EMOJI = {
    "ACV": "✈️", "HVN": "✈️", "VJC": "✈️", "AST": "🛍️",
    "DGC": "⚗️", "DHC": "📦", "PTB": "🪵", "TLG": "✏️",
}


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


def render(art: Article) -> str:
    tickers_badge = " ".join(
        f"{TICKER_EMOJI.get(t, '🏷️')} <b>{t}</b>" for t in art.tickers
    )
    lines = [f"📰 <b>{html.escape(art.title)}</b>", "", f"🏷️ Liên quan: {tickers_badge}"]

    # Why each ticker is relevant (skip noisy internal tags).
    for t in art.tickers[:4]:
        why = [w for w in art.reasons.get(t, []) if not w.startswith("[chủ đề")]
        why = [w.strip("[]") for w in why][:4]
        if why:
            lines.append(f"🧭 <b>{t}</b>: {html.escape(', '.join(why))}")

    meta = art.source_name
    ago = _ago(art.published)
    if ago:
        meta += f" · {ago}"
    lines.append(f"🗞️ {html.escape(meta)}")

    if art.final_summary:
        lines += ["", html.escape(art.final_summary)]

    lines += ["", f'🔗 <a href="{html.escape(art.url, quote=True)}">Đọc bài gốc</a>']
    text = "\n".join(lines)
    # Telegram hard limit 4096 chars.
    return text[:4090]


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
            "disable_web_page_preview": False,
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
