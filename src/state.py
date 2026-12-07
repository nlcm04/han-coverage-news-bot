"""Persistent 'already sent' store so a cron run never re-pushes a story.

Stored as state/seen.json and committed back by the GitHub Action. Keeps both
canonical-URL ids and headline fingerprints (to catch the same story that later
appears on another source with a different URL). Auto-prunes old entries."""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from . import textutil
from .models import Article

log = logging.getLogger("state")

ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = ROOT / "state" / "seen.json"
RETENTION_DAYS = 21


class SeenStore:
    def __init__(self, path: Path = STATE_PATH):
        self.path = path
        self.ids: dict[str, float] = {}          # url_id -> ts
        self.fprints: list[tuple[list[str], float]] = []  # (tokens, ts)
        self._load()

    def _load(self):
        if not self.path.exists():
            log.info("no prior state; starting fresh")
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.ids = data.get("ids", {})
            self.fprints = [(f["t"], f["ts"]) for f in data.get("fprints", [])]
            log.info("loaded state: %d ids, %d fingerprints",
                     len(self.ids), len(self.fprints))
        except Exception as exc:
            log.warning("could not read state (%s); starting fresh", exc)

    def seen(self, art: Article) -> bool:
        if art.uid in self.ids:
            return True
        fp = art.fingerprint
        for toks, _ in self.fprints:
            if textutil.titles_similar(fp, frozenset(toks)):
                return True
        return False

    def mark(self, art: Article):
        now = time.time()
        self.ids[art.uid] = now
        self.fprints.append((list(art.fingerprint), now))

    def prune(self):
        cutoff = time.time() - RETENTION_DAYS * 86400
        self.ids = {k: v for k, v in self.ids.items() if v >= cutoff}
        self.fprints = [(t, ts) for t, ts in self.fprints if ts >= cutoff]

    def save(self):
        self.prune()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "ids": self.ids,
            "fprints": [{"t": t, "ts": ts} for t, ts in self.fprints],
            "updated": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        }
        self.path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=0), encoding="utf-8"
        )
        log.info("saved state: %d ids", len(self.ids))
