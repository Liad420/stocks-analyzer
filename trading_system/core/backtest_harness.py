"""
Thin backtest harness - a replay ADAPTER, not a second strategy (Phase 24).
No rule lives here (they are strategy_core, pure) and no fill logic either
(that is contracts.SimulatedBroker); every gate this file calls is production:
stage1_filter.spy_regime_ok / filter_row, stage2_precision.stage2_evaluate,
strategy_core's market_stream / scanner_row_from_bars / cross_sectional_rank /
plan_order, and contracts for the fills, sizing, costs, caps and metrics
(CAGR, Max DD, Sharpe, Profit Factor, sector exposure).

    venv python backtest_harness.py                  # offline self-check
    venv python backtest_harness.py --live           # screener + MCP bars
    venv python backtest_harness.py --live --years 2023,2024 --json r.json
    venv python backtest_harness.py --live --bench SPY,QQQ,IWM,^GSPC

WINDOWS: `--year 2023`, `--years 2023,2024`, `--from/--to YYYY-MM-DD` (or none
= the whole span). One fetch, one pass per window; the frames are NEVER trimmed,
so a window bounds only WHEN a signal may be armed - warmup history and the
SPY regime stay intact. Multi-window runs write {"windows": [...]}, which is
exactly what dashboard.py already renders as one tab per year.

BENCHMARKS: `--bench` takes ANY history symbol (SPY/QQQ/IWM, indices like
^GSPC/^IXIC/^RUT, GLD, BTC-USD ...) and stores raw closes in the report; the
comparison chart rebases them to % change from each window's first session.

The report carries the dashboard's contract on purpose (`window`, `trades_detail`,
`trades_rejected`, `per_ticker`, `reject_hist`, `universe{mode}`, `biases`,
`rationale`, `costs`) so the CLI this file accepts is a drop-in for the one
dashboard.py already builds - one engine, one report shape.
"""
from __future__ import annotations

# --- Phase 32 move: this harness still consumes the ROOT production modules
# (stage1_filter, stage2_precision, service_a, history_service, strategy_core).
# Standalone runs (python backtest_harness.py, dashboard.py's subprocess) start
# at the repo root - make it importable before the imports below pull them in.
import sys as _sys
from pathlib import Path as _Path

_ROOT = str(_Path(__file__).resolve().parents[2])
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)


import os
import re
import sys
from dataclasses import asdict, replace

import pandas as pd
from dotenv import load_dotenv

load_dotenv()

import logging
logging.getLogger("stage2_precision").setLevel(logging.ERROR)  # no earnings_date
# on the live feed (Task 19.3): its warn-per-eval is a documented no-op here.
import stage1_filter                    # production gates, imported not copied
import stage2_precision
from trading_system.core.execution import (SimulatedBroker, format_report, report_from_book,
                       write_report)
from history_service import MIN_BARS
from service_a import sma200_series     # the 21-point SMA200 slope series
from strategy_core import (Policy, SignalEvent, coil_width_pct,
                           market_stream, plan_order)
from trading_system.filters.universe_scanner import (
    cross_sectional_rank, pocket_baseline, scanner_row_from_bars)

STEP = int(os.environ.get("BACKTEST_STEP", "1"))
SPAN = os.environ.get("BACKTEST_SPAN", "2y")
BENCH_DEFAULT = os.environ.get("BACKTEST_BENCH", "SPY,QQQ,IWM")
BENCH_LOOKBACK_DAYS = 40        # bars kept before a window start: rebasing needs
# a base close, and 40 calendar days covers a holiday-heavy stretch.

# ---------------------------------------------------------------------- CLI --
def _flag(args, name, default=None):
    """`--flag value` out of a plain argv list; a bare flag -> True."""
    args = list(args or ())
    if name not in args:
        return default
    i = args.index(name)
    if i + 1 >= len(args) or str(args[i + 1]).startswith("--"):
        return True
    return args[i + 1]


