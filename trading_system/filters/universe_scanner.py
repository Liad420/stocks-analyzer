"""
Universe scanner - bar-to-row conversion + the daily RS ranking (Phase 32 move).

Moved VERBATIM from strategy_core.py, semantics untouched:
    _last_sma / scaled_mcap / scanner_row_from_bars
    market_stream           (the ONE replay timeline)
    pocket_baseline         (max_down_vol_10d via the REAL detector)
    _rs_of / _day_of / _with_rank / cross_sectional_rank
                            (the daily Mansfield-RS watchlist cap, Task 20.8)

Import rules (strategy_core's Phase 24 contract, unchanged): MAY import
patterns.*, pandas, stdlib + the domain vocabulary
(trading_system.core.contracts); MUST NOT import an adapter.

TODO (spec'd, not implemented yet - make room only; do NOT fill in):
    rs_sector_map(rows) -> dict
        per-sector relative strength rolled up from the day's scanner rows
        (the "RS sectors" screen the spec wants).
    bull_island_sectors(rows) -> set
        the "Bull Island" filter: sectors whose RS turned up while the index
        stayed broken. Needs the map above + a definition sign-off.
Both change WHICH tickers the funnel sees - roadmap task first.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Mapping, Sequence

import pandas as pd

from patterns.quantitative import adx_dmi_gate, pocket_pivot
from trading_system.core.contracts import (MCAP_OFF_SENTINEL, LOOKBACK_252,
                                           SMA_STACK_WINDOW, MarketEvent)

# ---------------------------------------------------------------------------
# Bar -> live-input adapter (the one genuine backtest-vs-live difference)
# ---------------------------------------------------------------------------
def _last_sma(hist: pd.DataFrame, span: int):
    """Close SMA(span) at the last bar, or None when history is too short."""
    if len(hist) < span:
        return None
    return float(hist["close"].iloc[-span:].mean())


def scaled_mcap(mcap_today, close_today, close_at_bar):
    """Today's market cap re-priced to a historical close (constant shares).

    mcap = shares x price, so holding today's share count and moving the price
    is the closest available stand-in for a historical market cap. Still an
    approximation (buybacks/issuance are invisible to us), and reported as one.
    """
    try:
        if not mcap_today or not close_today or not close_at_bar:
            return None
        return float(mcap_today) * (float(close_at_bar) / float(close_today))
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def scanner_row_from_bars(hist: pd.DataFrame, ticker: str,
                          market_cap: float | None = None,
                          mcap_mode: str = "today",
                          close_today: float | None = None) -> dict:
    """Bars up to bar i -> the scanner-row shape stage1_filter consumes.

    The live funnel reads these columns off TradingView; a replay must build
    them from the bars it has, and the only acceptable way is through the same
    indicator family the live path uses — ADX/+DI/-DI come straight out of
    patterns.quantitative.adx_dmi_gate's own metrics (Phase 13.3 ladder). Every
    value is computed on bars 0..i: no look-ahead.

    mcap_mode: "today" (carry the snapshot), "scaled" (constant shares),
    "none" (gate disabled via MCAP_OFF_SENTINEL — a visible degradation, never
    a silent fail-closed rejection of every bar).
    """
    win = hist.iloc[-LOOKBACK_252:]
    adx_m = adx_dmi_gate(hist).metrics or {}
    if mcap_mode == "none":
        _mcap = MCAP_OFF_SENTINEL
    elif mcap_mode == "scaled":
        _mcap = scaled_mcap(market_cap,
                            close_today if close_today
                            else float(hist["close"].iloc[-1]),
                            float(hist["close"].iloc[-1]))
    else:
        _mcap = market_cap
    if _mcap is None:
        # No market cap for this name: the ONE gate we cannot evaluate is
        # skipped and the ticker is reported in mcap_unavailable, rather than
        # letting a fail-closed gate reject every bar over a missing input.
        _mcap = MCAP_OFF_SENTINEL
    return {
        "ticker": ticker,
        "close": float(hist["close"].iloc[-1]),
        "market_cap": _mcap,
        "avg_vol_50d": (float(hist["volume"].iloc[-50:].mean())
                        if len(hist) >= 50 else None),
        "sma50": _last_sma(hist, 50),
        "sma150": _last_sma(hist, 150),
        "sma200": _last_sma(hist, SMA_STACK_WINDOW),
        "adx": adx_m.get("adx14"),
        "plus_di": adx_m.get("plus_di14"),
        "minus_di": adx_m.get("minus_di14"),
        "high_52w": float(win["high"].max()),
        "low_52w": float(win["low"].min()),
        "earnings_date": None,      # all-null upstream (Task 19.3) — as live
    }


def market_stream(frames, sectors=None):
    """Frames -> session-ordered MarketEvents: the ONE replay timeline.

    Yields (session, [MarketEvent, ...]) oldest first, so a sequential walk can
    never see a later bar than the one it is deciding on. Pure — a mapping of
    frames in, events out, no I/O — which is why it belongs in the core and can
    be reused by every adapter (backtest replay, paper replay, a recorder).
    """
    by_day: dict = {}
    for ticker, frame in (frames or {}).items():
        sector = (sectors or {}).get(ticker) if sectors else None
        for when, row in frame.iterrows():
            by_day.setdefault(pd.Timestamp(when), []).append(
                MarketEvent.from_frame_row(ticker, when, row, sector))
    for day in sorted(by_day):
        yield day, by_day[day]


def pocket_baseline(stock_data) -> int | None:
    """max_down_vol_10d via the REAL detector — never hand-rolled twice.

    Monotone drift has NO down-days (baseline 0), which means no usable
    baseline exists yet; 0 maps to None like any unusable input (a later
    pocket trigger on a zero baseline would fire on dust volume).
    """
    try:
        m = pocket_pivot(stock_data).metrics
    except (ValueError, TypeError, KeyError):
        return None
    v = m.get("max_down_vol_10")
    try:
        return int(v) if v is not None and int(v) > 0 else None
    except (TypeError, ValueError):
        return None


def _rs_of(item, key: str) -> float:
    """Ranking key off a live scanner row (dict) or a SignalEvent."""
    raw = (item.get(key) if isinstance(item, Mapping)
           else getattr(item, key, None))
    try:
        return float(raw or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _day_of(item, key: str):
    """Grouping key: the row's own session, or None for a live (today) row."""
    if isinstance(item, Mapping):
        return item.get(key)
    return getattr(item, key, None)


