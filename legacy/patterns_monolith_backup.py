"""
Pattern detection library â€” bulk_scanner.py
============================================

Five classic technical layouts, each evaluated on a plain list of daily candle
dicts ({date, open, high, low, close, volume}) fetched via tradingview-mcp:

  1. Cup & Handle        (William O'Neil rules â€” ported from bulk_scanner)
  2. Double Bottom       (O'Neil-style: two lows within 5%, 15-40% base depth)
  3. Ascending Triangle  (flat resistance + rising lows, coil under breakout)
  4. Bull Flag           (strong pole 18%+, tight downward drift, volume dry)
  5. Flat Base           (>=35 bars, <=15% depth after a prior uptrend)

Each detector returns a PatternMatch carrying:
  status   â€” "FOUND" | "DEVELOPING" | "NO_PATTERN"
  reason   â€” human-readable explanation (success or first failing criterion)
  anchors  â€” {label: (bar_index, price)} marked on the chart
  levels   â€” [(label, idx0, idx1, price)] horizontal guide lines
  metrics  â€” numeric details for the DB / terminal report
"""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
from math import fsum, isfinite

import numpy as np
from scipy.signal import find_peaks

logger = logging.getLogger(__name__)

# ----------------------------------------------------------------------------
# Shared parameters
# ----------------------------------------------------------------------------
EXTREMA_ORDER          = 5      # +/- bars to label local peaks / valleys

# Cup & Handle (O'Neil / CANSLIM institutional)
PRIOR_TREND_LOOKBACK   = 60
PRIOR_TREND_MIN_GAIN   = 0.20      # Task 9.2: +20% minimum run-up into the rim
CUP_MIN_DEPTH          = 0.12
CUP_MAX_DEPTH          = 0.35      # FOUND ceiling; volatile extension below
CUP_MAX_DEPTH_VOLATILE = 0.45      # DEVELOPING allowance for volatile markets
CUP_U_SHAPE_MIN        = 0.25      # rounded-U floor (_u_shape_ratio)
LIP_SYMMETRY_TOL       = 0.05
CUP_MIN_SPAN           = 30
CUP_MAX_SPAN           = 200
RECOVERY_MIN_SPAN      = 10
HANDLE_WINDOW          = 60
HANDLE_MIN_DROP        = 0.02
HANDLE_MAX_DROP        = 0.15
HANDLE_MIN_LEN         = 5         # Task 9.2: typical 5-25 bar handle
HANDLE_MAX_LEN         = 25
HANDLE_MAX_CUP_FRACTION = 0.50     # handle drop never > 50% of cup depth
HANDLE_SHOULDER        = 0.20      # legacy (upper-half midpoint check used)
HANDLE_RECENCY         = 10
HANDLE_VOL_SMA_PERIOD  = 50        # handle avg volume vs 50-day SMA
HANDLE_VOL_MAX_RATIO   = 1.00      # dry-up: handle avg < SMA50
HANDLE_VOL_DEV_RATIO   = 1.15      # near-miss tolerance
VOL_HANDLE_MAX_RATIO   = 1.00      # legacy (SMA50 check used)
VOL_DEVELOPING_RATIO   = 1.15      # legacy (SMA50 check used)

# Double Bottom
DB_WINDOW              = 140
DB_MIN_DEPTH           = 0.15
DB_MAX_DEPTH           = 0.40
DB_BOTTOM_TOL          = 0.05   # second low within 5% of the first
DB_MIN_GAP             = 10     # bars between the two bottoms
DB_MID_RALLY_MIN       = 0.10   # rebound between bottoms >= +10%
DB_RECOVERY_MIN        = 0.05   # rally off the 2nd bottom for a live setup
DB_RECENCY             = 15

# Ascending Triangle
AT_WINDOW              = 75
AT_TOUCH_TOL           = 0.02   # high counts as a resistance touch within 2%
AT_MIN_TOUCHES         = 3
AT_LOW_RISE_MIN        = 0.05   # rising lows must gain >= 5% across the window
AT_NEAR_RESISTANCE     = 0.95   # FOUND when close is within 5% of resistance
AT_MID_RANGE           = 0.90   # DEVELOPING threshold

# Bull Flag (high-momentum pole + orderly consolidation, Task 9.3)
POLE_MIN_GAIN          = 0.15      # Task 9.3: +15% minimum impulse
POLE_MIN_SPAN          = 5
POLE_MAX_SPAN          = 15
POLE_RECENCY           = 45     # pole top no older than this many bars
POLE_VOL_SMA_FAST      = 20        # pole expansion vs 20-day average
POLE_VOL_SMA_SLOW      = 50        # ... and vs 50-day average
POLE_VOL_MIN_RATIO     = 1.50      # pole avg >= 1.5x SMA (either window)
FLAG_MIN_LEN           = 5         # Task 9.3: short 5-20 bar consolidation
FLAG_MAX_LEN           = 20
FLAG_RETRACE_FOUND     = 0.382     # strict: <=38.2% of pole for FOUND
FLAG_RETRACE_DEV       = 0.50      # maximum: <=50% caps at DEVELOPING
FLAG_MIN_RETRACE       = 0.00      # floor kept for reference (no minimum)
FLAG_MAX_RETRACE       = 0.50      # hard ceiling = DEVELOPING cap (legacy 0.60)
FLAG_MAX_WIDTH         = 0.10      # tight channel: (max-min)/mean <=10%
FLAG_MAX_WIDTH_DEV     = 0.15      # DEVELOPING allowance
FLAG_SLOPE_MAX         = 0.003     # parallel or slightly down (per-bar/mean)
FLAG_SLOPE_MIN         = -0.03     # ... but not a waterfall
FLAG_MIN_R2            = 0.10      # reference floor (not a gate: tight flags score low)
VOL_FLAG_MAX_RATIO     = 0.95      # flag avg <=0.95x pole avg for FOUND
VOL_FLAG_DEV_RATIO     = 1.10      # ... <=1.10x caps at DEVELOPING
FLAG_DRY_MAX_RATIO     = 1.05      # progressive dry-up: 2nd half <= 1.05x 1st half

# Flat Base
FB_MIN_LEN             = 35
FB_MAX_LEN             = 60
FB_MAX_DEPTH           = 0.15
FB_MIN_DEPTH           = 0.04
FB_PRIOR_TREND         = 0.20   # >= +20% run-up before the base
FB_PRIOR_LOOKBACK      = 120
FB_NEAR_HIGH           = 0.95   # FOUND when close within 5% of base high
FB_NEAR_HIGH_DEV       = 0.90

STATUS_RANK = {"FOUND": 2, "DEVELOPING": 1, "NO_PATTERN": 0}


