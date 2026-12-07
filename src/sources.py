"""Build the full list of feeds to poll: static RSS from sources.yaml +
auto-generated Google-News search feeds from every coverage/macro query.

Google-News search RSS is the key mechanism for catching thematic stories that
never mention the ticker (e.g. 'giá phốt pho vàng' -> DGC)."""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote_plus


@dataclass
class Feed:
    id: str
    name: str
    url: str
    weight: int = 3
    kind: str = "rss"          # "rss" or "gnews"
    # For gnews feeds we remember which tickers the query targets, so matched
    # articles can be pre-credited even if the body is thin.
    hint_tickers: tuple[str, ...] = ()


def _gnews_url(query: str, settings: dict) -> str:
    hl = settings.get("gnews_hl", "vi")
    gl = settings.get("gnews_gl", "VN")
    ceid = settings.get("gnews_ceid", "VN:vi")
    return (
        "https://news.google.com/rss/search?"
        f"q={quote_plus(query)}&hl={hl}&gl={gl}&ceid={ceid}"
    )


def build_feeds(sources_cfg: dict, coverage_cfg: dict) -> list[Feed]:
    settings = sources_cfg.get("settings", {})
    feeds: list[Feed] = []

    # 1) Static RSS feeds.
    for f in sources_cfg.get("feeds", []):
        feeds.append(
            Feed(
                id=f["id"],
                name=f["name"],
                url=f["url"],
                weight=int(f.get("weight", 3)),
                kind=f.get("type", "rss"),
            )
        )

    # 2) Google-News search feeds from per-ticker queries.
    seen_queries: dict[str, set[str]] = {}
    for ticker, meta in coverage_cfg.get("tickers", {}).items():
        for q in meta.get("queries", []) or []:
            seen_queries.setdefault(q, set()).add(ticker)

    # 3) Google-News search feeds from macro themes (multi-ticker).
    for theme in coverage_cfg.get("macro_themes", []) or []:
        for q in theme.get("queries", []) or []:
            for t in theme.get("tickers", []) or []:
                seen_queries.setdefault(q, set()).add(t)

    for i, (q, tickers) in enumerate(sorted(seen_queries.items())):
        feeds.append(
            Feed(
                id=f"gnews_{i:02d}",
                name=f"Google News · {q}",
                url=_gnews_url(q, settings),
                weight=3,
                kind="gnews",
                hint_tickers=tuple(sorted(tickers)),
            )
        )

    return feeds