_OVERRIDES = (("capital", "--capital", float),
              ("risk_pct", "--risk", float),
              ("max_hold", "--max-hold", int),
              ("stop_atr", "--stop-atr", float),
              ("target_r", "--target-r", float),
              ("trigger_sessions", "--trigger-sessions", int),
              ("max_coil_pct", "--max-coil-pct", float),
              ("watchlist_cap", "--watchlist-cap", int),
              ("commission_pct", "--commission", float),
              ("slippage_pct", "--slippage", float),
              ("trail_atr", "--trail-atr", float),
              ("trail_activate_r", "--trail-activate-r", float),
              ("breakeven_at_r", "--breakeven-at-r", float),
              ("cost_model", "--cost-model", str),
              ("max_positions", "--max-positions", int),
              ("sector_max_positions", "--sector-max", int),
              ("entry_family", "--entry-family", str))


def policy_for(cfg=None) -> Policy:
    """Policy.from_env() + this run's CLI flags. The flag wins over the env.

    One tuning surface (strategy_core.Policy): the dashboard sends both, so the
    precedence has to be stated exactly once, here.
    """
    policy, over = Policy.from_env(), {}
    for field, flag, cast in _OVERRIDES:
        value = _flag(cfg, flag)
        if value not in (None, True):
            over[field] = cast(value)
    return replace(policy, **over) if over else policy


def apply_gate_overrides(cfg=None) -> list:
    """CLI -> the PRODUCTION gate modules' own constants (Task 27.5).

    The ADR floor lives in ``stage2_precision`` as a module constant read from
    STAGE2_* at import. A replay that wants a different floor must move that
    SAME constant — re-implementing the gate inside the adapter is precisely how
    two engines drift apart. The notes are returned so the caller can put them
    in the report's ``biases``: an override is never silent about itself.
    """
    notes = []
    adr = _flag(cfg, "--adr-min")
    if adr not in (None, True):
        was = stage2_precision.ADR_MIN
        stage2_precision.ADR_MIN = float(adr)
        notes.append(f"gate override: ADR_MIN {was:g}% -> {float(adr):g}% "
                     f"(stage2_precision.ADR_MIN, via --adr-min)")
    return notes


def _cost_text(policy) -> str:
    """One line naming the cost model in force (Task 27.1)."""
    name = str(getattr(policy, "cost_model", "") or "").strip().lower()
    if name in ("flat", "flat-pct", "pct"):
        return f"{policy.commission_pct:.4%}/side flat commission"
    return ("IBKR Pro Tiered per-share: $0.0060/share, $0.35 order floor, 1% of "
            "value cap (contracts.IBKRTieredCostModel)")


def windows_for(cfg=None) -> list:
    """CLI -> [(label, start|None, end|None)]; no year flags = one window."""
    years = str(_flag(cfg, "--years") or "")
    single = str(_flag(cfg, "--year") or "")
    start = str(_flag(cfg, "--from") or "")
    end = str(_flag(cfg, "--to") or "")
    picked = [y.strip() for y in years.split(",") if y.strip()]
    if single.strip() and not picked:
        picked = [single.strip()]
    if picked:
        return [(str(y), f"{int(y)}-01-01", f"{int(y)}-12-31") for y in picked]
    if start.strip() or end.strip():
        return [(f"{start.strip() or 'start'}..{end.strip() or 'end'}",
                 start.strip() or None, end.strip() or None)]
    return [("all", None, None)]


def _day(value):
    """'2023-01-01' -> Timestamp; None/'' -> None (an open-ended bound)."""
    if value in (None, "", True):
        return None
    return pd.Timestamp(str(value)[:10])

def load(tickers, span=None, fetch=None):
    """The live data boundary, unchanged: history_service / bar_cache frames."""
    if fetch is None:
        fetch = _loader(None, span)
    data = fetch(list(tickers)) or {}
    frames, spy = dict(data.get("frames") or {}), data.get("spy")
    if spy is None:                     # fail loudly: no benchmark, no scoring
        raise RuntimeError("SPY frame missing - the SPY gate needs a benchmark")
    frames.pop("SPY", None)
    return frames, spy, dict(data.get("dropped") or {})

