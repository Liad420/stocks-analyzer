"""
Local strategy validation â€” headless daily backtest (Phase 20, Task 20.5).
==========================================================================
Runs the LIVE Service A strategy over the SAME 2y MCP daily frames Service A
already fetches (NO new data source) and prints the exact reason for every
gate decision, so each taken or skipped trade is auditable line by line.

Pipeline â€” every gate is the production code, nothing re-implemented:
    SPY regime gate      stage1_filter.spy_regime_ok
    Stage 1 macro gates  stage1_filter.filter_row      (row = build_row())
    Stage 2 precision    stage2_precision.stage2_evaluate (squeeze + raw
                         Mansfield RS + ADR% + earnings exclusion)
    trade rules          Task 22.2/22.3 semantics: breakout trigger = next
                         session's high > squeeze_high (bb_upper); gap-open
                         above the level skipped; stop = entry - 1.5*ATR14;
                         target = entry + 2.5R; one position per ticker (no
                         pyramiding); stop-first on an ambiguous bar.

Row building: the scanner's SMA/ADX/52w columns are computed LOCALLY per
historical date (the live path reads them from TradingView). Indicator math is
reused, never rewritten â€” ADX/+DI/-DI come straight out of
patterns.quantitative.adx_dmi_gate's own metrics; SMA/52w-range/avg-volume are
pandas one-liners.

Deliberate backtest simplifications (each marked at its site):
  * market_cap is not a historical series in the free feed â€” today's value
    rides along on every bar and the universe is today's top-mcap list, so
    survivorship/look-ahead bias is inherent (ceiling: a backtest, not a
    promise; upgrade path = point-in-time mcap from a paid feed);
  * earnings_date is all-null on the free feed (Task 19.3) â€” the earnings
    exclusion is a no-op here exactly as it is live, so nothing is hidden;
  * capital is modelled in R multiples at RISK_PCT=1% of equity compounded in
    exit order â€” no concurrent-notional model and no share rounding
    (risk_engine.py owns sizing, Task 22.3);
  * MAX_HOLD_DAYS time exit (env, default 60, 0 = hold to end of data) closes
    trades the live swing engine would still be holding: it exists so a
    backtest produces a closed-trade sample and is NOT part of the strategy.

Public API:
  build_row(frame, i, ticker, market_cap=None) -> scanner-shaped row dict
  signals(ticker, frame, spy, market_cap=None, warmup=None, step=None,
          log=None) -> accepted signal dicts (rationale streamed to ``log``)
  replay(frame, signals, max_hold=None, log=None) -> closed/open trade dicts
  run_backtest(universe=None, fetch=None, ...) -> report dict
  parse_windows(year=None, years=None, date_from=None, date_to=None) -> list
  run_windows(windows, ...) -> list of report dicts (ONE fetch, one pass each)
  verify_span(spy, span) -> None, raises if the MCP silently downgraded it
  format_report(report, include_rationale=False) -> str
  format_windows_table(reports) -> str

Self-check (offline, zero network):  venv python backtest.py
Real run (scanner + MCP history):    venv python backtest.py --live --limit 20

Year windows (change it every run - no code edit):
    venv python backtest.py --live --year 2019 --limit 40
    venv python backtest.py --live --years 2015,2016,2017
    venv python backtest.py --live --from 2019-01-01 --to 2019-06-30
    venv python backtest.py --live --year 2008 --span 30y --tickers AAPL,MSFT
`--span` is the Yahoo/MCP range fetched ONCE (default 2y, auto-widened to
20y when a window is asked for); every requested year is then sliced out of
the SAME frames in memory, so extra years cost no extra data. A window still
needs WARMUP bars of history BEFORE it opens (SMA200 / Mansfield RS / ATR14),
so a year sitting inside the warmup is skipped with an honest reason - widen
--span instead of lowering the warmup (a window that merely OPENS before the
warmup is capped at the warmup and still trades the rest of the window).
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone

import pandas as pd
from dotenv import load_dotenv

load_dotenv()

import service_a
import stage1_filter
import stage2_precision
from history_service import MIN_BARS, fetch_batch
from patterns.quantitative import adx_dmi_gate

log = logging.getLogger(__name__)

# The historical path has no earnings dates (upstream all-null — Task 19.3),
# so stage2_precision warns once per evaluation. A backtest calls it thousands
# of times; silence that ONE logger (the gate is a no-op here, as live).
logging.getLogger("stage2_precision").setLevel(logging.ERROR)

# --- tunables (env-overridable) ---------------------------------------------
WARMUP = int(os.environ.get("BACKTEST_WARMUP", str(MIN_BARS)))
STEP = int(os.environ.get("BACKTEST_STEP", "1"))
CAPITAL = float(os.environ.get("BACKTEST_CAPITAL", "100000"))
RISK_PCT = float(os.environ.get("BACKTEST_RISK_PCT", "0.01"))
MAX_HOLD = int(os.environ.get("BACKTEST_MAX_HOLD_DAYS", "60"))
LIMIT = int(os.environ.get("BACKTEST_LIMIT", "20"))
SPAN = os.environ.get("BACKTEST_SPAN", "2y")            # no-window default
WINDOW_SPAN = os.environ.get("BACKTEST_WINDOW_SPAN", "20y")   # window default
STOP_ATR = float(os.environ.get("BACKTEST_STOP_ATR", "1.5"))
TARGET_R = float(os.environ.get("BACKTEST_TARGET_R", "2.5"))
# Coil-tightness cap (% of the coil top). 0 = off = historical behaviour.
# Measured 2026-09-15 over 8 mega-caps: when ttm_squeeze says on, the
# breakout level sits a MEDIAN 3.2% above the close (p75 5.3%) because the
# containment test is ATR-scaled, so a violent name can be in a squeeze
# with a 15%-wide coil. BACKTEST-ONLY: never touches the live funnel.
MAX_COIL_WIDTH_PCT = float(os.environ.get("BACKTEST_MAX_COIL_PCT", "0"))
# Sessions a signal stays armed for its breakout trigger. 1 = next session
# only (the original rule). BACKTEST-ONLY knob.
TRIGGER_SESSIONS = max(1, int(os.environ.get("BACKTEST_TRIGGER_SESSIONS", "1")))
SMA200_WINDOW = 200             # stack + slope series (service_a owns the span)
LOOKBACK_252 = 252              # 52-week window


def _span_years(span: str) -> float | None:
    """'20y' -> 20.0; anything without a year suffix -> None (1mo/1y style)."""
    _s = str(span or "").strip().lower()
    return float(_s[:-1]) if _s.endswith("y") and _s[:-1].isdigit() else None


def verify_span(spy, span: str, now=None) -> None:
    """Abort LOUDLY when the deployed MCP silently downgraded the period.

    The MCP rewrites an unknown period to "1y" instead of failing, so a 20y
    request that quietly returns ~250 bars would later be sliced into "years"
    that are simply not in the data - wrong numbers, silently. Comparing the
    oldest SPY bar against the requested span turns that into a hard error.
    SPY is the instrument to check: it is the benchmark and has bars back to
    1993, unlike a recent IPO.
    """
    _yrs = _span_years(span)
    if _yrs is None or spy is None or not len(spy):
        return
    _oldest = pd.Timestamp(spy.index[0])
    _now = pd.Timestamp(now) if now is not None else pd.Timestamp.now()
    _have = (_now - _oldest).total_seconds() / (365.25 * 86400.0)
    if _have < 0.75 * _yrs:
        raise RuntimeError(
            f"asked the MCP for span {span!r} but SPY only reaches back "
            f"{_have:.1f} years ({_oldest:%Y-%m-%d}) - the deployed "
            f"tradingview-mcp copy is downgrading unknown periods to 1y. "
            f"Apply the allowlist patch to BOTH copies "
            f"(tradingview-mcp/src + vendor/tradingview-mcp/src, "
            f"core/services/history_service.py) and retry; refusing to slice "
            f"year windows out of data that is not there.")


def _window_index(frame: pd.DataFrame, start, end):
    """(first, last) bar index inside [start, end] inclusive -> (None, None).

    Inclusive on both ends so --year 2019 means 2019-01-01..2019-12-31 and
    --from/--to behave the same way a human reads them.
    """
    if frame is None or not len(frame):
        return None, None
    i0 = int(frame.index.searchsorted(pd.Timestamp(start), side="left"))
    i1 = int(frame.index.searchsorted(pd.Timestamp(end), side="right")) - 1
    i1 = min(i1, len(frame) - 1)
    if i0 >= len(frame) or i1 < i0:
        return None, None
    return i0, i1


def parse_windows(year=None, years=None, date_from=None, date_to=None) -> list:
    """CLI-ish window spec -> [{label, start, end}, ...] ([] when none asked).

    --year 2019 / --years 2015,2016 / --from + --to are just conveniences over
    the same (start, end) pair, so every downstream code path is one shape.
    """
    def _year_window(spec: str) -> dict:
        """'2019' -> {label, start, end}; anything else fails LOUD and clear."""
        try:
            n = int(spec)
        except ValueError:
            raise ValueError(f"bad year {spec!r} - use 4 digits, e.g. 2019")
        if not 1900 <= n <= 2999:
            raise ValueError(f"bad year {spec!r} - outside 1900..2999")
        return {"label": str(n), "start": f"{n}-01-01", "end": f"{n}-12-31"}

    _y = str(year or "").strip()
    _from, _to = str(date_from or "").strip(), str(date_to or "").strip()
    specs = [s.strip() for s in str(years or "").split(",") if s.strip()]
    out = [_year_window(s) for s in specs]
    if _y and not out:
        out = [_year_window(_y)]
    if _from or _to:
        if _y or out:
            raise ValueError("use either --year/--years or --from/--to, "
                             "not both")
        out = [{"label": f"{_from or 'start'}..{_to or 'end'}",
                "start": _from or "1900-01-01",
                "end": _to or "2999-12-31"}]
    return out


HERE = os.path.dirname(os.path.abspath(__file__))
REPORT_PATH = os.path.join(HERE, "backtest_report.json")


class RationaleLog(list):
    """Rationale sink: keeps every line (report) and optionally echoes it."""

    def __init__(self, echo: bool = False):
        super().__init__()
        self.echo = echo

    def __call__(self, line: str) -> None:
        self.append(line)
        if self.echo:
            print(line, flush=True)


def _sink(log_fn):
    """None -> a no-op sink, so callers never need a log."""
    return log_fn if log_fn is not None else (lambda _line: None)


def _norm_reason(reason: str) -> str:
    """Reason -> countable shape: numbers become '#' (price 13.11 < 15 ->
    price # < #). Exact numbers stay in the rationale log and rejection
    details; grouping keeps the summary readable and the JSON small."""
    return re.sub(r"(?<![A-Za-z0-9])\d+(?:\.\d+)?", "#", str(reason))


def _bump(counts: dict | None, reason: str) -> None:
    """Tally one gate rejection (None-safe: counting is opt-in)."""
    if counts is not None:
        key = _norm_reason(reason)
        counts[key] = counts.get(key, 0) + 1


def _reject(rejects: list | None, ticker: str, sig: dict, reason: str,
            detail: str) -> None:
    """Record a TRADE-level rejection: a gate-passed signal that never filled.

    Kept structured (not just a printed line) so the report can group them and
    the dashboard can read them from the JSON instead of parsing text.
    """
    if rejects is None:
        return
    rejects.append({
        "ticker": ticker,
        "signal_date": _iso(sig.get("signal_date")),
        "level": sig.get("level"),
        "atr14": sig.get("atr14"),
        "reason": reason,
        "detail": detail,
    })


def _hist_by(rows: list, key: str = "reason") -> dict:
    """[{reason: ...}, ...] -> {reason: count}, biggest first."""
    hist: dict[str, int] = {}
    for row in rows or []:
        hist[row[key]] = hist.get(row[key], 0) + 1
    return dict(sorted(hist.items(), key=lambda kv: -kv[1]))


def _top_reason(hist: dict) -> str | None:
    """Biggest-count key of a {reason: count} map (None when empty)."""
    return max(hist.items(), key=lambda kv: kv[1])[0] if hist else None


def _no_trade_reason(counts: dict, rej: list, n_signals: int) -> str:
    """One-line honest answer to 'why is this ticker not in the trade list?'"""
    top_trade = _top_reason(_hist_by(rej))
    if top_trade:
        return f"signal never filled: {top_trade}"
    if n_signals:
        return "signal rejected before entry (see the rationale log)"
    return f"no signal: {_top_reason(counts) or 'no bars evaluated'}"


def _sma_last(hist: pd.DataFrame, span: int):
    """Close SMA(span) at the last bar, or None when history is too short."""
    if len(hist) < span:
        return None
    return float(hist["close"].iloc[-span:].mean())


def build_row(frame: pd.DataFrame, i: int, ticker: str,
              market_cap: float | None = None) -> dict:
    """Scanner-shaped row at bar ``i`` -> stage1_filter consumes it unchanged.

    Same keys as scanner_query rows. Every value comes off the bars up to and
    including ``i`` (no look-ahead); ``market_cap`` is carried from today's
    snapshot (see the module docstring â€” no historical mcap exists upstream).
    ADX/+DI/-DI come from the detector's own metrics, so the numbers match the
    live path's indicator family.
    """
    hist = frame.iloc[:i + 1]
    win = hist.iloc[-LOOKBACK_252:]
    adx_m = adx_dmi_gate(hist).metrics or {}
    return {
        "ticker": ticker,
        "close": float(hist["close"].iloc[-1]),
        "market_cap": market_cap,
        "avg_vol_50d": (float(hist["volume"].iloc[-50:].mean())
                        if len(hist) >= 50 else None),
        "sma50": _sma_last(hist, 50),
        "sma150": _sma_last(hist, 150),
        "sma200": _sma_last(hist, SMA200_WINDOW),
        "adx": adx_m.get("adx14"),
        "plus_di": adx_m.get("plus_di14"),
        "minus_di": adx_m.get("minus_di14"),
        "high_52w": float(win["high"].max()),
        "low_52w": float(win["low"].min()),
        "earnings_date": None,      # all-null upstream (Task 19.3) â€” as live
    }


def stage2_reason(verdict: dict) -> str:
    """Readable Stage-2 failure text built from the verdict's OWN fields."""
    parts = []
    if "squeeze" in verdict["fail_gates"]:
        parts.append("no squeeze (Bollinger bands outside the Keltner channel)")
    if "mansfield" in verdict["fail_gates"]:
        parts.append(f"mansfield {verdict['rs_reason']}")
    if "adr" in verdict["fail_gates"]:
        parts.append(f"adr {verdict['adr_reason']}")
    if "earnings" in verdict["fail_gates"]:
        parts.append(f"earnings {verdict['earnings_reason']}")
    return "; ".join(parts) or "stage2-failed"

def signals(ticker: str, frame: pd.DataFrame, spy: pd.DataFrame,
            market_cap: float | None = None, warmup: int | None = None,
            step: int | None = None, log=None, reject_counts=None) -> list:
    """Walk the bars: SPY gate -> Stage 1 -> Stage 2, one rationale line each.

    Evaluation bar ``i`` only ever sees bars 0..i (no look-ahead). Returns the
    ACCEPTED signals as dicts; every decision â€” accepted or rejected â€” goes to
    ``log`` as a line, so the report is a complete audit trail.

    ponytail: indicators are re-evaluated per bar (O(n^2) per ticker inside the
    detectors). Fine for 2y x ~20 names; upgrade path = incremental indicator
    state if the universe ever grows past a few hundred tickers.
    """
    say = _sink(log)
    warmup = WARMUP if warmup is None else warmup
    step = STEP if step is None else step
    start = max(warmup, 1)
    if spy is None:
        raise RuntimeError("SPY frame missing â€” the regime gate and Mansfield "
                           "RS need a benchmark; aborting instead of scoring "
                           "blind")
    if len(frame) <= start:
        say(f"{ticker} | REJECTED: only {len(frame)} bars (< warmup "
            f"{warmup} + 1) â€” not enough history to evaluate")
        return []
    spy_closes = [float(v) for v in spy["close"].tolist()]
    out = []
    for i in range(start, len(frame), step):
        day = frame.index[i]
        # SPY regime gate is market-wide: one verdict per date (Task 20.1),
        # evaluated on SPY bars up to and including this date only.
        pos = int(spy.index.searchsorted(day, side="right"))
        ok, why = stage1_filter.spy_regime_ok(spy_closes[:pos])
        if not ok:
            _bump(reject_counts, f"regime: {why}")
            say(f"{day:%Y-%m-%d} {ticker} | REJECTED: market regime gate "
                f"({why} â€” the live funnel aborts the whole day here)")
            continue
        row = build_row(frame, i, ticker, market_cap)
        series = service_a.sma200_series(frame.iloc[:i + 1])
        ok, why = stage1_filter.filter_row(row, series)
        if not ok:
            _bump(reject_counts, f"stage1: {why}")
            say(f"{day:%Y-%m-%d} {ticker} | REJECTED stage1: {why}")
            continue
        stock = frame.iloc[:i + 1]
        verdict = stage2_precision.stage2_evaluate(
            ticker, stock, spy.iloc[:pos], None, day)
        if not verdict["pass"]:
            _bump(reject_counts, f"stage2: {stage2_reason(verdict)}")
            say(f"{day:%Y-%m-%d} {ticker} | REJECTED stage2: "
                f"{stage2_reason(verdict)}")
            continue
        level = float(verdict["squeeze_high"])
        _coil = (((level - float(verdict["squeeze_low"])) / level * 100.0)
                 if verdict.get("squeeze_low") else 0.0)
        if MAX_COIL_WIDTH_PCT and _coil > MAX_COIL_WIDTH_PCT:
            _bump(reject_counts, f"stage2: coil too wide (> {MAX_COIL_WIDTH_PCT:g}%)")
            say(f"{day:%Y-%m-%d} {ticker} | REJECTED: coil {_coil:.1f}% wide "
                f"(> {MAX_COIL_WIDTH_PCT:g}%) - breakout level {level:.2f} "
                f"is out of reach")
            continue
        say(f"{day:%Y-%m-%d} {ticker} | ACCEPTED: RS "
            f"{verdict['mansfield_rs']:.1f}, ADR {verdict['adr_pct']:.2f}%, "
            f"squeeze on (BB {verdict['squeeze_low']:.2f}-{level:.2f}), "
            f"breakout level {level:.2f}, ATR14 {verdict['atr14']:.2f}")
        out.append({
            "ticker": ticker, "signal_idx": i, "signal_date": day,
            "level": level, "atr14": float(verdict["atr14"]),
            "rs": float(verdict["mansfield_rs"]),
            "adr_pct": float(verdict["adr_pct"]),
            "coil_pct": _coil,
        })
    return out


def replay(frame: pd.DataFrame, sigs: list, max_hold: int | None = None,
           log=None, rejects=None) -> list:
    """Trade the accepted signals, one position per ticker (no pyramiding).

    Entry (Task 22.2/22.5 semantics): the session AFTER the signal must trade
    through ``level`` -> filled at the level; a gap-open above it is skipped
    (the live trigger skips gaps rather than chasing), and a signal whose next
    session never trades through the level expires â€” the live funnel rebuilds
    the watchlist daily, it never chases an old level.
    Exit: stop = entry - 1.5*ATR14, target = entry + 2.5R, first touch wins.
    An ambiguous bar (both edges touched) is resolved as STOP â€” the worst case
    â€” because the intra-bar path is unknowable from daily bars. A time exit
    (max_hold sessions, 0 = hold to the end of the data) is a backtest-only
    assumption, documented in the module docstring.
    """
    say = _sink(log)
    max_hold = MAX_HOLD if max_hold is None else max_hold
    trades = []
    open_until = -1                       # entry_idx of the live position
    for sig in sorted(sigs, key=lambda s: s["signal_idx"]):
        t = sig["ticker"]
        if sig["signal_idx"] <= open_until:
            _reject(rejects, t, sig, "position already open (no pyramiding)",
                    "the live swing engine holds one position per ticker")
            say(f"{sig['signal_date']:%Y-%m-%d} {t} | REJECTED: position "
                f"already open (no pyramiding â€” Task 22.2)")
            continue
        j = sig["signal_idx"] + 1
        if j >= len(frame):
            _reject(rejects, t, sig, "signal on the last bar "
                    "(no session left to trigger)",
                    "the trigger needs the NEXT session to trade through")
            say(f"{sig['signal_date']:%Y-%m-%d} {t} | REJECTED: signal on the "
                f"last bar - no session left to trigger (end of data)")
            continue
        level = sig["level"]
        _end = min(j + TRIGGER_SESSIONS, len(frame))
        bar, gap_bar = None, None
        for k in range(j, _end):
            b = frame.iloc[k]
            if float(b["open"]) > level:       # gap rule: never chase
                gap_bar, bar = b, k
                break
            if float(b["high"]) > level:       # trigger: fill AT the level
                bar = k
                break
        if gap_bar is not None:
            _reject(rejects, t, sig, "gap open above the level (skipped)",
                    f"opened {float(gap_bar['open']):.2f} above level "
                    f"{level:.2f}; the trigger never chases a gap (Task 22.2)")
            say(f"{sig['signal_date']:%Y-%m-%d} {t} | REJECTED: gap open "
                f"{float(gap_bar['open']):.2f} above level {level:.2f}"
                f" - skipped (Task 22.2 gap rule)")
            continue
        if bar is None:
            _hi = float(frame.iloc[_end - 1]["high"])
            if TRIGGER_SESSIONS == 1:
                _why = "no breakout (signal expired)"
                _det = (f"next session high {_hi:.2f} <= level "
                        f"{level:.2f}; the funnel rebuilds the watchlist "
                        f"daily instead of chasing an old level")
            else:
                _why = f"no breakout within {TRIGGER_SESSIONS} sessions"
                _det = (f"highest high {_hi:.2f} over {_end - j} armed "
                        f"session(s) <= level {level:.2f}")
            _log = _det
            _reject(rejects, t, sig, _why, _det)
            say(f"{sig['signal_date']:%Y-%m-%d} {t} | REJECTED: {_why} - {_log}")
            continue
        j = bar
        bar = frame.iloc[j]
        atr = sig.get("atr14")
        entry = level
        stop = round(entry - STOP_ATR * atr, 2) if atr else None
        if not stop or stop <= 0 or stop >= entry:
            _reject(rejects, t, sig, "unusable ATR14 (refused to size)",
                    f"ATR14 {atr} gives no usable stop; the risk engine "
                    f"refuses to guess (Task 22.3)")
            say(f"{sig['signal_date']:%Y-%m-%d} {t} | REJECTED: unusable ATR14 "
                f"({atr}) â€” refusing to size a trade with no stop")
            continue
        risk = entry - stop
        target = round(entry + TARGET_R * risk, 2)
        trade = {
            "ticker": t, "signal_date": sig["signal_date"],
            "entry_date": frame.index[j], "entry": entry, "stop": stop,
            "target": target, "atr14": atr, "rs": sig["rs"],
            "adr_pct": sig.get("adr_pct"), "exit_date": None, "exit": None,
            "exit_reason": None, "r": None, "sessions_held": None,
            "open": True,
        }
        say(f"{frame.index[j]:%Y-%m-%d} {t} | TRADE OPEN: entry {entry:.2f} "
            f"stop {stop:.2f} target {target:.2f} (+{TARGET_R:g}R, "
            f"risk {risk:.2f})")
        for k in range(j, len(frame)):
            low = float(frame['low'].iloc[k])
            high = float(frame['high'].iloc[k])
            hit_stop, hit_target = low <= stop, high >= target
            if hit_stop:
                # stop-first on an ambiguous bar: worst case, never optimistic
                reason = ("stop (ambiguous bar â€” stop assumed)"
                          if hit_target else "stop")
                trade.update(exit=stop, r=-1.0)
            elif hit_target:
                reason = "target"
                trade.update(exit=target, r=TARGET_R)
            elif max_hold and (k - j) >= max_hold:
                reason = f"time exit ({max_hold} sessions)"
                close_k = float(frame["close"].iloc[k])
                trade.update(exit=close_k, r=(close_k - entry) / risk)
            else:
                continue
            trade.update(exit_reason=reason, exit_date=frame.index[k],
                         sessions_held=k - j, open=False)
            say(f"{frame.index[k]:%Y-%m-%d} {t} | TRADE EXIT ({reason}): "
                f"{trade['r']:+.2f}R at {trade['exit']:.2f}")
            break
        else:                             # still open at the end of the data
            last = float(frame["close"].iloc[-1])
            trade.update(open=True, exit=last,
                         r=(last - entry) / risk,
                         sessions_held=len(frame) - 1 - j,
                         exit_reason="open at end of data",
                         exit_date=frame.index[-1])
            say(f"{frame.index[-1]:%Y-%m-%d} {t} | OPEN at end of data: "
                f"marked {trade['r']:+.2f}R at {last:.2f} (excluded from win "
                f"rate)")
        open_until = j + trade["sessions_held"]   # exit bar (or last bar)
        trades.append(trade)
    return trades


def _iso(ts) -> str:
    """Timestamp/date -> YYYY-MM-DD (report-friendly, JSON-safe)."""
    return ts.strftime("%Y-%m-%d") if ts is not None else None


def metrics(trades: list, capital: float | None = None,
            risk_pct: float | None = None, start_date=None) -> dict:
    """Equity curve + win rate + R distribution + max drawdown.

    Equity compounds RISK_PCT of current equity per trade, in exit order â€”
    i.e. the 1%-risk contract of risk_engine.py (Task 22.3) in R space. Open
    trades are reported separately and excluded from the win rate (marking
    them to market would flatter the stats with unrealised R).
    """
    capital = CAPITAL if capital is None else capital
    risk_pct = RISK_PCT if risk_pct is None else risk_pct
    closed = sorted((t for t in trades if not t["open"]),
                    key=lambda t: t["exit_date"])
    eq, peak, mdd = capital, capital, 0.0
    curve = []
    if start_date is not None:
        curve.append({"date": _iso(start_date), "equity": round(eq, 2)})
    for t in closed:
        eq *= (1.0 + risk_pct * t["r"])
        curve.append({"date": _iso(t["exit_date"]), "equity": round(eq, 2)})
        peak = max(peak, eq)
        mdd = max(mdd, (peak - eq) / peak)
    rs = [t["r"] for t in closed]
    n = len(rs)
    dist = {"<=-1": 0, "-1..0": 0, "0..1": 0, "1..2": 0, "2..2.5": 0, ">=2.5": 0}
    for r in rs:
        if r <= -1:
            dist["<=-1"] += 1
        elif r < 0:
            dist["-1..0"] += 1
        elif r < 1:
            dist["0..1"] += 1
        elif r < 2:
            dist["1..2"] += 1
        elif r < TARGET_R:
            dist["2..2.5"] += 1
        else:
            dist[">=2.5"] += 1
    wins = sum(1 for r in rs if r > 0)
    return {
        "closed": n, "open": len(trades) - n, "wins": wins,
        "losses": sum(1 for r in rs if r < 0),
        "scratches": sum(1 for r in rs if r == 0),
        "win_rate": (wins / n if n else None),
        "avg_r": (sum(rs) / n if n else None),
        "total_r": (sum(rs) if n else 0.0),
        "expectancy_r": (sum(rs) / n if n else None),
        "distribution": dist,
        "max_drawdown_pct": mdd * 100.0,
        "initial_equity": capital,
        "final_equity": round(eq, 2),
        "equity_curve": curve,
        "risk_pct": risk_pct,
    }


def _reject_hist(lines) -> dict:
    """Rejection reason -> count: the audit summary of where the funnel leaks.

    Handles both line shapes: ``... | REJECTED stage1: <reason>`` (per-stock
    gate) and ``... | REJECTED: market regime gate (...)`` (market-wide day).
    """
    hist: dict[str, int] = {}
    for line in lines:
        parts = line.split(" | REJECTED", 1)
        if len(parts) == 2:
            reason = _norm_reason(parts[1].lstrip(": ").strip())
            hist[reason] = hist.get(reason, 0) + 1
    return dict(sorted(hist.items(), key=lambda kv: -kv[1]))


def run_backtest(universe=None, fetch=None, tickers=None, limit=None,
                 warmup=None, step=None, capital=None, risk_pct=None,
                 max_hold=None, log=None, data=None, window=None,
                 span=None) -> dict:
    """Full strategy pass over the fetched frames -> report dict.

    Data path = Service A's (scanner universe -> history_service.fetch_batch
    on the MCP boundary) â€” same frames, same gates, no second data source.
    ``universe``/``fetch`` are injectable so the self-check runs offline with
    zero network; ``log`` collects the rationale lines. ``data`` = a
    pre-fetched payload, which is what lets a multi-year run reuse ONE fetch,
    and ``window`` = {"label", "start", "end"} restricts which bars may
    signal: each ticker keeps its FULL prior history for SMA200/RS/ATR (the
    window bounds the traded range, never the indicator lookback, so there is
    no look-ahead and no artificially blind warmup).
    """
    log = log if log is not None else RationaleLog()
    fetch = fetch or (lambda tks: fetch_batch(tks, period=span or SPAN))
    if universe is None:
        import scanner_query

        universe = scanner_query.query_stage1_universe()
    rows = list((universe or {}).get("rows") or [])
    if tickers:
        want = {t.strip().upper() for t in tickers if t.strip()}
        rows = [r for r in rows if str(r["ticker"]).upper() in want]
    elif limit is not None:
        rows = rows[:limit]
    data = data if data is not None else (fetch([r["ticker"] for r in rows])
                                          or {})
    frames, dropped = dict(data.get("frames") or {}), dict(
        data.get("dropped") or {})
    spy = data.get("spy")
    if spy is None:
        raise RuntimeError("SPY frame missing â€” the regime gate and Mansfield "
                           "RS need a benchmark; aborting instead of scoring "
                           "blind")
    # A long span must really be long: the MCP silently rewrites an unknown
    # period to "1y", and slicing year windows out of 1y of data would be
    # wrong numbers rather than a visible failure.
    if (_span_years(span or SPAN) or 0) > 2:
        verify_span(spy, span or SPAN)
    mcap = {r["ticker"]: r.get("market_cap") for r in rows}
    win = dict(window) if window else None
    need = WARMUP if warmup is None else warmup
    skipped: dict[str, str] = {}
    sigs, trades = [], []
    trade_rejects: list = []
    per_ticker: dict[str, dict] = {}
    for t in sorted(frames):
        if t == "SPY":
            continue
        fr, wu = frames[t], warmup
        if win:
            i0, i1 = _window_index(fr, win["start"], win["end"])
            if i0 is None:
                skipped[t] = (f"no bars inside {win['label']} (frame "
                              f"{fr.index[0]:%Y-%m-%d}..{fr.index[-1]:%Y-%m-%d})")
                continue
            if i1 < need:
                skipped[t] = (f"{win['label']} ends at bar {i1}, inside the "
                              f"{need}-bar indicator warmup - no bar here can "
                              f"be evaluated; widen --span")
                continue
            # A window that merely OPENS before the warmup is capped at it (the
            # early bars are the indicators' warmup), never evaluated blind.
            fr, wu = fr.iloc[:i1 + 1], max(i0, need)
        counts: dict[str, int] = {}
        found = signals(t, fr, spy, mcap.get(t), wu, step, log,
                        reject_counts=counts)
        sigs.extend(found)
        t_trades = replay(fr, found, max_hold, log, rejects=trade_rejects)
        trades.extend(t_trades)
        # Per-ticker funnel: the audit trail for "why did this one not trade?"
        # lives beside the ticker, so nobody has to grep a 10k-line log.
        closed_t = [x for x in t_trades if not x["open"]]
        rej_t = [r for r in trade_rejects if r["ticker"] == t]
        per_ticker[t] = {
            "bars": len(fr), "signals": len(found), "trades": len(t_trades),
            "closed": len(closed_t), "open": len(t_trades) - len(closed_t),
            "wins": sum(1 for x in closed_t if x["r"] > 0),
            "avg_r": (sum(x["r"] for x in closed_t) / len(closed_t)
                      if closed_t else None),
            "total_r": (sum(x["r"] for x in closed_t) if closed_t else 0.0),
            "gate_rejections": counts,
            "trade_rejections": _hist_by(rej_t),
            "why_no_trade": (None if t_trades else
                             _no_trade_reason(counts, rej_t, len(found))),
        }
    bars = [f.index for f in frames.values() if len(f)]
    start_date = pd.Timestamp(win["start"]) if win else min(
        (ix[0] for ix in bars), default=None)
    stats = metrics(trades, capital, risk_pct, start_date=start_date)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tickers": sorted(t for t in frames if t != "SPY"),
        "requested": len(rows), "dropped": dropped,
        "span": span or SPAN,
        "window": {
            "label": (win or {}).get("label"),
            "requested_start": (win or {}).get("start"),
            "requested_end": (win or {}).get("end"),
            "start": _iso(min((ix[0] for ix in bars), default=None)),
            "end": _iso(max((ix[-1] for ix in bars), default=None)),
            "warmup": need,
            "step": STEP if step is None else step,
            "max_hold_days": MAX_HOLD if max_hold is None else max_hold,
            "skipped": skipped,
        },
        "signals": len(sigs),
        "reject_hist": _reject_hist(log),
        "trades_detail": trades,
        "trades_rejected": trade_rejects,
        "trades_rejected_hist": _hist_by(trade_rejects),
        "per_ticker": per_ticker,
        "rationale": list(log),
        **stats,
    }


