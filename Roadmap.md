# Project Roadmap: Automated Stock Scanner & Telegram Bot

*Instructions for Cline: Follow these phases sequentially. Mark tasks with `[x]` when completed and tested. Pause and ask the user for confirmation before starting a new Phase.*

*Last updated after full code review (2026-09-01). Package status noted per phase — ask the user before installing anything new (per Rules.md).*

## Phase 1: Foundation & Safe State
- [x] Task 1.1: Create/verify `.gitignore` (ensure `.env`, `*.db`, `__pycache__/`, `charts/` are ignored). ✅ Done & committed with the roadmap initialization.
- [ ] Task 1.2: Create a `.env.example` file with placeholder variables for TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID. *(python-dotenv already installed ✅)* — DONE locally, awaiting user test confirmation before checkbox.
- [ ] Task 1.3: Initialize `database.py` with SQLite logic. Create tables for `scanned_tickers` (with cooldown timestamps) to prevent duplicate alerts. *(Consolidates the DB code currently scattered in `bulk_scanner.py`/`scanner.py` into one module; cooldown logic is genuinely missing today — every scan re-alerts.)* — DONE locally: self-test passed, real DB migrated (85 rows preserved), awaiting user confirmation.
- [ ] Task 1.4 *(new)*: Retire or quarantine legacy `scanner.py` — it depends on `yfinance` + `matplotlib`, both uninstalled; the MCP-native `bulk_scanner.py` is its replacement. — DONE locally: moved to `legacy/` with README, awaiting user confirmation.

## Phase 2: Technical Analysis Upgrade
- [ ] Task 2.1: Refactor existing TA logic to integrate `pandas-ta` or `scipy.signal` for robust peak/trough and pattern detection. *⚠️ Neither is installed — alternatives: (a) ask user to install `scipy` (small, reliable `scipy.signal.argrelextrema`), or (b) harden the existing pure-Python extrema helpers in `patterns.py` with zero new deps. Recommend (b) first, install only if precision issues appear.*
- [ ] Task 2.2: Add Risk Management calculations (Entry, Stop Loss below support, Take Profit targets) to the pattern logic. *(Zero new deps — pure math on existing anchors/levels. Entry = breakout level, SL below handle/base low, TP via measured-move / 2:1 R-multiple.)*

## Phase 3: Visuals & Charting
- [ ] Task 3.1: Update `charting.py` to overlay Entry, SL, and TP horizontal lines on the Plotly charts. *(Zero new deps ✅)*
- [ ] Task 3.2: Implement logic to export a static image (e.g., PNG) of the chart to be used for Telegram, alongside the interactive HTML. *⚠️ Requires `kaleido` — must ask user to install. Alternative: Chrome-based export via installed `plotly_get_chrome`.*

## Phase 4: AI Fundamental Context (Tavily)
- [ ] Task 4.1: Create `news_agent.py`. *(Zero new deps ✅)*
- [ ] Task 4.2: Integrate Tavily MCP to fetch recent news for a ticker when a pattern is found, returning a 2-sentence summary. *⚠️ Blocked: Tavily is available to Cline directly, but NOT configured as an MCP server in `cline_mcp_settings.json` — for the bot to call Tavily autonomously we need either a Tavily API key in `.env` (call REST API via `requests`, already installed) or a Tavily MCP server entry. Decide with user.*

## Phase 5: Telegram Integration
- [ ] Task 5.1: Create `notifier.py`. *(Zero new deps if using plain `requests` against the Telegram Bot HTTP API ✅ — `python-telegram-bot` library optional, ask user.)*
- [ ] Task 5.2: Write the Telegram bot integration to send a formatted message (Ticker, Pattern, Risk Levels, News Summary) and attach the static chart image. *(Depends on 3.2 for the image; message-only alerts can ship earlier.)*

## Phase 6: Cloud Readiness & Automation
- [ ] Task 6.1: Create an `app.py` or `main.py` entry point that connects the Database, Scanner, News Agent, and Notifier. *(Will reuse `bulk_scanner.run_scan` as the engine.)*
- [ ] Task 6.2: Implement a scheduling loop (e.g., using the `schedule` library) so the script runs automatically at market close or specific intervals. *⚠️ `schedule` not installed — alternatives: ask user to install it, use a plain `asyncio`/`time` loop (zero deps), or Windows Task Scheduler (no code, cloud-unfriendly). Recommend asking for `schedule`.*
