"""SQLite log + de-duplication store.

Keeps a permanent, queryable record of every article pushed to Telegram, and
guarantees the same story is never sent twice:
  * exact url hash (uid)  -> permanent: a given article is sent at most once, ever.
  * headline fingerprint  -> near-duplicate catch over a recent window, so the
    same event reworded by another outlet is also suppressed.

Self-contained: uses Python's stdlib `sqlite3`, no external service. The DB file
lives at state/news.db and is committed back by the GitHub Action each run.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import textutil
from .filters import same_event
from .models import Article

log = logging.getLogger("db")

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "state" / "news.db"
LEGACY_JSON = ROOT / "state" / "seen.json"
DEFAULT_DEDUP_WINDOW_DAYS = 30
DEFAULT_EVENT_WINDOW_HOURS = 72


class NewsDB:
    def __init__(self, path: Path = DB_PATH,
                 dedup_window_days: int = DEFAULT_DEDUP_WINDOW_DAYS,
                 event_window_hours: int = DEFAULT_EVENT_WINDOW_HOURS):
        self.path = path
        self.window_days = dedup_window_days
        self.event_window_hours = event_window_hours
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self._init_schema()
        self._migrate_columns()
        self._migrate_from_json()
        self._recent_fps = self._load_recent_fingerprints()
        self._event_rows = self._load_event_rows()
        log.info("db ready: %d rows total, %d in dedup window, %d in event window",
                 self.count(), len(self._recent_fps), len(self._event_rows))

    # ---- schema ---------------------------------------------------------
    def _init_schema(self):
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sent_news (
                uid           TEXT PRIMARY KEY,
                canonical_url TEXT,
                title         TEXT,
                fingerprint   TEXT,
                tickers       TEXT,
                reasons       TEXT,
                source        TEXT,
                score         REAL,
                event_cat     TEXT,
                published     TEXT,
                sent_at       TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_sent_at ON sent_news(sent_at);
            CREATE INDEX IF NOT EXISTS idx_tickers ON sent_news(tickers);
            """
        )
        self.conn.commit()

    def _migrate_columns(self):
        """Add columns introduced after the first deployment (e.g. event_cat)."""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(sent_news)")}
        if "event_cat" not in cols:
            self.conn.execute("ALTER TABLE sent_news ADD COLUMN event_cat TEXT DEFAULT ''")
            self.conn.commit()
            log.info("schema migrated: added event_cat column")

    # ---- one-time migration from the old JSON store ---------------------
    def _migrate_from_json(self):
        if self.count() > 0 or not LEGACY_JSON.exists():
            return
        try:
            import json
            data = json.loads(LEGACY_JSON.read_text(encoding="utf-8"))
            ids = data.get("ids", {})
            if not ids:
                return
            now = datetime.now(timezone.utc).isoformat()
            rows = [(uid, "legacy", now) for uid in ids]
            self.conn.executemany(
                "INSERT OR IGNORE INTO sent_news (uid, source, sent_at) VALUES (?,?,?)",
                rows,
            )
            self.conn.commit()
            log.info("migrated %d ids from legacy seen.json", len(rows))
        except Exception as exc:
            log.warning("legacy migration skipped: %s", exc)

    # ---- dedup ----------------------------------------------------------
    def _load_recent_fingerprints(self) -> list[frozenset[str]]:
        cutoff = _iso_days_ago(self.window_days)
        cur = self.conn.execute(
            "SELECT fingerprint FROM sent_news WHERE sent_at >= ? AND fingerprint <> ''",
            (cutoff,),
        )
        return [frozenset(r["fingerprint"].split()) for r in cur.fetchall()]

    def _load_event_rows(self):
        """Recent (fingerprint, tickers, event_cat) for same-event dedup."""
        cutoff = _iso_hours_ago(self.event_window_hours)
        cur = self.conn.execute(
            "SELECT fingerprint, tickers, event_cat FROM sent_news "
            "WHERE sent_at >= ? AND tickers <> ''",
            (cutoff,),
        )
        rows = []
        for r in cur.fetchall():
            fp = frozenset((r["fingerprint"] or "").split())
            tickers = (r["tickers"] or "").split(",") if r["tickers"] else []
            rows.append((fp, tickers, r["event_cat"] or ""))
        return rows

    def seen(self, art: Article) -> bool:
        """True if this article (or a near-/same-event duplicate) was already sent."""
        cur = self.conn.execute("SELECT 1 FROM sent_news WHERE uid = ?", (art.uid,))
        if cur.fetchone():
            return True
        fp = art.fingerprint
        for other in self._recent_fps:
            if textutil.titles_similar(fp, other):
                return True
        # same-event (same ticker + same event category within the event window)
        for ofp, otickers, ocat in self._event_rows:
            if same_event(fp, art.tickers, art.event_cat, ofp, otickers, ocat):
                return True
        return False

    # ---- record ---------------------------------------------------------
    def record(self, art: Article):
        """Log a sent article. Idempotent on uid."""
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "INSERT OR IGNORE INTO sent_news "
            "(uid, canonical_url, title, fingerprint, tickers, reasons, source, "
            " score, event_cat, published, sent_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                art.uid,
                art.canonical,
                art.title,
                " ".join(sorted(art.fingerprint)),
                ",".join(art.tickers),
                _reasons_text(art),
                art.source_name,
                float(art.score),
                art.event_cat,
                art.published.isoformat() if art.published else "",
                now,
            ),
        )
        self.conn.commit()
        # keep the in-memory dedup sets current within this run
        self._recent_fps.append(art.fingerprint)
        self._event_rows.append((art.fingerprint, art.tickers, art.event_cat))

    # ---- housekeeping / inspection -------------------------------------
    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM sent_news").fetchone()[0]

    def ticker_counts_since(self, hours: int) -> dict[str, int]:
        """How many stories per PRIMARY ticker were sent in the last `hours`."""
        cutoff = _iso_hours_ago(hours)
        cur = self.conn.execute(
            "SELECT tickers FROM sent_news WHERE sent_at >= ? AND tickers <> ''",
            (cutoff,),
        )
        counts: dict[str, int] = {}
        for r in cur.fetchall():
            primary = (r["tickers"] or "").split(",")[0]
            if primary:
                counts[primary] = counts.get(primary, 0) + 1
        return counts

    def recent(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT sent_at, tickers, source, title FROM sent_news "
            "ORDER BY sent_at DESC LIMIT ?",
            (limit,),
        ).fetchall()

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


def _reasons_text(art: Article) -> str:
    parts = []
    for t, why in art.reasons.items():
        clean = [w for w in why if not w.startswith("[")]
        if clean:
            parts.append(f"{t}:{'/'.join(clean[:4])}")
    return "; ".join(parts)


def _iso_days_ago(days: int) -> str:
    from datetime import timedelta
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _iso_hours_ago(hours: int) -> str:
    from datetime import timedelta
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


# --------------------------------------------------------------------------
# CLI: inspect the log  ->  python -m src.db [N]
# --------------------------------------------------------------------------
if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 25
    db = NewsDB()
    print(f"\nTotal stories logged: {db.count()}\n")
    print(f"Last {n} sent:")
    for r in db.recent(n):
        print(f"  {r['sent_at'][:16]}  [{r['tickers'] or '-':<18}] {r['source'][:18]:<18} {r['title'][:70]}")
    db.close()
