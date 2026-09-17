"""Strategy interface + registry (Phase 32 scaffolding - no new math).

A strategy here is the existing signal-tuple contract, made explicit:

    generate_signal(hist, policy) -> (fire: bool, level: float,
                                      stop: float, reason: str)

    fire      this bar's history satisfies the entry family
    level     the price the order arms at
    stop      the family's own stop hint (plan_order still owns the final
              stop: policy.stop_atr * ATR14, widened only by the hint - the
              existing rule, untouched)
    reason    the countable tag the funnel reports

The v1 squeeze family is deliberately NOT in the registry: it IS the
production funnel (stage2_precision.stage2_evaluate -> SignalEvent), and
keltner is a CONFIRMATION gate over that funnel's signal, not a signal
source of its own.

TODO (spec'd, not implemented yet - make room only):
    * per-strategy R targets (donchian 3.0R / pullback 1.5R) - blocked on a
      sweep; see trading_system/config/settings.py::strategy_target_r.
    * backtest_harness.signal_on still runs the single production funnel;
      consulting STRATEGIES[policy.entry_family] there is the wiring task
      that follows the move-parity check. Until then this registry is the
      map, not the switch.
"""
from __future__ import annotations

from trading_system.strategies.donchian_breakout import donchian_signal
from trading_system.strategies.rsi_pullback import pullback_signal

# Policy.entry_family -> the (hist, policy) -> (fire, level, stop, reason)
# callable. "squeeze"/"keltner" map to None on purpose (see the docstring).
STRATEGIES = {
    "squeeze": None,
    "pullback": pullback_signal,
    "donchian": donchian_signal,
    "keltner": None,
    # TODO: "tactical_hedge" / "decoupled_long" register here once
    # implemented (tactical_hedge.py / decoupled_long.py are stubs only).
}


# --- moved verbatim from strategy_core.py: the keltner family's gate --------
def keltner_confirm(hist, kc_upper: float, policy) -> tuple:
    import math
    days = max(1, int(policy.kelt_confirm_days))
    if not math.isfinite(kc_upper) or kc_upper <= 0:
        return False, "bad-levels"
    closes = [float(v) for v in hist["close"].iloc[-days:]]
    if any(c >= kc_upper for c in closes):
        return True, "closed-above-kc"
    return False, "no-kc-confirm"