def run_windows(windows: list, universe=None, fetch=None, tickers=None,
                limit=None, warmup=None, step=None, capital=None,
                risk_pct=None, max_hold=None, span=None) -> list:
    """Run ONE pass per window over ONE shared fetch -> list of reports.

    Fetching is the slow part (an MCP round-trip per ticker), so the wide span
    is fetched exactly once and every window is then sliced out of the same
    frames in memory: adding 2016 after 2015 costs zero extra data. Each report
    carries its own rationale log and its own metrics, so comparing years is a
    table rather than a re-run.
    """
    if not windows:
        return []
    fetch = fetch or (lambda tks: fetch_batch(tks, period=span or WINDOW_SPAN))
    if universe is None:
        import scanner_query

        universe = scanner_query.query_stage1_universe()
    rows = list((universe or {}).get("rows") or [])
    if tickers:
        want = {t.strip().upper() for t in tickers if t.strip()}
        rows = [r for r in rows if str(r["ticker"]).upper() in want]
    elif limit is not None:
        rows = rows[:limit]
    data = fetch([r["ticker"] for r in rows]) or {}
    spy = data.get("spy")
    out = []
    for win in windows:
        out.append(run_backtest(
            universe={"rows": rows}, fetch=fetch, data=data, window=win,
            warmup=warmup, step=step, capital=capital, risk_pct=risk_pct,
            max_hold=max_hold, span=span or WINDOW_SPAN, log=RationaleLog()))
    return out


