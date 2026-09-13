"""patterns package - modular split of the patterns.py monolith (Phase 11)."""
from __future__ import annotations

import os

from dotenv import load_dotenv

load_dotenv()

from .base_helpers import (
    PatternMatch, STATUS_RANK,
    EXTREMA_ORDER, EXTREMA_PROMINENCE_PCT,
    PRIOR_TREND_LOOKBACK, PRIOR_TREND_MIN_GAIN,
    CUP_MIN_DEPTH, CUP_MAX_DEPTH, CUP_MAX_DEPTH_VOLATILE, CUP_U_SHAPE_MIN,
    LIP_SYMMETRY_TOL, CUP_MIN_SPAN, CUP_MAX_SPAN, RECOVERY_MIN_SPAN,
    HANDLE_WINDOW, HANDLE_MIN_DROP, HANDLE_MAX_DROP, HANDLE_MIN_LEN,
    HANDLE_MAX_LEN, HANDLE_MAX_CUP_FRACTION, HANDLE_SHOULDER, HANDLE_RECENCY,
    HANDLE_VOL_SMA_PERIOD, HANDLE_VOL_MAX_RATIO, HANDLE_VOL_DEV_RATIO,
    VOL_HANDLE_MAX_RATIO, VOL_DEVELOPING_RATIO,
    DB_WINDOW, DB_MIN_DEPTH, DB_MAX_DEPTH, DB_BOTTOM_TOL, DB_MIN_GAP,
    DB_MID_RALLY_MIN, DB_RECOVERY_MIN, DB_RECENCY,
    AT_WINDOW, AT_TOUCH_TOL, AT_MIN_TOUCHES, AT_LOW_RISE_MIN,
    AT_NEAR_RESISTANCE, AT_MID_RANGE,
    POLE_MIN_GAIN, POLE_MIN_SPAN, POLE_MAX_SPAN, POLE_RECENCY,
    POLE_VOL_SMA_FAST, POLE_VOL_SMA_SLOW, POLE_VOL_MIN_RATIO,
    FLAG_MIN_LEN, FLAG_MAX_LEN, FLAG_RETRACE_FOUND, FLAG_RETRACE_DEV,
    FLAG_MIN_RETRACE, FLAG_MAX_RETRACE, FLAG_MAX_WIDTH, FLAG_MAX_WIDTH_DEV,
    FLAG_SLOPE_MAX, FLAG_SLOPE_MIN, FLAG_MIN_R2,
    VOL_FLAG_MAX_RATIO, VOL_FLAG_DEV_RATIO, FLAG_DRY_MAX_RATIO,
    FB_MIN_LEN, FB_MAX_LEN, FB_MAX_DEPTH, FB_MIN_DEPTH, FB_PRIOR_TREND,
    FB_PRIOR_LOOKBACK, FB_NEAR_HIGH, FB_NEAR_HIGH_DEV,
    STOP_BUFFER_PCT, MEASURED_MOVE_MULT, RR_TARGET, MIN_RR,
    _local_extrema, _debug_log, _sma, _sma_safe, _avg_vs_sma,
    _u_shape_ratio, _channel_stats, compute_risk,
    to_unified_dict, candles_to_df, df_to_candles,
)
from .geometric import (
    detect_cup_and_handle, detect_double_bottom,
    detect_ascending_triangle, detect_bull_flag, detect_flat_base,
    cup_and_handle_strict, cup_and_handle_loose,
    STRICT_PRESET, LOOSE_PRESET,
)
from .quantitative import (
    QUANT_DETECTORS, minervini_trend_template, ttm_squeeze, pocket_pivot,
    vcp_contraction, rs_new_high_mansfield, shakeout_reclaim,
    high_tight_flag, first_pullback_10ema, donchian_55_high, adx_dmi_gate,
)

