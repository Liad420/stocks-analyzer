"""
Batch daily OHLCV history service — Stage-2 bar data (Phase 19, Task 19.4).

Fetches >= 260 daily bars per Stage-1 survivor (+ SPY, cached in-process)
through the SAME MCP boundary as the rest of the system: one stdio session
to the local tradingview-mcp server, concurrent under a semaphore
(MAX_CONCURRENT=6, chunked like bulk_scanner.run_scan). Transport
primitives (_server_params / call_tool / fetch_daily_history) are reused
from bulk_scanner — this module adds concurrency + gates, not a second
transport. No yfinance anywhere (Rules.md data rule intact).

Why period="2y": Mansfield RS needs a 252-day SMA with margin for missing
days — 1y (~252 bars) leaves zero warmup. 2y (~504 bars) covers SMA252,
SMA200, ATR14/SMA50/ADR20 warmups and the 200-common-bar SPY alignment.

Public API (Phase 20 consumes this):
    fetch_batch(tickers, ...) -> {"frames", "dropped", "spy"}
    align_with_spy(df, spy)   -> (df_a, spy_a, reason_or_None)
    staleness_pct(df, scanner_close) -> float | None

Drop rules (logged, never raised — EXCEPT a missing SPY, which is
load-bearing for Mansfield RS and raises loudly):
    * MCP failure after RETRIES backoff retries -> dropped
    * empty / malformed payload                 -> dropped
    * < MIN_BARS rows after close-dropna        -> dropped (recent IPO)

Standalone verification (python history_service.py):
    runs the real pipeline shape — query_stage1_universe() -> top-50 ->
    fetch_batch — and asserts every frame >= 260 rows, reports staleness
    vs the scanner close column and wall-clock vs the 3-min budget.
"""
from __future__ import annotations

import asyncio
import os
import time

import pandas as pd
from dotenv import load_dotenv
from mcp import ClientSession
from mcp.client.stdio import stdio_client

from bulk_scanner import _server_params, fetch_daily_history

load_dotenv()

# --- tunables (env-overridable; defaults per the Phase 19 roadmap) ----------
HISTORY_PERIOD = os.environ.get("HISTORY_PERIOD", "2y")
# Yahoo/MCP ranges this project may ask for. 5y+ were unlocked 2026-09-15 for
# the year-selectable backtest (ONE wide fetch -> slice any calendar year).
# The deployed tradingview-mcp server must carry the matching allowlist patch
# (vendor/tradingview-mcp + tradingview-mcp copies): an unknown period there is
# silently rewritten to "1y", so backtest.py verifies the returned span and
# aborts loudly instead of slicing years that are not in the data.
PERIODS = ("1mo", "3mo", "6mo", "1y", "2y", "5y", "10y", "20y", "30y")
MIN_BARS = int(os.environ.get("HISTORY_MIN_BARS", "260"))
MIN_COMMON_BARS = int(os.environ.get("HISTORY_MIN_COMMON_BARS", "200"))
MAX_CONCURRENT = int(os.environ.get("HISTORY_MAX_CONCURRENT", "6"))
RETRIES = 2
RETRY_BACKOFF_S = (2.0, 5.0)
SPY_TICKER = "SPY"
STALENESS_TOL = 0.005          # 0.5% vs the scanner close column
STALE_TOL_DAYS = 3             # last bar older than this = stale data
                               # (fresh bar + pct skew = session skew —
                               # expected, see module docstring)

_SPY_CACHE: dict[str, pd.DataFrame] = {}


def _mcp_symbol(ticker: str) -> str:
    """Bare ticker -> MCP/yahoo-style symbol (BRK.B -> BRK-B).

    Same normalization as bulk_scanner.fetch_universe.
    """
    return ticker.strip().upper().replace(".", "-")


def candles_to_frame(candles: list[dict]) -> pd.DataFrame:
    """Normalize an MCP candle payload to a date-indexed OHLCV frame.

    Raises ValueError on empty / malformed payloads (fail loudly — the
    caller converts this into a logged drop, never a silent short frame).
    """
    if not candles:
        raise ValueError("empty candle payload")
    df = pd.DataFrame(candles)
    df.columns = [str(c).lower() for c in df.columns]
    for need in ("date", "open", "high", "low", "close"):
        if need not in df.columns:
            raise ValueError(
                f"candle payload missing {need!r} "
                f"(keys: {list(df.columns)[:8]})")
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df = df.dropna(subset=["date", "close"])
    for c in ("open", "high", "low", "close"):
        df[c] = df[c].astype(float)
    df["volume"] = pd.to_numeric(
        df["volume"] if "volume" in df.columns else 0.0,
        errors="coerce").fillna(0.0)
    df = df.sort_values("date").drop_duplicates(
        subset=["date"], keep="last").set_index("date")
    return df