def _loader(cfg=None, span=None):
    """The ONE place a run picks its data path (and the only cache switch):
    default = bar_cache (cache-first), --refresh-cache = refetch into the cache,
    --no-cache = straight to history_service.fetch_batch, nothing cached."""
    span = span or SPAN
    if _flag(cfg, "--no-cache"):
        import history_service
        return lambda tks: history_service.fetch_batch(list(tks), span)
    import bar_cache
    refresh = bool(_flag(cfg, "--refresh-cache"))
    return lambda tks: bar_cache.fetch_cached(list(tks), span, refresh=refresh)

def load_benchmarks(symbols, span=None, fetch=None):
    """Comparison symbols -> ({symbol: frame}, {symbol: why it is missing}).

    Never fatal, never silent: ANY symbol the history feed knows works (ETFs
    SPY/QQQ/IWM, indices ^GSPC/^IXIC/^RUT, GLD, BTC-USD ...) and one it cannot
    answer is reported by name, so a chart never quietly loses a line.
    """
    syms = [str(s).strip().upper() for s in (symbols or []) if str(s).strip()]
    if not syms:
        return {}, {}
    fetch = fetch or _loader(None, span)
    try:
        data = fetch(syms) or {}
    except Exception as exc:            # the replay itself must still finish
        why = f"{type(exc).__name__}: {exc}"
        return {}, {sym: why for sym in syms}
    frames = dict(data.get("frames") or {})
    if data.get("spy") is not None:     # SPY comes back in its own slot
        frames.setdefault("SPY", data["spy"])
    dropped = dict(data.get("dropped") or {})
    out, errors = {}, {}
    for sym in syms:
        frame = frames.get(sym)
        if frame is None or getattr(frame, "empty", True):
            errors[sym] = dropped.get(sym) or "no bars returned"
        else:
            out[sym] = frame
    return out, errors

def bench_series(frames, start=None, end=None) -> dict:
    """{symbol: frame} -> {symbol: [{"date", "close"}]} for a window.

    RAW closes - the rebasing belongs to the chart, so one series serves every
    window and changing the base never needs a re-run.
    """
    lo = (start - pd.Timedelta(days=BENCH_LOOKBACK_DAYS)
          if start is not None else None)
    out = {}
    for sym, frame in (frames or {}).items():
        out[sym] = [{"date": str(when)[:10], "close": round(float(close), 4)}
                    for when, close in zip(frame.index, frame["close"])
                    if (lo is None or when >= lo)
                    and (end is None or when <= end)]
    return out

def _iso(when) -> str:
    return str(when)[:10]

def signal_on(ticker, frame, spy, i, sector, market_cap, policy=None,
              mcap_mode="today"):
    """One bar through the PRODUCTION funnel -> (SignalEvent | None, reason);
    a reason always comes back, so the funnel's leaks stay countable."""
    day = frame.index[i]
    pos = int(spy.index.searchsorted(day, side="right"))
    ok, why = stage1_filter.spy_regime_ok(
        [float(v) for v in spy["close"].iloc[:pos]])
    if not ok: return None, f"regime: {why}"        # market-wide: one per date
    hist = frame.iloc[:i + 1]
    ok, why = stage1_filter.filter_row(
        scanner_row_from_bars(hist, ticker, market_cap, mcap_mode),
        sma200_series(hist))
    if not ok: return None, f"stage1: {why}"
    v = stage2_precision.stage2_evaluate(ticker, hist, spy.iloc[:pos], None, day)
    if not v["pass"]: return None, "stage2: " + ";".join(v["fail_gates"])
    level = float(v["squeeze_high"])
    return SignalEvent(
        ticker=ticker, signal_date=day, level=level, atr14=float(v["atr14"]),
        mansfield_rs=float(v["mansfield_rs"]), adr_pct=v["adr_pct"],
        squeeze_low=v["squeeze_low"], squeeze_kc_upper=v.get("squeeze_kc_upper"),
        coil_pct=coil_width_pct(level, v["squeeze_low"]), sector=sector,
        bar_index=i, max_down_vol_10d=pocket_baseline(hist)), "ok"

