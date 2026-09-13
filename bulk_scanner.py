"""
Bulk Stock Scanner â€” multi-pattern (O'Neil-style) via tradingview-mcp
=====================================================================

Spawns the LOCAL tradingview-mcp server over stdio and calls its MCP tools to
fetch daily OHLCV history AND the top-100 US stock universe (stock_screener)
â€” no yfinance / external API calls are made from this script; every data
request goes through the MCP boundary.

Universe:
  ~100 largest US common stocks (fetched live via the MCP stock_screener tool)
  + a hardcoded ETF/index watchlist. Falls back to the hardcoded list if the
  screener call fails.

Patterns evaluated per ticker (patterns.py):
  Cup & Handle, Double Bottom, Ascending Triangle, Bull Flag, Flat Base.
The best-ranked match (FOUND > DEVELOPING, then pattern significance) wins.

Output:
  * Terminal table â€” ticker / price / pattern / status / reason
  * Interactive Plotly charts for every RELEVANT ticker -> charts/*.html
    plus a charts/index.html overview page
  * Every RELEVANT ticker inserted into scanner_results.db
    (table relevant_patterns â€” created if missing)

Run with the tradingview-mcp venv python (it ships the `mcp` client SDK):

    ".venv\\Scripts\\python.exe" bulk_scanner.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from datetime import datetime

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from patterns import scan_all_patterns
import charting

# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------
HERE = os.path.dirname(os.path.abspath(__file__))
VENV_PYTHON = os.path.join(
    HERE, "tradingview-mcp", ".venv",
    "Scripts" if os.name == "nt" else "bin",
    "python.exe" if os.name == "nt" else "python",
)
SERVER_ARGS = ["-m", "tradingview_mcp.server"]
HISTORY_PERIOD = "1y"          # 6-12 months of daily data
MAX_CONCURRENT = 6             # parallel MCP calls to the server
UNIVERSE_SIZE = 100            # top-N US stocks from the MCP stock_screener
MIN_PRICE = 5.0                # skip penny names from the screener result
MAKE_CHARTS = True             # render interactive Plotly charts

DB_PATH = os.path.join(HERE, "scanner_results.db")

# Hardcoded fallback + ETF/index watchlist
WATCHLIST = [
    "AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA", "AMD",
    "NFLX", "AVGO", "CRM", "ORCL", "ADBE", "INTC", "QCOM", "QQQ",
    "SPY", "DIA", "IWM", "XLK",
]
ETF_LIST = [
    "QQQ", "SPY", "DIA", "IWM", "XLK", "SMH", "XLF", "XLE", "XLY",
    "XLP", "XLU", "XBI", "ARKK", "VTI", "VOO",
]


# ----------------------------------------------------------------------------
# MCP transport
# ----------------------------------------------------------------------------
def _server_params() -> StdioServerParameters:
    """Spawn the local tradingview-mcp server with the venv interpreter."""
    command = VENV_PYTHON if os.path.exists(VENV_PYTHON) else sys.executable
    return StdioServerParameters(command=command, args=SERVER_ARGS)


async def call_tool(session: ClientSession, name: str, arguments: dict):
    """Call an MCP tool and return its parsed JSON payload (or raw text)."""
    result = await session.call_tool(name, arguments)
    if getattr(result, "isError", False):
        text = " ".join(getattr(b, "text", "") for b in result.content)
        raise RuntimeError(f"MCP tool {name} failed: {text[:300]}")
    for block in result.content:
        text = getattr(block, "text", None)
        if text is None:
            continue
        try:
            return json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return text
    return None


async def fetch_daily_history(session: ClientSession, ticker: str,
                              period: str = HISTORY_PERIOD) -> list[dict]:
    """Fetch daily OHLCV candles for one ticker via the MCP server.

    period defaults to the scanner's full lookback; quote checks (Task 8.6)
    pass a short period so the last candle doubles as a live price.
    """
    payload = await call_tool(session, "daily_price_history",
                              {"symbol": ticker, "period": period})
    if not isinstance(payload, dict) or "candles" not in payload:
        raise RuntimeError(f"unexpected payload for {ticker}: {str(payload)[:200]}")
    return payload["candles"]


async def fetch_universe(session: ClientSession) -> list[str]:
    """Broaden the search: top-N US common stocks via the MCP stock_screener.

    Falls back to the hardcoded WATCHLIST if the screener call fails.
    """
    try:
        payload = await call_tool(session, "stock_screener", {
            "country": "america", "stock_type": "common",
            "limit": UNIVERSE_SIZE, "sort_by": "market_cap", "compact": True,
        })
        rows = payload.get("rows", []) if isinstance(payload, dict) else []
        tickers: list[str] = []
        for row in rows:
            symbol = str(row.get("symbol") or row.get("ticker") or "")
            bare = symbol.split(":")[-1].upper().replace(".", "-")
            price = row.get("price") or 0.0
            if not bare or not bare.isalpha() or len(bare) > 6:
                continue
            if price and float(price) < MIN_PRICE:
                continue
            if bare not in tickers:
                tickers.append(bare)
        if len(tickers) < 20:
            raise RuntimeError(f"screener returned only {len(tickers)} tickers")
        merged = tickers + [t for t in ETF_LIST if t not in tickers]
        print(f"Universe: {len(tickers)} top stocks (MCP stock_screener) "
              f"+ {len(ETF_LIST)} ETFs = {len(merged)} tickers\n")
        return merged
    except Exception as e:
        print(f"stock_screener unavailable ({str(e)[:80]}) â€” "
              f"falling back to the hardcoded watchlist\n")
        merged = WATCHLIST + [t for t in ETF_LIST if t not in WATCHLIST]
        return sorted(set(merged))

# ----------------------------------------------------------------------------
# Pattern evaluation (delegates to patterns.scan_all_patterns — all enabled
# detectors: geometric (flag-gated) + quantitative)
# ----------------------------------------------------------------------------
def evaluate_ticker(candles: list[dict]) -> dict:
    """Run ALL enabled detectors and pick the best-scoring detected match.

    Phase 19 (Task 19.2): was evaluate_all (geometric-only). With
    ENABLE_GEOMETRIC_PATTERNS off this still reports quantitative hits —
    scan_all_patterns picks the best-scoring DETECTED unified entry and we
    map it back to its PatternMatch (kept for charting/alerts). Return
    shape is unchanged: {"status", "reason", "pattern", "details", "match"}.
    """
    if not candles:
        return {"status": "NO_PATTERN", "reason": "No data", "pattern": "-",
                "details": {}, "match": None}
    best, _all_unified, matches = scan_all_patterns(candles)
    if best is not None:
        match = next((m for m in matches if m.name == best["pattern"]), None)
        if match is not None:
            return {"status": match.status, "reason": match.reason,
                    "pattern": match.name, "details": match.metrics,
                    "match": match}
    return {"status": "NO_PATTERN", "reason": "No data", "pattern": "-",
            "details": {}, "match": None}



# ----------------------------------------------------------------------------
# SQLite logging
# ----------------------------------------------------------------------------
def init_db(db_path: str = DB_PATH) -> sqlite3.Connection:
    """Create the SQLite DB + relevant_patterns table if they do not exist."""
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS relevant_patterns (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            date_scanned    TEXT NOT NULL,
            ticker          TEXT NOT NULL,
            price           REAL NOT NULL,
            cup_depth_pct   REAL,
            handle_drop_pct REAL,
            vol_ratio       REAL
        )
    """)
    # migrate older installs: add the multi-pattern columns if missing
    existing = {row[1] for row in conn.execute("PRAGMA table_info(relevant_patterns)")}
    for col, decl in (("pattern", "TEXT"), ("status", "TEXT"),
                      ("reason", "TEXT"), ("metrics_json", "TEXT")):
        if col not in existing:
            conn.execute(f"ALTER TABLE relevant_patterns ADD COLUMN {col} {decl}")
    conn.commit()
    return conn


