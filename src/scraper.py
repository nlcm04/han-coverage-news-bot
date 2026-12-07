"""Fetch RSS feeds and (optionally) article bodies.

Robust to flaky feeds: every network call is wrapped; a dead feed is logged and
skipped, never fatal. Google-News titles carry a ' - Publisher' suffix that we
clean, and Google-News links are unwrapped to the real article URL when possible.
"""
from __future__ import annotations

import html
import logging
import re
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, parse_qs

import feedparser
import requests
from bs4 import BeautifulSoup

from .models import Article
from .sources import Feed

log = logging.getLogger("scraper")


def _session(user_agent: str) -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": user_agent, "Accept-Language": "vi,en;q=0.8"})
    return s


def _parse_date(entry) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        val = entry.get(key)
        if val:
            try:
                return datetime(*val[:6], tzinfo=timezone.utc)
            except Exception:
                pass
    return None


def _clean_gnews_title(title: str) -> str:
    # Google News appends ' - Source Name'; drop the last such segment.
    return re.sub(r"\s+-\s+[^-]+$", "", title).strip() if " - " in title else title


def _unwrap_gnews_link(link: str) -> str:
    """Google-News links look like news.google.com/rss/articles/...?... with the
    real URL sometimes in a 'url' query param. Return the real one if present."""
    try:
        p = urlparse(link)
        if "news.google.com" in p.netloc:
            qs = parse_qs(p.query)
            if "url" in qs and qs["url"]:
                return qs["url"][0]
    except Exception:
        pass
    return link


def _unescape(text: str) -> str:
    """Decode HTML entities. Some feeds (e.g. VietnamBiz) double-encode, turning
    'ê' into '&amp;#234;', so unescape twice."""
    if not text:
        return ""
    return html.unescape(html.unescape(text))


def _strip_html(text: str) -> str:
    if not text:
        return ""
    text = _unescape(text)
    if "<" in text and ">" in text:
        text = BeautifulSoup(text, "lxml").get_text(" ")
    return re.sub(r"\s+", " ", text).strip()


def fetch_feed(feed: Feed, settings: dict, session: requests.Session) -> list[Article]:
    lookback_hours = int(settings.get("lookback_hours", 24))
    max_items = int(settings.get("max_items_per_feed", 60))
    cutoff = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)

    parsed = None
    for attempt in range(3):
        try:
            resp = session.get(feed.url, timeout=25)
            if resp.status_code == 429:
                wait = 4 * (attempt + 1)
                log.info("feed 429     %-28s backoff %ss", feed.id, wait)
                time.sleep(wait)
                continue
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
            break
        except Exception as exc:
            if attempt == 2:
                log.warning("feed FAILED  %-28s %s", feed.id, exc)
                return []
            time.sleep(2 * (attempt + 1))
    if parsed is None:
        log.warning("feed FAILED  %-28s exhausted retries", feed.id)
        return []

    articles: list[Article] = []
    for entry in parsed.entries[:max_items]:
        title = _unescape((entry.get("title") or "").strip())
        link = (entry.get("link") or "").strip()
        if not title or not link:
            continue

        if feed.kind == "gnews":
            title = _clean_gnews_title(title)
            link = _unwrap_gnews_link(link)

        published = _parse_date(entry)
        # Freshness gate — but keep items with no date (some feeds omit it).
        if published and published < cutoff:
            continue

        summary_raw = _strip_html(entry.get("summary") or entry.get("description") or "")

        articles.append(
            Article(
                title=title,
                url=link,
                source_id=feed.id,
                source_name=feed.name,
                source_weight=feed.weight,
                summary_raw=summary_raw,
                published=published,
            )
        )
    log.info("feed OK      %-28s %3d items", feed.id, len(articles))
    return articles


def fetch_all(feeds: list[Feed], settings: dict) -> list[Article]:
    session = _session(settings.get("user_agent", "HanCoverageBot/1.0"))
    gnews_delay = float(settings.get("gnews_delay_seconds", 1.5))
    out: list[Article] = []
    for feed in feeds:
        out.extend(fetch_feed(feed, settings, session))
        # Google News throttles bursts; pace those more than ordinary RSS.
        time.sleep(gnews_delay if feed.kind == "gnews" else 0.3)
    log.info("fetched %d raw articles from %d feeds", len(out), len(feeds))
    return out


# ---------------------------------------------------------------------------
# Optional: fetch article body for better summaries. Called lazily, only for
# articles that already passed the relevance filter (keeps request volume low).
# ---------------------------------------------------------------------------
_CONTENT_SELECTORS = [
    "article", "div.detail-content", "div.article-content", "div.news-content",
    "div.contentdetail", "div.fck_detail", "div#main-detail", "div.the-article-body",
    "div.content-detail", "div.sapo", "div.post-content",
]


def fetch_body(url: str, settings: dict, session: requests.Session | None = None,
               max_chars: int = 2500) -> str:
    session = session or _session(settings.get("user_agent", "HanCoverageBot/1.0"))
    try:
        resp = session.get(url, timeout=20)
        resp.raise_for_status()
    except Exception as exc:
        log.debug("body fetch failed %s: %s", url, exc)
        return ""

    soup = BeautifulSoup(resp.content, "lxml")
    for tag in soup(["script", "style", "noscript", "figure", "figcaption"]):
        tag.decompose()

    chunks: list[str] = []
    for sel in _CONTENT_SELECTORS:
        node = soup.select_one(sel)
        if node:
            text = node.get_text(" ")
            if len(text) > 200:
                chunks.append(text)
                break
    if not chunks:
        # fallback: concatenate paragraph tags
        paras = [p.get_text(" ") for p in soup.find_all("p")]
        chunks.append(" ".join(paras))

    text = re.sub(r"\s+", " ", " ".join(chunks)).strip()
    return text[:max_chars]