def _reason_key(reason: str):
    """'price 13.1 < 15' -> 'price # < #' (a countable shape); 'ok' -> None."""
    if reason is None or reason == "ok":
        return None
    return re.sub(r"(?<![A-Za-z0-9])\d+(?:\.\d+)?", "#", str(reason))

def _bump(counts: dict, key: str) -> None:
    counts[key] = counts.get(key, 0) + 1

def _pt_default() -> dict:
    """One PER-TICKER FUNNEL row, empty (the dashboard's own key names)."""
    return {"gate_rejections": {}, "signals": 0, "trades": 0, "closed": 0,
            "open": 0, "wins": 0, "avg_r": None, "total_r": None,
            "why_no_trade": ""}

def replay(frames, spy, policy, sectors=None, market_cap=None, warmup=None,
           step=None, window=None, mcap_mode="today"):
    """Walk the sessions ONCE -> (broker, gate counters, per-ticker funnel,
    armed plans, refusals, raw signals, displaced).

    ``window`` = (start|None, end|None): the sessions a NEW signal may be armed
    in. The frames are never trimmed, so a window bounds WHEN a signal may fire,
    never WHAT the indicators may see - warmup and the SPY regime stay intact -
    and a position opened inside the window is still managed to its last
    session, so whatever is open there is reported OPEN, as live would be.
    """
    broker = SimulatedBroker(policy)
    gates, per_ticker, plans, refusals = {}, {}, {}, []
    raw = displaced = 0
    step = step or STEP
    warmup = MIN_BARS if warmup is None else warmup
    start, end = window or (None, None)
    for day, events in market_stream(frames, sectors):
        if end is not None and day > end:
            break                                   # window over: stop the walk
        by_ticker = {e.ticker: e for e in events}
        for ev in events:                       # exits, then armed triggers
            broker.on_bar(ev)
        in_window = start is None or day >= start
        sigs = []
        for ticker, frame in frames.items():
            if ticker not in by_ticker:         # no bar today -> nothing to see
                continue
            i = int(frame.index.get_loc(day))
            if i < warmup or (step > 1 and (i - warmup) % step):
                continue                        # too early / off-stride
            if not in_window:
                continue                        # warmup-only bar: no new signal
            sig, why = signal_on(ticker, frame, spy, i,
                                 by_ticker[ticker].sector,
                                 (market_cap or {}).get(ticker), policy,
                                 mcap_mode)
            pt = per_ticker.setdefault(ticker, _pt_default())
            key = _reason_key(why)
            if key is not None:        # numbers collapsed: 'price 13 < 15'
                _bump(gates, key)
                _bump(pt["gate_rejections"], key)
            if sig is not None:
                sigs.append(sig)
                pt["signals"] += 1
        raw += len(sigs)
        kept, out = cross_sectional_rank(sigs, policy.watchlist_cap)
        displaced += len(out)
        for sig in kept:
            prop, why = plan_order(sig, policy)
            if prop is None:                    # risk refused: stated, counted
                key = _reason_key(f"risk: {why}")
                _bump(gates, key)
                _bump(per_ticker.setdefault(sig.ticker,
                                            _pt_default())["gate_rejections"],
                      key)
                refusals.append({"ticker": sig.ticker,
                                 "signal_date": _iso(sig.signal_date),
                                 "level": round(sig.level, 2), "atr14": sig.atr14,
                                 "reason": f"risk: {why}",
                                 "detail": "the risk plan refused this signal"})
            else:
                plans[(sig.ticker, _iso(sig.signal_date))] = prop
                broker.submit(prop, by_ticker[sig.ticker])
        broker.mark(day, {t: e.close for t, e in by_ticker.items()})
    return broker, gates, per_ticker, plans, refusals, raw, displaced

def _signal_cols(proposal) -> dict:
    """The signal-side columns the dashboard's TRADES TAKEN table shows."""
    sig = getattr(proposal, "signal", None)
    return {"rs": (round(sig.mansfield_rs, 2) if sig else None),
            "adr_pct": (sig.adr_pct if sig else None),
            "atr14": (sig.atr14 if sig else None)}

