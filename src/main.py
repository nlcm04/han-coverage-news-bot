"""Pipeline entry point.

  scrape -> relevance filter -> within-run dedup -> cross-run (state) dedup
         -> summarize -> Telegram (1 msg/article) -> persist state

Fully self-contained: no external model/API is ever called.

Run locally:
  python -m src.main --dry-run            # no Telegram, prints messages
  python -m src.main --max 5 --no-body    # limit + skip body fetch (faster)
Env:
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   (required unless --dry-run)
"""
from __future__ import annotations

import argparse
import logging
import os
import sys

from . import config
from .filters import RelevanceEngine, dedup_within_run
from .models import Article
from .scraper import fetch_all, fetch_body, _session
from .sources import build_feeds
from .db import NewsDB
from . import llm
from .summarizer import summarize
from .telegram import Telegram


def _force_utf8_stdout():
    # Windows consoles default to cp1252 and choke on emoji in --dry-run prints.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass


def setup_logging(verbose: bool):
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)-10s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )


def parse_args():
    ap = argparse.ArgumentParser(description="HAN Coverage Intelligence Bot")
    ap.add_argument("--dry-run", action="store_true",
                    help="Do everything except send to Telegram (prints messages).")
    ap.add_argument("--max", type=int, default=int(os.environ.get("MAX_MESSAGES", "25")),
                    help="Max messages to send in one run (safety cap).")
    ap.add_argument("--no-llm", action="store_true",
                    help="Skip the GitHub Models layer; use the keyword engine only.")
    ap.add_argument("--no-body", action="store_true",
                    help="Skip fetching article bodies (faster, weaker summaries).")
    ap.add_argument("--verbose", action="store_true")
    return ap.parse_args()


def main():
    args = parse_args()
    _force_utf8_stdout()
    setup_logging(args.verbose)
    log = logging.getLogger("main")

    coverage = config.load_coverage()
    sources_cfg = config.load_sources()
    settings = sources_cfg.get("settings", {})

    feeds = build_feeds(sources_cfg, coverage)
    log.info("built %d feeds (%d static + google-news queries)",
             len(feeds), len(sources_cfg.get("feeds", [])))

    # 1) Scrape
    raw = fetch_all(feeds, settings)

    # map feed id -> hint tickers (for google-news topic scoping)
    hint_map = {f.id: f.hint_tickers for f in feeds}

    # 2) Relevance
    engine = RelevanceEngine(coverage)
    relevant: list[Article] = []
    for art in raw:
        if engine.score_article(art, hint_tickers=hint_map.get(art.source_id, ())):
            relevant.append(art)
    log.info("relevant: %d / %d raw", len(relevant), len(raw))

    # 3) Dedup within run
    relevant = dedup_within_run(relevant)
    log.info("after within-run dedup: %d", len(relevant))

    # 4) Cross-run dedup against the database (already sent before)
    db = NewsDB(
        dedup_window_days=int(settings.get("dedup_window_days", 30)),
        event_window_hours=int(settings.get("event_window_hours", 72)),
    )
    fresh = [a for a in relevant if not db.seen(a)]
    log.info("new (not previously sent): %d", len(fresh))

    # Rank: highest relevance score first, newest first.
    def _rank(a):
        return (a.score, a.published.timestamp() if a.published else 0.0)
    fresh.sort(key=_rank, reverse=True)

    # 4a) Optional semantic layer (LLM). Does semantic same-event de-dup across
    #     sources + re-tagging + summaries in one batched call. Falls back to the
    #     keyword path (returns None) when no key / rate-limited / error.
    llm_used = False
    if not args.no_llm and llm.available():
        refined = llm.refine(fresh, coverage)
        if refined is not None:
            fresh = sorted(refined, key=_rank, reverse=True)
            llm_used = True
            log.info("semantic layer active (model=%s)", llm.MODEL)
    elif not args.no_llm:
        log.info("no LLM_API_KEY -> keyword engine only")

    # 4b) Per-ticker burst cap — stop any single name flooding the channel, even
    #     when same-event dedup misses a reworded headline.
    max_run = int(settings.get("max_per_ticker_per_run", 3))
    max_day = int(settings.get("max_per_ticker_per_day", 6))
    day_counts = db.ticker_counts_since(24)
    run_counts: dict[str, int] = {}
    capped: list[Article] = []
    for art in fresh:
        pt = art.tickers[0] if art.tickers else "?"
        rc = run_counts.get(pt, 0)
        if rc >= max_run or day_counts.get(pt, 0) + rc >= max_day:
            continue
        capped.append(art)
        run_counts[pt] = rc + 1
    if len(capped) < len(fresh):
        log.info("per-ticker cap: %d -> %d (run<=%d, day<=%d)",
                 len(fresh), len(capped), max_run, max_day)
    fresh = capped[: args.max]

    # 5) Enrich + summarize. The semantic layer may have already written a
    #    summary; only fall back to the extractive summarizer when it didn't.
    sess = _session(settings.get("user_agent", "HanCoverageBot/1.0"))
    for art in fresh:
        if not args.no_body and not art.body:
            art.body = fetch_body(art.url, settings, session=sess)
        if not art.final_summary:
            art.final_summary = summarize(art)

    # 6) Deliver
    token = config.env("TELEGRAM_BOT_TOKEN")
    chat_id = config.env("TELEGRAM_CHAT_ID")
    dry = args.dry_run or not (token and chat_id)
    if dry and not args.dry_run:
        log.warning("TELEGRAM_BOT_TOKEN/CHAT_ID not set -> dry-run mode")
    tg = Telegram(token or "", chat_id or "", dry_run=dry)

    sent = 0
    for art in fresh:
        if tg.send(art):
            sent += 1
            # Record to the DB only for REAL sends, so a --dry-run never
            # pollutes the log or suppresses a later genuine send.
            if not args.dry_run:
                db.record(art)
        else:
            log.error("failed to send: %s", art.title[:80])

    log.info("DONE — sent %d message(s); DB now holds %d stories",
             sent, db.count())
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