@dataclass
class PatternMatch:
    """Result of evaluating one pattern layout on one ticker."""
    name: str
    status: str                      # FOUND / DEVELOPING / NO_PATTERN
    reason: str
    priority: int                    # higher = more significant layout
    anchors: dict = field(default_factory=dict)   # label -> (idx, price)
    levels: list = field(default_factory=list)    # (label, idx0, idx1, price)
    metrics: dict = field(default_factory=dict)
    risk: dict = field(default_factory=dict)      # entry / stop / targets

    @property
    def rank(self) -> tuple:
        return (STATUS_RANK.get(self.status, 0), self.priority)


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------
# Prominence floor for scipy find_peaks: a swing high/low must stand out from
# its surroundings by at least this fraction of the price to register as a
# structural pivot. 3% filters out day-to-day noise on daily candles while
# keeping every pattern-relevant swing (O'Neil bases are >= 12% deep).
EXTREMA_PROMINENCE_PCT = 0.03


def _local_extrema(values: list[float], order: int = EXTREMA_ORDER):
    """Indices of local maxima (peaks) and minima (valleys) on Close.

    Robust implementation built on ``scipy.signal.find_peaks``:
      * ``distance=order`` enforces the same +/-bar separation the old
        hand-rolled version used (one pivot per ``order``-bar window);
      * ``prominence`` requires each pivot to stand out by at least
        ``EXTREMA_PROMINENCE_PCT`` of the series' price level, filtering
        noise pivots that the naive windowed max/min approach accepted.

    The return contract is unchanged: ``(peaks, valleys)`` as two sorted
    lists of integer bar indices.
    """
    arr = np.asarray(values, dtype=float)
    if arr.size < 2 * order + 1:
        return [], []

    # Scale prominence by the median price so the filter is symbol-agnostic
    # (a $5 stock and a $500 stock get proportionally identical treatment).
    level = float(np.median(arr))
    prominence = max(level * EXTREMA_PROMINENCE_PCT, 1e-9)

    peaks, _ = find_peaks(arr, distance=order, prominence=prominence)
    valleys, _ = find_peaks(-arr, distance=order, prominence=prominence)
    return peaks.tolist(), valleys.tolist()


def _debug_log(detector, metric, value, threshold, passed,
               debug=False, checks=None):
    """One diagnostic line: metric | value vs threshold | [PASS]/[FAIL].

    Always logs at DEBUG via logging; also prints when debug=True for
    single-ticker readability. Appends to checks when given (detectors
    expose the trail via metrics debug_checks in Task 9.4). Returns
    passed so call sites read as ok &= _debug_log(...).
    """
    status = "PASS" if passed else "FAIL"
    line = "[%s] %s: %s vs %s [%s]" % (detector, metric, value,
                                       threshold, status)
    logger.debug(line)
    if debug:
        print(line, flush=True)
    if checks is not None:
        checks.append(line)
    return passed


def _sma(values: list[float], period: int) -> list:
    out: list = [None] * len(values)
    run = 0.0
    for i, v in enumerate(values):
        run += v
        if i >= period:
            run -= values[i - period]
        if i >= period - 1:
            out[i] = run / period
    return out


def _sma_safe(values, period):
    """Gap-aware SMA with leading Nones until the window fills.

    None/non-finite inputs propagate: any window containing one yields
    None at that position (never a synthetic average over gaps).
    Raises ValueError for a non-positive period. Separate from _sma
    (chart overlay inputs are always dense; detectors need strict).
    """
    if not isinstance(period, int) or isinstance(period, bool):
        raise ValueError("period must be a positive integer")
    if period < 1:
        raise ValueError("period must be a positive integer")
    from collections import deque
    from numbers import Real
    out = [None] * len(values)
    window = deque()
    run = 0.0
    for i, v in enumerate(values):
        try:
            fv = float(v)
        except (TypeError, ValueError):
            fv = float("nan")
        if v is None or not isinstance(v, Real) or not isfinite(fv):
            window.clear()
            run = 0.0
            out[i] = None
            continue
        window.append(fv)
        run += fv
        if len(window) > period:
            run -= window.popleft()
        if len(window) == period:
            out[i] = run / period
    return out


def _avg_vs_sma(values, sma_values):
    """Mean(values)/mean(SMA) over shared bars; -1.0 when unavailable.

    Only bars where BOTH value and SMA are present participate. Zero
    overlapping bars, or a non-positive SMA mean, returns -1.0 (never
    a synthetic ratio).
    """
    pairs = []
    for v, s in zip(values, sma_values):
        if v is None or s is None:
            continue
        try:
            fv, fs = float(v), float(s)
        except (TypeError, ValueError):
            continue
        if not isfinite(fv) or not isfinite(fs):
            continue
        pairs.append((fv, fs))
    if not pairs:
        return -1.0
    scale = max(max(abs(v), abs(s)) for v, s in pairs)
    if scale == 0:
        return -1.0
    v_mean = fsum(v / scale for v, _ in pairs) / len(pairs)
    s_mean = fsum(s / scale for _, s in pairs) / len(pairs)
    if s_mean <= 0:
        return -1.0
    return v_mean / s_mean


