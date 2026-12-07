# HAN Coverage Intelligence Bot — Aviation & Industrials

Self-contained news bot that scrapes diversified Vietnamese + official sources,
filters for stories relevant to a defined equity coverage list (even when the
company/ticker is **never named**), de-duplicates across sources and across runs,
and pushes each matched story to a Telegram group — **one news item per message**
with headline + summary + which tickers it relates to + link.

Runs on GitHub Actions cron. The core pipeline is fully self-contained (keyword
relevance + extractive summaries, no API). An **optional semantic layer** calls
a **free LLM API** (Google Gemini's free tier by default; any OpenAI-compatible
provider works) as an extra cross-source de-duplication filter and to write
sharper summaries. It needs one GitHub secret (`LLM_API_KEY`); if that secret is
absent — or the call fails — the bot falls back automatically to the keyword
engine. See [Enable the semantic layer](#enable-the-semantic-layer-optional).

**Coverage:** `ACV` `HVN` `VJC` `AST` (aviation) · `DGC` `DHC` `PTB` `TLG` (industrials)

---

## How it works

```
 RSS feeds  ─┐
             ├─► scrape ─► keyword relevance ─► dedup (run) ─► dedup (history)
 Google News ┘            + ticker tagging                      │
                                                                ▼
                                            LLM layer (optional, free API):
                                            semantic same-event dedup + summary
                                                                │  └─ fallback ─┐
                                                                ▼               ▼
          Telegram  ◄── render (1 msg/news) ◄──────── summary (LLM or extractive)
```

1. **Scrape** (`src/scraper.py`) — pulls ~18 curated RSS feeds (CafeF, Vietstock,
   VnEconomy, Báo Đầu tư, VietnamBiz, Báo Chính phủ, Báo Giao thông/Xây dựng, …)
   **plus** auto-generated Google-News search feeds built from every coverage
   query. Google-News search is the main way thematic stories that never mention
   the ticker get caught (e.g. *"giá phốt pho vàng"* → DGC). Dead feeds are
   skipped, never fatal; Google-News 429s are retried with backoff.

2. **Relevance + tagging** (`src/filters.py`, driven by `config/coverage.yaml`):
   - **anchors** — company/ticker/unique project ⇒ instant match.
   - **strong** — driver-specific terms (weight 4); ~2 of them, or 1 in the
     headline, qualify.
   - **context** — broad sector words (weight 1); only add weight to an already
     supported story.
   - **exclude** — veto homonyms/place names (e.g. *phường Phú Tài*).
   - **macro themes** — one jet-fuel story fans out to ACV/HVN/VJC at once.
   Matching is accent-insensitive and word-boundary aware. A title hit counts
   double.

3. **Dedup + database** — within a run, the same story from several sources
   collapses to the richest/most authoritative copy (headline-fingerprint
   Jaccard). Across runs, a **SQLite database** (`state/news.db`) keeps a
   permanent, queryable log of every story sent and guarantees nothing is pushed
   twice:
   - **exact** url hash → a given article is sent at most once, *ever*;
   - **near-duplicate** headline fingerprint → the same event reworded by another
     outlet is suppressed for `dedup_window_days` (default 30).
   The DB is committed back by the Action each run. Inspect it any time:
   ```bash
   python -m src.db 30        # show the last 30 stories sent
   ```

   **Semantic layer (optional, `src/llm.py`)** — when `LLM_API_KEY` is set, the
   fresh candidates are sent to a free LLM in one batched call that does what
   keyword rules cannot: it merges stories about the *same event* worded
   differently across outlets (e.g. three outlets' takes on the TLG/Kokuyo board
   change → one), drops anything not truly tied to the coverage, re-tags tickers,
   and writes a 2-sentence Vietnamese summary. It is **best effort**: no key, a
   rate-limit (429), an auth error, or any bad response all fall back cleanly to
   the keyword path below — the bot never depends on it. Disable it for a run
   with `--no-llm`. Configure via env (see below): `LLM_BASE_URL`, `LLM_MODEL`,
   `LLM_MAX_ITEMS` (default 40).

4. **Summary** (`src/summarizer.py`) — used whenever the semantic layer didn't
   write one: purely extractive — lead sentence + the sentences carrying the
   matched driver terms ("why it matters"). No API.

5. **Telegram** (`src/telegram.py`) — one minimal, informative message per
   article (no icons, no large link-preview card):

   > **Headline**
   >
   > **ACV · AST** — khách quốc tế, sân bay Long Thành
   > CafeF · 2 giờ trước
   >
   > _summary…_
   >
   > Đọc bài gốc

---

## Setup

### 1. Create a Telegram bot + get the chat id
1. Message **@BotFather** → `/newbot` → copy the **bot token**.
2. Add the bot to your group (and make it an admin if the group restricts posting).
3. Get the **chat id**: add **@RawDataBot** to the group briefly, or call
   `https://api.telegram.org/bot<TOKEN>/getUpdates` after sending a message in the
   group, and read `chat.id` (group ids look like `-1001234567890`).

### 2. Add GitHub repository secrets
`Settings → Secrets and variables → Actions → New repository secret`:

| Secret | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | the BotFather token |
| `TELEGRAM_CHAT_ID`   | the group chat id (e.g. `-1001234567890`) |
| `LLM_API_KEY` *(optional)* | free LLM key for the semantic de-dup layer — see below |

### 3. Push the repo
The workflow `.github/workflows/news-bot.yml` runs on the cron schedule and also
has a manual **Run workflow** button (with a *dry run* toggle). It needs
`contents: write` permission (already set) so it can commit `state/news.db`.

> First live run can be chatty (it has no history). Use the **dry run** button
> once, or temporarily set a low `max_messages`, to sanity-check.

### Enable the semantic layer (optional)

The keyword engine already de-dups across sources, but stories about the *same
event* worded very differently can slip through. The semantic layer closes that
gap with one free LLM call per run. It's **off until you add a key** — without
it the bot runs keyword-only.

**Currently wired to Groq (free, reliable, fast).**
1. Get a free key at <https://console.groq.com/keys> (sign in → *Create API Key*).
2. Add it as repo secret **`LLM_API_KEY`** (same Actions secrets page as above).

That's it — the next run logs `semantic layer active (model=llama-3.3-70b-versatile)`.
The provider/model are set in the workflow `env:` (`LLM_BASE_URL`, `LLM_MODEL`).

> The code's built-in default (if you remove those `env:` lines) is **Google
> Gemini** — key from <https://aistudio.google.com/app/apikey>. Gemini's free
> tier can return `503 "high demand"`; Groq is used here because it's steadier.

**Use a different provider** (no code change — set repo *variables* or edit the
`env:` in the workflow):

| Provider | `LLM_BASE_URL` | `LLM_MODEL` |
|---|---|---|
| Gemini (default) | *(unset)* | `gemini-flash-latest` |
| Groq | `https://api.groq.com/openai/v1` | `llama-3.3-70b-versatile` |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` |

Any OpenAI-compatible Chat Completions endpoint works. `LLM_MAX_ITEMS` (default
40) caps how many candidates are sent per run.

---

## Run locally

```bash
pip install -r requirements.txt

# See exactly what WOULD be sent, without touching Telegram:
python -m src.main --dry-run --max 8

# Real send (needs env vars):
export TELEGRAM_BOT_TOKEN=...     # PowerShell: $env:TELEGRAM_BOT_TOKEN="..."
export TELEGRAM_CHAT_ID=...
python -m src.main
```

Flags: `--dry-run` (no Telegram), `--max N` (cap messages/run), `--no-body`
(skip article fetch — faster, weaker summaries), `--verbose`.

---

## Tuning (no code changes)

- **`config/coverage.yaml`** — the brain. Add/adjust `anchors / strong / context /
  exclude / queries` per ticker, add a new ticker block, or add a `macro_themes`
  entry. Lower a ticker's `min_score` to widen its net, raise it to tighten.
- **`config/sources.yaml`** — add/remove RSS feeds, change `lookback_hours`
  (freshness window), `max_items_per_feed`, or Google-News locale/pacing.
- **Schedule** — edit the `cron:` lines in the workflow (UTC; Vietnam = UTC+7).

### Adding a new stock
Add a block under `tickers:` in `coverage.yaml` with its names, driver terms,
exclusions and a few Google-News `queries`. That's it — sourcing and filtering
pick it up automatically on the next run.

---

## Files

```
config/coverage.yaml   relevance taxonomy per ticker (the IP)
config/sources.yaml    RSS feed registry + settings
src/scraper.py         fetch feeds + article bodies (backoff, gnews unwrap)
src/sources.py         build feed list + Google-News search feeds
src/filters.py         relevance scoring + tagging + dedup
src/summarizer.py      extractive summary (no API)
src/llm.py             optional LLM semantic dedup/summary layer (free API)
src/telegram.py        message rendering + delivery
src/db.py              SQLite log + cross-run dedup (NewsDB); `python -m src.db`
src/main.py            pipeline orchestration
.github/workflows/news-bot.yml   cron + manual trigger + DB commit
state/news.db          SQLite log of every story sent (committed by the Action)
```

## Notes & limits
- Relevance is keyword/heuristic — expect the occasional miss or over-tag. Tune
  `coverage.yaml` over time; it is designed to be edited.
- Feeds change URLs; a dead feed logs a warning and is skipped. Google News keeps
  coverage resilient if a specific site feed breaks.
- Respect source terms of use; this polls public RSS at a low rate.
