"""Central settings - the ONE module allowed to read environment thresholds.

Phase 24 gave that role to strategy_core._env; with the strategies split into
their own modules (Phase 32), the env reader moves here and Policy.from_env
delegates to settings.env(). One tuning surface, one level up.

TODO (spec'd, not implemented yet - make room only; do NOT fill in):
    strategy_target_r(strategy: str) -> float | None
        Per-strategy R targets (spec: donchian_breakout 3.0R, rsi_pullback
        1.5R) instead of the single Policy.target_r=2.5 that plan_order
        applies to every family today. Deliberately unwritten: wiring it in
        changes which trades pay, so it needs its own sweep first.
    hedge_hard_stop_pct -> float
        The tactical SQQQ hedge's hard stop (spec: -7%). Belongs to
        trading_system/strategies/tactical_hedge.py when that exists.
    UNIVERSE_FILE -> str | None
        An explicit ticker list for --universe-file runs (the harness takes
        the path as a CLI flag today; centralizing it is a convenience TODO).
"""
from __future__ import annotations

import os


def env(name: str, default) -> str:
    """Env reader for the ONE module allowed to parse thresholds.

    Same contract strategy_core._env had: str()-coerced default, os.environ
    wins. Policy.from_env() binds this as its _env, so every historical
    BACKTEST_* key keeps working unchanged.
    """
    return os.environ.get(name, str(default))