async def _fetch_one(session: ClientSession, ticker: str,
                     period: str) -> tuple[str, pd.DataFrame | None, str]:
    """Fetch + normalize ONE ticker with RETRIES backoff retries.

    Returns (ticker, frame_or_None, reason). Never raises — failures become
    logged drops in fetch_batch. SPY semantics are identical; the CALLER
    decides that a missing SPY is fatal.
    """
    sym = _mcp_symbol(ticker)
    last_err = "unknown"
    for attempt in range(1 + RETRIES):
        try:
            candles = await fetch_daily_history(session, sym, period)
            break
        except Exception as exc:            # MCP error / timeout / bad tool
            last_err = str(exc)[:90]
            if attempt < RETRIES:
                await asyncio.sleep(RETRY_BACKOFF_S[attempt])
    else:
        return ticker, None, f"mcp fetch failed x{1 + RETRIES}: {last_err}"
    try:
        return ticker, candles_to_frame(candles), ""
    except ValueError as exc:
        return ticker, None, str(exc)[:120]


async def _fetch_async(tickers: list[str], period: str,
                       include_spy: bool) -> tuple[dict[str, pd.DataFrame],
                                                  dict[str, str]]:
    """One MCP session, semaphore-bounded concurrent fetches (the
    bulk_scanner.run_scan shape: semaphore + 20-ticker chunks)."""
    need_spy = (include_spy and SPY_TICKER not in _SPY_CACHE
                and SPY_TICKER not in tickers)
    ordered = list(dict.fromkeys(list(tickers)
                                 + ([SPY_TICKER] if need_spy else [])))
    frames: dict[str, pd.DataFrame] = dict(_SPY_CACHE)
    dropped: dict[str, str] = {}
    params = _server_params()
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            sem = asyncio.Semaphore(MAX_CONCURRENT)

            async def _bounded(t: str):
                async with sem:
                    return await _fetch_one(session, t, period)

            for start in range(0, len(ordered), 20):
                for t, frame, reason in await asyncio.gather(
                        *(_bounded(t) for t in ordered[start:start + 20])):
                    if frame is None:
                        dropped[t] = reason
                    elif len(frame) < MIN_BARS:
                        dropped[t] = (f"only {len(frame)} bars (< {MIN_BARS})"
                                      f" — recent IPO / thin history")
                    else:
                        frames[t] = frame
    if need_spy and SPY_TICKER in frames:
        _SPY_CACHE[SPY_TICKER] = frames[SPY_TICKER]
    return frames, dropped


def clear_spy_cache() -> None:
    """Reset the in-process SPY cache (tests + long-lived processes)."""
    _SPY_CACHE.clear()


def fetch_batch(tickers: list[str], period: str | None = None,
                include_spy: bool = True) -> dict:
    """Fetch daily frames for a batch of tickers (+ SPY) in ONE MCP session.

    Returns {"frames": {ticker: DataFrame}, "dropped": {ticker: reason},
             "spy": DataFrame}.

    Raises RuntimeError when SPY itself is missing — SPY is load-bearing
    for Mansfield RS (Task 20.2); a screener run without a benchmark must
    abort loudly, never rank off an empty benchmark.
    """
    tickers = [t for t in dict.fromkeys(tickers or []) if t]
    period = period or HISTORY_PERIOD
    if period not in PERIODS:
        raise ValueError(
            f"invalid HISTORY_PERIOD {period!r} — MCP accepts "
            f"{'/'.join(PERIODS)} (use 2y for the 252-bar Mansfield warmup; "
            f"5y+ exists for year-window backtests)")
    t0 = time.perf_counter()
    frames, dropped = asyncio.run(_fetch_async(tickers, period, include_spy))
    spy = frames.pop(SPY_TICKER, _SPY_CACHE.get(SPY_TICKER))
    dt = time.perf_counter() - t0
    print(f"[history_service] {len(frames)} frames kept, "
          f"{len(dropped)} dropped in {dt:.1f}s "
          f"(SPY {'cached' if SPY_TICKER not in dropped else 'MISSING'})",
          flush=True)
    for t, reason in dropped.items():
        print(f"  drop {t}: {reason}", flush=True)
    if include_spy and spy is None:
        raise RuntimeError(
            f"SPY history missing after retries "
            f"({dropped.get(SPY_TICKER, 'not fetched')}) — Mansfield RS "
            f"needs a benchmark; aborting instead of ranking blind")
    return {"frames": frames, "dropped": dropped, "spy": spy}


