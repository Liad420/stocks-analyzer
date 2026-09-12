"""Pure mathematical indicators and trend models (Phases 13-15, stepwise)."""
from __future__ import annotations

import numpy as np

from .base_helpers import (
    PatternMatch, compute_risk, _sma_safe,
    candles_to_df, df_to_candles,
)

QUANT_DETECTORS = ()


def _as_df(data):
    if hasattr(data, "iloc"):
        df = data.copy()
        df.columns = [str(c).lower() for c in df.columns]
        return df
    return candles_to_df(list(data))


def _sma_s(series, period):
    return series.rolling(period, min_periods=period).mean()


def _ema_s(series, period):
    return series.ewm(span=period, adjust=False).mean()


def _norm(data):
    df = _as_df(data)
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = df[c].astype(float)
    return df


def _quant_no_pattern(name):
    return PatternMatch(name, "NO_PATTERN",
                        "not implemented yet (Phase 13+)", 1)


def minervini_trend_template(data, debug=False):
    """Stage 2 uptrend (Phase 13.1): Close>SMA50>SMA150>SMA200 + 200d up."""
    df = _norm(data)
    n = len(df)
    base = PatternMatch("Minervini Trend Template", "NO_PATTERN",
                        "Not enough history (need 260 bars)", 2,
                        {}, [], {"bars": n})
    if n < 260:
        return base
    close = df["close"]
    vol = df["volume"]
    s50 = _sma_s(close, 50)
    s150 = _sma_s(close, 150)
    s200 = _sma_s(close, 200)
    c, a, b, d = (float(close.iloc[-1]), float(s50.iloc[-1]),
                  float(s150.iloc[-1]), float(s200.iloc[-1]))
    sma200_now = float(s200.iloc[-1])
    sma200_prev = float(s200.iloc[-21])
    sma200_up = sma200_now > sma200_prev
    above_all = c > a > b > d
    hi252 = float(close.iloc[-252:].max())
    lo252 = float(close.iloc[-252:].min())
    dist_high = (hi252 - c) / hi252 if hi252 > 0 else 1.0
    above_low = (c / lo252 - 1.0) if lo252 > 0 else 0.0
    near_high = dist_high <= 0.25
    off_low = above_low >= 0.25
    vol_ok = float(vol.iloc[-1]) > float(vol.tail(50).mean())
    checks = [above_all, sma200_up, near_high, off_low]
    score = round(100.0 * (sum(checks) + (0.5 if vol_ok else 0.0)) / 4.5, 1)
    metrics = {"close": round(c, 2), "sma50": round(a, 2),
               "sma150": round(b, 2), "sma200": round(d, 2),
               "sma200_trend_20d_pct":
               round((sma200_now / sma200_prev - 1.0) * 100, 2),
               "dist_to_252w_high_pct": round(dist_high * 100, 2),
               "above_252w_low_pct": round(above_low * 100, 2),
               "volume_confirm": bool(vol_ok),
               "confidence_score": score,
               "bars": n}
    if debug:
        print(f"[Minervini] stack={above_all} trend={sma200_up} "
              f"high_dist={dist_high:.1%} low_off={above_low:.1%} "
              f"vol={vol_ok} score={score}", flush=True)
    ok = all(checks)
    near = sum(checks) >= 3
    status = "FOUND" if ok else ("DEVELOPING" if near else "NO_PATTERN")
    reason = ("Stage 2 uptrend: Close>SMA50>SMA150>SMA200, "
              "SMA200 rising, in upper range" if ok
              else f"Minervini {sum(checks)}/4 gates "
              f"(stack={above_all} trend={sma200_up} "
              f"high={near_high} low={off_low})")
    risk = {}
    if status != "NO_PATTERN":
        risk = compute_risk(c, a, c - a, c)
    return PatternMatch("Minervini Trend Template", status, reason, 2,
                        {"pivot": (n - 1, c)}, [], metrics, risk)


