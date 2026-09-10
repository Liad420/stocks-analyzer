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

# Cup & Handle (O'Neil)
PRIOR_TREND_LOOKBACK   = 60
PRIOR_TREND_MIN_GAIN   = 0.15
CUP_MIN_DEPTH          = 0.12
CUP_MAX_DEPTH          = 0.33
LIP_SYMMETRY_TOL       = 0.05
CUP_MIN_SPAN           = 30
CUP_MAX_SPAN           = 200
RECOVERY_MIN_SPAN      = 10
HANDLE_WINDOW          = 60
HANDLE_MIN_DROP        = 0.02
HANDLE_MAX_DROP        = 0.15
HANDLE_SHOULDER        = 0.20
HANDLE_RECENCY         = 10
VOL_HANDLE_MAX_RATIO   = 1.00
VOL_DEVELOPING_RATIO   = 1.15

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

# Bull Flag
POLE_MIN_GAIN          = 0.18
POLE_MIN_SPAN          = 5
POLE_MAX_SPAN          = 15
POLE_RECENCY           = 45     # pole top no older than this many bars
FLAG_MIN_LEN           = 4
FLAG_MAX_LEN           = 25
FLAG_MAX_RETRACE       = 0.60   # flag retrace <= 60% of the pole
FLAG_MIN_RETRACE       = 0.12
VOL_FLAG_MAX_RATIO     = 0.95   # flag volume must dry vs pole volume
VOL_FLAG_DEV_RATIO     = 1.10   # near-miss tolerance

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
                 base_depth: float | None = None) -> dict:
    """Build the risk block attached to every actionable PatternMatch.

    Parameters
    ----------
    entry       breakout trigger price (pivot)
    support     structural support the stop-loss hides under
    base_depth  pattern height in dollars (entry - pattern low); when given,
                the measured-move target is entry + base_depth, otherwise it
                falls back to the 2:1 R-multiple.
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
    return {
        "entry": round(entry, 4),
        "stop_loss": stop,
        "take_profit_1": tp1,
        "take_profit_2": tp2,
        "risk_pct": round(risk_per_share / entry * 100, 2),
        "reward_risk": round(rr, 2),
        "rr_ok": rr >= MIN_RR,
    }


# ----------------------------------------------------------------------------
# 1. Cup & Handle (O'Neil) â€” ported from the original bulk_scanner
# ----------------------------------------------------------------------------
def detect_cup_and_handle(candles: list[dict]) -> PatternMatch:
    closes = [float(c["close"]) for c in candles]
    volumes = [float(c.get("volume") or 0.0) for c in candles]
    n = len(closes)
    last_idx = n - 1
    base = PatternMatch("Cup & Handle", "NO_PATTERN", "No cup-like structure", 5)

    if n < CUP_MIN_SPAN * 2 + PRIOR_TREND_LOOKBACK:
        base.reason = "Not enough history"
        return base

    peaks, valleys = _local_extrema(closes)
    best: tuple | None = None

    for bi in valleys:                       # candidate cup bottom
        bottom = closes[bi]
        for li in peaks:                     # candidate left lip
            if li >= bi:
                continue
            left_lip = closes[li]
            if left_lip <= 0:
                continue

            prior_start = max(0, li - PRIOR_TREND_LOOKBACK)
            prior_low = min(closes[prior_start:li]) if li > prior_start else 0.0
            prior_gain = (left_lip / prior_low - 1.0) if prior_low > 0 else 0.0
            prior_ok = prior_gain >= PRIOR_TREND_MIN_GAIN

            cup_depth = (left_lip - bottom) / left_lip
            depth_ok = CUP_MIN_DEPTH <= cup_depth <= CUP_MAX_DEPTH
            if not depth_ok:
                reason = (f"Cup too deep ({cup_depth:.0%})"
                          if cup_depth > CUP_MAX_DEPTH
                          else f"Cup too shallow ({cup_depth:.0%})")
            elif not prior_ok:
                reason = (f"No prior uptrend (+{prior_gain:.0%} only, "
                          f"needs +{PRIOR_TREND_MIN_GAIN:.0%})")
            else:
                reason = ""

            anchors: dict = {"left lip": (li, left_lip), "bottom": (bi, bottom)}
            if not reason:
                span_ok = CUP_MIN_SPAN <= bi - li <= CUP_MAX_SPAN
                if not span_ok:
                    reason = ("Base too wide" if bi - li > CUP_MAX_SPAN
                              else "Base too short")
                else:
                    rights = [p for p in peaks
                              if bi + RECOVERY_MIN_SPAN <= p <= bi + HANDLE_WINDOW]
                    if not rights:
                        reason = "No right-lip recovery yet"
            if not reason:
                ri = rights[0]
                right_lip = closes[ri]
                anchors["right lip"] = (ri, right_lip)
                if abs(right_lip / left_lip - 1.0) > LIP_SYMMETRY_TOL:
                    reason = "Lips not symmetric (>5% apart)"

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
                    if not (HANDLE_MIN_DROP <= drop <= HANDLE_MAX_DROP):
                        reason = (f"Handle drop too deep ({drop:.0%})"
                                  if drop > HANDLE_MAX_DROP
                                  else f"Handle too flat ({drop:.0%})")
                    elif handle_low <= bottom + HANDLE_SHOULDER * cup_height:
                        reason = "Handle reached too deep into the cup"
                    elif last_idx - h_low_idx > HANDLE_RECENCY:
                        reason = "Handle too old (not a live setup)"
                    elif closes[last_idx] <= handle_low:
                        reason = "No recovery after handle pullback yet"
                    else:
                        cup_vol = volumes[li:ri + 1]
                        handle_vol = volumes[ri + 1:h_low_idx + 1]
                        cup_avg = sum(cup_vol) / len(cup_vol) if cup_vol else 0.0
                        handle_avg = (sum(handle_vol) / len(handle_vol)
                                      if handle_vol else 0.0)
                        vol_ratio = (handle_avg / cup_avg) if cup_avg > 0 else 1.0
                        metrics = {
                            "cup_depth_pct": cup_depth * 100,
                            "handle_drop_pct": drop * 100,
                            "vol_ratio": vol_ratio,
                            "prior_gain_pct": prior_gain * 100,
                        }
                        levels = [
                            ("left lip", li, ri, left_lip),
                            ("pivot", ri, last_idx, right_lip),
                        ]
                        if vol_ratio < VOL_HANDLE_MAX_RATIO:
                            m = PatternMatch(
                                "Cup & Handle", "FOUND",
                                "Cup & Handle found — handle forming perfectly",
                                5, anchors, levels, metrics,
                                compute_risk(right_lip, handle_low,
                                             cup_height))
                            score = 4
                        elif vol_ratio < VOL_DEVELOPING_RATIO:
                            m = PatternMatch(
                                "Cup & Handle", "DEVELOPING",
                                "Handle developing — volume not fully dry "
                                f"({vol_ratio:.2f}x)", 5, anchors, levels, metrics,
                                compute_risk(right_lip, handle_low,
                                             cup_height))
                            score = 3
                        else:
                            m = PatternMatch(
                                "Cup & Handle", "NO_PATTERN",
                                f"Volume not drying up ({vol_ratio:.2f}x)",
                                5, anchors, levels, metrics)
                            score = 2
                        if best is None or score > best[0]:
                            best = (score, m)
                        continue

            if best is None or 2 > best[0]:
                best = (2, PatternMatch(
                    "Cup & Handle", "NO_PATTERN", reason, 5, anchors, [],
                    {"cup_depth_pct": cup_depth * 100,
                     "prior_gain_pct": prior_gain * 100}))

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
def detect_bull_flag(candles: list[dict]) -> PatternMatch:
    closes = [float(c["close"]) for c in candles]
    volumes = [float(c.get("volume") or 0.0) for c in candles]
    n = len(closes)
    last_idx = n - 1
    base = PatternMatch("Bull Flag", "NO_PATTERN", "No bull-flag structure", 3)
    search_from = max(POLE_MAX_SPAN, n - POLE_RECENCY)

    best: tuple | None = None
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
            flag = closes[j + 1:]
            flag_low = min(flag)
            f_low_idx = j + 1 + flag.index(flag_low)
            pole_range = closes[j] - closes[i]
            retrace = ((closes[j] - flag_low) / pole_range
                       if pole_range > 0 else 1.0)
            if not (FLAG_MIN_RETRACE <= retrace <= FLAG_MAX_RETRACE):
                continue
            pole_vol = volumes[i:j + 1]
            flag_vol = volumes[j + 1:]
            pole_avg = sum(pole_vol) / len(pole_vol) if pole_vol else 0.0
            flag_avg = sum(flag_vol) / len(flag_vol) if flag_vol else 0.0
            vol_ratio = (flag_avg / pole_avg) if pole_avg > 0 else 1.0

            anchors = {"pole start": (i, closes[i]),
                       "pole top": (j, closes[j]),
                       "flag low": (f_low_idx, flag_low)}
            levels = [("pole support", i, last_idx, closes[i])]
            metrics = {"pole_gain_pct": gain * 100,
                       "retrace_pct": retrace * 100,
                       "vol_ratio": vol_ratio}

            in_top_half = closes[last_idx] >= (closes[j] + flag_low) / 2.0
            if vol_ratio <= VOL_FLAG_MAX_RATIO and in_top_half:
                m = PatternMatch("Bull Flag", "FOUND",
                                 "Bull flag — tight consolidation on drying "
                                 "volume after strong pole", 3,
                                 anchors, levels, metrics,
                                 compute_risk(closes[j], flag_low,
                                              closes[j] - flag_low))
            elif vol_ratio <= VOL_FLAG_DEV_RATIO:
                m = PatternMatch("Bull Flag", "DEVELOPING",
                                 "Bull flag developing — consolidating after "
                                 f"pole, volume not fully dry ({vol_ratio:.2f}x)",
                                 3, anchors, levels, metrics,
                                 compute_risk(closes[j], flag_low,
                                              closes[j] - flag_low))
            else:
                continue
            score = (STATUS_RANK[m.status], j)           # prefer latest pole
            if best is None or score > best[0]:
                best = (score, m)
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


def evaluate_all(candles: list[dict]) -> tuple:
    """Run every detector; return (best_match, all_results).

    The best match prefers FOUND over DEVELOPING, then the higher-priority
    (more significant) layout. (None, []) only for empty input.
    """
    if not candles:
        return None, []
    results = [m for m in (fn(candles) for fn in DETECTORS) if m is not None]
    if not results:
        return None, []
    best = max(results, key=lambda m: m.rank)
    return best, results

