"""
Adapter self-check for backtest_harness.py — offline, zero network.
==================================================================
The RULES have their own checks (strategy_core.py, contracts.py); this file
checks the ADAPTER, which is the only thing backtest_harness.py adds:
bars -> the production gates -> a risk plan -> simulated fills -> metrics,
end to end, with synthetic data. If the wiring drifts, this fails.

    venv python test_harness.py
    venv python backtest_harness.py        # same check via the harness CLI
"""
from __future__ import annotations

import json

import pandas as pd

from trading_system.core.backtest_harness import (apply_gate_overrides, load, load_benchmarks,
                              policy_for, run, signal_on, universe_rows,
                              windows_for)
from trading_system.core.execution import benchmark_returns, format_report
from trading_system.core.contracts import Policy, UNCLASSIFIED


def _ramp(n, px, drift, band=0.03):
    """Steady uptrend on a 3% daily range: squeeze gates + a clean breakout."""
    idx = pd.date_range("2024-01-01", periods=n, freq="B")
    cl = [px + i * drift for i in range(n)]
    return pd.DataFrame({"open": cl, "high": [c * (1 + band) for c in cl],
                         "low": [c * (1 - band) for c in cl], "close": cl,
                         "volume": [2_000_000.0] * n}, index=idx)


def _payload():
    frames = {"AAA": _ramp(400, 100.0, 0.30)}
    spy = _ramp(400, 400.0, 0.005)
    rows = [{"ticker": "AAA", "market_cap": 5e9, "sector": "Technology"}]
    return frames, spy, rows, (lambda _t: {"frames": frames, "dropped": {},
                                           "spy": spy})


