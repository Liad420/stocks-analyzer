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
  stage2    — Minervini feed (Task 17.1): Stage-2 stack — price above the
              50/150/200 SMAs with SMA50 > SMA150 > SMA200, 10d avg volume
              > 500K, within ~50% under the 52-week high (near-high leaders).
              Verify SMA200 rising + precise 252d range in-app.
  squeeze   — TTM feed (Task 17.2): volatility compression — ATR% < 4%,
              Bollinger width (upper-lower) tight vs price (< 15%), volume
              drying (today < 10d avg), ADX < 25 (not already extended).
              Fire direction confirmed locally by ttm_squeeze().
  pocket    — Pocket Pivot feed (Task 17.3): demand day — up-day
              (change > 0), volume > 1.5x the 10d average, close above the
              50 SMA, 1-week gain > 3%. Down-day-volume comparison and
              EMA10/50 proximity verified locally by pocket_pivot().
  vcp       — VCP feed (Task 17.4): tight dry contraction — weekly range
              < 8%, weekly range tighter than the 1-month range (contracting),
              volume drying (today < 10d avg), near 52w high (~15% band,
              verified precisely in-app by vcp_contraction()).
  leaders   — RS feed (Task 17.5): relative strength — 1M/3M/6M performance
              all positive, volume > 1M, 10d avg volume > 1M, near 52w high
              (~15% band; Mansfield + precise RS rank verified in-app).
  spring    — Shakeout feed (Task 17.6): spring setup — close within ~8% of
              the 1-month low (undercut zone), volume expanding > 1.3x the
              10d average, price still above the 200 SMA (uptrend context).
              STRICT by design: shakeout_reclaim() needs a 1-5% intraday
              undercut of 20-bar support on 1.3x vol + reclaim close within
              3 bars — often 0 focus hits. Other hits on these tickers are
              secondary, not the setup. Reclaim timing verified locally.
  power     — power feed (Task 17.7): 1M gain > 20%, volume expansion,
              close above the 50 SMA, ADX > 20 with +DI > -DI (trending).
              HTF/Donchian/Pullback pole/flag geometry verified locally.

Usage:
    from watchlists import get_watchlist, SCREENER_PATTERNS
    tickers = get_watchlist("pullback")
    SCREENER_PATTERNS["spring"]   # -> "Shakeout Reclaim" (focus pattern)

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
    # Task 17.1: Minervini Stage-2 stack. (SMA200-rising slope can't be
    # expressed server-side — verified in-app by minervini_trend_template.)
    "stage2": (
        _BASE + [
            col("average_volume_10d_calc") > 500_000,
            col("close") > col("SMA50"),
            col("close") > col("SMA150"),
            col("close") > col("SMA200"),
            col("SMA50") > col("SMA150"),
            col("SMA150") > col("SMA200"),
            col("price_52_week_high").not_empty(),
        ],
        "market_cap_basic",
        True,
    ),
    # Task 17.2: TTM compression. BB width tight vs price, ATR% calm,
    # volume drying, not already extended (ADX < 25).
    # NOTE: col-arithmetic is unsupported by tradingview-screener, so
    # ratio filters (ATR/close, BB-width/close, volume/avg) are applied
    # as a LOCAL post-filter in get_watchlist() over extra columns.
    "squeeze": (
        _BASE + [
            col("ADX") < 25,
        ],
        "Volatility.W",
        False,
    ),
    # Task 17.3: Pocket Pivot demand day. Volume-ratio + down-day-vol
    # comparison + EMA proximity verified locally by pocket_pivot();
    # server pre-filters up-days on the 50 SMA in a rising week.
    "pocket": (
        _BASE + [
            col("change") > 0,
            col("close") > col("SMA50"),
            col("Perf.W") > 3,
        ],
        "volume",
        True,
    ),
    # Task 17.4: VCP contraction. T1>T2>T3 shrink + dry T3 verified
    # precisely in-app by vcp_contraction(); the server pre-filters to
    # tight, drying, large-cap names (near-high cut is a local
    # post-filter on price_52_week_high — High.52Wk is null on america).
    "vcp": (
        _BASE + [
            col("Volatility.W") < 8,
            col("Volatility.W") < col("Volatility.M"),
            col("volume") < col("average_volume_10d_calc"),
            col("market_cap_basic") > 2_000_000_000,
        ],
        "Volatility.W",
        False,
    ),
    # Task 17.5: RS leaders. Mansfield + RS rank verified in-app by
    # rs_new_high_mansfield(); the server pre-filters multi-timeframe
    # outperformers with institutional volume (near-high cut is a local
    # post-filter on price_52_week_high).
    "leaders": (
        _BASE + [
            col("average_volume_10d_calc") > 1_000_000,
            col("volume") > 1_000_000,
            col("Perf.1M") > 0,
            col("Perf.3M") > 0,
            col("Perf.6M") > 0,
        ],
        "Perf.6M",
        True,
    ),
    # Task 17.6: Shakeout spring zone. Low.1M has no col-arithmetic, so
    # proximity to the 1M low + volume-ratio expansion are applied as a
    # LOCAL post-filter (see _POST_FILTERS); server pre-filters volume
    # up-days in an SMA200 uptrend. Reclaim timing by shakeout_reclaim().
    "spring": (
        _BASE + [
            col("change") > 0,
            col("close") > col("SMA200"),
        ],
        "volume",
        True,
    ),
    # Task 17.7: power feed for HTF / Donchian / First-Pullback geometry
    # (pole/flag/high measurements verified locally). Perf.1M > 20 is a
    # plain column-vs-value filter (supported); volume-ratio expansion is
    # a LOCAL post-filter (see _POST_FILTERS).
    "power": (
        _BASE + [
            col("Perf.1M") > 20,
            col("close") > col("SMA50"),
            col("ADX") > 20,
            col("Recommend.All") > 0,
        ],
        "Perf.1M",
        True,
    ),
}


