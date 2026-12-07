"""Text utilities: Vietnamese accent folding, normalisation, tokenisation,
title fingerprinting for cross-source dedup."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode

# Tracking params we strip so the same article on different links dedups cleanly.
_TRACKING_PREFIXES = ("utm_", "fbclid", "gclid", "ref", "cmp", "zarsrc", "spm")


def strip_accents(text: str) -> str:
    """Fold Vietnamese diacritics to ASCII: 'phốt pho' -> 'phot pho'.
    đ/Đ handled explicitly (NFD does not decompose them)."""
    if not text:
        return ""
    text = text.replace("đ", "d").replace("Đ", "D")
    nfkd = unicodedata.normalize("NFD", text)
    return "".join(c for c in nfkd if unicodedata.category(c) != "Mn")


def normalize(text: str) -> str:
    """Lowercase, accent-fold, collapse whitespace. Used for keyword matching."""
    text = strip_accents(text or "").lower()
    text = re.sub(r"\s+", " ", text)
    return text.strip()


_WORD_RE = re.compile(r"[a-z0-9&]+")


def tokens(text: str) -> list[str]:
    return _WORD_RE.findall(normalize(text))


def contains_phrase(haystack_norm: str, phrase: str) -> bool:
    """Word-boundary-aware phrase match on already-normalised text.
    `phrase` is normalised here. Avoids 'acv' matching inside 'reactive'."""
    p = normalize(phrase)
    if not p:
        return False
    pattern = r"(?<![a-z0-9])" + re.escape(p).replace(r"\ ", r"\s+") + r"(?![a-z0-9])"
    return re.search(pattern, haystack_norm) is not None


def canonical_url(url: str) -> str:
    """Strip tracking params + fragment so link-level dedup is stable."""
    if not url:
        return ""
    try:
        parsed = urlparse(url.strip())
        query = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=False)
            if not any(k.lower().startswith(pfx) for pfx in _TRACKING_PREFIXES)
        ]
        cleaned = parsed._replace(query=urlencode(query), fragment="")
        out = urlunparse(cleaned)
        return out.rstrip("/")
    except Exception:
        return url.strip().rstrip("/")


def url_id(url: str) -> str:
    return hashlib.sha1(canonical_url(url).encode("utf-8")).hexdigest()[:16]


_STOPWORDS = {
    "va", "la", "cua", "cho", "mot", "cac", "nhung", "da", "se", "trong", "voi",
    "den", "tu", "nam", "co", "khong", "duoc", "theo", "tai", "ve", "nay", "ra",
    "the", "and", "the", "for", "of", "to", "in", "on", "at", "by", "o", "len",
}


def title_fingerprint(title: str) -> frozenset[str]:
    """Significant-token set of a headline, for near-duplicate detection across
    sources (Jaccard over these sets)."""
    toks = [t for t in tokens(title) if t not in _STOPWORDS and len(t) > 1]
    return frozenset(toks)


def jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


def titles_similar(
    a: frozenset[str],
    b: frozenset[str],
    jac: float = 0.60,
    contain: float = 0.80,
    min_tokens: int = 5,
) -> bool:
    """True when two headlines describe the same event.
    Two signals, either suffices:
      * Jaccard overlap >= jac (reworded but similar length), OR
      * containment: the smaller headline is >= `contain` inside the larger
        (one outlet uses a short headline, another a long one — same story)."""
    if not a or not b:
        return False
    inter = len(a & b)
    if inter == 0:
        return False
    if inter / len(a | b) >= jac:
        return True
    smaller = min(len(a), len(b))
    if smaller >= min_tokens and inter / smaller >= contain:
        return True
    return False
