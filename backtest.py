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
  format_report(report, include_rationale=False) -> str

Self-check (offline, zero network):  venv python backtest.py
Real run (scanner + MCP history):    venv python backtest.py --live --limit 20
"""
from __future__ import annotations

import json
import logging
import os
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
STOP_ATR = 1.5                  # stop = entry - 1.5*ATR14   (Task 22.3)
TARGET_R = 2.5                  # target = entry + 2.5R      (Task 22.3)
SMA200_WINDOW = 200             # stack + slope series (service_a owns the span)
LOOKBACK_252 = 252              # 52-week window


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
            step: int | None = None, log=None) -> list:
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
            say(f"{day:%Y-%m-%d} {ticker} | REJECTED: market regime gate "
                f"({why} â€” the live funnel aborts the whole day here)")
            continue
        row = build_row(frame, i, ticker, market_cap)
        series = service_a.sma200_series(frame.iloc[:i + 1])
        ok, why = stage1_filter.filter_row(row, series)
        if not ok:
            say(f"{day:%Y-%m-%d} {ticker} | REJECTED stage1: {why}")
            continue
        stock = frame.iloc[:i + 1]
        verdict = stage2_precision.stage2_evaluate(
            ticker, stock, spy.iloc[:pos], None, day)
        if not verdict["pass"]:
            say(f"{day:%Y-%m-%d} {ticker} | REJECTED stage2: "
                f"{stage2_reason(verdict)}")
            continue
        level = float(verdict["squeeze_high"])
        say(f"{day:%Y-%m-%d} {ticker} | ACCEPTED: RS "
            f"{verdict['mansfield_rs']:.1f}, ADR {verdict['adr_pct']:.2f}%, "
            f"squeeze on (BB {verdict['squeeze_low']:.2f}-{level:.2f}), "
            f"breakout level {level:.2f}, ATR14 {verdict['atr14']:.2f}")
        out.append({
            "ticker": ticker, "signal_idx": i, "signal_date": day,
            "level": level, "atr14": float(verdict["atr14"]),
            "rs": float(verdict["mansfield_rs"]),
            "adr_pct": float(verdict["adr_pct"]),
        })
    return out


def replay(frame: pd.DataFrame, sigs: list, max_hold: int | None = None,
           log=None) -> list:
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
            say(f"{sig['signal_date']:%Y-%m-%d} {t} | REJECTED: position "
                f"already open (no pyramiding â€” Task 22.2)")
            continue
        j = sig["signal_idx"] + 1
        if j >= len(frame):
            say(f"{sig['signal_date']:%Y-%m-%d} {t} | REJECTED: signal on the "
                f"last bar â€” no session left to trigger (end of data)")
            continue
        bar = frame.iloc[j]
        level = sig["level"]
        if float(bar["open"]) > level:
            say(f"{sig['signal_date']:%Y-%m-%d} {t} | REJECTED: gap open "
                f"{float(bar['open']):.2f} above level {level:.2f} â€” skipped "
                f"(Task 22.2 gap rule)")
            continue
        if float(bar["high"]) <= level:
            say(f"{sig['signal_date']:%Y-%m-%d} {t} | REJECTED: no breakout â€” "
                f"next session high {float(bar['high']):.2f} <= level "
                f"{level:.2f}; signal expired")
            continue
        atr = sig.get("atr14")
        entry = level
        stop = round(entry - STOP_ATR * atr, 2) if atr else None
        if not stop or stop <= 0 or stop >= entry:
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
            reason = parts[1].lstrip(": ").strip()
            hist[reason] = hist.get(reason, 0) + 1
    return dict(sorted(hist.items(), key=lambda kv: -kv[1]))


def run_backtest(universe=None, fetch=None, tickers=None, limit=None,
                 warmup=None, step=None, capital=None, risk_pct=None,
                 max_hold=None, log=None) -> dict:
    """Full strategy pass over the 2y frames -> report dict.

    Data path = Service A's (scanner universe -> history_service.fetch_batch
    on the MCP boundary) â€” same frames, same gates, no second data source.
    ``universe``/``fetch`` are injectable so the self-check runs offline with
    zero network; ``log`` collects the rationale lines.
    """
    log = log if log is not None else RationaleLog()
    fetch = fetch or fetch_batch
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
    frames, dropped = dict(data.get("frames") or {}), dict(
        data.get("dropped") or {})
    spy = data.get("spy")
    if spy is None:
        raise RuntimeError("SPY frame missing â€” the regime gate and Mansfield "
                           "RS need a benchmark; aborting instead of scoring "
                           "blind")
    mcap = {r["ticker"]: r.get("market_cap") for r in rows}
    sigs, trades = [], []
    for t in sorted(frames):
        if t == "SPY":
            continue
        found = signals(t, frames[t], spy, mcap.get(t), warmup, step, log)
        sigs.extend(found)
        trades.extend(replay(frames[t], found, max_hold, log))
    bars = [f.index for f in frames.values() if len(f)]
    stats = metrics(trades, capital, risk_pct,
                    start_date=min((ix[0] for ix in bars), default=None))
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tickers": sorted(t for t in frames if t != "SPY"),
        "requested": len(rows), "dropped": dropped,
        "window": {
            "start": _iso(min((ix[0] for ix in bars), default=None)),
            "end": _iso(max((ix[-1] for ix in bars), default=None)),
            "warmup": WARMUP if warmup is None else warmup,
            "step": STEP if step is None else step,
            "max_hold_days": MAX_HOLD if max_hold is None else max_hold,
        },
        "signals": len(sigs),
        "reject_hist": _reject_hist(log),
        "trades_detail": trades,
        "rationale": list(log),
        **stats,
    }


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
    hist = report.get("reject_hist") or {}
    lines.append("-" * 78)
    lines.append(f"rejections ({sum(hist.values())} decisions, "
                 f"{len(hist)} distinct reasons)")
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
        _rep = run_backtest(
            tickers=_tk.split(",") if _tk else None,
            limit=_arg(_argv, "--limit", int, LIMIT),
            warmup=_arg(_argv, "--warmup", int, WARMUP),
            step=_arg(_argv, "--step", int, STEP),
            capital=_arg(_argv, "--capital", float, CAPITAL),
            risk_pct=_arg(_argv, "--risk", float, RISK_PCT),
            max_hold=_arg(_argv, "--max-hold", int, MAX_HOLD),
            log=RationaleLog(echo="--verbose" in _argv))
        print(format_report(_rep, include_rationale="--quiet" not in _argv))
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
    assert _h == {"stage1: adx 19.9 < 20": 2,
                  "market regime gate (spy-below-sma50)": 1}, _h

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

    print("backtest.py self-test: ALL CHECKS PASSED")