def ttm_squeeze(data, debug=False):
    """Volatility compression (Phase 13.2): BB inside KC + momentum fire."""
    df = _norm(data)
    n = len(df)
    base = PatternMatch("TTM Squeeze", "NO_PATTERN",
                        "Not enough history (need 60 bars)", 2,
                        {}, [], {"bars": n})
    if n < 60:
        return base
    close = df["close"]
    high = df["high"]
    low = df["low"]
    basis = _sma_s(close, 20)
    sd = close.rolling(20, min_periods=20).std(ddof=0)
    bb_up = basis + 2.0 * sd
    bb_lo = basis - 2.0 * sd
    tr = np.maximum(high - low,
                    np.maximum((high - close.shift(1)).abs(),
                               (low - close.shift(1)).abs()))
    atr = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean()
    kc_mid = _sma_s(close, 20)
    kc_up = kc_mid + 1.5 * atr
    kc_lo = kc_mid - 1.5 * atr
    mom_src = close - ((high + low + close) / 3.0).rolling(20,
                                                           min_periods=20
                                                           ).mean()
    mom = mom_src.rolling(20, min_periods=20).apply(
        lambda y: float(np.polyfit(np.arange(len(y)), y, 1)[0]),
        raw=False)
    i = n - 1
    sqz_on = bool(bb_lo.iloc[i] > kc_lo.iloc[i]
                  and bb_up.iloc[i] < kc_up.iloc[i])
    prev_on = bool(bb_lo.iloc[i - 1] > kc_lo.iloc[i - 1]
                   and bb_up.iloc[i - 1] < kc_up.iloc[i - 1])
    firing = bool(prev_on and not sqz_on)
    m0, m1 = float(mom.iloc[i]), float(mom.iloc[i - 1])
    mom_up = m0 > m1
    mom_pos = m0 > 0
    width = ((float(bb_up.iloc[i]) - float(bb_lo.iloc[i]))
             / float(basis.iloc[i]) if float(basis.iloc[i]) else 1.0)
    score = (40.0 if sqz_on else (35.0 if firing else 10.0))
    score += 20.0 if mom_up else 5.0
    score += 20.0 if mom_pos else 5.0
    score += max(0.0, 20.0 * (1.0 - width / 0.10))
    score = round(min(score, 100.0), 1)
    metrics = {"squeeze_on": sqz_on, "firing": firing,
               "momentum": round(m0, 4),
               "momentum_rising": bool(mom_up),
               "bb_width_pct": round(width * 100, 2),
               "bb_upper": round(float(bb_up.iloc[i]), 2),
               "bb_lower": round(float(bb_lo.iloc[i]), 2),
               "kc_upper": round(float(kc_up.iloc[i]), 2),
               "kc_lower": round(float(kc_lo.iloc[i]), 2),
               "confidence_score": score, "bars": n}
    if debug:
        print(f"[TTM] squeeze_on={sqz_on} firing={firing} "
              f"mom={m0:.4f} rising={mom_up} width={width:.2%} "
              f"score={score}", flush=True)
    if firing and mom_pos:
        status, reason = ("FOUND",
                          "Squeeze fired: BB exited KC, momentum positive")
    elif sqz_on:
        status, reason = ("DEVELOPING",
                          "In squeeze: BB inside KC, compression building")
    elif firing:
        status, reason = ("DEVELOPING",
                          "Squeeze released, awaiting momentum confirmation")
    else:
        status, reason = ("NO_PATTERN", "No squeeze: BB outside KC")
    risk = {}
    if status != "NO_PATTERN":
        c = float(close.iloc[i])
        risk = compute_risk(c, float(bb_lo.iloc[i]),
                            float(bb_up.iloc[i]) - float(bb_lo.iloc[i]),
                            c)
    return PatternMatch("TTM Squeeze", status, reason, 2,
                        {"pivot": (i, round(float(close.iloc[i]), 2))},
                        [], metrics, risk)


def pocket_pivot(data, debug=False):
    """Constructive-base demand entry (Phase 13.3): up-day record volume."""
    df = _norm(data)
    n = len(df)
    base = PatternMatch("Pocket Pivot", "NO_PATTERN",
                        "Not enough history (need 60 bars)", 2,
                        {}, [], {"bars": n})
    if n < 60:
        return base
    o = df["open"]
    h = df["high"]
    lo = df["low"]
    c = df["close"]
    v = df["volume"]
    i = n - 1
    co, cc, ch, cl = (float(o.iloc[i]), float(c.iloc[i]),
                      float(h.iloc[i]), float(lo.iloc[i]))
    up_day = cc > co
    rng = ch - cl
    upper_half = cc >= cl + 0.5 * rng if rng > 0 else True
    down = c < o
    down_vol = v.where(down, 0.0)
    max_down_10 = float(down_vol.iloc[i - 10:i].max())
    cv = float(v.iloc[i])
    vol_ok = cv > max_down_10
    ema10 = float(_ema_s(c, 10).iloc[i])
    sma50 = float(_sma_s(c, 50).iloc[i])
    near_ema = abs(cc - ema10) / cc <= 0.03 if cc else False
    near_sma = abs(cc - sma50) / cc <= 0.03 if cc else False
    base_ok = near_ema or near_sma
    hi20 = float(c.iloc[i - 20:i + 1].max())
    extended = (cc / hi20 - 1.0) > 0.05 if hi20 > 0 else False
    score = 0.0
    score += 30.0 if up_day else 0.0
    score += 30.0 if vol_ok else 0.0
    score += 15.0 if upper_half else 0.0
    score += 15.0 if base_ok else 0.0
    score += 10.0 if not extended else 0.0
    score = round(score, 1)
    metrics = {"up_day": bool(up_day),
               "close": round(cc, 2), "volume": int(cv),
               "max_down_vol_10": int(max_down_10),
               "vol_ratio_vs_down": round(cv / max_down_10, 2)
               if max_down_10 > 0 else 0.0,
               "upper_half_close": bool(upper_half),
               "near_ema10": bool(near_ema), "near_sma50": bool(near_sma),
               "extended_past_20d_high": bool(extended),
               "confidence_score": score, "bars": n}
    if debug:
        print(f"[Pocket] up={up_day} vol {cv:.0f} vs down-max "
              f"{max_down_10:.0f} upper={upper_half} base={base_ok} "
              f"ext={extended} score={score}", flush=True)
    gates = [up_day, vol_ok, upper_half, base_ok, not extended]
    if all(gates):
        status, reason = ("FOUND", "Pocket pivot: record demand "
                                   "off support, not extended")
    elif sum(gates) >= 3 and up_day and vol_ok:
        status, reason = ("DEVELOPING", "Pocket pivot forming: demand "
                                        "but stretched or off support")
    else:
        status, reason = ("NO_PATTERN",
                          "No pocket pivot: needs up-day record volume "
                          "near support")
    risk = {}
    if status != "NO_PATTERN":
        risk = compute_risk(cc, cl, cc - cl, cc)
    return PatternMatch("Pocket Pivot", status, reason, 2,
                        {"pivot": (i, round(cc, 2))}, [], metrics, risk)


QUANT_DETECTORS = (minervini_trend_template, ttm_squeeze, pocket_pivot)
