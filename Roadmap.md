# Project Roadmap: Automated Stock Scanner & Telegram Bot

*Instructions for Cline: Follow these phases sequentially. Mark tasks with `[x]` when completed and tested. Pause and ask the user for confirmation before starting a new Phase.*

## Phase 1: Foundation & Safe State
- [ ] Task 1.1: Create/verify `.gitignore` (ensure `.env`, `*.db`, `__pycache__/`, `charts/` are ignored).
- [ ] Task 1.2: Create a `.env.example` file with placeholder variables for TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.
- [ ] Task 1.3: Initialize `database.py` with SQLite logic. Create tables for `scanned_tickers` (with cooldown timestamps) to prevent duplicate alerts.

## Phase 2: Technical Analysis Upgrade
- [ ] Task 2.1: Refactor existing TA logic to integrate `pandas-ta` or `scipy.signal` for robust peak/trough and pattern detection.
- [ ] Task 2.2: Add Risk Management calculations (Entry, Stop Loss below support, Take Profit targets) to the pattern logic.

## Phase 3: Visuals & Charting
- [ ] Task 3.1: Update `charting.py` to overlay Entry, SL, and TP horizontal lines on the Plotly charts.
- [ ] Task 3.2: Implement logic to export a static image (e.g., PNG) of the chart to be used for Telegram, alongside the interactive HTML.

## Phase 4: AI Fundamental Context (Tavily)
- [ ] Task 4.1: Create `news_agent.py`.
- [ ] Task 4.2: Integrate Tavily MCP to fetch recent news for a ticker when a pattern is found, returning a 2-sentence summary.

## Phase 5: Telegram Integration
- [ ] Task 5.1: Create `notifier.py`.
- [ ] Task 5.2: Write the Telegram bot integration to send a formatted message (Ticker, Pattern, Risk Levels, News Summary) and attach the static chart image.

## Phase 6: Cloud Readiness & Automation
- [ ] Task 6.1: Create an `app.py` or `main.py` entry point that connects the Database, Scanner, News Agent, and Notifier.
- [ ] Task 6.2: Implement a scheduling loop (e.g., using the `schedule` library) so the script runs automatically at market close or specific intervals.
