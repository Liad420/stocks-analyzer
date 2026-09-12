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
# Risk management (Task 2.2) -- Entry / Stop Loss / Take Profit
# ----------------------------------------------------------------------------
# Conventions (O'Neil-style position management):
#   * Entry  = the pattern's breakout trigger (pivot). Buy only on a break
#              above it -- never inside the base.
#   * Stop   = below the pattern's most relevant support (handle low, second
#              bottom, flag low...), with a small buffer so ordinary noise
#              doesn't shake the position out.
#   * TP1    = conservative first target: the smaller of (a) the measured
#              move -- entry + 1x base depth -- and (b) a 2:1 reward-to-risk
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


# ----------------------------------------------------------------------------
# Unified output schema (Phase 16) + DataFrame adapters
# ----------------------------------------------------------------------------
def to_unified_dict(match, grade, pivot_price=None, stop_loss=None):
    """Convert a PatternMatch to the unified detector dict."""
    risk = match.risk or {}
    return {
        "pattern": match.name,
        "detected": match.status in ("FOUND", "DEVELOPING"),
        "grade": grade,
        "score": float(match.metrics.get("confidence_score", 0.0)),
        "pivot_price": (pivot_price if pivot_price is not None
                        else risk.get("entry")),
        "stop_loss": (stop_loss if stop_loss is not None
                      else risk.get("stop_loss")),
        "metrics": dict(match.metrics),
    }


def candles_to_df(candles):
    """Normalize list[dict] candles to a pandas DataFrame."""
    import pandas as pd
    df = pd.DataFrame(candles)
    df.columns = [str(c).lower() for c in df.columns]
    return df


def df_to_candles(df):
    """Normalize a DataFrame to list[dict] candles."""
    cols = {str(c).lower(): c for c in df.columns}
    out = []
    for i in range(len(df)):
        row = df.iloc[i]
        date = str(row[cols["date"]]) if "date" in cols else f"bar{i}"
        vol = row[cols["volume"]] if "volume" in cols else 0.0
        out.append({"date": date, "open": float(row[cols["open"]]),
                    "high": float(row[cols["high"]]),
                    "low": float(row[cols["low"]]),
                    "close": float(row[cols["close"]]),
                    "volume": float(vol)})
    return out