def _u_shape_ratio(closes, start, end, lip, bottom):
    """U-vs-V score: lower-third fraction x bottom flatness, in [0, 1].

    Classical U-cups score >= ~0.25 (U-sine ~0.45, flat ~0.39);
    sharp V-bottoms score low (V-triangle ~0.23). Returns 0.0 for
    degenerate (lip <= bottom) geometry. Raises ValueError on bad idx.
    """
    n = len(closes)
    if not (0 <= start <= end < n):
        raise ValueError("cup window indices out of range")
    window = list(closes[start:end + 1])
    depth = lip - bottom
    if not window or depth <= 0:
        return 0.0
    floor = bottom + depth / 3.0
    lower_frac = sum(1 for c in window if c <= floor) / len(window)
    mid = window[len(window) // 3:2 * len(window) // 3] or window
    flatness = 1.0 - (max(mid) - min(mid)) / depth
    return max(0.0, min(1.0, lower_frac * max(0.0, flatness)))


def _channel_stats(values):
    """Regression-channel shape: slope_pct / rel_width / r_squared.

    Slope = least-squares drift per bar / window mean; rel_width =
    (max-min)/mean (tight flag < ~8-10%); r_squared = orderliness
    (parallel channel -> high R2; erratic range -> low R2). Fewer
    than 2 bars, non-finite, or zero mean -> all zeros.
    """
    y = np.asarray(list(values), dtype=float)
    if y.ndim != 1 or not np.isfinite(y).all() or y.size < 2:
        return {"slope_pct": 0.0, "rel_width": 0.0, "r_squared": 0.0}
    mean = float(y.mean())
    if mean == 0:
        return {"slope_pct": 0.0, "rel_width": 0.0, "r_squared": 0.0}
    x = np.arange(y.size, dtype=float)
    xm, ym = x.mean(), mean
    denom = float(((x - xm) ** 2).sum())
    if denom:
        slope = float(((x - xm) * (y - ym)).sum() / denom)
    else:
        slope = 0.0
    y_hat = ym + slope * (x - xm)
    ss_tot = float(((y - ym) ** 2).sum())
    ss_res = float(((y - y_hat) ** 2).sum())
    if ss_tot > 0:
        r2 = 1.0 - ss_res / ss_tot
    else:
        r2 = 0.0
    return {"slope_pct": slope / mean,
            "rel_width": float((y.max() - y.min()) / mean),
            "r_squared": max(0.0, min(1.0, r2))}


# ----------------------------------------------------------------------------
# Risk management (Task 2.2) — Entry / Stop Loss / Take Profit
# ----------------------------------------------------------------------------
# Conventions (O'Neil-style position management):
#   * Entry  = the pattern's breakout trigger (pivot). Buy only on a break
#              above it — never inside the base.
#   * Stop   = below the pattern's most relevant support (handle low, second
#              bottom, flag low...), with a small buffer so ordinary noise
#              doesn't shake the position out.
#   * TP1    = conservative first target: the smaller of (a) the measured
#              move — entry + 1x base depth — and (b) a 2:1 reward-to-risk
#              multiple of the stop distance.
#   * TP2    = extended target: the larger of those two levels.
#   * Targets are always ordered TP1 <= TP2. Setups whose first target
#     offers less than MIN_RR reward:risk are flagged via ``rr_ok``.
STOP_BUFFER_PCT = 0.02        # stop sits 2% under support
MEASURED_MOVE_MULT = 1.0      # measured move = entry + 1.0x base depth
RR_TARGET = 2.0               # 2:1 reward-to-risk target
MIN_RR = 1.5                  # setups below this reward:risk get flagged


def compute_risk(entry: float, support: float,
                 base_depth: float | None = None,
                 last_close: float | None = None) -> dict:
    """Build the risk block attached to every actionable PatternMatch.

    Parameters
    ----------
    entry       breakout trigger price (pivot)
    support     structural support the stop-loss hides under
    base_depth  pattern height in dollars (entry - pattern low); when given,
                the measured-move target is entry + base_depth, otherwise it
                falls back to the 2:1 R-multiple.
    last_close  most recent close, used ONLY for the read-only
                ``dist_to_pivot_pct`` readout (how far price sits from the
                pivot). Never affects detection or ranking.
    """
    if entry <= 0 or support <= 0 or support >= entry:
        return {}
    stop = round(support * (1.0 - STOP_BUFFER_PCT), 4)
    risk_per_share = entry - stop

    if base_depth and base_depth > 0:
        measured = entry + base_depth * MEASURED_MOVE_MULT
    else:
        measured = entry + risk_per_share * RR_TARGET
    rr_target = entry + risk_per_share * RR_TARGET

    tp1 = round(min(measured, rr_target), 4)
    tp2 = round(max(measured, rr_target), 4)

    rr = (tp1 - entry) / risk_per_share
    ref_close = last_close if last_close is not None else entry
    return {
        "entry": round(entry, 4),
        "stop_loss": stop,
        "take_profit_1": tp1,
        "take_profit_2": tp2,
        "risk_pct": round(risk_per_share / entry * 100, 2),
        "reward_risk": round(rr, 2),
        "rr_ok": rr >= MIN_RR,
        # Read-only distance readout: how far the last close sits from the
        # pivot (positive = below pivot / still forming; negative = already
        # above it). No detection or ranking logic may depend on this.
        "dist_to_pivot_pct": round((entry - ref_close) / entry * 100, 2),
        "pivot": round(entry, 4),
        "last_close": round(ref_close, 4),
    }


# ----------------------------------------------------------------------------
# 1. Cup & Handle (O'Neil) â€” ported from the original bulk_scanner
# ----------------------------------------------------------------------------
def detect_cup_and_handle(candles: list[dict], debug: bool = False) -> PatternMatch:
    """Classical Cup & Handle (CANSLIM institutional, Task 9.2).

    FOUND needs prior run-up +20%, depth 12-35%, rounded-U >=0.25,
    symmetric lips, 5-25 bar handle in the upper half dropping 2-15%
    but never >50% of cup depth, drying base volume and handle volume
    under the 50-day SMA. Deep cups (35-45%) or soft volume cap at
    DEVELOPING; V-bottoms and deep handles reject.
    """
    closes = [float(c["close"]) for c in candles]
    volumes = [float(c.get("volume") or 0.0) for c in candles]
    n = len(closes)
    last_idx = n - 1
    base = PatternMatch("Cup & Handle", "NO_PATTERN", "No cup-like structure", 5)

    if n < CUP_MIN_SPAN * 2 + PRIOR_TREND_LOOKBACK:
        base.reason = "Not enough history"
        return base

    peaks, valleys = _local_extrema(closes)
    vol_sma50 = _sma_safe(volumes, HANDLE_VOL_SMA_PERIOD)
    best: tuple | None = None
    best_checks: list = []

    for bi in valleys:                       # candidate cup bottom
        bottom = closes[bi]
        for li in peaks:                     # candidate left lip
            if li >= bi:
                continue
            left_lip = closes[li]
            if left_lip <= 0:
                continue
            checks: list = []
            tag = f"C&H li={li} bi={bi}"

            prior_start = max(0, li - PRIOR_TREND_LOOKBACK)
            prior_low = min(closes[prior_start:li]) if li > prior_start else 0.0
            prior_gain = (left_lip / prior_low - 1.0) if prior_low > 0 else 0.0
            prior_ok = _debug_log(tag, "prior_gain",
                                  f"+{prior_gain:.1%}",
                                  f">=+{PRIOR_TREND_MIN_GAIN:.0%}",
                                  prior_gain >= PRIOR_TREND_MIN_GAIN,
                                  False, checks)

            cup_depth = (left_lip - bottom) / left_lip
            depth_dev_ok = CUP_MIN_DEPTH <= cup_depth <= CUP_MAX_DEPTH_VOLATILE
            _debug_log(tag, "cup_depth", f"{cup_depth:.1%}",
                       f"{CUP_MIN_DEPTH:.0%}-{CUP_MAX_DEPTH:.0%} "
                       f"(dev<={CUP_MAX_DEPTH_VOLATILE:.0%})",
                       depth_dev_ok, False, checks)
            if cup_depth > CUP_MAX_DEPTH_VOLATILE:
                reason = f"Cup too deep ({cup_depth:.0%})"
            elif cup_depth < CUP_MIN_DEPTH:
                reason = f"Cup too shallow ({cup_depth:.0%})"
            elif not prior_ok:
                reason = (f"No prior uptrend (+{prior_gain:.0%} only, "
                          f"needs +{PRIOR_TREND_MIN_GAIN:.0%})")
            else:
                reason = ""

            anchors: dict = {"left lip": (li, left_lip), "bottom": (bi, bottom)}
            if not reason:
                span_ok = _debug_log(tag, "cup_span_bars", bi - li,
                                     f"{CUP_MIN_SPAN}-{CUP_MAX_SPAN}",
                                     CUP_MIN_SPAN <= bi - li <= CUP_MAX_SPAN,
                                     False, checks)
                if not span_ok:
                    reason = ("Base too wide" if bi - li > CUP_MAX_SPAN
                              else "Base too short")
                else:
                    rights = [p for p in peaks
                              if bi + RECOVERY_MIN_SPAN <= p <= bi + HANDLE_WINDOW]
                    if not _debug_log(tag, "right_lip_recovery",
                                       f"{len(rights)} candidate(s)",
                                       ">=1 recovery peak", bool(rights),
                                       False, checks):
                        reason = "No right-lip recovery yet"
            if not reason:
                ri = rights[0]
                right_lip = closes[ri]
                anchors["right lip"] = (ri, right_lip)
                lip_ok = _debug_log(tag, "lip_symmetry",
                                    f"{abs(right_lip / left_lip - 1.0):.1%}",
                                    f"within {LIP_SYMMETRY_TOL:.0%}",
                                    abs(right_lip / left_lip - 1.0) <= LIP_SYMMETRY_TOL,
                                    False, checks)
                if not lip_ok:
                    reason = "Lips not symmetric (>5% apart)"
                else:
                    try:
                        u_shape = _u_shape_ratio(closes, li, ri,
                                                 left_lip, bottom)
                    except ValueError:
                        u_shape = 0.0
                    u_ok = _debug_log(tag, "u_shape_ratio", f"{u_shape:.2f}",
                                      f">={CUP_U_SHAPE_MIN:.2f} (rounded-U)",
                                      u_shape >= CUP_U_SHAPE_MIN,
                                      False, checks)
                    if not u_ok:
                        reason = (f"V-bottom rejected (U-shape {u_shape:.2f} "
                                  f"< {CUP_U_SHAPE_MIN:.2f})")

            if not reason:
                seg = closes[ri + 1:min(ri + 1 + HANDLE_WINDOW, n)]
                if not seg:
                    reason = "No handle forming yet"
                else:
                    h_low_idx = ri + 1 + seg.index(min(seg))
                    handle_low = closes[h_low_idx]
                    anchors["handle low"] = (h_low_idx, handle_low)
                    drop = (right_lip - handle_low) / right_lip
                    cup_height = right_lip - bottom
                    handle_len = h_low_idx - ri
                    handle_frac = ((right_lip - handle_low) / cup_height
                                   if cup_height > 0 else 1.0)
                    midpoint = bottom + 0.5 * cup_height
                    drop_ok = _debug_log(tag, "handle_drop", f"{drop:.1%}",
                                         f"{HANDLE_MIN_DROP:.0%}-{HANDLE_MAX_DROP:.0%}",
                                         HANDLE_MIN_DROP <= drop <= HANDLE_MAX_DROP,
                                         False, checks)
                    upper_ok = _debug_log(tag, "handle_above_midpoint",
                                          f"{handle_low:.2f}",
                                          f"> {midpoint:.2f} (upper half)",
                                          handle_low > midpoint,
                                          False, checks)
                    len_ok = _debug_log(tag, "handle_len_bars", handle_len,
                                        f"{HANDLE_MIN_LEN}-{HANDLE_MAX_LEN}",
                                        HANDLE_MIN_LEN <= handle_len <= HANDLE_MAX_LEN,
                                        False, checks)
                    frac_ok = _debug_log(tag, "handle_vs_cup_depth",
                                         f"{handle_frac:.0%}",
                                         f"<={HANDLE_MAX_CUP_FRACTION:.0%} of cup",
                                         handle_frac <= HANDLE_MAX_CUP_FRACTION,
                                         False, checks)
                    if not drop_ok:
                        reason = (f"Handle drop too deep ({drop:.0%})"
                                  if drop > HANDLE_MAX_DROP
                                  else f"Handle too flat ({drop:.0%})")
                    elif not upper_ok:
                        reason = "Handle reached too deep into the cup"
                    elif not len_ok:
                        reason = (f"Handle too long ({handle_len} bars)"
                                  if handle_len > HANDLE_MAX_LEN
                                  else f"Handle too short ({handle_len} bars)")
                    elif not frac_ok:
                        reason = (f"Handle exceeds {HANDLE_MAX_CUP_FRACTION:.0%} "
                                  f"of cup depth ({handle_frac:.0%})")
                    elif last_idx - h_low_idx > HANDLE_RECENCY:
                        _debug_log(tag, "handle_recency_bars",
                                   last_idx - h_low_idx,
                                   f"<={HANDLE_RECENCY}", False, False, checks)
                        reason = "Handle too old (not a live setup)"
                    elif closes[last_idx] <= handle_low:
                        _debug_log(tag, "handle_recency_bars",
                                   last_idx - h_low_idx,
                                   f"<={HANDLE_RECENCY}", True, False, checks)
                        _debug_log(tag, "recovery_above_handle_low",
                                   f"{closes[last_idx]:.2f}",
                                   f"> {handle_low:.2f}", False, False, checks)
                        reason = "No recovery after handle pullback yet"
                    else:
                        _debug_log(tag, "handle_recency_bars",
                                   last_idx - h_low_idx,
                                   f"<={HANDLE_RECENCY}", True, False, checks)
                        _debug_log(tag, "recovery_above_handle_low",
                                   f"{closes[last_idx]:.2f}",
                                   f"> {handle_low:.2f}", True, False, checks)
                        half = max(1, (bi - li) // 2)
                        first = volumes[li:li + half]
                        second = volumes[max(bi - half + 1, li):bi + 1]
                        f_avg = sum(first) / len(first) if first else 0.0
                        s_avg = sum(second) / len(second) if second else 0.0
                        base_dry = (s_avg / f_avg) if f_avg > 0 else 1.0
                        base_dry_ok = _debug_log(
                            tag, "cup_base_dry_ratio", f"{base_dry:.2f}x",
                            "<=1.00x (dev<=1.15x)", base_dry <= 1.15,
                            False, checks)
                        handle_seg = volumes[ri + 1:h_low_idx + 1]
                        sma_seg = vol_sma50[ri + 1:h_low_idx + 1]
                        vol_vs_sma = _avg_vs_sma(handle_seg, sma_seg)
                        vol_ok = _debug_log(
                            tag, "handle_vol_vs_sma50", f"{vol_vs_sma:.2f}x",
                            f"<{HANDLE_VOL_MAX_RATIO:.2f}x "
                            f"(dev<{HANDLE_VOL_DEV_RATIO:.2f}x)",
                            0 <= vol_vs_sma < HANDLE_VOL_MAX_RATIO,
                            False, checks)
                        vol_dev_ok = (0 <= vol_vs_sma < HANDLE_VOL_DEV_RATIO)
                        if vol_vs_sma < 0:
                            reason = "Not enough volume history for SMA50"
                        elif not base_dry_ok:
                            reason = (f"Base volume not drying "
                                      f"({base_dry:.2f}x)")
                        else:
                            cup_vol = volumes[li:ri + 1]
                            cup_avg = (sum(cup_vol) / len(cup_vol)
                                       if cup_vol else 0.0)
                            handle_avg = (sum(handle_seg) / len(handle_seg)
                                          if handle_seg else 0.0)
                            vol_ratio = ((handle_avg / cup_avg)
                                         if cup_avg > 0 else 1.0)
                            metrics = {
                                "cup_depth_pct": cup_depth * 100,
                                "handle_drop_pct": drop * 100,
                                "handle_len_bars": handle_len,
                                "handle_vs_cup_pct": handle_frac * 100,
                                "u_shape_ratio": round(u_shape, 3),
                                "base_dry_ratio": round(base_dry, 3),
                                "handle_vol_vs_sma50": round(vol_vs_sma, 3),
                                "vol_ratio": vol_ratio,
                                "prior_gain_pct": prior_gain * 100,
                            }
                            levels = [
                                ("left lip", li, ri, left_lip),
                                ("pivot", ri, last_idx, right_lip),
                            ]
                            deep_volatile = cup_depth > CUP_MAX_DEPTH
                            if vol_ok and not deep_volatile and base_dry <= 1.0:
                                m = PatternMatch(
                                    "Cup & Handle", "FOUND",
                                    "Cup & Handle found — handle forming perfectly",
                                    5, anchors, levels, metrics,
                                    compute_risk(right_lip, handle_low,
                                                 cup_height,
                                                 closes[last_idx]))
                                score = 4
                            elif vol_dev_ok or deep_volatile:
                                why = []
                                if deep_volatile:
                                    why.append(f"deep cup {cup_depth:.0%}")
                                if not vol_ok:
                                    why.append(f"vol {vol_vs_sma:.2f}x")
                                if base_dry > 1.0:
                                    why.append(f"base {base_dry:.2f}x")
                                m = PatternMatch(
                                    "Cup & Handle", "DEVELOPING",
                                    "Handle developing — " + ", ".join(why),
                                    5, anchors, levels, metrics,
                                    compute_risk(right_lip, handle_low,
                                                 cup_height,
                                                 closes[last_idx]))
                                score = 3
                            else:
                                m = PatternMatch(
                                    "Cup & Handle", "NO_PATTERN",
                                    "Volume not drying up "
                                    f"({vol_vs_sma:.2f}x SMA50)",
                                    5, anchors, levels, metrics)
                                score = 2
                            if best is None or score > best[0]:
                                best = (score, m)
                                best_checks = list(checks)
                            continue

            if best is None or 2 > best[0]:
                best = (2, PatternMatch(
                    "Cup & Handle", "NO_PATTERN", reason, 5, anchors, [],
                    {"cup_depth_pct": cup_depth * 100,
                     "prior_gain_pct": prior_gain * 100}))
                best_checks = list(checks)

    if debug and best is not None:
        print(f"[Cup & Handle] evaluated {len(peaks)} peaks x "
              f"{len(valleys)} valleys; best: {best[1].status} — "
              f"{best[1].reason}", flush=True)
        for line in best_checks:
            print(line, flush=True)
    return best[1] if best else base




# ----------------------------------------------------------------------------
# 2. Double Bottom (O'Neil-style W)
# ----------------------------------------------------------------------------
def detect_double_bottom(candles: list[dict]) -> PatternMatch:
    closes = [float(c["close"]) for c in candles]
    n = len(closes)
    last_idx = n - 1
    base = PatternMatch("Double Bottom", "NO_PATTERN",
                        "No double-bottom structure", 4)
    if n < DB_WINDOW:
        base.reason = "Not enough history"
        return base

    start = n - DB_WINDOW
    win = closes[start:]
    peaks, valleys = _local_extrema(win)
    valleys = [start + v for v in valleys]
    peaks = [start + p for p in peaks]

    if len(valleys) < 2:
        base.reason = "Not enough swing lows"
        return base

    best: PatternMatch | None = None

    for b1 in valleys:
        bottom1 = closes[b1]
        highs_before = [p for p in peaks if p < b1]
        if not highs_before:
            continue
        base_top = max(closes[p] for p in highs_before)
        depth = (base_top - bottom1) / base_top
        if not (DB_MIN_DEPTH <= depth <= DB_MAX_DEPTH):
            continue
        for b2 in valleys:                   # second bottom
            if b2 <= b1 + DB_MIN_GAP or b2 > last_idx - 2:
                continue
            bottom2 = closes[b2]
            if abs(bottom2 / bottom1 - 1.0) > DB_BOTTOM_TOL:
                continue
            mids = [p for p in peaks if b1 < p < b2]
            if not mids:
                continue
            mid_i = max(mids, key=lambda p: closes[p])
            mid = closes[mid_i]
            if mid / bottom1 - 1.0 < DB_MID_RALLY_MIN:
                continue
            anchors = {"base top": (highs_before[0], base_top),
                       "bottom 1": (b1, bottom1),
                       "middle peak": (mid_i, mid),
                       "bottom 2": (b2, bottom2)}
            levels = [("neckline", mid_i, last_idx, mid)]
            rally = closes[last_idx] / bottom2 - 1.0
            metrics = {"depth_pct": depth * 100,
                       "mid_rally_pct": (mid / bottom1 - 1.0) * 100,
                       "recovery_pct": rally * 100}
            if rally >= DB_RECOVERY_MIN and last_idx - b2 <= DB_RECENCY:
                m = PatternMatch("Double Bottom", "FOUND",
                                 "Double bottom confirmed — rallying off "
                                 "second low", 4, anchors, levels, metrics,
                                 compute_risk(mid, min(bottom1, bottom2),
                                            mid - min(bottom1, bottom2)))
            elif rally >= 0.02:
                m = PatternMatch("Double Bottom", "DEVELOPING",
                                 "Double bottom developing — early recovery "
                                 "off second low", 4, anchors, levels, metrics,
                                 compute_risk(mid, min(bottom1, bottom2),
                                            mid - min(bottom1, bottom2)))
            else:
                continue
            if best is None or m.rank > best.rank:
                best = m
    return best or base


# ----------------------------------------------------------------------------
# 3. Ascending Triangle
# ----------------------------------------------------------------------------
def detect_ascending_triangle(candles: list[dict]) -> PatternMatch:
    closes = [float(c["close"]) for c in candles]
    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    n = len(closes)
    last_idx = n - 1
    base = PatternMatch("Ascending Triangle", "NO_PATTERN",
                        "No ascending-triangle structure", 3)
    if n < AT_WINDOW + 10:
        base.reason = "Not enough history"
        return base

    start = n - AT_WINDOW
    win_highs = highs[start:]
    resistance = max(win_highs)
    res_idx = start + win_highs.index(resistance)

    touches = [start + i for i, h in enumerate(win_highs)
               if h >= resistance * (1.0 - AT_TOUCH_TOL)]
    clusters, prev = 0, -99
    for t in touches:
        if t - prev > 5:
            clusters += 1
        prev = t

    third = AT_WINDOW // 3
    low_start = min(lows[start:start + third])
    low_end = min(lows[n - third:])
    low_rise = low_end / low_start - 1.0

    metrics = {"resistance": round(resistance, 2), "touches": clusters,
               "low_rise_pct": low_rise * 100}
    anchors = {"resistance high": (res_idx, resistance),
               "early low": (start + lows[start:start + third].index(low_start),
                             low_start),
               "recent low": (n - 1 - lows[n - third:][::-1].index(low_end),
                              low_end)}
    levels = [("resistance", res_idx, last_idx, resistance)]

    if clusters < AT_MIN_TOUCHES:
        base.reason = "Too few resistance touches"
        return base
    if low_rise < AT_LOW_RISE_MIN:
        base.reason = f"Lows not rising ({low_rise:+.1%})"
        return base

    if closes[last_idx] >= resistance * AT_NEAR_RESISTANCE:
        return PatternMatch("Ascending Triangle", "FOUND",
                            "Ascending triangle â€” coiling just under "
                            "resistance, breakout watch", 3,
                            anchors, levels, metrics,
                            compute_risk(resistance, low_end,
                                         resistance - low_start))
    if closes[last_idx] >= resistance * AT_MID_RANGE:
        return PatternMatch("Ascending Triangle", "DEVELOPING",
                            "Ascending triangle forming â€” rising lows into "
                            "flat resistance", 3, anchors, levels, metrics,
                            compute_risk(resistance, low_end,
                                         resistance - low_start))
    base.reason = "Triangle valid but price too far below resistance"
    return base


# ----------------------------------------------------------------------------
# 4. Bull Flag
# ----------------------------------------------------------------------------
def detect_bull_flag(candles: list[dict], debug: bool = False) -> PatternMatch:
    """Bullish Flag: vertical pole + orderly consolidation (Task 9.3).

    FOUND needs a +15% pole in 5-15 bars on >=1.5x SMA20/50 volume, a
    5-20 bar flag retracing <=38.2% of the pole in a tight (<=10%
    wide) parallel-or-slightly-down channel, progressive volume dry-up,
    and a close in the top half of the flag. Retrace/width/volume
    near-misses (<=50% / <=15% / <=1.10x) cap at DEVELOPING; deeper
    retraces, wide/steep channels, or missing pole expansion reject.
    """
    closes = [float(c["close"]) for c in candles]
    volumes = [float(c.get("volume") or 0.0) for c in candles]
    n = len(closes)
    last_idx = n - 1
    base = PatternMatch("Bull Flag", "NO_PATTERN", "No bull-flag structure", 3)
    search_from = max(POLE_MAX_SPAN, n - POLE_RECENCY)
    vol_sma20 = _sma_safe(volumes, POLE_VOL_SMA_FAST)
    vol_sma50 = _sma_safe(volumes, POLE_VOL_SMA_SLOW)
    best: tuple | None = None
    best_checks: list = []
    tag = "BullFlag"
    deepest: list = []   # trail of the candidate that passed the most gates

    def _note(chk: list) -> None:
        nonlocal deepest
        if sum(line.endswith("[PASS]") for line in chk) > \
                sum(line.endswith("[PASS]") for line in deepest):
            deepest = list(chk)
    for j in range(n - 1, search_from - 1, -1):          # pole top
        for span in range(POLE_MIN_SPAN, POLE_MAX_SPAN + 1):
            i = j - span
            if i < 0:
                continue
            gain = closes[j] / closes[i] - 1.0
            if gain < POLE_MIN_GAIN:
                continue
            flag_len = last_idx - j
            if not (FLAG_MIN_LEN <= flag_len <= FLAG_MAX_LEN):
                continue
            checks: list = []
            _debug_log(tag, f"pole_gain i={i} j={j}", f"+{gain:.1%}",
                       f">=+{POLE_MIN_GAIN:.0%}", True, False, checks)
            _debug_log(tag, f"flag_len j={j}", flag_len,
                       f"{FLAG_MIN_LEN}-{FLAG_MAX_LEN}", True, False, checks)
            flag = closes[j + 1:]
            flag_low = min(flag)
            f_low_idx = j + 1 + flag.index(flag_low)
            pole_range = closes[j] - closes[i]
            retrace = ((closes[j] - flag_low) / pole_range
                       if pole_range > 0 else 1.0)
            retrace_found_ok = retrace <= FLAG_RETRACE_FOUND
            retrace_dev_ok = retrace <= FLAG_RETRACE_DEV
            _debug_log(tag, "retrace_vs_pole", f"{retrace:.1%}",
                       f"FOUND<={FLAG_RETRACE_FOUND:.1%} "
                       f"DEV<={FLAG_RETRACE_DEV:.0%}",
                       retrace_dev_ok, False, checks)
            if not retrace_dev_ok:
                _note(checks)
                continue
            pole_seg = volumes[i:j + 1]
            # Baseline = SMA *before* the pole (index i-1), per spec:
            # "pole volume above the 20/50-day average". Comparing against
            # the SMA *during* the pole dilutes the ratio (the average rises
            # with the pole itself), rejecting genuinely expanding poles.
            pole_avg = (sum(pole_seg) / len(pole_seg)) if pole_seg else 0.0
            b20 = vol_sma20[i - 1] if i >= 1 else None
            b50 = vol_sma50[i - 1] if i >= 1 else None
            pole_vs_20 = ((pole_avg / b20)
                          if b20 is not None and b20 > 0 else -1.0)
            pole_vs_50 = ((pole_avg / b50)
                          if b50 is not None and b50 > 0 else -1.0)
            pole_vol_ok = ((0 <= pole_vs_20
                            and pole_vs_20 >= POLE_VOL_MIN_RATIO)
                           or (0 <= pole_vs_50
                               and pole_vs_50 >= POLE_VOL_MIN_RATIO))
            _debug_log(tag, "pole_vol_vs_sma20", f"{pole_vs_20:.2f}x",
                       f">={POLE_VOL_MIN_RATIO:.1f}x",
                       pole_vs_20 >= POLE_VOL_MIN_RATIO
                       if pole_vs_20 >= 0 else False, False, checks)
            _debug_log(tag, "pole_vol_vs_sma50", f"{pole_vs_50:.2f}x",
                       f">={POLE_VOL_MIN_RATIO:.1f}x",
                       pole_vs_50 >= POLE_VOL_MIN_RATIO
                       if pole_vs_50 >= 0 else False, False, checks)
            if pole_vs_20 < 0 and pole_vs_50 < 0:
                _note(checks)
                continue
            if not pole_vol_ok:
                _note(checks)
                continue
            ch = _channel_stats(flag)
            width_dev_ok = ch["rel_width"] <= FLAG_MAX_WIDTH_DEV
            _debug_log(tag, "flag_channel_width", f"{ch['rel_width']:.1%}",
                       f"FOUND<={FLAG_MAX_WIDTH:.0%} "
                       f"DEV<={FLAG_MAX_WIDTH_DEV:.0%}",
                       width_dev_ok, False, checks)
            if not width_dev_ok:
                _note(checks)
                continue
            slope_ok = FLAG_SLOPE_MIN <= ch["slope_pct"] <= FLAG_SLOPE_MAX
            _debug_log(tag, "flag_slope_per_bar", f"{ch['slope_pct']:+.4f}",
                       f"{FLAG_SLOPE_MIN:+.3f}..{FLAG_SLOPE_MAX:+.3f}",
                       slope_ok, False, checks)
            if not slope_ok:
                _note(checks)
                continue
            half = max(1, len(flag) // 2)
            f_vol = volumes[j + 1:j + 1 + half]
            s_vol = volumes[j + 1 + half:]
            f_avg = (sum(f_vol) / len(f_vol)) if f_vol else 0.0
            s_avg = (sum(s_vol) / len(s_vol)) if s_vol else 0.0
            dry_ratio = (s_avg / f_avg) if f_avg > 0 else 1.0
            dry_ok = _debug_log(tag, "flag_progressive_dry",
                                f"{dry_ratio:.2f}x",
                                f"<={FLAG_DRY_MAX_RATIO:.2f}x",
                                dry_ratio <= FLAG_DRY_MAX_RATIO,
                                False, checks)
            pole_vol = volumes[i:j + 1]
            flag_vol = volumes[j + 1:]
            pole_avg = sum(pole_vol) / len(pole_vol) if pole_vol else 0.0
            flag_avg = sum(flag_vol) / len(flag_vol) if flag_vol else 0.0
            vol_ratio = (flag_avg / pole_avg) if pole_avg > 0 else 1.0
            vol_dry_ok = _debug_log(tag, "flag_vol_vs_pole",
                                    f"{vol_ratio:.2f}x",
                                    f"<={VOL_FLAG_MAX_RATIO:.2f}x "
                                    f"(dev<={VOL_FLAG_DEV_RATIO:.2f}x)",
                                    vol_ratio <= VOL_FLAG_DEV_RATIO,
                                    False, checks)
            if not vol_dry_ok:
                _note(checks)
                continue

            anchors = {"pole start": (i, closes[i]),
                       "pole top": (j, closes[j]),
                       "flag low": (f_low_idx, flag_low)}
            levels = [("pole support", i, last_idx, closes[i])]
            chan_w = ch["rel_width"] * 100
            metrics = {"pole_gain_pct": gain * 100,
                       "retrace_pct": retrace * 100,
                       "pole_vol_vs_sma20": round(pole_vs_20, 3),
                       "pole_vol_vs_sma50": round(pole_vs_50, 3),
                       "channel_width_pct": round(chan_w, 2),
                       "channel_slope_pct": round(ch["slope_pct"] * 100, 3),
                       "channel_r2": round(ch["r_squared"], 3),
                       "dry_ratio_2nd_vs_1st": round(dry_ratio, 3),
                       "vol_ratio": vol_ratio}

            in_top_half = closes[last_idx] >= (closes[j] + flag_low) / 2.0
            _debug_log(tag, "close_in_top_half", f"{closes[last_idx]:.2f}",
                       f">= {(closes[j] + flag_low) / 2.0:.2f}",
                       in_top_half, False, checks)
            width_found_ok = ch["rel_width"] <= FLAG_MAX_WIDTH
            found_gates = (retrace_found_ok and width_found_ok and dry_ok
                           and vol_ratio <= VOL_FLAG_MAX_RATIO and in_top_half)
            dev_gates = (vol_ratio <= VOL_FLAG_DEV_RATIO
                         and in_top_half and dry_ok)
            if found_gates:
                m = PatternMatch("Bull Flag", "FOUND",
                                 "Bull flag — tight consolidation on drying "
                                 "volume after strong pole", 3,
                                 anchors, levels, metrics,
                                 compute_risk(closes[j], flag_low,
                                              closes[j] - flag_low,
                                              closes[last_idx]))
            elif dev_gates:
                why = []
                if not retrace_found_ok:
                    why.append(f"retrace {retrace:.0%}")
                if not width_found_ok:
                    why.append(f"width {chan_w:.1f}%")
                if not in_top_half:
                    why.append("below mid-flag")
                if not dry_ok:
                    why.append(f"dry {dry_ratio:.2f}x")
                if vol_ratio > VOL_FLAG_MAX_RATIO:
                    why.append(f"vol {vol_ratio:.2f}x")
                m = PatternMatch("Bull Flag", "DEVELOPING",
                                 "Bull flag developing — "
                                 + ", ".join(why), 3,
                                 anchors, levels, metrics,
                                 compute_risk(closes[j], flag_low,
                                              closes[j] - flag_low,
                                              closes[last_idx]))
            else:
                _note(checks)
                continue
            score = (STATUS_RANK[m.status], j)           # prefer latest pole
            if best is None or score > best[0]:
                best = (score, m)
                best_checks = list(checks)
    if debug and best is not None:
        print(f"[Bull Flag] best: {best[1].status} — {best[1].reason}",
              flush=True)
        for line in best_checks:
            print(line, flush=True)
    if debug and best is None and deepest:
        print("[Bull Flag] no match — deepest candidate trail:", flush=True)
        for line in deepest:
            print(line, flush=True)
    base.metrics = {"debug_checks": deepest}
    return best[1] if best else base

def detect_flat_base(candles: list[dict]) -> PatternMatch:
    closes = [float(c["close"]) for c in candles]
    n = len(closes)
    last_idx = n - 1
    base = PatternMatch("Flat Base", "NO_PATTERN", "No flat-base structure", 2)
    if n < FB_MIN_LEN + FB_PRIOR_LOOKBACK // 2:
        base.reason = "Not enough history"
        return base

    for length in (FB_MAX_LEN, FB_MIN_LEN):
        start = n - length
        win = closes[start:]
        base_high = max(win)
        base_low = min(win)
        depth = (base_high - base_low) / base_high
        if not (FB_MIN_DEPTH <= depth <= FB_MAX_DEPTH):
            continue
        prior_start = max(0, start - FB_PRIOR_LOOKBACK)
        prior_low = min(closes[prior_start:start]) if start > prior_start else 0.0
        prior_gain = (base_high / prior_low - 1.0) if prior_low > 0 else 0.0
        if prior_gain < FB_PRIOR_TREND:
            continue
        high_idx = start + win.index(base_high)
        low_idx = start + win.index(base_low)
        anchors = {"base high": (high_idx, base_high),
                   "base low": (low_idx, base_low)}
        levels = [("base top", high_idx, last_idx, base_high),
                  ("base floor", low_idx, last_idx, base_low)]
        metrics = {"depth_pct": depth * 100, "prior_gain_pct": prior_gain * 100,
                   "length_bars": length}
        if closes[last_idx] >= base_high * FB_NEAR_HIGH:
            return PatternMatch("Flat Base", "FOUND",
                                "Flat base — holding near highs after prior "
                                "run-up, breakout watch", 2,
                                anchors, levels, metrics,
                                compute_risk(base_high, base_low,
                                             base_high - base_low))
        if closes[last_idx] >= base_high * FB_NEAR_HIGH_DEV:
            return PatternMatch("Flat Base", "DEVELOPING",
                                "Flat base developing — tight range, needs to "
                                "drift toward the highs", 2,
                                anchors, levels, metrics,
                                compute_risk(base_high, base_low,
                                             base_high - base_low))
        base.reason = "Flat range valid but price too far below base high"
        return base
    base.reason = "No tight flat range (or no prior uptrend)"
    return base


# ----------------------------------------------------------------------------
# Aggregator
# ----------------------------------------------------------------------------
DETECTORS = (detect_cup_and_handle, detect_double_bottom,
             detect_ascending_triangle, detect_bull_flag, detect_flat_base)


def evaluate_all(candles: list[dict], debug: bool = False) -> tuple:
    """Run every detector; return (best_match, all_results).

    The best match prefers FOUND over DEVELOPING, then the higher-priority
    (more significant) layout. (None, []) only for empty input.
    debug=True forwards to the Task 9.2/9.3 detectors so a single-ticker
    run prints the full metric trail; other detectors ignore the flag.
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
    best = max(results, key=lambda m: m.rank)
    return best, results


# ----------------------------------------------------------------------------
# Standalone verification (Task 9.5): python patterns.py [--live SYMBOL]
# ----------------------------------------------------------------------------
def _synthetic_cup_and_handle():
    """U-cup + handle fixture (mirrors test_patterns.py)."""
    import math
    n_pre, n_cup, n_handle = 80, 90, 12
    out = []

    def cup_fn(i):
        if i < n_pre:
            return 100 + i * 0.5
        if i < n_pre + n_cup:
            t = (i - n_pre) / n_cup
            return 140.0 - 27.8 * math.sin(math.pi * t)
        t = i - n_pre - n_cup
        if t < 8:
            return 140.0 - t * 1.0
        return 131.0 + (t - 8) * 1.0

    total = n_pre + n_cup + n_handle
    for i in range(total):
        c = cup_fn(i)
        vol = 1_500_000 if i < n_pre + n_cup else 600_000
        out.append({"date": f"d{i:03d}", "open": c * 0.995,
                    "high": c * 1.008, "low": c * 0.992,
                    "close": c, "volume": vol})
    return out


def _synthetic_bull_flag():
    """Pole-on-expansion + tight drying flag fixture (mirrors tests)."""
    out = []

    def flag_fn(i):
        if i < 200:
            return 100 + i * 0.1
        if i < 212:
            return 120 + (i - 200) * 2.2
        t = i - 212
        if t < 8:
            return 144.2 - 0.4 * t
        return 141.0 + (t - 8) * 0.25

    def flag_vol(i):
        if i < 200:
            return 800_000
        if i < 212:
            return 2_500_000
        return 800_000 if (i - 212) < 9 else 600_000

    for i in range(230):
        c = flag_fn(i)
        out.append({"date": f"d{i:03d}", "open": c * 0.995,
                    "high": c * 1.008, "low": c * 0.992,
                    "close": c, "volume": flag_vol(i)})
    return out


def _run_debug_block(title, candles):
    print(f"\n===== {title} ({len(candles)} bars) =====", flush=True)
    best, results = evaluate_all(candles, debug=True)
    for r in results:
        line = f"  {r.name:<20} {r.status:<10} {r.reason}"
        dist = (r.risk or {}).get("dist_to_pivot_pct")
        if dist is not None:
            line += (f" | {abs(dist):.1f}% "
                     f"{'below pivot' if dist > 0 else 'above pivot'}")
        print(line, flush=True)
    if best is not None:
        print(f"  --> BEST: {best.name} {best.status} — {best.reason}",
              flush=True)
    return best


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 3 and sys.argv[1] == "--live":
        symbol = sys.argv[2].upper()
        print(f"[patterns] live debug scan: {symbol}", flush=True)
        try:
            from bulk_scanner import fetch_histories_sync
            histories = fetch_histories_sync([symbol])
            live = histories.get(symbol, [])
        except Exception as exc:
            print(f"[patterns] live fetch failed: {exc}", flush=True)
            live = []
        if not live:
            print("[patterns] no live candles; falling back to synthetic",
                  flush=True)
            _run_debug_block("synthetic Cup & Handle",
                             _synthetic_cup_and_handle())
            _run_debug_block("synthetic Bull Flag", _synthetic_bull_flag())
        else:
            _run_debug_block(f"live {symbol}", live)
    else:
        _run_debug_block("synthetic Cup & Handle",
                         _synthetic_cup_and_handle())
        _run_debug_block("synthetic Bull Flag", _synthetic_bull_flag())
        print("\nTip: python patterns.py --live AAPL", flush=True)

