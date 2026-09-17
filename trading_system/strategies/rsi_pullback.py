"""
rsi_pullback - the pullback entry family (Phase 32 move).

Moved VERBATIM from strategy_core.py::pullback_signal (the v2 / Task 27.10
scratch implementation, semantics untouched): a Donchian-style breakout
pb_breakout_min_age..pb_breakout_max_age bars ago on volume >=
pb_breakout_volx, the pullback low touching the pb_ema_period EMA on a DRY
volume day (<= pb_max_volx vs the 50-day volume SMA) while the pivot holds
-pb_hold_pct%; entry = the signal close, stop = min(low, pivot floor)*0.98.
The signal contract is UNCHANGED: (hist, policy) -> (fire, level, stop, reason).

TODO (spec'd, not implemented yet; do NOT fill in):
    * the spec's RSI variant: enter when RSI(14) sits in the 36-48 band while
      price pulls back near a rising 50-SMA. TODAY the "pullback" is a
      low-vs-EMA touch, NOT an RSI read - adding the RSI gate changes which
      bars fire, so it needs its own sweep before it replaces the touch rule.
    * this family's own R target (spec: 1.5R) - see
      trading_system/config/settings.py::strategy_target_r.
"""

from __future__ import annotations

from trading_system.core.contracts import _ema, _sma_list

def pullback_signal(hist, policy) -> tuple:
    import math
    n = len(hist)
    need = max(int(policy.pb_breakout_lookback),
               int(policy.pb_breakout_max_age) + 5, 60)
    if n < need + 1:
        return False, 0.0, 0.0, "need-%d-bars" % need
    closes = [float(v) for v in hist["close"].iloc[:]]
    highs = [float(v) for v in hist["high"].iloc[:]]
    lows = [float(v) for v in hist["low"].iloc[:]]
    vols = [float(v) for v in hist["volume"].iloc[:]]
    ema = _ema(closes, max(2, int(policy.pb_ema_period)))
    vsma = _sma_list(vols, 50)
    last, ema_now = closes[-1], ema[-1]
    last_low, last_vol = lows[-1], vols[-1]
    if not (math.isfinite(ema_now) and ema_now > 0):
        return False, 0.0, 0.0, "bad-ema"
    touch = abs(last_low - ema_now) / ema_now * 100.0
    if touch > float(policy.pb_touch_pct):
        return False, 0.0, 0.0, "no-ema-touch"
    vbase = vsma[-1]
    if not math.isfinite(vbase) or vbase <= 0:
        return False, 0.0, 0.0, "bad-vol-base"
    if last_vol / vbase > float(policy.pb_max_volx):
        return False, 0.0, 0.0, "vol-wet"
    lb = int(policy.pb_breakout_lookback)
    lo_age, hi_age = int(policy.pb_breakout_min_age), int(policy.pb_breakout_max_age)
    for age in range(lo_age, hi_age + 1):
        k = n - 1 - age
        if k < lb:
            continue
        pivot = max(highs[k - lb:k])
        if not pivot or pivot <= 0:
            continue
        bk_base = sum(vols[k - lb:k]) / float(lb)
        bk_volx = vols[k] / bk_base if bk_base > 0 else 0.0
        if closes[k] > pivot and bk_volx >= float(policy.pb_breakout_volx):
            floor = pivot * (1.0 - float(policy.pb_hold_pct) / 100.0)
            if last_low < floor:
                return False, 0.0, 0.0, "lost-pivot"
            return True, last, min(last_low, floor) * 0.98, "pb-ok"
    return False, 0.0, 0.0, "no-breakout"




# ---------------------------------------------------------------------------
# TODO (spec'd, not implemented yet - make room only; do NOT fill in)
# ---------------------------------------------------------------------------
def rsi_band_ok(hist, period: int = 14, lo: float = 36.0,
                hi: float = 48.0) -> bool:
    """TODO: RSI(14) in the 36-48 band near a rising 50-SMA (the spec's entry).

    Raises for now: wiring this gate into pullback_signal changes which bars
    fire, so it needs its own sweep first (see the module docstring). A
    silent never-fires gate would look like a working filter - loud beats
    quiet.
    """
    raise NotImplementedError(
        "rsi_band_ok is a spec'd stub (Phase 32) - see module docstring.")