def _plan_of(plans, ticker, when):
    """The plan armed for this ticker on (or just before) a session."""
    if not plans:
        return None
    day = _iso(when)
    hit = plans.get((ticker, day))
    if hit is not None:
        return hit
    best = None
    for (tkr, d), prop in plans.items():
        if tkr == ticker and d <= day and (best is None or d > best[0]):
            best = (d, prop)
    return best[1] if best else None

def _detail_rows(closed, positions, plans) -> list:
    """The TRADES TAKEN table: closed trades first, then what is still open."""
    rows = []
    for t in closed:
        prop = _plan_of(plans, t.ticker, t.signal_date)
        rows.append({"ticker": t.ticker, "entry_date": _iso(t.entry_date),
                     "exit_date": _iso(t.exit_date), "entry": round(t.entry, 2),
                     "stop": round(t.stop_initial, 2),
                     "target": (round(prop.target, 2) if prop else None),
                     "exit": round(t.exit, 2), "r": t.r,
                     "sessions_held": t.bars_held, "exit_reason": t.exit_reason,
                     "open": False, "shares": t.shares, "pnl": t.pnl,
                     "sector": t.sector, "mfe_r": t.mfe_r,
                     "signal_date": _iso(t.signal_date),
                     **_signal_cols(prop)})
    for pos in positions:
        rows.append({"ticker": pos.ticker, "entry_date": _iso(pos.entry_date),
                     "exit_date": None, "entry": round(pos.entry_fill, 2),
                     "stop": round(pos.stop, 2),
                     "target": round(pos.proposal.target, 2), "exit": None,
                     "r": None, "sessions_held": pos.bars_held,
                     "exit_reason": "open", "open": True,
                     "shares": pos.shares, "pnl": None, "sector": pos.sector,
                     "mfe_r": None,
                     "signal_date": _iso(pos.proposal.signal_date),
                     **_signal_cols(pos.proposal)})
    return rows

def _rejected_rows(rejections, refusals=(), plans=None) -> list:
    """Gate-passed signals that never became a trade, with the exact reason."""
    rows = []
    for r in rejections:
        prop = _plan_of(plans, r.ticker, r.date)
        rows.append({"signal_date": (_iso(prop.signal.signal_date) if prop
                                     else _iso(r.date)),
                     "date": _iso(r.date), "ticker": r.ticker,
                     "level": (round(prop.entry, 2) if prop else None),
                     "atr14": (prop.signal.atr14 if prop else None),
                     "reason": f"{r.stage}: {r.reason}", "detail": r.detail})
    rows += [dict(x) for x in (refusals or ())]
    return rows

def _rationale(closed, plans, rejections=()) -> list:
    """Every trade decision in words, oldest first (the dashboard's log)."""
    out = []
    for t in closed:
        prop = _plan_of(plans, t.ticker, t.signal_date)
        if prop is not None:
            sig = prop.signal
            out.append(f"{_iso(t.signal_date)}  {t.ticker}  SIGNAL  level "
                       f"{prop.entry:.2f}  atr14 {sig.atr14:.2f}  rs "
                       f"{sig.mansfield_rs:+.2f}  -> armed for the next session "
                       f"(stop {prop.stop:.2f} = entry - {prop.risk_per_share:.2f}"
                       f", target {prop.target:.2f} = {prop.r_target:.1f}R)")
        out.append(f"{_iso(t.entry_date)}  {t.ticker}  FILLED {t.entry:.2f}  "
                   f"stop {t.stop_initial:.2f}  {t.shares} shares")
        out.append(f"{_iso(t.exit_date)}  {t.ticker}  EXIT {t.exit_reason} at "
                   f"{t.exit:.2f}  {t.r:+.2f}R  {t.pnl:+,.2f}$  held "
                   f"{t.bars_held} sessions  (mfe {t.mfe_r:+.2f}R)")
    for r in list(rejections)[:2000]:
        out.append(f"{_iso(r.date)}  {r.ticker}  NO TRADE  {r.stage}: "
                   f"{r.reason} - {r.detail}")
    return out