def format_windows_table(reports: list) -> str:
    """Year-by-year comparison table (one line per window, honest blanks)."""
    head = (f"{'window':<24}{'signals':>8}{'trades':>8}{'win%':>7}"
            f"{'avgR':>7}{'totalR':>8}{'maxDD%':>8}{'final eq':>12}")
    lines = ["=" * 78, "YEAR-BY-YEAR COMPARISON", "-" * 78, head, "-" * 78]
    for rep in reports:
        w = rep.get("window") or {}
        wr = rep.get("win_rate")
        avg = rep.get("avg_r")
        lines.append(
            f"{str(w.get('label') or '?'):<24}{rep.get('signals', 0):>8}"
            f"{rep.get('closed', 0):>8}"
            f"{(f'{wr:.1%}' if wr is not None else '-'):>7}"
            f"{(f'{avg:+.2f}' if avg is not None else '-'):>7}"
            f"{rep.get('total_r', 0.0):>+8.2f}"
            f"{rep.get('max_drawdown_pct', 0.0):>8.2f}"
            f"{rep.get('final_equity', 0.0):>12,.0f}")
        for t, why in (w.get("skipped") or {}).items():
            lines.append(f"    skipped {t}: {why}")
    lines.append("-" * 78)
    lines.append("same frames for every window: one fetch, one pass per year.")
    lines.append("Informational only — not financial advice.")
    return "\n".join(lines)