def align_with_spy(df: pd.DataFrame, spy: pd.DataFrame,
                   min_common: int = MIN_COMMON_BARS):
    """Inner-join a stock frame with SPY on dates for Mansfield RS.

    Returns (df_aligned, spy_aligned, reason_or_None). reason is None on
    success, else a drop-reason string (caller logs it like any other drop).
    """
    common = df.index.intersection(spy.index)
    if len(common) < min_common:
        return None, None, (f"only {len(common)} common bars with SPY "
                            f"(< {min_common})")
    common = common.sort_values()
    return df.loc[common], spy.loc[common], None


def staleness_pct(df: pd.DataFrame, scanner_close: float | None):
    """|hist last close - scanner close| / scanner close (None if no basis).

    See the trading-vs-premarket-skew note in the module docstring: a bare
    pct number CANNOT distinguish true staleness from session skew, so pair
    this with frame_age_days() — flag a frame only when pct > tol AND the
    last bar is older than STALE_TOL_DAYS.
    """
    if scanner_close is None or scanner_close <= 0 or df is None or not len(df):
        return None
    try:
        last = float(df["close"].iloc[-1])
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    return abs(last - scanner_close) / scanner_close


def frame_age_days(df: pd.DataFrame):
    """Calendar-day age of the newest bar (None when undeterminable).

    The second half of the staleness guard: pct skew on a FRESH frame is
    session skew (expected) — the verifier flags a frame only when pct >
    tol AND age > STALE_TOL_DAYS.
    """
    if df is None or not len(df):
        return None
    try:
        last_ts = pd.to_datetime(df.index[-1])
        return (pd.Timestamp.now() - last_ts).total_seconds() / 86400.0
    except (TypeError, ValueError, OverflowError):
        return None


def is_truly_stale(df: pd.DataFrame, scanner_close: float | None,
                   tol: float = STALENESS_TOL):
    """(flag_bool, skew_pct_or_None, age_days_or_None) for the guard."""
    sp = staleness_pct(df, scanner_close)
    age = frame_age_days(df)
    flag = (sp is not None and sp > tol
            and (age is None or age > STALE_TOL_DAYS))
    return flag, sp, age


if __name__ == "__main__":
    # Standalone verification: the real pipeline shape —
    # query_stage1_universe() -> top-50 by mcap -> fetch_batch — with the
    # Task 19.4 assertions (frames, staleness, wall-clock budget).
    from scanner_query import query_stage1_universe

    LIMIT_50 = int(os.environ.get("HISTORY_VERIFY_LIMIT", "50"))
    BUDGET_S = 180.0
    t0 = time.perf_counter()
    uni = query_stage1_universe()
    tickers = [r["ticker"] for r in uni["rows"][:LIMIT_50]]
    scanner_close = {r["ticker"]: r["close"] for r in uni["rows"][:LIMIT_50]}
    print(f"[verify] universe={uni['universe_count']} -> "
          f"fetching {len(tickers)} + SPY ...")
    out = fetch_batch(tickers)
    dt = time.perf_counter() - t0
    frames, dropped, spy = out["frames"], out["dropped"], out["spy"]

    stale_worst = 0.0
    bad = []
    for t, df in sorted(frames.items()):
        flag, sp, age = is_truly_stale(df, scanner_close.get(t))
        if sp is not None:
            stale_worst = max(stale_worst, sp)
        n_common = len(df.index.intersection(spy.index))
        if len(df) < MIN_BARS:
            bad.append(f"{t}: only {len(df)} bars")
        if flag:
            bad.append(f"{t}: TRULY stale {sp:.2%} vs scanner, "
                       f"last bar {age:.1f}d old")
        if t != SPY_TICKER and n_common < MIN_COMMON_BARS:
            bad.append(f"{t}: {n_common} common bars with SPY")
    assert len(spy) >= MIN_BARS, f"SPY only {len(spy)} bars"
    assert not bad, "frame problems:\n  " + "\n  ".join(bad[:15])
    print(f"[verify] SPY {len(spy)} bars; "
          f"worst session skew {stale_worst:.3%} (stale only if bar "
          f"> {STALE_TOL_DAYS}d old)")
    print(f"\nVERDICT: {len(frames)} frames all >= {MIN_BARS} bars, no truly "
          f"stale frame (skew-vs-age guard), SPY aligned  |  {dt:.1f}s "
          f"({'< 3min OK' if dt < BUDGET_S else 'TOO SLOW'})")