def _per_ticker_rows(per_ticker, broker, plans) -> dict:
    """The PER-TICKER FUNNEL: for every name, why it did or did not trade."""
    out = {t: _pt_default() for t in (per_ticker or {})}
    for t, d in (per_ticker or {}).items():
        out[t].update(d)
        out[t]["gate_rejections"] = dict(d.get("gate_rejections") or {})
    r_by: dict = {}
    for trade in broker.closed:
        d = out.setdefault(trade.ticker, _pt_default())
        d["trades"] += 1
        d["closed"] += 1
        d["wins"] += 1 if trade.r > 0 else 0
        r_by.setdefault(trade.ticker, []).append(trade.r)
    for pos in broker.positions.values():
        d = out.setdefault(pos.ticker, _pt_default())
        d["trades"] += 1
        d["open"] += 1
    for tkr, d in out.items():
        rs = r_by.get(tkr) or []
        d["avg_r"] = round(sum(rs) / len(rs), 3) if rs else None
        d["total_r"] = round(sum(rs), 3) if rs else None
        if not d["trades"]:
            top = (max(d["gate_rejections"].items(), key=lambda kv: kv[1])[0]
                   if d["gate_rejections"] else "")
            d["why_no_trade"] = (
                "signal(s) armed, never filled - see SIGNALS REJECTED"
                if d["signals"] else top or "no bar cleared the gates")
    return dict(sorted(out.items()))

def _universe_mode(cfg=None) -> str:
    if _flag(cfg, "--all"):
        return "all"
    if _flag(cfg, "--universe-file"):
        return "file"
    return "top-n"

def _biases(policy, cfg, mcap_mode, label, start, end) -> list:
    """The caveats, printed next to the numbers they qualify (never hidden)."""
    mcap_txt = {"today": "today's market-cap snapshot applied to every "
                         "historical bar (no point-in-time market cap)",
                "scaled": "market cap scaled by the price ratio (constant "
                          "shares outstanding)",
                "none": "market-cap gate DISABLED (MCAP_OFF_SENTINEL) - a "
                        "visible degradation, never a silent pass"}.get(
        mcap_mode, str(mcap_mode))
    out = [f"universe: today's {_universe_mode(cfg)} list - survivorship bias "
           "is inherent (delisted and not-yet-listed names are absent)",
           f"market cap: {mcap_txt}",
           "sector: today's screener sector applied to historical bars (the "
           "free feed has no sector history) - exposure reporting only, never "
           "a gate",
           "prices: split-adjusted, NOT dividend-adjusted (Task 20.6) - a "
           "dividend payer's benchmark therefore understates total return",
           f"costs: {_cost_text(policy)} + "
           f"{policy.slippage_pct:.4%}/side adverse slippage on entry AND exit",
           f"trade management: break-even at {policy.breakeven_at_r:g}R, ATR "
           f"trail {policy.trail_atr:g}xATR once {policy.trail_activate_r:g}R "
           f"in profit, trigger window {policy.trigger_sessions} session(s)"]
    stride = int(_flag(cfg, "--step", STEP) or 1)
    if stride > 1:
        out.append(f"stride: only 1 session in {stride} is evaluated for new "
                   "signals (--step) - a coarse sweep, not the live cadence")
    if start is not None or end is not None:
        out.append(f"window {label}: new signals are armed only between "
                   f"{_iso(start) if start is not None else 'the fetch start'}"
                   f" and {_iso(end) if end is not None else 'the fetch end'}, "
                   "while the frames keep the FULL history for warmup")
    return out

