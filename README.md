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

# one scan of the full universe + charts + DB log (no alerts):
& $py bulk_scanner.py

# the autonomous bot — one alert cycle now:
& $py main.py

# the bot on a schedule (weekdays at SCAN_TIME from .env, default 16:05):
& $py main.py --loop

# quick test with a small universe, without sending Telegram messages:
& $py main.py --tickers AAPL,NVDA --dry-run
```

Each module also self-tests when run directly: `database.py`, `patterns.py`,
`charting.py`, `news_agent.py`, `notifier.py`.

## Architecture

| Module | Role |
|---|---|
| `main.py` | Entry point / scheduler — wires everything together |
| `bulk_scanner.py` | Scanner engine — MCP data, universe, pattern ranking |
| `patterns.py` | The 5 O'Neil-style detectors + risk math (scipy extrema) |
| `charting.py` | Plotly HTML charts + PNG export (kaleido) |
| `database.py` | SQLite — alert cooldown registry + pattern history |
| `news_agent.py` | Tavily 2-sentence news summaries |
| `notifier.py` | Telegram delivery (message + chart photo) |

Data flows through the local `tradingview-mcp` server (`tradingview-mcp/`) —
no direct external data APIs. Secrets live in `.env` (gitignored).

## Roadmap & status

See [Roadmap.md](Roadmap.md). Phases 1–5 complete; Phase 6 (automation) in
progress; Phase 7 (alert performance tracking) planned.

**Disclaimer:** educational tool, not financial advice. All analysis is
informational only — do your own research before trading.

## Watchlist

Set `WATCHLIST=AAPL,NVDA,...` in `.env` to scan your own list (used by every run, `--loop` included). Leave it empty to scan the full top-100 US stock universe via the screener. `--tickers` overrides both for a single run.