def _with_rank(item, rank: int):
    """Stamp the rank: rows are mutated in place, frozen events are rebuilt."""
    if isinstance(item, Mapping):
        item["rank"] = rank
        return item
    return replace(item, rank=rank)


def cross_sectional_rank(items: Sequence, cap: int,
                         rs_key: str = "mansfield_rs",
                         date_key: str = "signal_date") -> tuple:
    """Keep the top ``cap`` items PER SESSION by ``rs_key`` desc -> (kept, out).

    This IS the live funnel's truncation: service_a sorts the day's Stage-2
    survivors by Mansfield RS descending, keeps WATCHLIST_MAX and writes THAT
    to watchlist_latest.json, and Service B may only trade rows inside it. A
    replay that trades every survivor over-counts trades and mis-states both
    trade count and profit, so both callers share this function instead of
    each writing the sort. ``cap <= 0`` = off (trade them all, reported).
    """
    items = list(items or [])
    if not cap or cap <= 0:
        return items, []
    groups: dict = {}
    for it in items:
        groups.setdefault(_day_of(it, date_key), []).append(it)
    kept, displaced = [], []
    for day in sorted(groups, key=lambda d: (d is None, str(d))):
        ranked = sorted(groups[day], key=lambda it: -_rs_of(it, rs_key))
        for rank, it in enumerate(ranked, 1):
            it = _with_rank(it, rank)
            (kept if rank <= cap else displaced).append(it)
    return kept, displaced


# ---------------------------------------------------------------------------
# TODO (spec'd, not implemented yet - make room only; do NOT fill in)
# ---------------------------------------------------------------------------
def rs_sector_map(rows) -> dict:
    """TODO: per-sector relative strength from the day's scanner rows.

    Raises for now: the per-ticker Mansfield RS exists, the sector-level
    rollup does not, and inventing one silently would change which tickers
    the funnel sees. Roadmap task + sweep first (see module docstring).
    """
    raise NotImplementedError(
        "rs_sector_map is a spec'd stub (Phase 32) - see module docstring.")


def bull_island_sectors(rows) -> set:
    """TODO: sectors whose RS turned up while the index stayed broken."""
    raise NotImplementedError(
        "bull_island_sectors is a spec'd stub (Phase 32) - blocked on "
        "rs_sector_map.")