def run(rows, fetch=None, span=None, policy=None, warmup=None, step=None,
        sectors=None, window=None, bench=None, bench_errors=None, cfg=None,
        mcap_mode=None) -> tuple:
    """Replay ONE window of ONE universe -> (report, broker). The entry point.

    rows   : scanner rows (ticker / market_cap / sector)
    window : (label, start, end) as strings; None = the whole fetched span
    bench  : {symbol: frame} the comparison chart rebases per window
    """
    cfg = list(cfg or ())
    policy = policy or policy_for(cfg)
    span = span or str(_flag(cfg, "--span", SPAN) or SPAN)
    mcap_mode = str(mcap_mode or _flag(cfg, "--mcap-mode", "today") or "today")
    label, start_s, end_s = (window or ("all", None, None))
    start, end = _day(start_s), _day(end_s)
    frames, spy, dropped = load((r["ticker"] for r in rows), span, fetch)
    pat = (MIN_BARS if warmup is None else warmup)
    broker, gates, per_ticker, plans, refusals, raw, displaced = replay(
        frames, spy, policy,
        sectors or {r["ticker"]: r.get("sector") for r in rows
                    if r.get("sector")},
        {r["ticker"]: r.get("market_cap") for r in rows},
        pat, step, (start, end), mcap_mode)
    if start is not None or end is not None:
        # The pre-window sessions are warmup: equity is flat there (nothing can
        # be armed), so dropping them from the CURVE makes every metric - max
        # drawdown, sessions, CAGR, exposure - the WINDOW's own number.
        lo, hi = (_iso(start) if start is not None else None,
                  _iso(end) if end is not None else None)
        broker.curve = [p for p in broker.curve
                        if (lo is None or p["date"] >= lo)
                        and (hi is None or p["date"] <= hi)]
    rep = report_from_book(broker.book())
    biases = _biases(policy, cfg, mcap_mode, label, start, end)
    if start is not None and raw == 0 and frames:
        # The most common silent zero: the fetch begins so close to the window
        # that the warmup never completes, so no bar could be evaluated at all.
        thin = min(int((f.index < start).sum()) for f in frames.values())
        if thin < pat:
            biases.append(
                f"WINDOW TOO EARLY FOR THE SPAN: the oldest fetched bar is only "
                f"{thin} session(s) before {_iso(start)}, but the warmup needs "
                f"{pat} - not ONE bar in this window could be evaluated, so the "
                f"zero is the span's fault, not the strategy's. Raise --span "
                f"(or lower --warmup) and re-run.")
    rep.update(
        # --- window + provenance (the dashboard's own contract) ------------
        window={"label": label,
                "start": (_iso(start) if start is not None else
                          (broker.curve[0]["date"] if broker.curve else None)),
                "end": (_iso(end) if end is not None else
                        (broker.curve[-1]["date"] if broker.curve else None)),
                "warmup": pat, "step": step or STEP,
                "max_hold_days": policy.max_hold, "skipped": dropped},
        span=span, requested=len(rows), tickers=sorted(frames), dropped=dropped,
        universe={"mode": _universe_mode(cfg), "requested": len(rows),
                  "kept": len(frames), "mcap_mode": mcap_mode},
        costs={**asdict(policy), "venue": broker.cost_model.describe()},
        biases=biases,
        # --- the funnel: every "no" is a counted reason, not a shrug ------
        signals=raw - displaced, signals_raw=raw, displaced_by_cap=displaced,
        watchlist_cap=policy.watchlist_cap,
        gate_rejections=dict(sorted(gates.items(), key=lambda kv: -kv[1])),
        reject_hist=dict(sorted(gates.items(), key=lambda kv: -kv[1])),
        per_ticker=_per_ticker_rows(per_ticker, broker, plans),
        # --- trades: the harness shape + the dashboard's two tables -------
        trades=[asdict(t) for t in broker.closed],
        trades_detail=_detail_rows(broker.closed, broker.positions.values(),
                                   plans),
        trade_rejections=[asdict(r) for r in broker.rejections],
        trades_rejected=_rejected_rows(broker.rejections, refusals, plans),
        rationale=_rationale(broker.closed, plans, broker.rejections),
        # --- the comparison lines (raw closes; the chart rebases) ---------
        benchmarks=(bench_series(bench, start, end) if bench else {}),
        benchmark_symbols=sorted(bench or ()),
        benchmark_errors=dict(bench_errors or {}))
    return rep, broker

