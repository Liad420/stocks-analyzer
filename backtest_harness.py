"""Backward-compat shim (Phase 32 modular move).

The replay adapter moved verbatim to trading_system/core/backtest_harness.py;
this root file keeps the dashboard's engine path (`python backtest_harness.py
--live ...`) and the documented commands working unchanged.
"""
from trading_system.core.backtest_harness import (  # noqa: F401
    BENCH_DEFAULT, BENCH_LOOKBACK_DAYS, SPAN, STEP, apply_gate_overrides,
    bench_series, load, load_benchmarks, main, payload_for, policy_for,
    replay, run, run_windows, signal_on, universe_rows, windows_for)

if __name__ == "__main__":
    raise SystemExit(main())