# Local post-filters for ratio conditions the screener engine can't express
# (no col-arithmetic: col/volume math must run on returned columns).
# name -> (extra select columns, predicate over the result DataFrame)
_POST_FILTERS = {
    # ATR% calm + BB width tight vs price + volume drying.
    "squeeze": (
        ["ATR", "close", "BB.upper", "BB.lower", "volume",
         "average_volume_10d_calc"],
        lambda df: (
            (df["ATR"] / df["close"] < 0.04)
            & ((df["BB.upper"] - df["BB.lower"]) / df["close"] < 0.15)
            & (df["volume"] < df["average_volume_10d_calc"])
        ),
    ),
    # Volume expansion vs the 10d average (up-day already server-side).
    "pocket": (
        ["volume", "average_volume_10d_calc"],
        lambda df: (
            df["volume"] > df["average_volume_10d_calc"] * 1.5
        ),
    ),
    # Near the 1M low (undercut/reclaim zone) + volume expansion.
    # 8% band (was 5%): the screener sees only close-vs-low, while the
    # detector measures intraday undercuts — the wider net keeps true
    # undercut-zone names that already reclaimed a few percent above.
    "spring": (
        ["close", "Low.1M", "volume", "average_volume_10d_calc"],
        lambda df: (
            (df["close"] < df["Low.1M"] * 1.08)
            & (df["volume"] > df["average_volume_10d_calc"] * 1.3)
        ),
    ),
    # Volume expansion on top of the trending power pre-filter.
    "power": (
        ["volume", "average_volume_10d_calc"],
        lambda df: df["volume"] > df["average_volume_10d_calc"],
    ),
    # Within ~50% under the 52-week high (near-high Stage-2 leaders).
    "stage2": (
        ["close", "price_52_week_high"],
        lambda df: df["close"] > df["price_52_week_high"] * 0.5,
    ),
    # Within ~15% of the 52-week high (tight dry contraction at highs).
    "vcp": (
        ["close", "price_52_week_high"],
        lambda df: df["close"] > df["price_52_week_high"] * 0.85,
    ),
    # Within ~15% of the 52-week high (leaders at highs).
    "leaders": (
        ["close", "price_52_week_high"],
        lambda df: df["close"] > df["price_52_week_high"] * 0.85,
    ),
}


# Screener -> focus-pattern map (Phase 18, Task 18.1). Each feed names the
# ONE detector it was built for. The scan itself still runs ALL detectors on
# every ticker — the feeder screener only shapes the candidate universe.
# The Telegram /scan reply (and any consumer) shows the focus hit first when
# FOUND/DEVELOPING, then every other hit ranked by score. Per-feed
# single-pattern scanning (focus-only) is intentionally NOT the default: a
# spring-screened ticker printing a textbook Bull Flag is signal, not noise.
# Generic lists (main/pullback/highvol) have no focus pattern (None).
SCREENER_PATTERNS: dict[str, str | tuple[str, ...] | None] = {
    "main": None,
    "pullback": None,
    "highvol": None,
    "stage2": "Minervini Trend Template",
    "squeeze": "TTM Squeeze",
    "pocket": "Pocket Pivot",
    "vcp": "VCP Contraction",
    "leaders": "RS New High + Mansfield",
    "spring": "Shakeout + Reclaim",
    "power": ("High-Tight Flag", "Donchian 55 High",
              "First Pullback 10EMA"),
}


def get_watchlist(name: str, limit: int = 40) -> list[str]:
    """Return the tickers matching a named watchlist, e.g. get_watchlist('pullback')."""
    name = (name or "").strip().lower()
    if name not in WATCHLISTS:
        raise ValueError(f"unknown watchlist {name!r}; known: {list(WATCHLISTS)}")
    filters, order_col, desc = WATCHLISTS[name]
    extra = list(_POST_FILTERS.get(name, ((), None))[0])
    cols = ["close"] + [c for c in extra if c != "close"]
    query = (
        Query()
        .set_markets("america")
        .select(*cols)
        .where(*filters)
        .order_by(order_col, ascending=not desc)
        .limit(limit * 3 if name in _POST_FILTERS else limit)
    )
    _total, df = query.get_scanner_data()
    if name in _POST_FILTERS:
        _, predicate = _POST_FILTERS[name]
        try:
            keep = predicate(df)
            df = df[keep.fillna(False)]
        except Exception:
            pass
        df = df.head(limit)
    tickers = [t.split(":")[-1] for t in df["ticker"].tolist()]  # strip NASDAQ:/NYSE:
    return tickers


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("--list", "list"):
        for name in WATCHLISTS:
            focus = SCREENER_PATTERNS.get(name)
            if focus is None:
                label = "all patterns"
            elif isinstance(focus, tuple):
                label = "focus: " + ", ".join(focus) + " (+ all others)"
            else:
                label = f"focus: {focus} (+ all others)"
            print(f"{name:<10} {label}")
        raise SystemExit(0)
    name = sys.argv[1] if len(sys.argv) > 1 else "pullback"
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else 40
    result = get_watchlist(name, limit)
    print(f"{name} watchlist ({len(result)} tickers):")
    print(",".join(result))