def format_report(report: dict, include_rationale: bool = False) -> str:
    """Human-readable report: funnel, stats, distribution, rejection summary."""
    w = report.get("window") or {}
    _hold = w.get("max_hold_days")
    _hold_txt = f"time exit {_hold} sessions" if _hold else "hold to data end"
    lines = ["=" * 78,
             f"BACKTEST  {report.get('generated_at')}",
             f"window {w.get('start')} -> {w.get('end')}  "
             f"(warmup {w.get('warmup')} bars, step {w.get('step')}, "
             f"{_hold_txt})",
             "-" * 78]
    dropped = report.get("dropped") or {}
    lines.append(f"universe {report.get('requested')} -> kept "
                 f"{len(report.get('tickers') or [])} tickers "
                 f"({len(dropped)} dropped)")
    for t, why in list(dropped.items())[:5]:
        lines.append(f"  drop {t}: {why}")
    n_closed, n_open = report.get("closed", 0), report.get("open", 0)
    lines.append(f"signals {report.get('signals', 0)} -> trades {n_closed} "
                 f"closed + {n_open} open")
    if not n_closed:
        lines.append("no closed trades â€” nothing to score (no edge claim made)")
    else:
        lines.append(f"win rate {report['win_rate']:.1%} "
                     f"({report['wins']}W / {report['losses']}L / "
                     f"{report['scratches']} scratch)")
        lines.append(f"avg R {report['avg_r']:+.2f}  |  total R "
                     f"{report['total_r']:+.2f}  |  expectancy "
                     f"{report['expectancy_r']:+.2f}R per trade")
        lines.append(f"equity {report['initial_equity']:,.0f} -> "
                     f"{report['final_equity']:,.0f} at "
                     f"{report['risk_pct']:.2%} risk/trade  |  max drawdown "
                     f"{report['max_drawdown_pct']:.2f}%")
        dist = " | ".join(f"{k}: {v}" for k, v in
                          (report.get("distribution") or {}).items())
        lines.append(f"R distribution  {dist}")
        curve = report.get("equity_curve") or []
        if len(curve) >= 2:                   # sampled equity curve, readable
            step = max(1, len(curve) // 12)
            pts = curve[::step]
            if pts[-1] != curve[-1]:
                pts.append(curve[-1])
            lines.append("equity curve  " + "  ".join(
                f"{p['date']}:{p['equity']:,.0f}" for p in pts))
    def _num(v, fmt=".2f"):
        """Number or 'n/a' - report columns must never blow up on None."""
        return f"{v:{fmt}}" if isinstance(v, (int, float)) else "n/a"

    taken = report.get("trades_detail") or []
    lines.append("-" * 78)
    lines.append(f"TRADES TAKEN ({len(taken)})")
    if not taken:
        lines.append("  none - no accepted signal reached a fill in this window")
    else:
        lines.append(f"  {'entry':<11}{'exit':<11}{'tkr':<7}{'entry px':>9}"
                     f"{'stop':>8}{'target':>8}{'exit px':>9}{'R':>8}{'held':>5}"
                     f"  {'exit reason':<24}entry context")
        for tr in sorted(taken, key=lambda x: (x["entry_date"], x["ticker"])):
            lines.append(
                f"  {tr['entry_date']:%Y-%m-%d} {tr['exit_date']:%Y-%m-%d} "
                f"{tr['ticker']:<7}{tr['entry']:>9.2f}{tr['stop']:>8.2f}"
                f"{tr['target']:>8.2f}{tr['exit']:>9.2f}{tr['r']:>+8.2f}"
                f"{tr['sessions_held']:>5}  {str(tr['exit_reason']):<24}"
                f"RS {_num(tr.get('rs'), '.1f')} / ADR "
                f"{_num(tr.get('adr_pct'))}% / ATR {_num(tr.get('atr14'))}")
    rej = report.get("trades_rejected") or []
    rej_hist = report.get("trades_rejected_hist") or {}
    lines.append("-" * 78)
    lines.append(f"SIGNALS REJECTED BEFORE ENTRY ({len(rej)}) - signals that "
                 f"passed every gate but never filled")
    if not rej:
        lines.append("  none - every accepted signal filled")
    else:
        for reason, count in rej_hist.items():
            lines.append(f"  {count:>5}x  {reason}")
        lines.append("  details:")
        for row in rej[:12]:
            lines.append(f"    {row['signal_date']} {row['ticker']:<7}"
                         f"level {_num(row.get('level'))}  {row['detail']}")
        if len(rej) > 12:
            lines.append(f"    ... {len(rej) - 12} more (see the JSON report)")
    pt = report.get("per_ticker") or {}
    if pt:
        lines.append("-" * 78)
        lines.append("PER-TICKER FUNNEL")
        lines.append(f"  {'ticker':<7}{'signals':>8}{'trades':>7}{'closed':>7}"
                     f"{'W':>4}{'avgR':>8}   why no trade / top rejection")
        for tkr, d in sorted(pt.items(), key=lambda kv: (-kv[1]["trades"],
                                                        -kv[1]["signals"],
                                                        kv[0])):
            note = (d.get("why_no_trade")
                    or _top_reason(d.get("gate_rejections") or {}) or "")
            avg = d.get("avg_r")
            lines.append(
                f"  {tkr:<7}{d['signals']:>8}{d['trades']:>7}{d['closed']:>7}"
                f"{d['wins']:>4}"
                f"{(f'{avg:+.2f}' if avg is not None else '-'):>8}   {note}")
    hist = report.get("reject_hist") or {}
    lines.append("-" * 78)
    lines.append(f"gate rejections before entry ({sum(hist.values())} decisions, "
                 f"{len(hist)} distinct reason shapes)")
    for reason, count in list(hist.items())[:8]:
        lines.append(f"  {count:>5}x  {reason}")
    if len(hist) > 8:
        lines.append(f"  ... {len(hist) - 8} more distinct reasons "
                     f"(see the JSON report)")
    if include_rationale:
        lines.append("-" * 78)
        lines.append("rationale log (every gate decision, oldest first)")
        lines.extend(report.get("rationale") or [])
    lines.append("=" * 78)
    lines.append("Informational only â€” not financial advice.")
    return "\n".join(lines)
if __name__ == "__main__":
    import sys

    def _arg(argv, flag, cast=str, default=None):
        """Tiny CLI helper: --flag value (no argparse ceremony for 8 flags)."""
        return cast(argv[argv.index(flag) + 1]) if flag in argv else default

    if "--live" in sys.argv:               # real run: scanner + MCP history
        logging.basicConfig(level=logging.INFO,
                            format="%(levelname)s %(name)s: %(message)s")
        _argv = sys.argv[1:]
        _tk = _arg(_argv, "--tickers")
        _wins = parse_windows(
            year=_arg(_argv, "--year"),
            years=_arg(_argv, "--years"),
            date_from=_arg(_argv, "--from"),
            date_to=_arg(_argv, "--to"))
        _span = _arg(_argv, "--span", str, WINDOW_SPAN if _wins else SPAN)
        _common = dict(
            tickers=_tk.split(",") if _tk else None,
            limit=_arg(_argv, "--limit", int, LIMIT),
            warmup=_arg(_argv, "--warmup", int, WARMUP),
            step=_arg(_argv, "--step", int, STEP),
            capital=_arg(_argv, "--capital", float, CAPITAL),
            risk_pct=_arg(_argv, "--risk", float, RISK_PCT),
            max_hold=_arg(_argv, "--max-hold", int, MAX_HOLD),
            span=_span)
        if _wins:                          # year windows: ONE fetch, N passes
            _reps = run_windows(_wins, **_common)
            for _r in _reps:
                print(format_report(_r, include_rationale=False))
            print(format_windows_table(_reps))
            _rep = _reps[0] if len(_reps) == 1 else {"windows": _reps}
        else:
            _rep = run_backtest(
                log=RationaleLog(echo="--verbose" in _argv), **_common)
            print(format_report(_rep,
                                include_rationale="--quiet" not in _argv))
        _out = _arg(_argv, "--json", str, REPORT_PATH)
        with open(_out, "w", encoding="utf-8") as _fh:
            json.dump(_rep, _fh, indent=2, default=str)
        print(f"report written to {_out}")
        raise SystemExit(0)

# ---------------------------------------------------------------- offline
    # Self-check (zero network): exact gate-verdict strings, the trade rules
    # vector-by-vector, metrics math, and one integration pass through seams.

    def _frame(rows, start="2024-01-01"):
        """rows = [(open, high, low, close)] -> OHLCV frame with volume."""
        _idx = pd.date_range(start, periods=len(rows), freq="B")
        return pd.DataFrame(
            {"open": [r[0] for r in rows], "high": [r[1] for r in rows],
             "low": [r[2] for r in rows], "close": [r[3] for r in rows],
             "volume": [2_000_000.0] * len(rows)}, index=_idx)

    def _ramp(n, px, drift, band=0.03, vol=2_000_000.0, start="2024-01-01"):
        """Steady ramp: close px + i*drift, high/low = close*(1 +/- band)."""
        _idx = pd.date_range(start, periods=n, freq="B")
        _cl = [px + i * drift for i in range(n)]
        return pd.DataFrame(
            {"open": _cl, "high": [c * (1 + band) for c in _cl],
             "low": [c * (1 - band) for c in _cl], "close": _cl,
             "volume": [vol] * n}, index=_idx)

    _GOOD = _ramp(300, 100.0, 0.30)             # strong trend + wide ADR
    _SPY = _ramp(300, 400.0, 0.005)             # slow benchmark -> RS > 0
    _I0 = 260                                   # first evaluation bar

    # --- build_row: values off the bars, same keys as scanner_query ---------
    _r = build_row(_GOOD, len(_GOOD) - 1, "AAA", 5e9)
    assert set(_r) >= {"ticker", "close", "market_cap", "avg_vol_50d", "sma50",
                       "sma150", "sma200", "adx", "plus_di", "minus_di",
                       "high_52w", "low_52w", "earnings_date"}, _r
    assert _r["close"] == float(_GOOD["close"].iloc[-1])
    assert _r["close"] > _r["sma50"] > _r["sma150"] > _r["sma200"], _r
    assert _r["adx"] > stage1_filter.ADX_MIN, _r
    assert _r["plus_di"] > _r["minus_di"], _r
    assert _r["avg_vol_50d"] == 2_000_000.0 and _r["earnings_date"] is None
    assert _r["high_52w"] == float(_GOOD["high"].iloc[-252:].max())
    assert _r["low_52w"] == float(_GOOD["low"].iloc[-252:].min())
    _short = _ramp(30, 100.0, 0.30)
    _rs = build_row(_short, len(_short) - 1, "BBB", 5e9)
    assert _rs["sma50"] is None and _rs["adx"] is None, _rs
    assert stage1_filter.filter_row(_rs, None) == (False, "bad-avg-vol")

    # --- every Stage-1 gate's EXACT rejection string (hand-built rows) ------
    _row_ok = {"ticker": "AAA", "close": 100.0, "market_cap": 5e9,
               "avg_vol_50d": 2e6, "sma50": 90.0, "sma150": 80.0,
               "sma200": 70.0, "adx": 25.0, "plus_di": 22.0, "minus_di": 15.0,
               "high_52w": 110.0, "low_52w": 60.0, "earnings_date": None}
    _trend = [float(60 + i) for i in range(21)]      # SMA200 rising 20 sessions
    _trend19 = [float(60)] * 20                      # only 20 pts -> fail closed
    for _label, _mut, _needle in (
            ("price", {"close": 14.99}, "price 14.99 < 15"),
            ("vol", {"avg_vol_50d": 999999.0}, "avg-vol 999999 < 1e+06"),
            ("mcap", {"market_cap": 9e8}, "mcap 9e+08 < 1e+09"),
            ("stack", {"sma50": 101.0}, "stack close<=sma50"),
            ("low", {"low_52w": 80.0}, "too-close-to-52w-low"),
            ("high", {"high_52w": 140.0}, "too-far-from-52w-high"),
            ("adx", {"adx": 19.9}, "adx 19.9 < 20"),
            ("di", {"plus_di": 10.0, "minus_di": 12.0}, "+di<=-di")):
        _bad = dict(_row_ok)
        _bad.update(_mut)
        _ok, _why = stage1_filter.filter_row(_bad, _trend)
        assert (not _ok) and _why == _needle, (_label, _ok, _why)
    assert stage1_filter.filter_row(_row_ok, _trend) == (True, "stage1-pass")
    assert stage1_filter.filter_row(_row_ok, _trend19) == (
        False, "sma200-trend-unavailable")

    # --- Stage-2 failure text is built from the verdict's own fields --------
    _v = stage2_precision.stage2_evaluate(
        "AAA", _GOOD.iloc[:_I0 + 1], _SPY.iloc[:_I0 + 1], None, _GOOD.index[_I0])
    assert _v["pass"], _v
    assert stage2_reason(dict(_v, fail_gates=["squeeze"])) == (
        "no squeeze (Bollinger bands outside the Keltner channel)")
    assert stage2_reason(dict(_v, fail_gates=["mansfield"])).startswith(
        "mansfield ")
    assert stage2_reason(dict(_v, fail_gates=["adr"])).startswith("adr ")

    # --- signals(): the ACCEPTED line carries the verdict's OWN numbers -----
    _lg = RationaleLog()
    _sigs = signals("AAA", _GOOD, _SPY, 5e9, warmup=_I0, step=1, log=_lg)
    assert _sigs and _sigs[0]["signal_idx"] == _I0, _sigs[:2]
    _acc = [ln for ln in _lg if "| ACCEPTED:" in ln]
    assert len(_acc) == len(_sigs), (len(_acc), len(_sigs))
    assert f"RS {_v['mansfield_rs']:.1f}" in _acc[0], _acc[0]
    assert f"breakout level {_v['squeeze_high']:.2f}" in _acc[0], _acc[0]
    assert _sigs[0]["level"] == float(_v["squeeze_high"]), _sigs[0]
    assert _sigs[0]["rs"] == float(_v["mansfield_rs"]), _sigs[0]

    # --- signals(): a rejected bar prints the gate's EXACT reason -----------
    _mutant = _ramp(300, 100.0, 0.02, band=0.01)     # nothing useful passes
    _lg2 = RationaleLog()
    assert signals("CCC", _mutant, _SPY, 5e9, warmup=_I0, log=_lg2) == []
    _why_m = stage1_filter.filter_row(
        build_row(_mutant, _I0, "CCC", 5e9),
        service_a.sma200_series(_mutant.iloc[:_I0 + 1]))[1]
    assert _lg2[0].endswith(f"| REJECTED stage1: {_why_m}"), _lg2[0]
    assert _lg2[0].startswith(f"{_mutant.index[_I0]:%Y-%m-%d} CCC | "), _lg2[0]

    # regime gate: SPY below SMA50 -> exact line, zero per-stock evaluation
    _lg3 = RationaleLog()
    assert signals("AAA", _GOOD, _ramp(300, 460.0, -0.05), 5e9, warmup=_I0,
                   log=_lg3) == []
    assert "| REJECTED: market regime gate (spy-below-sma50" in _lg3[0], _lg3[0]
    assert "aborts the whole day here)" in _lg3[0], _lg3[0]
    assert len({ln.split(" ", 1)[1] for ln in _lg3}) == 1, _lg3[:3]
    try:
        signals("AAA", _GOOD, None, 5e9, warmup=_I0)
    except RuntimeError as _exc:
        assert "SPY frame missing" in str(_exc), _exc
    else:
        raise AssertionError("missing SPY swallowed instead of raised")
    _lg4 = RationaleLog()
    assert signals("SHORT", _ramp(50, 100.0, 0.3), _SPY, 5e9, log=_lg4) == []
    assert "only 50 bars" in _lg4[0], _lg4[0]

    # --- replay(): the trade rules, vector by vector ------------------------
    # level 100, ATR14 2 -> stop 97.00, target 107.50 (+2.5R); entry on the
    # session AFTER the signal, filled AT the level.
    _idx = pd.date_range("2024-06-03", periods=5, freq="B")
    _SIG = {"ticker": "T", "signal_idx": 0, "signal_date": _idx[0],
            "level": 100.0, "atr14": 2.0, "rs": 10.0, "adr_pct": 4.0}
    _entry_bar = (99.0, 101.0, 98.0, 100.0)

    def _bars(*tail, head=(99.0, 100.5, 98.5, 100.0)):
        """Signal bar + entry bar + tail -> a frame of len(tail) + 2 bars."""
        return _frame([head, _entry_bar] + list(tail), start="2024-06-03")

    _lg5 = RationaleLog()
    _t = replay(_bars((101.0, 108.0, 100.0, 107.0)), [_SIG], 0, _lg5)
    assert len(_t) == 1 and not _t[0]["open"], _t
    assert (_t[0]["entry"], _t[0]["stop"], _t[0]["target"]) == (100.0, 97.0,
                                                               107.5), _t[0]
    assert _t[0]["r"] == 2.5 and _t[0]["exit"] == 107.5, _t[0]
    assert _t[0]["exit_reason"] == "target" and _t[0]["sessions_held"] == 1
    assert _t[0]["entry_date"] == _idx[1], _t[0]      # signal + 1 session
    assert "| TRADE OPEN: entry 100.00 stop 97.00 target 107.50" in _lg5[0], _lg5
    assert "TRADE EXIT (target): +2.50R at 107.50" in _lg5[1], _lg5[1]

    _t = replay(_bars((100.0, 101.0, 96.0, 97.0)), [_SIG], 0, RationaleLog())
    assert _t[0]["r"] == -1.0 and _t[0]["exit_reason"] == "stop", _t[0]
    assert _t[0]["exit"] == 97.0 and _t[0]["sessions_held"] == 1, _t[0]

    _lg6 = RationaleLog()                 # both edges in one bar -> stop first
    _t = replay(_bars((100.0, 108.0, 96.0, 100.0)), [_SIG], 0, _lg6)
    assert _t[0]["r"] == -1.0, _t[0]
    assert "ambiguous" in str(_t[0]["exit_reason"]), _t[0]
    assert "ambiguous" in _lg6[-1], _lg6[-1]

    _lg7 = RationaleLog()                 # gap open above the level -> skipped
    _gap = _frame([(99.0, 100.5, 98.5, 100.0), (101.0, 102.0, 100.5, 101.5),
                   (102.0, 103.0, 101.0, 102.5)], start="2024-06-03")
    assert replay(_gap, [_SIG], 0, _lg7) == []
    assert "gap open 101.00 above level 100.00" in _lg7[0], _lg7[0]
    assert "Task 22.2 gap rule" in _lg7[0], _lg7[0]

    _lg8 = RationaleLog()                 # no trade-through -> signal expires
    _flat = _frame([(99.0, 100.5, 98.5, 100.0), (99.0, 99.5, 98.0, 99.0),
                    (99.0, 99.5, 98.0, 99.0)], start="2024-06-03")
    assert replay(_flat, [_SIG], 0, _lg8) == []
    assert "no breakout" in _lg8[0] and "next session high 99.50 <= level " \
        "100.00" in _lg8[0], _lg8[0]
    assert "signal expired" in _lg8[0], _lg8[0]

    _lg9 = RationaleLog()                 # signal on the last bar
    assert replay(_flat, [dict(_SIG, signal_idx=2)], 0, _lg9) == []
    assert "no session left to trigger (end of data)" in _lg9[0], _lg9[0]

    _lg10 = RationaleLog()                # unusable ATR -> refuse to size
    assert replay(_bars((101.0, 108.0, 100.0, 107.0)),
                  [dict(_SIG, atr14=None)], 0, _lg10) == []
    assert "unusable ATR14" in _lg10[0], _lg10[0]

    # time exit: entry at bar1, bars 1-4 all inside -> exit on the 3rd bar held
    _inside = _bars((100.0, 101.0, 98.5, 100.0), (100.0, 101.0, 98.5, 100.0),
                    (100.0, 101.0, 98.5, 102.0))
    _t = replay(_inside, [_SIG], 3, RationaleLog())
    assert _t[0]["exit_reason"] == "time exit (3 sessions)", _t[0]
    assert _t[0]["sessions_held"] == 3 and _t[0]["exit"] == 102.0, _t[0]
    assert abs(_t[0]["r"] - (102.0 - 100.0) / 3.0) < 1e-12, _t[0]

    # hold-to-end (max_hold=0), never stopped -> OPEN, marked, not scored
    _t = replay(_inside, [_SIG], 0, RationaleLog())
    assert _t[0]["open"] and _t[0]["exit_reason"] == "open at end of data"
    assert _t[0]["exit"] == 102.0 and abs(_t[0]["r"] - 2.0 / 3.0) < 1e-12, _t[0]

    # no pyramiding: a second signal while the first is open is suppressed
    _lg11 = RationaleLog()
    _t = replay(_bars((101.0, 108.0, 100.0, 107.0)), [_SIG, dict(
        _SIG, signal_idx=1, signal_date=_idx[1])], 0, _lg11)
    assert len(_t) == 1, _t
    assert any("position already open (no pyramiding" in ln for ln in _lg11), \
        _lg11

    # --- metrics(): equity compounding, drawdown, distribution, win rate ----
    _m = metrics([{"open": False, "exit_date": _idx[1], "r": 2.5},
                  {"open": False, "exit_date": _idx[2], "r": -1.0},
                  {"open": True, "exit_date": _idx[3], "r": 1.0}],
                 100000.0, 0.01, start_date=_idx[0])
    assert (_m["closed"], _m["open"]) == (2, 1), _m
    assert (_m["wins"], _m["losses"], _m["scratches"]) == (1, 1, 0), _m
    assert abs(_m["win_rate"] - 0.5) < 1e-12, _m
    assert abs(_m["total_r"] - 1.5) < 1e-12 and abs(_m["avg_r"] - 0.75) < 1e-12
    assert abs(_m["final_equity"] - 100000.0 * 1.025 * 0.99) < 1e-6, _m
    assert abs(_m["max_drawdown_pct"] - 1.0) < 1e-9, _m
    assert _m["distribution"] == {"<=-1": 1, "-1..0": 0, "0..1": 0, "1..2": 0,
                                  "2..2.5": 0, ">=2.5": 1}, _m
    assert len(_m["equity_curve"]) == 3, _m["equity_curve"]   # start + 2 closes
    assert _m["equity_curve"][0] == {"date": "2024-06-03", "equity": 100000.0}
    _none = metrics([], 100000.0, 0.01)
    assert _none["win_rate"] is None and _none["final_equity"] == 100000.0
    assert _none["max_drawdown_pct"] == 0.0 and _none["total_r"] == 0.0

    # --- _reject_hist(): both line shapes, duplicates counted ----------------
    _h = _reject_hist(["x | REJECTED stage1: adx 19.9 < 20",
                       "y | REJECTED: market regime gate (spy-below-sma50)",
                       "z | REJECTED stage1: adx 19.9 < 20",
                       "w | TRADE OPEN: entry 100.00",
                       "v | ACCEPTED: RS 5.0"])
    assert _h == {"stage1: adx # < #": 2,
                  "market regime gate (spy-below-sma50)": 1}, _h
    # numeric VALUES collapse to '#', identifiers keep their digits
    assert _norm_reason("stage1: price 13.1135 < 15") == "stage1: price # < #"
    assert _norm_reason("stack close<=sma50") == "stack close<=sma50"
    assert _norm_reason("ATR14 0.0") == "ATR14 #"

    # --- integration: run_backtest over injected universe + fetch seams -----
    _uni = {"rows": [{"ticker": "AAA", "close": 190.0, "market_cap": 5e9},
                     {"ticker": "BBB", "close": 130.0, "market_cap": 5e9}]}
    _log_bt = RationaleLog()
    _rep = run_backtest(
        universe=_uni,
        fetch=lambda tks: {"frames": {"AAA": _GOOD, "BBB": _ramp(300, 100.0,
                                                                 0.001)},
                           "dropped": {}, "spy": _SPY},
        warmup=_I0, step=1, max_hold=20, capital=100000.0, risk_pct=0.01,
        log=_log_bt)
    assert _rep["tickers"] == ["AAA", "BBB"] and _rep["requested"] == 2, _rep
    assert _rep["signals"] >= 1 and _rep["closed"] >= 1, _rep
    assert _rep["rationale"] and _rep["reject_hist"], _rep
    assert _rep["window"]["start"].endswith("2024-01-01"), _rep["window"]
    assert _rep["equity_curve"][0]["equity"] == 100000.0, _rep["equity_curve"][0]
    assert len(_rep["equity_curve"]) == _rep["closed"] + 1, _rep
    assert _rep["rationale"] == list(_log_bt) and not _log_bt.echo
    json.dumps(_rep, default=str)                 # JSON-report safe
    _txt = format_report(_rep, include_rationale=True)
    for _needle in ("BACKTEST", "universe 2 -> kept 2 tickers", "signals ",
                    "win rate", "avg R", "max drawdown", "R distribution",
                    "equity curve", "rejections", "rationale log",
                    "not financial advice"):
        assert _needle in _txt, (_needle, _txt[:400])
    assert "rationale log" not in format_report(_rep)   # opt-in only

    # hand-audit proxy: re-derive EVERY stage-1 rejection from the bars and
    # assert the printed reason is verbatim what the gate returns today.
    _frames = {"AAA": _GOOD, "BBB": _ramp(300, 100.0, 0.001)}
    _audited = 0
    for _ln in _rep["rationale"]:
        _day, _rest = _ln.split(" ", 1)
        _tk, _kind = _rest.split(" | ", 1)
        if not _kind.startswith("REJECTED stage1: "):
            continue
        _fx = _frames[_tk]
        _ii = int(_fx.index.get_loc(pd.Timestamp(_day)))
        _why_again = stage1_filter.filter_row(
            build_row(_fx, _ii, _tk, 5e9),
            service_a.sma200_series(_fx.iloc[:_ii + 1]))[1]
        assert _kind == f"REJECTED stage1: {_why_again}", _ln
        _audited += 1
    assert _audited >= 10, _audited            # >= 10 decisions, line by line

    # every ACCEPTED line's level/RS matches a fresh Stage-2 verdict
    for _ln in [ln for ln in _rep["rationale"] if "| ACCEPTED:" in ln][:3]:
        _day, _rest = _ln.split(" ", 1)
        _tk, _kind = _rest.split(" | ", 1)
        _fx = _frames[_tk]
        _ii = int(_fx.index.get_loc(pd.Timestamp(_day)))
        _pos = int(_SPY.index.searchsorted(_fx.index[_ii], side="right"))
        _vv = stage2_precision.stage2_evaluate(
            _tk, _fx.iloc[:_ii + 1], _SPY.iloc[:_pos], None, _fx.index[_ii])
        assert _vv["pass"], (_ln, _vv)
        assert f"RS {_vv['mansfield_rs']:.1f}" in _ln, _ln
        assert f"ATR14 {_vv['atr14']:.2f}" in _ln, _ln
    _trade0 = _rep["trades_detail"][0]
    _acc0 = next(ln for ln in _rep["rationale"] if "| ACCEPTED:" in ln)
    assert f"breakout level {_trade0['entry']:.2f}" in _acc0, (_trade0, _acc0)
    assert _trade0["signal_date"] == pd.Timestamp(_acc0.split(" ", 1)[0]), _acc0

    # open trades are reported but never scored; spy is load-bearing
    _rep_open = run_backtest(
        universe=_uni, fetch=lambda tks: {"frames": {"AAA": _GOOD},
                                          "dropped": {}, "spy": _SPY},
        warmup=_I0, max_hold=0, log=RationaleLog())
    assert _rep_open["closed"] == 0 and _rep_open["open"] >= 1, _rep_open
    assert _rep_open["win_rate"] is None, _rep_open
    try:
        run_backtest(universe=_uni,
                     fetch=lambda tks: {"frames": {}, "dropped": {}, "spy": None},
                     log=RationaleLog())
    except RuntimeError as _exc:
        assert "SPY frame missing" in str(_exc), _exc
    else:
        raise AssertionError("run_backtest ran without a benchmark")

    # empty funnel: no tickers -> still a valid, printable report
    _rep0 = run_backtest(
        universe={"rows": [{"ticker": "X", "market_cap": 5e9}]},
        fetch=lambda tks: {"frames": {}, "dropped": {"X": "only 100 bars "
                                                     "(< 260) — IPO"},
                           "spy": _SPY}, log=RationaleLog())
    assert _rep0["closed"] == 0 and _rep0["tickers"] == [], _rep0
    assert "no closed trades" in format_report(_rep0)
    assert "1 dropped" in format_report(_rep0)

    # ---------------------------------------------------------------- windows
    # Year windows: fetch ONCE, slice per year; every rejection is structured.
    def _d(i):
        return _GOOD.index[i].strftime("%Y-%m-%d")

    _pw = parse_windows(year="2019")
    assert _pw == [{"label": "2019", "start": "2019-01-01",
                    "end": "2019-12-31"}], _pw
    assert [w["label"] for w in parse_windows(years="2015, 2016")] == ["2015",
                                                                     "2016"]
    assert parse_windows(date_from="2019-01-01",
                         date_to="2019-06-30")[0]["end"] == "2019-06-30"
    assert parse_windows() == [] and parse_windows(year="") == []
    try:
        parse_windows(year="2019", date_from="2019-01-01")
    except ValueError as _exc:
        assert "not both" in str(_exc), _exc
    else:
        raise AssertionError("--year and --from accepted together")

    # inclusive bounds, and a window with no bars -> honest (None, None)
    assert _window_index(_GOOD, _d(5), _d(9)) == (5, 9)
    assert _window_index(_GOOD, _d(0), _d(-1)) == (0, len(_GOOD) - 1)
    assert _window_index(_GOOD, "1999-01-01", "1999-12-31") == (None, None)

    # the MCP-downgrade guard: a 1y frame may never pass for a 20y span
    verify_span(_SPY, "1y")
    try:
        verify_span(_SPY, "20y")
    except RuntimeError as _exc:
        assert "downgrading unknown periods to 1y" in str(_exc), _exc
        assert "history_service.py" in str(_exc), _exc
    else:
        raise AssertionError("a 20y span was accepted from a 1y frame")

    _uni1 = {"rows": [{"ticker": "AAA", "market_cap": 5e9}]}
    _calls: list = []

    def _fetch1(tks):
        _calls.append(list(tks))
        return {"frames": {"AAA": _GOOD}, "dropped": {}, "spy": _SPY}

    # whole-frame window == the unwindowed answer, and the fetch happens once
    _rep_nw = run_backtest(universe=_uni1, fetch=_fetch1, warmup=_I0,
                           log=RationaleLog())
    _rep_w = run_backtest(universe=_uni1, fetch=_fetch1, warmup=_I0,
                          window={"label": "all", "start": _d(0),
                                  "end": _d(-1)}, log=RationaleLog())
    assert _rep_w["closed"] + _rep_w["open"] >= 1, _rep_w
    assert (_rep_w["closed"], _rep_w["open"], _rep_w["signals"],
            _rep_w["total_r"]) == \
        (_rep_nw["closed"], _rep_nw["open"], _rep_nw["signals"],
         _rep_nw["total_r"]), \
        ("a whole-frame window must equal the unwindowed run",
         _rep_w["closed"], _rep_nw["closed"])
    # structured trade-level rejections are grouped and attached per ticker
    assert _rep_w["trades_rejected_hist"], _rep_w["trades_rejected_hist"]
    _pt_a = _rep_w["per_ticker"]["AAA"]
    assert _pt_a["trade_rejections"], _pt_a
    assert _pt_a["trades"] == len(_rep_w["trades_detail"]), _pt_a
    assert _pt_a["why_no_trade"] is None, _pt_a
    assert _rep_w["window"]["label"] == "all"
    assert _rep_w["window"]["requested_start"] == _d(0), _rep_w["window"]
    assert _calls == [["AAA"], ["AAA"]], _calls

    # window cut AT the signal bar: the entry session falls outside it, so the
    # signal is now a structured trade-level rejection instead of a fill
    _rep_edge = run_backtest(universe=_uni1, fetch=_fetch1, warmup=_I0,
                             window={"label": "to-signal", "start": _d(0),
                                     "end": _d(_I0)}, log=RationaleLog())
    assert _rep_edge["signals"] >= 1 and _rep_edge["closed"] == 0, _rep_edge
    assert _rep_edge["trades_rejected"], _rep_edge
    assert all(r["reason"].startswith("signal on the last bar")
               for r in _rep_edge["trades_rejected"]), \
        _rep_edge["trades_rejected"]
    assert _rep_edge["trades_rejected_hist"], _rep_edge
    _edge0 = _rep_edge["trades_rejected"][0]
    assert _edge0["ticker"] == "AAA" and _edge0["signal_date"] == _d(_I0)
    _acc_edge = next(ln for ln in _rep_edge["rationale"]
                     if "| ACCEPTED:" in ln)
    assert f"breakout level {_edge0['level']:.2f}" in _acc_edge, \
        (_edge0, _acc_edge)
    assert _edge0["detail"] == "the trigger needs the NEXT session to trade " \
        "through", _edge0

    # a window that lies entirely INSIDE the warmup is skipped, honestly
    _rep_early = run_backtest(universe=_uni1, fetch=_fetch1, warmup=_I0,
                              window={"label": "early", "start": _d(0),
                                      "end": _d(50)}, log=RationaleLog())
    _why_win = _rep_early["window"]["skipped"]["AAA"]
    assert "warmup" in _why_win and "--span" in _why_win, _why_win
    assert _rep_early["signals"] == 0 and _rep_early["per_ticker"] == {}

    # a window that merely OPENS before the warmup is capped at the warmup and
    # still trades the rest of the window (never evaluates blind bars)
    _rep_cap = run_backtest(universe=_uni1, fetch=_fetch1, warmup=_I0,
                            window={"label": "capped", "start": _d(0),
                                    "end": _d(-1)}, log=RationaleLog())
    assert (_rep_cap["open"], _rep_cap["closed"]) == (_rep_nw["open"],
                                                     _rep_nw["closed"]), \
        _rep_cap["closed"]
    assert "skipped" not in _rep_cap["window"] or not _rep_cap["window"][
        "skipped"], _rep_cap["window"]

    # gate rejections are counted per ticker, so "why no trade" is answerable
    _rep_m = run_backtest(
        universe={"rows": [{"ticker": "CCC", "market_cap": 5e9}]},
        fetch=lambda tks: {"frames": {"CCC": _mutant}, "dropped": {},
                           "spy": _SPY}, warmup=_I0, log=RationaleLog())
    _ccc = _rep_m["per_ticker"]["CCC"]
    assert _ccc["trades"] == 0 and _ccc["signals"] == 0, _ccc
    assert _ccc["why_no_trade"].startswith("no signal: "), _ccc
    assert _ccc["gate_rejections"], _ccc

    # multi-year: ONE fetch for N windows, per-window reports + table
    _calls.clear()
    _reps = run_windows([{"label": "w-early", "start": _d(0), "end": _d(280)},
                         {"label": "w-late", "start": _d(281), "end": _d(-1)}],
                        universe=_uni1, fetch=_fetch1, warmup=_I0, span="1y")
    assert len(_calls) == 1, _calls
    assert [r["window"]["label"] for r in _reps] == ["w-early", "w-late"]
    assert _reps[0]["rationale"] and _reps[1]["rationale"], (
        len(_reps[0]["rationale"]), len(_reps[1]["rationale"]))
    assert _reps[0]["closed"] + _reps[0]["open"] == \
        len(_reps[0]["trades_detail"]), _reps[0]
    _tbl = format_windows_table(_reps)
    for _needle in ("YEAR-BY-YEAR COMPARISON", "w-early", "w-late",
                    "one fetch, one pass per year", "not financial advice"):
        assert _needle in _tbl, (_needle, _tbl)
    assert run_windows([], universe=_uni1, fetch=_fetch1) == []

    # the report itself lists taken trades, rejected signals and the funnel
    _txt_w = format_report(_rep_w)
    for _needle in ("TRADES TAKEN", "SIGNALS REJECTED BEFORE ENTRY",
                    "PER-TICKER FUNNEL", "gate rejections before entry",
                    "entry context", "exit reason"):
        assert _needle in _txt_w, (_needle, _txt_w[:400])
    assert "none - every accepted signal filled" not in _txt_w
    assert "..." not in _txt_w or "more (see the JSON report)" in _txt_w
    _txt_e = format_report(_rep_edge)
    assert "SIGNALS REJECTED BEFORE ENTRY" in _txt_e, _txt_e[:400]

    # ------------------------------------------------- tuner knobs (env-only)
    # The coil gate and the multi-session trigger are BACKTEST-ONLY knobs; the
    # runs above prove they are inert when unset. Rebinding the module globals
    # is exactly what the env vars do at import time.
    _f_kn = _frame([(99, 101, 98, 100), (100, 101.5, 99, 100.5),
                    (101, 103, 100, 102.5)])
    _sig_kn = {"ticker": "AAA", "signal_idx": 0,
               "signal_date": _f_kn.index[0], "level": 102.0, "atr14": 1.0,
               "rs": 10.0, "adr_pct": 4.0}
    _rej1 = []
    assert replay(_f_kn, [dict(_sig_kn)], max_hold=0, log=RationaleLog(),
                  rejects=_rej1) == []
    assert _rej1[0]["reason"] == "no breakout (signal expired)", _rej1
    _trig_default = TRIGGER_SESSIONS
    _cap_default = MAX_COIL_WIDTH_PCT
    try:
        TRIGGER_SESSIONS = 2            # stay armed one extra session
        _rej2 = []
        _tr2 = replay(_f_kn, [dict(_sig_kn)], max_hold=0,
                      log=RationaleLog(), rejects=_rej2)
        assert len(_tr2) == 1 and not _rej2, (_tr2, _rej2)
        assert _tr2[0]["entry"] == 102.0 and _tr2[0]["r"] is not None, _tr2
        assert _tr2[0]["entry_date"] == _f_kn.index[2], _tr2  # 2nd armed bar
        # a coil wider than the cap never becomes a signal at all
        MAX_COIL_WIDTH_PCT = 1.0
        _cnt_kn = {}
        assert signals("AAA", _GOOD, _SPY, 5e9, _I0, 1, RationaleLog(),
                       reject_counts=_cnt_kn) == []
        assert any(k.startswith("stage2: coil too wide") for k in _cnt_kn), \
            _cnt_kn
    finally:
        TRIGGER_SESSIONS = _trig_default
        MAX_COIL_WIDTH_PCT = _cap_default

    print("backtest.py self-test: ALL CHECKS PASSED")