def log_relevant(conn: sqlite3.Connection, ticker: str, price: float,
                 pattern: str, status: str, reason: str,
                 details: dict) -> None:
    """Insert one RELEVANT ticker into relevant_patterns."""
    conn.execute(
        "INSERT INTO relevant_patterns (date_scanned, ticker, price, "
        "cup_depth_pct, handle_drop_pct, vol_ratio, "
        "pattern, status, reason, metrics_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), ticker, round(price, 4),
         round(details.get("cup_depth_pct") or details.get("depth_pct")
               or details.get("retrace_pct") or details.get("pole_gain_pct")
               or 0.0, 2),
         round(details.get("handle_drop_pct") or 0.0, 2),
         round(details.get("vol_ratio") or 0.0, 3),
         pattern, status, reason,
         json.dumps(details, default=str)),
    )
    conn.commit()

# ----------------------------------------------------------------------------
# Scanner core
# ----------------------------------------------------------------------------
async def scan_ticker(session: ClientSession, ticker: str) -> dict:
    """Fetch history via MCP and evaluate all patterns for one ticker."""
    try:
        candles = await fetch_daily_history(session, ticker)
    except Exception as e:
        return {"ticker": ticker, "status": "ERROR", "pattern": "-",
                "reason": str(e)[:60], "price": None, "details": {},
                "match": None, "candles": []}
    verdict = evaluate_ticker(candles)
    price = candles[-1]["close"] if candles else None
    return {"ticker": ticker, "price": price, "candles": candles, **verdict}