def universe_rows(cfg=None) -> list:
    """The rows this run scores: screener rows, an explicit ticker list, or a
    file - the same three modes the dashboard's Manager tab offers."""
    import scanner_query
    rows = list((scanner_query.query_stage1_universe() or {}).get("rows") or [])
    path = _flag(cfg, "--universe-file")
    if isinstance(path, str) and path.strip():
        with open(path.strip(), encoding="utf-8") as fh:
            want = [ln.strip().upper() for ln in fh
                    if ln.strip() and not ln.strip().startswith("#")]
        have = {str(r.get("ticker", "")).upper(): r for r in rows}
        return [have.get(t, {"ticker": t}) for t in want]
    want = {t.upper() for t in str(_flag(cfg, "--tickers") or "").split(",") if t}
    if want:
        return [r for r in rows if str(r.get("ticker", "")).upper() in want]
    if _flag(cfg, "--all"):
        return rows
    return rows[:int(_flag(cfg, "--limit", 20) or 20)]

def _bench_symbols(cfg=None) -> list:
    """--bench 'SPY,QQQ,IWM' (or `none`). Default: the three US index ETFs."""
    raw = _flag(cfg, "--bench", BENCH_DEFAULT)
    if raw is True or raw is None:
        raw = BENCH_DEFAULT
    if str(raw).strip().lower() in ("", "none", "off"):
        return []
    return [s.strip() for s in str(raw).split(",") if s.strip()]

def run_windows(rows, cfg=None, fetch=None, bench=None, bench_errors=None) -> list:
    """Every requested window, one report each (multi-year = one tab per year)."""
    cfg = list(cfg or ())
    span = str(_flag(cfg, "--span", SPAN) or SPAN)
    policy = policy_for(cfg)
    gate_notes = apply_gate_overrides(cfg)      # Task 27.5, before any window
    warmup = int(_flag(cfg, "--warmup", MIN_BARS) or MIN_BARS)
    step = int(_flag(cfg, "--step", STEP) or STEP)
    out = []
    for label, start, end in windows_for(cfg):
        rep, _broker = run(rows, fetch=fetch, span=span, policy=policy,
                           warmup=warmup, step=step, window=(label, start, end),
                           bench=bench, bench_errors=bench_errors, cfg=cfg)
        if gate_notes:
            rep["biases"] = list(rep.get("biases") or []) + gate_notes
        out.append(rep)
    return out

def payload_for(reps, rows, cfg=None, bench_errors=None) -> dict:
    """One window -> the report itself; many -> {"windows": [...]}. Both shapes
    are exactly what dashboard.report_windows() already reads."""
    if len(reps) == 1:
        return reps[0]
    return {"windows": list(reps), "span": reps[0].get("span"),
            "requested": len(rows), "tickers": reps[0].get("tickers") or [],
            "costs": reps[0].get("costs") or {},
            "benchmarks": reps[0].get("benchmarks") or {},
            "benchmark_symbols": reps[0].get("benchmark_symbols") or [],
            "benchmark_errors": dict(bench_errors or {})}

def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--live" not in args:                 # offline: adapter self-check
        import test_harness
        return test_harness.main()
    span = str(_flag(args, "--span", SPAN) or SPAN)
    quiet = bool(_flag(args, "--quiet"))
    fetch = _loader(args, span)
    rows = universe_rows(args)
    symbols = _bench_symbols(args)
    bench, bench_errors = (load_benchmarks(symbols, span, fetch) if symbols
                           else ({}, {}))
    if bench_errors and not quiet:
        print("benchmark(s) unavailable: " + "; ".join(
            f"{s}: {why}" for s, why in sorted(bench_errors.items())))
    reps = run_windows(rows, args, fetch=fetch, bench=bench,
                       bench_errors=bench_errors)
    for rep in reps:
        if not quiet:
            print(f"\n=== window {rep['window']['label']} ===")
            print(format_report(rep))
    path = write_report(payload_for(reps, rows, args, bench_errors),
                        str(_flag(args, "--json", "backtest_report.json")))
    if not quiet:
        print(f"\nreport written to {path}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())