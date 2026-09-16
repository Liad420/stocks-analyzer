"""
Full-US-universe TradingView Scanner query — Stage-1 candidate feed
(Phase 19, Task 19.3).

One server-side filtered query over the WHOLE US market via the
tradingview-screener library (the same data path the vendored
tradingview-mcp server wraps — no yfinance; Rules.md data rule intact).
The MCP ``stock_screener`` tool exposes no arbitrary columns, so — like
watchlists.py since Phase 17 — screener queries go through the library
directly. History fetching (Stage 2) stays on the MCP boundary
(bulk_scanner.fetch_histories_sync).

Hard gates (server-side, env-tunable):
    SCREENER_MIN_PRICE     15        — close >= 15$
    SCREENER_MIN_MCAP      1e9       — market cap >= 1B$
    SCREENER_MIN_VOL_50D   1_000_000 — avg volume >= 1M shares/day
(Universe caps)  SCREENER_UNIVERSE_CAP 1500 / SCREENER_MAX_STAGE2 400

Column notes (live-probed 2026-09-13, tradingview-screener==3.0.0):
  * There is NO 50d average-volume column (average_volume_50d_calc comes
    back all-null) — average_volume_60d_calc is used as the pre-filter
    proxy (nearest window >= 50d; Stage 2 recomputes the exact 50d from
    daily bars).
  * earnings_date is accepted but all-null on america — the earnings
    exclusion therefore degrades gracefully: rows carry earnings_date=None
    and Stage 2 (Task 20.2) skips the exclusion with a warning.
  * sector IS carried (live-probed 2026-09-16: "Electronic Technology",
    "Technology Services", "Finance") and rides in every row dict for the
    Task 22.8 exposure caps and the backtest's sector report. It stays
    OPTIONAL — absent/all-null degrades to None plus one warning, never a
    failed scan (the same posture as earnings_date).
  * +DI/-DI are the TV columns ADX+DI / ADX-DI.

Standalone verification (python scanner_query.py):
  prints row count + min/max per gate, asserts every returned row passes
  the 3 hard gates, and reports wall-clock + determinism across 2 runs.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime

from dotenv import load_dotenv

load_dotenv()

from tradingview_screener import Query, col

HERE = os.path.dirname(os.path.abspath(__file__))

# --- thresholds (env-tunable, defaults per the Phase 19 roadmap) -----------
MIN_PRICE = float(os.environ.get("SCREENER_MIN_PRICE", "15"))
MIN_MCAP = float(os.environ.get("SCREENER_MIN_MCAP", "1e9"))
MIN_VOL_50D = float(
    os.environ.get("SCREENER_MIN_VOL_50D", "1000000").replace("_", ""))
UNIVERSE_CAP = int(os.environ.get("SCREENER_UNIVERSE_CAP", "1500"))
MAX_STAGE2 = int(os.environ.get("SCREENER_MAX_STAGE2", "400"))

WATCHLIST_PATH = os.path.join(HERE, "watchlist_latest.json")

# --- TradingView scanner columns (probed live; see module docstring) --------
_TV_AVG_VOL = "average_volume_60d_calc"   # proxy: no 50d column exists
TV_REQUIRED = (
    "close", "market_cap_basic", "volume", _TV_AVG_VOL,
    "SMA50", "SMA150", "SMA200", "ADX", "ADX+DI", "ADX-DI",
    "price_52_week_high", "price_52_week_low",
)
TV_EARNINGS = "earnings_date"             # optional (all-null on america)
TV_SECTOR = "sector"                      # optional (feeds sector exposure)
# NOTE: never select 'ticker' — tradingview-screener auto-prepends it, and
# selecting it again creates a DUPLICATE column (df['ticker'] then returns
# a DataFrame, not a Series). watchlists.py never selects it either.
TV_BASE_COLS = ("type", "typespecs", "exchange")

# Base universe: US common stocks on listed exchanges (mirrors
# watchlists._BASE — no OTC, no funds, no preferreds).
_BASE_UNIVERSE = [
    col("type") == "stock",
    col("typespecs").has(["common"]),
    col("exchange") != "OTC",
]


class ScreenerQueryError(RuntimeError):
    """Screener unavailable / empty / structurally broken — NEVER silent."""


class ScreenerColumnError(ScreenerQueryError):
    """A required column vanished or went all-null (upstream drift)."""


def _strip_exchange(ticker: str) -> str:
    """NASDAQ:NVDA -> NVDA (same convention as watchlists.get_watchlist)."""
    return ticker.split(":")[-1]


def _f(v):
    """float-or-None normalizer for scanner cells (NaN -> None)."""
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def query_stage1_universe() -> dict:
    """Run the Stage-1 universe query and return the standardized payload.

    Returns:
        {"generated_at", "market_count" (post-filter total reported by TV),
        "universe_count" (rows kept), "capped" (universe hit UNIVERSE_CAP), "stage2_count", "rows" (row dicts sorted by
        market cap desc, capped at MAX_STAGE2), "stats" {min/max per gate}}

    Raises:
        ScreenerQueryError: request failed or 0 rows (never silent-empty).
        ScreenerColumnError: a required column is missing / all-null.
    """
    cols = list(TV_BASE_COLS) + list(TV_REQUIRED) + [TV_EARNINGS, TV_SECTOR]
    query = (
        Query()
        .set_markets("america")
        .select(*cols)
        .where(
            *_BASE_UNIVERSE,
            col("close") >= MIN_PRICE,
            col("market_cap_basic") >= MIN_MCAP,
            col(_TV_AVG_VOL) >= MIN_VOL_50D,
        )
        .order_by("market_cap_basic", ascending=False)
        .limit(UNIVERSE_CAP)
    )
    try:
        market_count, df = query.get_scanner_data()
    except Exception as exc:
        raise ScreenerQueryError(
            f"TradingView scanner query failed: {exc}") from exc

    # --- fail loudly, never silent-empty ------------------------------------
    if df is None or len(df) == 0:
        raise ScreenerQueryError(
            "scanner returned 0 rows — column drift, API change, or outage "
            "(these gates always pass hundreds of US names in a healthy feed)")
    missing = [c for c in TV_REQUIRED if c not in df.columns]
    if missing:
        raise ScreenerColumnError(
            f"columns vanished from the scanner response: {missing}")
    for c in TV_REQUIRED:
        if df[c].notna().sum() == 0:
            raise ScreenerColumnError(
                f"column {c!r} is all-null — upstream drift (fail loudly, "
                f"never silently scan an empty universe)")

    # --- earnings fallback: warn once, degrade, never fail ------------------
    earnings_ok = (TV_EARNINGS in df.columns
                   and df[TV_EARNINGS].notna().sum() > 0)
    if not earnings_ok:
        print("[scanner_query] WARNING: earnings_date unavailable — "
              "the <= 5-day earnings exclusion will be SKIPPED in Stage 2 "
              "(roadmap Task 19.3 fallback)", flush=True)

    raw_earn = (df[TV_EARNINGS] if earnings_ok else None)
    # --- sector: OPTIONAL (Phase 24). Never in TV_REQUIRED: a feed that stops
    # carrying it must degrade to "unclassified" in the exposure report, not
    # fail-closed and blank the whole universe. Probed live 2026-09-16:
    # "Electronic Technology" / "Technology Services" / "Finance".
    sector_ok = TV_SECTOR in df.columns and df[TV_SECTOR].notna().sum() > 0
    if not sector_ok:
        print("[scanner_query] WARNING: sector unavailable — sector exposure "
              "will report 'unclassified' (dashboard-only degradation)",
              flush=True)
    raw_sector = (df[TV_SECTOR] if sector_ok else None)
    rows = []
    for i, r in df.iterrows():
        rows.append({
            "ticker": _strip_exchange(str(r["ticker"])),
            "close": _f(r["close"]),
            "market_cap": _f(r["market_cap_basic"]),
            "volume": _f(r["volume"]),
            "avg_vol_50d": _f(r[_TV_AVG_VOL]),   # 60d proxy — see docstring
            "sma50": _f(r["SMA50"]),
            "sma150": _f(r["SMA150"]),
            "sma200": _f(r["SMA200"]),
            "adx": _f(r["ADX"]),
            "plus_di": _f(r["ADX+DI"]),
            "minus_di": _f(r["ADX-DI"]),
            "high_52w": _f(r["price_52_week_high"]),
            "low_52w": _f(r["price_52_week_low"]),
            "sector": (str(raw_sector[i]) if raw_sector is not None
                       and raw_sector[i] is not None
                       and str(raw_sector[i]) != "nan" else None),
            "earnings_date": (str(raw_earn[i])
                              if raw_earn is not None
                              and raw_earn[i] is not None
                              and str(raw_earn[i]) != "nan" else None),
        })

    # --- caps: universe capped server-side; stage-2 cap applied here --------
    capped = len(rows) >= UNIVERSE_CAP
    stage2 = rows[:MAX_STAGE2]

    stats = {
        "min_close": min(r["close"] for r in rows),
        "max_close": max(r["close"] for r in rows),
        "min_mcap": min(r["market_cap"] for r in rows),
        "max_mcap": max(r["market_cap"] for r in rows),
        "min_avg_vol": min(r["avg_vol_50d"] for r in rows),
        "max_avg_vol": max(r["avg_vol_50d"] for r in rows),
    }
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "market_count": int(market_count),
        "universe_count": len(rows),
        "capped": capped,
        "stage2_count": len(stage2),
        "rows": stage2,
        "stats": stats,
    }


def load_stale_watchlist(max_age_hours: float = 20.0):
    """Outage path for Service A (Phase 20): reuse the last good watchlist.

    Returns (rows, age_hours) when watchlist_latest.json exists and is
    fresh enough, else (None, age_hours_or_None). The CALLER sends the
    Telegram banner (Task 20.3) — this module only reads the file, it
    never writes it (Task 20.3 owns the atomic write).
    """
    if not os.path.exists(WATCHLIST_PATH):
        return None, None
    age_h = (time.time() - os.path.getmtime(WATCHLIST_PATH)) / 3600.0
    try:
        with open(WATCHLIST_PATH, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (json.JSONDecodeError, OSError):
        return None, age_h
    rows = payload.get("rows") if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or not rows:
        return None, age_h
    if age_h > max_age_hours:
        return None, age_h
    return rows, age_h


def _assert_gates(payload: dict) -> None:
    """Standalone-verify helper: every row must satisfy the 3 hard gates."""
    for r in payload["rows"]:
        assert r["close"] >= MIN_PRICE, r
        assert r["market_cap"] >= MIN_MCAP, r
        assert r["avg_vol_50d"] >= MIN_VOL_50D, r


if __name__ == "__main__":
    times, counts = [], []
    for i in (1, 2):
        t0 = time.perf_counter()
        payload = query_stage1_universe()
        dt = time.perf_counter() - t0
        times.append(dt)
        counts.append(payload["universe_count"])
        _assert_gates(payload)
        s = payload["stats"]
        print(f"\n--- run {i}: {dt:.1f}s ---")
        print(f"market rows: {payload['market_count']}  |  post-gates "
              f"universe: {payload['universe_count']}"
              f"{' (CAPPED at UNIVERSE_CAP)' if payload['capped'] else ''}"
              f"  |  stage-2 cap: {payload['stage2_count']}")
        print(f"close   min/max: {s['min_close']:,.2f} / {s['max_close']:,.2f}"
              f"  (gate >= {MIN_PRICE:g})")
        print(f"mcap    min/max: {s['min_mcap']:,.0f} / {s['max_mcap']:,.0f}"
              f"  (gate >= {MIN_MCAP:g})")
        print(f"avg vol min/max: {s['min_avg_vol']:,.0f} / {s['max_avg_vol']:,.0f}"
              f"  (gate >= {MIN_VOL_50D:g})")
        print(f"top-5 by mcap: {[r['ticker'] for r in payload['rows'][:5]]}")
    print(f"\nVERDICT: gates hold on every row (asserted)  |  determinism: "
          f"run1={counts[0]} vs run2={counts[1]} "
          f"{'-> IDENTICAL' if counts[0] == counts[1] else '-> DIFFERENT'}  |  "
          f"latency {times[0]:.1f}s/{times[1]:.1f}s "
          f"({'< 60s OK' if max(times) < 60 else 'TOO SLOW'})")