# Phase 19 / Task 19.1: geometric detectors are DISABLED by default — the
# two-service quant system scans with the quantitative detectors only. The
# code is NOT deleted: set ENABLE_GEOMETRIC_PATTERNS=true in .env
# (1/true/yes/on, case-insensitive) to restore the exact pre-Phase-19
# behaviour. DETECTORS=() makes evaluate_all a natural no-op: zero loops
# -> (None, []) for every caller.
ENABLE_GEOMETRIC_PATTERNS = (
    os.environ.get("ENABLE_GEOMETRIC_PATTERNS", "false").strip().lower()
    in ("1", "true", "yes", "on"))
DETECTORS = ((detect_cup_and_handle, detect_double_bottom,
              detect_ascending_triangle, detect_bull_flag, detect_flat_base)
             if ENABLE_GEOMETRIC_PATTERNS else ())


def evaluate_all(candles, debug=False):
    """Run every enabled geometric detector; return (best_match, all_results).

    Geometric detectors are flag-gated (Phase 19, Task 19.1): with
    ENABLE_GEOMETRIC_PATTERNS unset/false, DETECTORS is empty and this
    returns (None, []) — a safe no-op for every caller.
    """
    if not candles:
        return None, []
    results = []
    for fn in DETECTORS:
        if fn in (detect_cup_and_handle, detect_bull_flag):
            m = fn(candles, debug=debug)
        else:
            m = fn(candles)
        if m is not None:
            results.append(m)
    if not results:
        return None, []
    return max(results, key=lambda m: m.rank), results