def main() -> int:
    frames, spy, rows, fetch = _payload()

    # --- the data seam: frames + SPY, exactly the live shapes --------------
    got_frames, got_spy, dropped = load(["AAA"], fetch=fetch)
    assert got_spy is spy and list(got_frames) == ["AAA"], (got_frames, got_spy)
    assert dropped == {}, dropped
    try:                                  # a missing SPY must abort loudly
        load(["AAA"], fetch=lambda _t: {"frames": frames, "dropped": {}, "spy": None})
    except RuntimeError as exc:
        assert "SPY" in str(exc), exc
    else:
        raise AssertionError("a missing SPY frame must raise, not score blind")

    # --- the funnel walk: it must produce a signal the risk engine accepts --
    rep, broker = run(rows, fetch=fetch, warmup=260,
                      policy=Policy(capital=100_000.0))
    assert rep["signals_raw"] >= 1, rep["gate_rejections"]
    assert rep["closed"] + rep["open"] >= 1, ("a real signal must become a "
                                              "trade", rep["gate_rejections"])
    assert broker.book()["open"] or broker.closed, "the book must hold a trade"
    assert rep["universe"]["mode"] == "top-n", rep["universe"]
    assert rep["universe"]["requested"] == 1 and rep["universe"]["kept"] == 1
    assert rep["tickers"] == ["AAA"], rep
    assert rep["watchlist_cap"] == Policy().watchlist_cap, rep

    # --- every metric the ticket asks for is present and honest ------------
    for key in ("cagr_pct", "max_drawdown_pct", "sharpe", "profit_factor",
                "sector_exposure", "win_rate", "avg_exposure_pct",
                "equity_curve", "gross_profit", "gross_loss"):
        assert key in rep, key
    assert rep["max_drawdown_pct"] >= 0.0 and rep["sessions"] > 100, rep
    assert rep["equity_curve"][-1]["equity"] == rep["final_equity"], rep
    for t in rep["trades"]:
        assert t["shares"] > 0 and t["exit_reason"] in (
            "stop", "target", "trailing stop", "break-even stop",
            "trailing stop (ambiguous bar — trail assumed)",
            "break-even stop (ambiguous bar — stop assumed)") \
            or t["exit_reason"].startswith("time exit"), t
        assert t["sector"] == "Technology", t
    assert UNCLASSIFIED not in rep["sector_exposure"], rep["sector_exposure"]
    assert rep["sector_exposure"]["Technology"]["trades"] == len(rep["trades"])

    # --- the dashboard's contract: one engine, one report shape ------------
    win = rep["window"]
    for key in ("label", "start", "end", "warmup", "step", "max_hold_days",
                "skipped"):
        assert key in win, (key, win)
    for key in ("trades_detail", "trades_rejected", "per_ticker", "reject_hist",
                "biases", "rationale", "costs", "benchmarks",
                "benchmark_symbols"):
        assert key in rep, key
    assert callable(universe_rows), "the run driver must stay importable"
    assert isinstance(rep["biases"], list) and rep["biases"], rep["biases"]
    assert isinstance(rep["costs"], dict) and rep["costs"]["capital"] == 100_000.0
    assert rep["reject_hist"] == rep["gate_rejections"], "one funnel, one count"
    taken = rep["trades_detail"]
    assert taken and {"ticker", "entry", "stop", "target", "exit", "r",
                      "sessions_held", "exit_reason", "open"} <= set(taken[0]), \
        taken[0]
    assert all(t["stop"] < t["entry"] for t in taken), taken
    assert list(rep["per_ticker"]) == ["AAA"], rep["per_ticker"]
    pt = rep["per_ticker"]["AAA"]
    assert pt["trades"] == len(taken) and pt["signals"] >= 1, pt
    assert (pt["why_no_trade"] == "") == (pt["trades"] > 0), pt

    # --- a window bounds WHEN a signal may fire, never what it may see -----
    assert windows_for([]) == [("all", None, None)], windows_for([])
    assert windows_for(["--years", "2023,2024"]) == [
        ("2023", "2023-01-01", "2023-12-31"),
        ("2024", "2024-01-01", "2024-12-31")], windows_for(["--years", "2023,2024"])
    assert windows_for(["--year", "2025"])[0][0] == "2025"
    assert windows_for(["--from", "2024-06-01", "--to", "2024-08-01"]) == [
        ("2024-06-01..2024-08-01", "2024-06-01", "2024-08-01")]
    live, _ = run(rows, fetch=fetch, warmup=260,
                  policy=Policy(capital=100_000.0),
                  window=("2024", "2024-01-01", "2024-12-31"))
    assert live["window"]["label"] == "2024" and live["signals_raw"] >= 1, \
        live["window"]
    assert live["window"]["skipped"] == {}, live["window"]["skipped"]
    dead, _ = run(rows, fetch=fetch, warmup=260,
                  policy=Policy(capital=100_000.0),
                  window=("2026", "2026-01-01", "2026-12-31"))
    assert dead["signals_raw"] == 0 and dead["closed"] == 0, dead["signals_raw"]
    assert "window 2026" in " ".join(dead["biases"]), dead["biases"]
    assert policy_for(["--risk", "0.02", "--watchlist-cap", "3"]).risk_pct == 0.02

    # --- Phase 27: the knobs the dashboard now sends are HONOURED -----------
    _def = policy_for([])
    assert (_def.trigger_sessions, _def.trail_atr) == (3, 2.0), _def
    assert (_def.breakeven_at_r, _def.cost_model) == (1.0, "ibkr-tiered"), _def
    _cli = policy_for(["--trigger-sessions", "1", "--trail-atr", "0",
                       "--trail-activate-r", "1.5", "--breakeven-at-r", "0.5",
                       "--cost-model", "flat"])
    assert (_cli.trigger_sessions, _cli.trail_atr) == (1, 0.0), _cli
    assert (_cli.trail_activate_r, _cli.breakeven_at_r) == (1.5, 0.5), _cli
    assert _cli.cost_model == "flat", _cli
    # ... and --adr-min moves the PRODUCTION gate's own constant (27.5) instead
    # of a copy of that gate living inside this adapter
    import stage2_precision as _s2
    _was = _s2.ADR_MIN
    try:
        _notes = apply_gate_overrides(["--adr-min", "2.6"])
        assert _s2.ADR_MIN == 2.6, _s2.ADR_MIN
        assert _notes and "2.6" in _notes[0], _notes
        assert apply_gate_overrides([]) == [], "no flag -> no note, no change"
        assert _s2.ADR_MIN == 2.6, "an empty override must not reset the floor"
    finally:
        _s2.ADR_MIN = _was
    assert _s2.ADR_MIN == _was, "the constant is restored after the check"
    # the cost basis really is the venue's schedule, in the report (27.1)
    assert rep["costs"]["cost_model"] == "ibkr-tiered", rep["costs"]
    assert rep["costs"]["venue"]["model"] == "ibkr-tiered-pro", rep["costs"]
    _flat_rep, _ = run(rows, fetch=fetch, warmup=260,
                       policy=Policy(capital=100_000.0, cost_model="flat"))
    assert _flat_rep["costs"]["venue"]["model"] == "flat-pct", _flat_rep["costs"]

    # --- the comparison lines: ANY symbol, rebased, never silently lost ----
    bench, bench_err = load_benchmarks(
        ["SPY", "QQQ", "ZZZ"], span="2y",
        fetch=lambda tks: {"frames": {"QQQ": spy.copy(), "ZZZ": None},
                           "spy": spy, "dropped": {"ZZZ": "only # bars"}})
    assert set(bench) == {"SPY", "QQQ"} and bench_err == {"ZZZ": "only # bars"}, \
        (list(bench), bench_err)
    rep_b, _ = run(rows, fetch=fetch, warmup=260,
                   policy=Policy(capital=100_000.0),
                   bench=bench, bench_errors=bench_err)
    assert set(rep_b["benchmarks"]) == {"SPY", "QQQ"}, list(rep_b["benchmarks"])
    assert rep_b["benchmark_symbols"] == ["QQQ", "SPY"], rep_b["benchmark_symbols"]
    assert rep_b["benchmark_errors"] == {"ZZZ": "only # bars"}
    rets = benchmark_returns(rep_b)
    assert set(rets) == {"SPY", "QQQ"} and all(v is not None
                                               for v in rets.values()), rets
    assert rets["SPY"] == rets["QQQ"], "the same series must rebase identically"
    assert "BENCHMARKS" in format_report(rep_b), format_report(rep_b)

    # --- the strictest budget knob is the sizing contract ------------------
    _tiny = run(rows, fetch=fetch, warmup=260,
                policy=Policy(capital=100.0, risk_pct=0.001))[0]
    assert _tiny["closed"] + _tiny["open"] == 0, "1c of risk must buy nothing"
    assert any("risk budget" in r["reason"] for r in _tiny["trade_rejections"]), \
        _tiny["trade_rejections"][:3]

    # --- JSON-safe, and printable through the shared report formatter ------
    assert json.dumps(rep, default=str), "the report must serialize"
    text = format_report(rep)
    for needle in ("PERFORMANCE", "CAGR", "Max DD", "Sharpe", "Profit factor",
                   "SECTOR EXPOSURE", "Technology", "not financial advice"):
        assert needle in text, (needle, text)
    print(text)
    print("test_harness.py self-check: ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
