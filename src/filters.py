"""Relevance scoring + deduplication.

Relevance strategy (handles news that never names the ticker):
  * ANCHOR match (company/ticker/unique project) -> instant relevance.
  * Otherwise accumulate score from STRONG (weight 4) and CONTEXT (weight 1)
    keywords, doubled when the hit is in the TITLE. Tag the ticker if score
    >= its min_score. This lets '2 strong driver terms' or '1 strong in the
    headline' qualify, while a lone broad word ('hàng không') never does.
  * EXCLUDE terms veto a ticker (kills homonyms / place names).
  * MACRO themes fan a story out to several tickers at once (e.g. jet fuel).
  * Google-News query feeds pre-credit their target tickers with a small boost,
    since the feed itself is already topic-scoped.

Dedup:
  * Link-level: canonical URL hash (handled by state + here within a run).
  * Story-level: Jaccard similarity of headline fingerprints across sources;
    the higher-authority / richer copy wins.
"""
from __future__ import annotations

import logging

from . import textutil
from .models import Article

log = logging.getLogger("filters")


class RelevanceEngine:
    def __init__(self, coverage: dict):
        self.coverage = coverage
        d = coverage.get("defaults", {})
        self.strong_w = int(d.get("strong_weight", 4))
        self.context_w = int(d.get("context_weight", 1))
        self.title_mult = int(d.get("title_multiplier", 2))
        self.default_min = int(d.get("min_score", 6))
        self.tickers = coverage.get("tickers", {})
        self.macro = coverage.get("macro_themes", [])
        self.event_categories = coverage.get("event_categories", {})

    def classify_event(self, title_norm: str, body_norm: str) -> str:
        """Pick the event category with the most keyword hits (title weighted)."""
        best, best_score = "", 0
        for cat, phrases in self.event_categories.items():
            score = 0
            for p in phrases:
                if textutil.contains_phrase(title_norm, p):
                    score += 2
                elif textutil.contains_phrase(body_norm, p):
                    score += 1
            if score > best_score:
                best, best_score = cat, score
        return best

    def _hits(self, phrases, title_norm, body_norm):
        """Return list of (phrase, in_title) for phrases present in title/body."""
        found = []
        for p in phrases or []:
            in_title = textutil.contains_phrase(title_norm, p)
            in_body = in_title or textutil.contains_phrase(body_norm, p)
            if in_body:
                found.append((p, in_title))
        return found

    def score_article(self, art: Article, hint_tickers: tuple[str, ...] = ()):
        title_norm = textutil.normalize(art.title)
        body_norm = textutil.normalize(" ".join([art.summary_raw, art.body]))

        matched: dict[str, float] = {}
        reasons: dict[str, list[str]] = {}

        for ticker, meta in self.tickers.items():
            # Veto first.
            excl = self._hits(meta.get("exclude"), title_norm, body_norm)
            anchors = self._hits(meta.get("anchors"), title_norm, body_norm)
            strongs = self._hits(meta.get("strong"), title_norm, body_norm)
            contexts = self._hits(meta.get("context"), title_norm, body_norm)

            if excl and not anchors:
                continue  # excluded (anchors override a veto)

            score = 0.0
            why: list[str] = []

            for p, in_title in anchors:
                score += 10 * (self.title_mult if in_title else 1)
                why.append(p)
            for p, in_title in strongs:
                score += self.strong_w * (self.title_mult if in_title else 1)
                why.append(p)
            for p, in_title in contexts:
                score += self.context_w * (self.title_mult if in_title else 1)

            # Topic-scoped feed boost.
            if ticker in hint_tickers:
                score += self.strong_w
                if strongs or anchors:
                    why.append("[chủ đề nguồn]")

            min_score = int(meta.get("min_score", self.default_min))
            relevant = bool(anchors) or score >= min_score

            # A lone context word (no strong/anchor, only hint) must not qualify.
            if relevant and not anchors and not strongs and not (
                ticker in hint_tickers and contexts
            ):
                relevant = False

            if relevant:
                matched[ticker] = score
                reasons[ticker] = _dedupe_keep_order(why) or ["[chủ đề liên quan]"]

        # Macro themes: fan out.
        for theme in self.macro:
            th_hits = self._hits(theme.get("strong"), title_norm, body_norm)
            if not th_hits:
                continue
            theme_score = sum(
                self.strong_w * (self.title_mult if in_t else 1) for _, in_t in th_hits
            )
            for t in theme.get("tickers", []):
                if t not in self.tickers:
                    continue
                if self._hits(self.tickers[t].get("exclude"), title_norm, body_norm) \
                        and not self._hits(self.tickers[t].get("anchors"), title_norm, body_norm):
                    continue
                matched[t] = matched.get(t, 0.0) + theme_score
                r = reasons.setdefault(t, [])
                r.append(f"[{theme.get('name','macro')}]")

        if not matched:
            return False

        ranked = sorted(matched.items(), key=lambda kv: kv[1], reverse=True)
        art.tickers = [t for t, _ in ranked]
        art.score = ranked[0][1]
        art.reasons = {t: _dedupe_keep_order(reasons.get(t, [])) for t, _ in ranked}
        art.event_cat = self.classify_event(title_norm, body_norm)
        return True


def _dedupe_keep_order(items):
    seen, out = set(), []
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


# ---------------------------------------------------------------------------
# Deduplication
# ---------------------------------------------------------------------------
def same_event(fp_a, tickers_a, cat_a, fp_b, tickers_b, cat_b) -> bool:
    """Two stories are the same event if EITHER:
      * their headlines are lexically similar (titles_similar), OR
      * they share the same primary ticker AND the same non-empty event
        category (e.g. both TLG + ma_ownership) — this catches same-event
        stories whose headlines use completely different words.
    """
    if textutil.titles_similar(fp_a, fp_b):
        return True
    if cat_a and cat_a == cat_b and tickers_a and tickers_b:
        if tickers_a[0] == tickers_b[0]:
            # tiny lexical anchor (same ticker => company tokens shared) guards
            # against merging two headlines that share literally nothing.
            if len(fp_a & fp_b) >= 2:
                return True
    return False


def dedup_within_run(articles: list[Article]) -> list[Article]:
    """Collapse the same story arriving from multiple feeds in one run.
    Keep the richer/more authoritative copy; merge ticker tags & reasons."""
    kept: list[Article] = []
    for art in articles:
        fp = art.fingerprint
        dup_of = None
        for existing in kept:
            if existing.canonical == art.canonical:
                dup_of = existing
                break
            if same_event(existing.fingerprint, existing.tickers, existing.event_cat,
                           fp, art.tickers, art.event_cat):
                dup_of = existing
                break
        if dup_of is None:
            kept.append(art)
            continue
        # Merge into whichever becomes the winner.
        winner, loser = _pick_winner(dup_of, art)
        if winner is art:
            kept[kept.index(dup_of)] = art
            _merge_tags(art, dup_of)
        else:
            _merge_tags(dup_of, art)
    return kept


def _pick_winner(a: Article, b: Article):
    """Higher source weight wins; tie-break on body/summary richness."""
    a_key = (a.source_weight, len(a.body), len(a.summary_raw))
    b_key = (b.source_weight, len(b.body), len(b.summary_raw))
    return (a, b) if a_key >= b_key else (b, a)


def _merge_tags(winner: Article, loser: Article):
    for t in loser.tickers:
        if t not in winner.tickers:
            winner.tickers.append(t)
    for t, why in loser.reasons.items():
        merged = _dedupe_keep_order(winner.reasons.get(t, []) + why)
        winner.reasons[t] = merged
    winner.score = max(winner.score, loser.score)
