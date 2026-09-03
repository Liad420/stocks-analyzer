"""
Dynamic watchlists via the TradingView screener.

Uses the tradingview-screener library directly (already installed — it is what
the TradingView MCP server wraps) so the filtering runs server-side at
TradingView instead of us downloading indicators and computing them.

Watchlists:
  main      — the primary daily list (Task 8.9): price > 5$, price above
              50 & 150 & 200 SMA, price below the 20 SMA (the dip),
              RSI(14) cooled into 40-60, 10d avg volume > 500K.
              (Same idea as pullback but without requiring the
              SMA50 > SMA150 > SMA200 stacked uptrend.)
  pullback  — O'Neil-style pullback in an uptrend:
              price > 5$, 10d avg volume > 500K, price above 50 & 150 & 200 SMA,
              50 SMA above 150 SMA above 200 SMA (healthy uptrend),
              price below the 20 SMA with RSI(14) cooled into 40-60 (the dip).
  highvol   — most actively traded US stocks today (price > 5$, excludes
              penny junk by requiring a 2B$+ market cap).

Usage:
    from watchlists import get_watchlist
    tickers = get_watchlist("pullback")

    python watchlists.py pullback [limit]   # CLI: print the list
"""

from __future__ import annotations

import sys

from tradingview_screener import Query, col

# Base filters shared by every list: US common stocks, no OTC, no pennies.
_BASE = [
    col("type") == "stock",
    col("typespecs").has(["common"]),
    col("exchange") != "OTC",
    col("close") > 5,
]

# name -> (extra filters, order_by column, descending)
WATCHLISTS: dict[str, tuple[list, str, bool]] = {
    # Task 8.9: the user's primary screener — uptrend pullback candidates
    # without the strict SMA-stacking requirement.
    "main": (
        _BASE + [
            col("average_volume_10d_calc") > 500_000,
            col("close") > col("SMA50"),
            col("close") > col("SMA150"),
            col("close") > col("SMA200"),
            col("close") < col("SMA20"),  # the dip
            col("RSI").between(40, 60),
        ],
        "market_cap_basic",
        True,
    ),
    "pullback": (
        _BASE + [
            col("average_volume_10d_calc") > 500_000,
            col("close") > col("SMA50"),
            col("close") > col("SMA150"),
            col("close") > col("SMA200"),
            col("SMA50") > col("SMA150"),
            col("SMA150") > col("SMA200"),
            col("close") < col("SMA20"),  # the pullback itself
            col("RSI").between(40, 60),
        ],
        "market_cap_basic",
        True,
    ),
    "highvol": (
        _BASE + [
            col("average_volume_10d_calc") > 1_000_000,
            col("market_cap_basic") > 2_000_000_000,
        ],
        "volume",
        True,
    ),
}


def get_watchlist(name: str, limit: int = 40) -> list[str]:
    """Return the tickers matching a named watchlist, e.g. get_watchlist('pullback')."""
    name = (name or "").strip().lower()
    if name not in WATCHLISTS:
        raise ValueError(f"unknown watchlist {name!r}; known: {list(WATCHLISTS)}")
    filters, order_col, desc = WATCHLISTS[name]
    query = (
        Query()
        .set_markets("america")
        .select("close")
        .where(*filters)
        .order_by(order_col, ascending=not desc)
        .limit(limit)
    )
    _total, df = query.get_scanner_data()
    tickers = [t.split(":")[-1] for t in df["ticker"].tolist()]  # strip NASDAQ:/NYSE:
    return tickers


if __name__ == "__main__":
    name = sys.argv[1] if len(sys.argv) > 1 else "pullback"
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else 40
    result = get_watchlist(name, limit)
    print(f"{name} watchlist ({len(result)} tickers):")
    print(",".join(result))
