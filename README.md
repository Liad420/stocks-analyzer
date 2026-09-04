# STOCKS ANALYZER 📈

Automated O'Neil-style stock scanner with Telegram alerts. Scans the top-100
US stocks (+ ETF watchlist) daily via a local TradingView MCP server, detects
5 chart patterns (Cup & Handle, Double Bottom, Ascending Triangle, Bull Flag,
Flat Base), computes Entry / Stop Loss / Take Profit levels, enriches the
setup with an AI news summary (Tavily), and delivers a formatted alert with a
chart PNG to Telegram — with a cooldown so you never get the same alert twice.

## Setup

```powershell
# 1. Python venv (the tradingview-mcp venv already has everything)
python -m venv tradingview-mcp\.venv
tradingview-mcp\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2. Secrets — copy .env.example to .env and fill in:
#    TAVILY_API_KEY      https://app.tavily.com  (news summaries)
#    TELEGRAM_BOT_TOKEN  @BotFather -> /newbot   (alert delivery)
#    TELEGRAM_CHAT_ID    your chat id (auto-detected, see below)
```

## Run

```powershell
$py = "tradingview-mcp\.venv\Scripts\python.exe"

# EASIEST — the desktop control panel (no console window):
#   double-click  "Start Stocks Analyzer.vbs"
# Tabs: Main / Pullback / High Vol screeners + a Custom ticker box.
# Scan any list with a button; the Telegram bot (/list /arm /dismiss
# /graph — on-demand charts) stays online while the window is open
# (minimize = keep running).
& $py gui.py

# one scan of the full universe + charts + DB log (no alerts):
& $py bulk_scanner.py

# the autonomous bot — one alert cycle now:
& $py main.py

# the bot on a schedule (weekdays: scans at SCAN_TIMES + intraday breakout
# checkpoints at MONITOR_TIMES from .env):
& $py main.py --loop

# one intraday breakout checkpoint for currently ARMED setups (Task 8.6):
& $py main.py --monitor

# quick test with a small universe, without sending Telegram messages:
& $py main.py --tickers AAPL,NVDA --dry-run
```

Each module also self-tests when run directly: `database.py`, `patterns.py`,
`charting.py`, `news_agent.py`, `notifier.py`.

## Architecture

| Module | Role |
|---|---|
| `main.py` | Entry point / scheduler — wires everything together; intraday breakout checkpoints (8.6) |
| `gui.py` | Desktop control panel — per-screener tabs, custom lists, bot online |
| `bulk_scanner.py` | Scanner engine — MCP data, universe, pattern ranking |
| `patterns.py` | The 5 O'Neil-style detectors + risk math (scipy extrema) |
| `charting.py` | Plotly HTML charts + PNG export (kaleido) |
| `database.py` | SQLite — alert cooldown registry + pattern history |
| `watchlists.py` | Live TradingView screener lists (main / pullback / highvol) |
| `news_agent.py` | Tavily 2-sentence news summaries |
| `notifier.py` | Telegram delivery (message + chart photo) |
| `telegram_bot.py` | Commands from your phone (/list /arm /dismiss /graph) |

Data flows through the local `tradingview-mcp` server (`tradingview-mcp/`) —
no direct external data APIs. Secrets live in `.env` (gitignored).

## Roadmap & status

See [Roadmap.md](Roadmap.md). Phases 1–5 complete; Phase 6 (automation) in
progress; Phase 7 (alert performance tracking) planned.

**Disclaimer:** educational tool, not financial advice. All analysis is
informational only — do your own research before trading.

## Watchlist

Set `WATCHLIST=AAPL,NVDA,...` in `.env` to scan your own list (used by every run, `--loop` included). Leave it empty to use the **`main` screener** (price > $5, above 50/150/200 SMA, below 20 SMA, RSI 40–60, 10d avg vol > 500K — resolved live from TradingView each run). `--tickers` overrides both for a single run.
