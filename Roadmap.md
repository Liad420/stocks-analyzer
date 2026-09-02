# Project Roadmap: Automated Stock Scanner & Telegram Bot

*Instructions for Cline: Follow these phases sequentially. Mark tasks with `[x]` when completed and tested. Pause and ask the user for confirmation before starting a new Phase.*

*Last updated after full code review (2026-09-01). Package status noted per phase — ask the user before installing anything new (per Rules.md).*

## Phase 1: Foundation & Safe State
- [x] Task 1.1: Create/verify `.gitignore` (ensure `.env`, `*.db`, `__pycache__/`, `charts/` are ignored). ✅ Done & committed with the roadmap initialization.
- [x] Task 1.2: Create a `.env.example` file with placeholder variables for TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID. ✅ Done & user-tested (python-dotenv already installed).
- [x] Task 1.3: Initialize `database.py` with SQLite logic. Create tables for `scanned_tickers` (with cooldown timestamps) to prevent duplicate alerts. ✅ Done & user-tested: self-test passed; real `scanner_results.db` migrated with all 85 existing rows preserved. Consolidates DB code scattered in `bulk_scanner.py`/`scanner.py`; adds the missing 24h cooldown logic.
- [x] Task 1.4 *(new)*: Retire or quarantine legacy `scanner.py` — it depends on `yfinance` + `matplotlib`, both uninstalled; the MCP-native `bulk_scanner.py` is its replacement. ✅ Done: moved to `legacy/` with README.

## Phase 2: Technical Analysis Upgrade ✅ COMPLETE
- [x] Task 2.1: Refactor existing TA logic to integrate `pandas-ta` or `scipy.signal` for robust peak/trough and pattern detection. ✅ Done: installed `scipy` 1.18.1; `_local_extrema` now uses `scipy.signal.find_peaks` with prominence filtering (3% of median price) — filters noise pivots while keeping the same function contract. Synthetic + live MCP tests pass.
- [x] Task 2.2: Add Risk Management calculations (Entry, Stop Loss below support, Take Profit targets) to the pattern logic. ✅ Done: `compute_risk()` + `risk` field on `PatternMatch`; all 5 detectors wired (Entry=breakout pivot, SL=2% under support, TP1/TP2 = measured-move & 2:1 R ordered, `rr_ok` flag at 1.5 R:R). Validated on synthetic + live AAPL/NVDA/TSLA scans.

## Phase 3: Visuals & Charting ✅ COMPLETE
- [x] Task 3.1: Update `charting.py` to overlay Entry, SL, and TP horizontal lines on the Plotly charts. ✅ Done: full-width dashed guides with priced labels for Entry / Stop / TP1 / TP2 drawn from the `PatternMatch.risk` block (guarded — only actionable setups get them). Verified `_figure()` emits 4 risk hlines.
- [x] Task 3.2: Implement logic to export a static image (e.g., PNG) of the chart to be used for Telegram, alongside the interactive HTML. ✅ Done: `save_chart_png()` reuses `_figure()` and exports via `kaleido` 1.4.0 (installed in the venv by design decision — cross-platform/easiest=most robust, survives the Phase 6 cloud move; user opted "I decide → most robust"). `bulk_scanner.py` now writes `<TICKER>.png` next to `<TICKER>.html`. `charting.py` self-test passes (HTML + PNG non-empty).

## Phase 4: AI Fundamental Context (Tavily) ✅ COMPLETE
- [x] Task 4.1: Create `news_agent.py`. ✅ Done: `summarize_news(ticker) -> {'summary', 'url'} | None` via Tavily REST (`requests`, already installed; zero new deps). One API call with `include_answer=True`, `topic=news`, 7-day window; answer trimmed to 2 sentences (`_two_sentences`, unit-verified). Graceful degradation — missing key / network errors / empty answers log a warning and return `None` so a news failure never kills a scan. Self-test in `__main__` (skip-path verified without key).
- [x] Task 4.2: Integrate Tavily to fetch recent news for a ticker when a pattern is found, returning a 2-sentence summary. ✅ Done & user-tested live: real `TAVILY_API_KEY` in local `.env` (gitignored); live AAPL self-test returns a real 2-sentence news summary + source URL. Fixed the self-check en route (counting "." chars broke on decimals like "2.5%" — now asserts the trimmer is a no-op, the true 2-sentence property). Final wiring into the alert flow happens in Task 6.1.

## Phase 5: Telegram Integration ✅ COMPLETE
- [x] Task 5.1: Create `notifier.py`. ✅ Done: plain `requests` against the Telegram Bot HTTP API (zero new deps — `python-telegram-bot` skipped per YAGNI). `send_alert(ticker, pattern, status, price, risk, news, png_path)` — sends `sendPhoto` with caption when a chart PNG exists, else `sendMessage`; graceful degradation (missing config / API errors log a warning, return `False`, never kill a scan). Message limits respected (caption 1024 / text 4096). Self-test in `__main__` with a 3-rung ladder: no token → config guidance; token without chat id → auto-detects the chat id via `getUpdates`; both set → live send asserted.
- [x] Task 5.2: Write the Telegram bot integration to send a formatted message (Ticker, Pattern, Risk Levels, News Summary) and attach the static chart image. ✅ Done & live-tested: `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` in local `.env` (gitignored); chat id auto-detected via the self-test's `getUpdates` ladder, test alert delivered to the user's Telegram (user-confirmed + re-verified in-session: "ALL CHECKS PASSED (test alert delivered to Telegram)"). `format_alert()` renders HTML-escaped Ticker/Pattern/Price/Entry–Stop–TP1–TP2/R:R/News+source; PNG attachment wired via `save_chart_png` output from Task 3.2. Final wiring into the scan loop happens in Task 6.1.

## Phase 6: Cloud Readiness & Automation
- [ ] Task 6.1: Create an `app.py` or `main.py` entry point that connects the Database, Scanner, News Agent, and Notifier. *(Will reuse `bulk_scanner.run_scan` as the engine.)*
- [ ] Task 6.2: Implement a scheduling loop (e.g., using the `schedule` library) so the script runs automatically at market close or specific intervals. *⚠️ `schedule` not installed — alternatives: ask user to install it, use a plain `asyncio`/`time` loop (zero deps), or Windows Task Scheduler (no code, cloud-unfriendly). Recommend asking for `schedule`.*