async def run_scan(universe: list[str] | None = None) -> tuple[list[dict], list[dict]]:
    """Scan the whole universe through a single MCP server session.

    ``universe`` overrides the auto-fetched screener universe (used by
    main.py's --tickers flag for small/test runs).
    """
    params = _server_params()
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            universe = universe or await fetch_universe(session)
            sem = asyncio.Semaphore(MAX_CONCURRENT)

            async def _bounded(t: str) -> dict:
                async with sem:
                    return await scan_ticker(session, t)

            results = []
            done = 0
            for chunk_start in range(0, len(universe), 20):
                chunk = universe[chunk_start:chunk_start + 20]
                results.extend(await asyncio.gather(
                    *(_bounded(t) for t in chunk)))
                done += len(chunk)
                print(f"  scanned {done}/{len(universe)} tickers...",
                      flush=True)

    results = list(results)
    # Fail loudly when the data layer is broken: every scan_ticker error comes
    # back as status "ERROR" (counted as irrelevant). A green run with 0 alerts
    # must never be caused by silently failing MCP fetches (e.g. the vendored
    # server missing a tool the scanner calls).
    errors = sum(1 for r in results if r["status"] == "ERROR")
    if results and errors == len(results):
        raise RuntimeError(
            f"all {len(results)} ticker fetches failed — MCP server/tool "
            f"unavailable (sample error: {results[0]['reason']})")
    if results and errors / len(results) >= 0.25:
        print(f"  WARNING: {errors}/{len(results)} ticker fetches failed "
              f"— data layer may be degraded\n", flush=True)
    relevant = [r for r in results if r["status"] in ("FOUND", "DEVELOPING")]
    irrelevant = [r for r in results if r["status"] not in ("FOUND", "DEVELOPING")]
    return relevant, irrelevant

def fetch_histories_sync(tickers: list[str]) -> dict[str, list[dict]]:
    """Fetch daily candles for a handful of tickers in ONE MCP session.

    Sync wrapper over the same stdio MCP path ``run_scan`` uses (Task 8.11:
    the Telegram /graph command). Tickers whose fetch fails come back as
    empty lists so the caller can report each one individually — a single
    bad symbol must not sink the whole command.
    """
    async def _fetch() -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        async with stdio_client(_server_params()) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                for t in tickers:
                    try:
                        out[t] = await fetch_daily_history(session, t)
                    except Exception as exc:
                        print(f"  {t}: history fetch failed "
                              f"({str(exc)[:80]})", flush=True)
                        out[t] = []
        return out

    return asyncio.run(_fetch())



def print_report(relevant: list[dict], irrelevant: list[dict]) -> None:
    """Clean formatted terminal table + categorized lists."""
    rows = sorted(relevant, key=lambda r: r["ticker"]) + \
           sorted(irrelevant, key=lambda r: r["ticker"])
    w = (10, 11, 13, 20, 46)
    header = (f"{'TICKER':<{w[0]}} {'PRICE':>{w[1]}} {'STATUS':^{w[2]}} "
              f"{'PATTERN':<{w[3]}} REASON")
    line = "-" * (sum(w) + 8)
    print(line)
    print(header)
    print(line)
    for r in rows:
        price = f"${r['price']:,.2f}" if r.get("price") else "n/a"
        print(f"{r['ticker']:<{w[0]}} {price:>{w[1]}} {r['status']:^{w[2]}} "
              f"{r.get('pattern', '-'):<{w[3]}} {r['reason']}")
    print(line)

    print("\nRELEVANT  :", ", ".join(r["ticker"] for r in relevant) or "(none)")
    print("IRRELEVANT:", ", ".join(r["ticker"] for r in irrelevant) or "(none)")


def main(universe: list[str] | None = None) -> None:
    print(f"Bulk Multi-Pattern Scanner — all enabled detectors "
          f"(geometric is flag-gated via ENABLE_GEOMETRIC_PATTERNS; "
          f"via tradingview-mcp, period={HISTORY_PERIOD})\n")
    relevant, irrelevant = asyncio.run(run_scan(universe))
    print_report(relevant, irrelevant)

    # --- interactive charts for every relevant ticker ------------------------
    if MAKE_CHARTS and relevant:
        print(f"\nRendering interactive charts -> {charting.CHARTS_DIR}\\")
        try:
            for r in sorted(relevant, key=lambda x: x["ticker"]):
                if r.get("candles") and r.get("match") is not None:
                    path = charting.save_chart(r["ticker"], r["candles"],
                                               r["match"])
                    png = charting.save_chart_png(r["ticker"], r["candles"],
                                                  r["match"])
                    print(f"  {r['ticker']:<8} {os.path.basename(path)} + "
                          f"{os.path.basename(png)}")
            charting.write_index(relevant)
            print(f"  overview  index.html")
        except Exception as e:
            print(f"  chart rendering failed: {e}")

    # --- database logging ----------------------------------------------------
    if relevant:
        conn = init_db()
        try:
            for r in relevant:
                if r.get("price") is not None:
                    log_relevant(conn, r["ticker"], r["price"],
                                 r.get("pattern", "-"), r["status"],
                                 r["reason"], r["details"])
            print(f"\n{len(relevant)} relevant ticker(s) logged to {DB_PATH} "
                  f"[{datetime.now():%Y-%m-%d %H:%M}]")
        finally:
            conn.close()
    else:
        print("\nNothing relevant to log.")


if __name__ == "__main__":
    # Task 19.2: optional explicit list — python bulk_scanner.py --tickers AAPL,NVDA
    argv = sys.argv[1:]
    _tickers = None
    if "--tickers" in argv:
        i = argv.index("--tickers")
        if i + 1 < len(argv):
            _tickers = [t.strip().upper() for t in argv[i + 1].split(",")
                        if t.strip()]
    main(_tickers)