def scan_all_patterns(data, debug=False, benchmark=None):
    """Unified entry: accept DataFrame or candles list.

    Returns (best_unified, all_unified, legacy_matches); unified dicts
    follow {pattern, detected, grade, score, pivot_price, stop_loss,
    metrics}. Geometric grade is Strict for Cup & Handle / Bull Flag,
    Loose for the other three layouts, Quantitative for math setups.
    Confluence: Minervini+VCP/Pocket >= 90 (A+), TTM fire+Pocket >= 85,
    RS+Minervini double confirmation bonus. Pass benchmark= (candles /
    DataFrame, e.g. SPY) to enable the market-regime gate in RS.
    """
    if data is None:
        return None, [], []
    candles = df_to_candles(data) if hasattr(data, "iloc") else list(data)
    _best, results = evaluate_all(candles, debug=debug)
    strict_names = {"Cup & Handle", "Bull Flag"}
    all_unified = [
        to_unified_dict(m, "Strict" if m.name in strict_names else "Loose")
        for m in results
    ]
    quant_results = [
        (fn(candles, benchmark, debug=debug)
         if fn.__name__ == "rs_new_high_mansfield"
         else fn(candles, debug=debug))
        for fn in QUANT_DETECTORS
    ]
    results = list(results) + quant_results
    for m in quant_results:
        risk = m.risk or {}
        all_unified.append({
            "pattern": m.name,
            "detected": m.status in ("FOUND", "DEVELOPING"),
            "grade": "Quantitative",
            "score": float(m.metrics.get("confidence_score", 0.0)),
            "pivot_price": risk.get("entry"),
            "stop_loss": risk.get("stop_loss"),
            "metrics": dict(m.metrics),
        })
    by_name = {u["pattern"]: u for u in all_unified}
    mini = by_name.get("Minervini Trend Template")
    pocket = by_name.get("Pocket Pivot")
    ttm = by_name.get("TTM Squeeze")
    vcp = by_name.get("VCP Contraction")
    rsm = by_name.get("RS New High + Mansfield")
    if (mini and pocket and vcp and mini.get("detected")
            and pocket.get("detected") and vcp.get("detected")):
        for u in all_unified:
            if u["pattern"] in ("Minervini Trend Template", "Pocket Pivot",
                                "VCP Contraction"):
                u["score"] = round(min(100.0, u["score"] + 10.0), 1)
                u["metrics"]["confluence"] = "Minervini+VCP+Pocket A+"
    elif (mini and pocket and mini.get("detected")
            and pocket.get("detected")):
        for u in all_unified:
            if u["pattern"] in ("Minervini Trend Template", "Pocket Pivot"):
                u["score"] = round(min(100.0, u["score"] + 10.0), 1)
                u["metrics"]["confluence"] = "Minervini+Pocket A+"
    if (ttm and pocket and ttm["metrics"].get("firing")
            and pocket.get("detected")):
        for u in all_unified:
            if u["pattern"] in ("TTM Squeeze", "Pocket Pivot"):
                u["score"] = round(min(100.0, u["score"] + 8.0), 1)
                u["metrics"]["confluence"] = "TTM fire+Pocket"
    if (rsm and mini and rsm.get("detected") and mini.get("detected")):
        for u in all_unified:
            if u["pattern"] in ("RS New High + Mansfield",
                                "Minervini Trend Template"):
                u["score"] = round(min(100.0, u["score"] + 8.0), 1)
                u["metrics"]["confluence"] = "RS+Minervini leaders"
    if rsm and rsm.get("detected") and rsm["metrics"].get("market_risk_on") is False:
        for u in all_unified:
            if u["pattern"] not in ("RS New High + Mansfield",):
                u["score"] = round(max(0.0, u["score"] - 5.0), 1)
                u["metrics"]["regime"] = "market-risk-off haircut"
    don = by_name.get("Donchian 55 High")
    if don and don.get("detected"):
        for name in ("Cup & Handle", "Bull Flag", "High-Tight Flag",
                     "First Pullback 10EMA", "Pocket Pivot"):
            u = by_name.get(name)
            if u and u.get("detected") and "confluence" not in u["metrics"]:
                u["score"] = round(min(100.0, u["score"] + 15.0), 1)
                u["metrics"]["confluence"] = "Donchian 55-high confirm +15"
        if "confluence" not in don["metrics"]:
            don["metrics"]["confluence"] = "Donchian 55-high donor"
    gate = by_name.get("ADX/DMI Gate")
    if gate:
        mult = float(gate["metrics"].get("multiplier", 1.0))
        gate["metrics"]["applied_as"] = "score multiplier (filter, not alert)"
        if mult != 1.0:
            for u in all_unified:
                if u["pattern"] == "ADX/DMI Gate":
                    continue
                u["score"] = round(max(0.0, min(100.0, u["score"] * mult)), 1)
                u["metrics"]["trend_gate_x"] = mult
    scored = [(u["score"] if u["detected"]
               and u["pattern"] != "ADX/DMI Gate" else -1.0, u)
              for u in all_unified]
    best_unified = max(scored, key=lambda t: t[0])[1] if scored else None
    if best_unified is not None and not best_unified["detected"]:
        best_unified = None
    return best_unified, all_unified, results


__all__ = [
    "PatternMatch", "STATUS_RANK", "DETECTORS", "QUANT_DETECTORS",
    "ENABLE_GEOMETRIC_PATTERNS",
    "evaluate_all", "scan_all_patterns",
    "detect_cup_and_handle", "detect_double_bottom",
    "detect_ascending_triangle", "detect_bull_flag", "detect_flat_base",
    "cup_and_handle_strict", "cup_and_handle_loose",
    "STRICT_PRESET", "LOOSE_PRESET",
    "minervini_trend_template", "ttm_squeeze", "pocket_pivot",
    "vcp_contraction", "rs_new_high_mansfield", "shakeout_reclaim",
    "high_tight_flag", "first_pullback_10ema", "donchian_55_high",
    "adx_dmi_gate",
    "_local_extrema", "_debug_log", "_sma", "_sma_safe", "_avg_vs_sma",
    "_u_shape_ratio", "_channel_stats", "compute_risk",
    "to_unified_dict", "candles_to_df", "df_to_candles",
]
