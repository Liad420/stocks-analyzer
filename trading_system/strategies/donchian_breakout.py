"""
donchian_breakout - the N-day-high breakout entry family (Phase 32 move).

Moved VERBATIM from strategy_core.py::donchian_signal (the v2 / Task 27.10
scratch implementation, semantics untouched): the close IS the donchian_days
high (within 0.1%), breakout-day volume >= donchian_volx vs the 50-day volume
SMA, and an ATR% cap (donchian_atr_pct) so it is a coil and not an extended
stock; entry = the signal close, stop = close - 2*ATR14. The signal contract
is UNCHANGED: (hist, policy) -> (fire, level, stop, reason).

TODO (spec'd, not implemented yet): this family's own R target (spec: 3.0R).
Today every family shares Policy.target_r (2.5) through plan_order - see
trading_system/config/settings.py::strategy_target_r.
"""

from __future__ import annotations

from trading_system.core.contracts import _atr14_list, _sma_list

def donchian_signal(hist, policy) -> tuple:
    import math
    days = max(10, int(policy.donchian_days))
    if len(hist) < days + 55:
        return False, 0.0, 0.0, "need-bars"
    closes = [float(v) for v in hist["close"].iloc[:]]
    highs = [float(v) for v in hist["high"].iloc[:]]
    lows = [float(v) for v in hist["low"].iloc[:]]
    vols = [float(v) for v in hist["volume"].iloc[:]]
    last = closes[-1]
    if last < max(highs[-days:]) * 0.999:
        return False, 0.0, 0.0, "off-high"
    vbase = _sma_list(vols, 50)[-1]
    if not math.isfinite(vbase) or vbase <= 0:
        return False, 0.0, 0.0, "bad-vol-base"
    if vols[-1] / vbase < float(policy.donchian_volx):
        return False, 0.0, 0.0, "vol-thin"
    atr = _atr14_list(highs, lows, closes)[-1]
    if not math.isfinite(atr) or atr <= 0 or last <= 0:
        return False, 0.0, 0.0, "bad-atr"
    if atr / last * 100.0 > float(policy.donchian_atr_pct):
        return False, 0.0, 0.0, "atr-wide"
    return True, last, last - 2.0 * atr, "donchian-ok"


