"""Pure mathematical indicators and trend models (Phases 13-15, stepwise)."""
from __future__ import annotations

import numpy as np
import pandas as pd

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


def vcp_contraction(data, debug=False):
    """Volatility Contraction Pattern (Phase 14.1): T1 > T2 > T3 range
    shrink >= 20% per leg over 60 bars, tight T3 <= 6%, dry volume."""
    df = _norm(data)
    n = len(df)
    base = PatternMatch("VCP Contraction", "NO_PATTERN",
                        "Not enough history (need 75 bars)", 2,
                        {}, [], {"bars": n})
    if n < 75:
        return base
    h = df["high"]
    lo = df["low"]
    c = df["close"]
    v = df["volume"]
    prev_c = c.shift(1)
    tr = ((h - lo).abs()
          .combine((h - prev_c).abs(), max)
          .combine((lo - prev_c).abs(), max))
    atr10 = tr.ewm(alpha=1.0 / 10.0, min_periods=10, adjust=False).mean()
    sma50 = _sma_s(c, 50)
    W = 60
    i = n - 1
    i0 = n - W
    segs = [(i0, i0 + 20), (i0 + 20, i0 + 40), (i0 + 40, n)]
    ranges, atrs, vols = [], [], []
    for s, e in segs:
        seg_h = float(h.iloc[s:e].max())
        seg_l = float(lo.iloc[s:e].min())
        seg_med = float(c.iloc[s:e].median())
        rng = (seg_h - seg_l) / seg_med if seg_med > 0 else 1.0
        ranges.append(rng)
        atrs.append(float(atr10.iloc[s:e].mean()))
        vols.append(float(v.iloc[s:e].mean()))
    r1, r2, r3 = ranges
    shrink12 = (r1 - r2) / r1 if r1 > 0 else 0.0
    shrink23 = (r2 - r3) / r2 if r2 > 0 else 0.0
    atr12 = (atrs[0] - atrs[1]) / atrs[0] if atrs[0] > 0 else 0.0
    atr23 = (atrs[1] - atrs[2]) / atrs[1] if atrs[1] > 0 else 0.0
    cc = float(c.iloc[i])
    sma50_last = float(sma50.iloc[i])
    vol_sma = float(v.tail(50).mean())
    t3_vol_ratio = vols[2] / vol_sma if vol_sma > 0 else 1.0
    vol_dry = t3_vol_ratio < 1.0 and vols[2] < vols[0]
    wh = float(h.iloc[i0:].max())
    t3_low = float(lo.iloc[i0 + 40:n].min())
    holds_high = (wh - cc) / wh <= 0.15 if wh > 0 else False
    above_sma = cc > sma50_last
    score = 0.0
    score += 15.0 * max(0.0, min(1.0, shrink12 / 0.20))
    score += 15.0 * max(0.0, min(1.0, shrink23 / 0.20))
    score += 10.0 * max(0.0, min(1.0, atr12 / 0.20))
    score += 10.0 * max(0.0, min(1.0, atr23 / 0.20))
    score += 20.0 if r3 <= 0.06 else 20.0 * max(0.0, 1.0 - (r3 - 0.06) / 0.06)
    score += 15.0 if vol_dry else (7.0 if t3_vol_ratio < 1.1 else 0.0)
    score += 8.0 if holds_high else 0.0
    score += 7.0 if above_sma else 0.0
    score = round(min(100.0, max(0.0, score)), 1)
    metrics = {"t1_range_pct": round(r1 * 100, 2),
               "t2_range_pct": round(r2 * 100, 2),
               "t3_range_pct": round(r3 * 100, 2),
               "shrink_t1_t2_pct": round(shrink12 * 100, 2),
               "shrink_t2_t3_pct": round(shrink23 * 100, 2),
               "atr_t1": round(atrs[0], 2),
               "atr_t2": round(atrs[1], 2),
               "atr_t3": round(atrs[2], 2),
               "atr_shrink_t1_t2_pct": round(atr12 * 100, 2),
               "atr_shrink_t2_t3_pct": round(atr23 * 100, 2),
               "t3_vol_vs_sma50": round(t3_vol_ratio, 2),
               "vol_drying_t3_lt_t1": bool(vols[2] < vols[0]),
               "holds_near_high": bool(holds_high),
               "above_sma50": bool(above_sma),
               "close": round(cc, 2),
               "confidence_score": score, "bars": n}
    if debug:
        print(f"[VCP] ranges {r1:.1%}->{r2:.1%}->{r3:.1%} "
              f"shrink {shrink12:.0%}/{shrink23:.0%} "
              f"atr {atr12:.0%}/{atr23:.0%} volx{t3_vol_ratio:.2f} "
              f"high={holds_high} sma={above_sma} score={score}",
              flush=True)
    shrink_ok = shrink12 >= 0.20 and shrink23 >= 0.20
    tight_ok = r3 <= 0.06
    if shrink_ok and tight_ok and vol_dry:
        status, reason = ("FOUND", "VCP: volatility contracting T1>T2>T3 "
                                    "with tight dry T3")
    elif ((shrink12 >= 0.15 or shrink23 >= 0.15) and r3 <= 0.08
            and t3_vol_ratio < 1.1):
        status, reason = ("DEVELOPING", "VCP forming: partial contraction "
                                        "with tightening range")
    else:
        status, reason = ("NO_PATTERN",
                          "No VCP: needs T1>T2>T3 >20% shrink + tight dry T3")
    risk = {}
    if status != "NO_PATTERN":
        risk = compute_risk(cc, t3_low, cc - t3_low, cc)
    return PatternMatch("VCP Contraction", status, reason, 2,
                        {"pivot": (i, round(cc, 2))}, [], metrics, risk)


def rs_new_high_mansfield(data, benchmark=None, debug=False):
    """RS New High + Mansfield + market regime gate (Phase 14.2).

    RS = target Close / benchmark Close (positional tail alignment; both
    series assumed daily, same calendar — documented approximation so the
    scanner needs no date-index join). Mansfield = RS / SMA200(RS) - 1.
    FOUND: Mansfield > 0, RS rank >= 80th pct of 252d, RS rising 20d,
    and benchmark > SMA200 when a benchmark is supplied. Without a
    benchmark the detector runs in self-only mode (rank + Mansfield)
    with market_risk_on=None.
    """
    df = _norm(data)
    n = len(df)
    base = PatternMatch("RS New High + Mansfield", "NO_PATTERN",
                        "Not enough history (need 260 bars)", 2,
                        {}, [], {"bars": n})
    if n < 260:
        return base
    tclose = df["close"]
    cc = float(tclose.iloc[-1])
    rs = tclose.copy()
    bench_mode = "self-only"
    blast = b200 = None
    market_on = None
    bench_n = 0
    if benchmark is not None:
        bdf = _as_df(benchmark)
        if "close" in bdf.columns and len(bdf) >= 210:
            bdf = bdf.copy()
            bdf["close"] = bdf["close"].astype(float)
            m = min(n, len(bdf))
            t_tail = tclose.iloc[-m:].reset_index(drop=True)
            b_tail = bdf["close"].iloc[-m:].reset_index(drop=True)
            b_tail = b_tail.replace(0.0, np.nan).ffill()
            rs = (t_tail / b_tail)
            rs.index = df.index[-m:]
            bench_mode = "aligned"
            bench_n = m
            bsma200 = b_tail.rolling(200, min_periods=200).mean()
            if not bool(bsma200.isna().iloc[-1]):
                blast = float(b_tail.iloc[-1])
                b200 = float(bsma200.iloc[-1])
                market_on = blast > b200
    rs_last = float(rs.iloc[-1])
    rs_sma = rs.rolling(200, min_periods=200).mean()
    if bool(rs_sma.isna().iloc[-1]):
        return base
    rs_sma_last = float(rs_sma.iloc[-1])
    mansfield = rs_last / rs_sma_last - 1.0 if rs_sma_last > 0 else -1.0
    window = rs.iloc[-252:]
    wmax = float(window.max())
    rank = float((window <= rs_last).mean()) * 100.0
    new_high = bool(rank >= 99.0 or (wmax > 0 and rs_last >= wmax * 0.999))
    rs_prev = float(rs.iloc[-21])
    rs_up = bool(rs_last > rs_prev)
    rs_trend_pct = (rs_last / rs_prev - 1.0) * 100.0 if rs_prev > 0 else 0.0
    mans_ok = bool(mansfield > 0.0)
    rank_ok = bool(rank >= 80.0)
    checks = [mans_ok, rank_ok, rs_up]
    if market_on is not None:
        checks.append(bool(market_on))
    score = 0.0
    score += 30.0 if mans_ok else (10.0 if mansfield > -0.02 else 0.0)
    score += 30.0 * max(0.0, min(1.0, rank / 80.0))
    score += 15.0 if rs_up else 0.0
    score += 10.0 if new_high else 0.0
    score += (15.0 if market_on else 0.0) if market_on is not None else 7.0
    score = round(min(100.0, max(0.0, score)), 1)
    metrics = {"rs_last": round(rs_last, 4),
               "rs_sma200": round(rs_sma_last, 4),
               "mansfield_pct": round(mansfield * 100, 2),
               "mansfield_positive": mans_ok,
               "rs_rank_252": round(rank, 1),
               "rs_new_high": new_high,
               "rs_rising_20d": rs_up,
               "rs_trend_20d_pct": round(float(rs_trend_pct), 2),
               "benchmark_mode": bench_mode,
               "bench_bars": bench_n,
               "bench_close": round(blast, 2) if blast else None,
               "bench_sma200": round(b200, 2) if b200 else None,
               "market_risk_on": market_on,
               "close": round(cc, 2),
               "confidence_score": score, "bars": n}
    if debug:
        print(f"[RS+Mansfield] mans={mansfield:.2%} rank={rank:.0f} "
              f"new_high={new_high} rs_up={rs_up} market={market_on} "
              f"mode={bench_mode} score={score}", flush=True)
    ok = all(checks)
    near = sum(checks) >= len(checks) - 1 and mans_ok
    if ok:
        status = "FOUND"
        reason = ("RS leadership: Mansfield > 0, 52w rank "
                  f"{rank:.0f}, rising RS"
                  + (" + market risk-on" if market_on else ""))
    elif near:
        status = "DEVELOPING"
        reason = (f"RS building: {sum(checks)}/{len(checks)} gates "
                  f"(mans={mans_ok} rank={rank_ok} rs_up={rs_up} "
                  f"market={market_on})")
    else:
        return PatternMatch("RS New High + Mansfield", "NO_PATTERN",
                            f"No RS leadership (mans={mans_ok} "
                            f"rank={rank:.0f} market={market_on})", 2,
                            {}, [], metrics)
    s50 = tclose.rolling(50, min_periods=50).mean()
    s50_last = float(s50.iloc[-1]) if not bool(s50.isna().iloc[-1]) else cc
    support = s50_last if s50_last < cc else cc * 0.95
    hi = float(tclose.iloc[-252:].max())
    risk = compute_risk(cc, support, cc - support, hi)
    return PatternMatch("RS New High + Mansfield", status, reason, 2,
                        {"pivot": (n - 1, round(cc, 2))}, [], metrics, risk)


def shakeout_reclaim(data, debug=False):
    """Wyckoff Spring / shakeout + reclaim (Phase 14.3).

    Support = lowest low of the 20 bars strictly before each candidate bar
    (rolling lookback, last 15 bars scanned); shakeout = a bar closes 1-5%
    beneath that support on volume >= 1.3x SMA50. FOUND: price closes back
    above support within 3 bars on reclaim volume >= 1.5x SMA50, with last
    close above support. DEVELOPING: shakeout + partial recovery (last
    close within 1.5% under support). Stop = shakeout low - 2%.
    """
    df = _norm(data)
    n = len(df)
    base = PatternMatch("Shakeout + Reclaim", "NO_PATTERN",
                        "Not enough history (need 60 bars)", 2,
                        {}, [], {"bars": n})
    if n < 60:
        return base
    win = df.iloc[-40:].copy().reset_index(drop=True)
    vol = df["volume"]
    vsma = vol.rolling(50, min_periods=50).mean()
    vsma_now = float(vsma.iloc[-1]) if not bool(vsma.isna().iloc[-1]) else float(vol.tail(50).mean())
    if vsma_now <= 0:
        vsma_now = max(float(vol.tail(50).mean()), 1.0)
    shake_idx = None
    shake_low = shake_close = shake_vol = shake_depth = None
    sup_low = sup_pos = None
    for k in range(n - 15, n):
        prior = df.iloc[max(0, k - 20):k]
        if len(prior) < 10:
            continue
        sup = float(prior["low"].min())
        c = float(df["close"].iloc[k])
        lo = float(df["low"].iloc[k])
        v = float(df["volume"].iloc[k])
        depth = (sup - c) / sup if sup > 0 else 0.0
        exp = v / vsma_now
        if 0.01 <= depth <= 0.05 and exp >= 1.3:
            shake_idx = k
            shake_low, shake_close, shake_vol = lo, c, v
            shake_depth = depth
            sup_low = sup
            sup_pos = int(df.iloc[max(0, k - 20):k]["low"].idxmin())
    cc = float(df["close"].iloc[-1])
    metrics = {"support_low": round(sup_low, 2) if sup_low else None,
               "vsma50": round(vsma_now, 0),
               "shakeout_idx": shake_idx,
               "shakeout_low": round(shake_low, 2) if shake_low else None,
               "shakeout_close": round(shake_close, 2) if shake_close else None,
               "shakeout_depth_pct": round(shake_depth * 100, 2) if shake_depth else None,
               "shakeout_volx": round(shake_vol / vsma_now, 2) if shake_vol else None,
               "close": round(cc, 2), "bars": n}
    if debug:
        print(f"[Shakeout] sup={sup_low:.2f} shake={shake_idx} "
              f"depth={metrics['shakeout_depth_pct']} volx={metrics['shakeout_volx']} "
              f"close={cc:.2f}", flush=True)
    if shake_idx is None:
        metrics["confidence_score"] = 0.0
        return PatternMatch("Shakeout + Reclaim", "NO_PATTERN",
                            "No 1-5% support undercut on expansion", 2,
                            {}, [], metrics)
    after = df.iloc[shake_idx + 1:]
    rec_idx = rec_close = rec_vol = None
    for k in range(min(3, len(after))):
        c = float(after["close"].iloc[k])
        if c > sup_low:
            rec_idx = shake_idx + 1 + k
            rec_close = c
            rec_vol = float(after["volume"].iloc[k])
            break
    rec_volx = rec_vol / vsma_now if rec_vol else None
    metrics.update({"reclaim_idx": rec_idx,
                    "reclaim_close": round(rec_close, 2) if rec_close else None,
                    "reclaim_volx": round(rec_volx, 2) if rec_volx else None})
    score = 0.0
    score += 30.0
    score += 15.0 if 0.01 <= (shake_depth or 0) <= 0.03 else 8.0
    score += 10.0 if (shake_vol or 0) / vsma_now >= 1.5 else 5.0
    if rec_idx is not None:
        score += 25.0
        score += 10.0 if (rec_volx or 0) >= 1.5 else 4.0
        score += 10.0 if cc > sup_low else 0.0
    else:
        gap = (sup_low - cc) / sup_low if sup_low > 0 else 1.0
        score += 15.0 if gap <= 0.015 else 5.0
    score = round(min(100.0, max(0.0, score)), 1)
    metrics["confidence_score"] = score
    entry = rec_close if rec_close else cc
    stop = (shake_low or cc) * 0.98
    risk = compute_risk(entry, stop, entry - stop, entry)
    anchors = {"support": (sup_pos, round(sup_low, 2)),
               "shakeout": (shake_idx, round(shake_low, 2))}
    if rec_idx is not None:
        anchors["reclaim"] = (rec_idx, round(rec_close, 2))
    if rec_idx is not None and cc > sup_low:
        return PatternMatch("Shakeout + Reclaim", "FOUND",
                            f"Wyckoff spring: undercut {shake_depth:.1%} "
                            f"reclaimed in {(rec_idx - shake_idx)} bars "
                            f"on {rec_volx:.1f}x vol", 2,
                            anchors, [], metrics, risk)
    if cc >= sup_low * 0.985:
        return PatternMatch("Shakeout + Reclaim", "DEVELOPING",
                            "Shakeout printed, recovery underway "
                            "(close within 1.5% of support)", 2,
                            anchors, [], metrics, risk)
    return PatternMatch("Shakeout + Reclaim", "NO_PATTERN",
                        "Shakeout without reclaim (still below support)", 2,
                        {}, [], metrics)


def high_tight_flag(data, debug=False):
    """High-Tight Flag / power pivot (Phase 15.1).

    Pole: +40-80% run in 15-25 bars ending 3-5 bars ago, on pole volume
    >= 2x the pre-pole baseline (up to 50 bars ending at the pole start,
    so the pole never inflates its own benchmark). Flag: last 3-5 bars
    drift < 10% deep, hold above the
    pole midpoint, on drying volume. FOUND: all gates pass. DEVELOPING:
    strong pole (+35%+) with flag <= 12% and vol <= 1.1x. Stop = flag low
    - 2%, entry = flag high (breakout pivot).
    """
    df = _norm(data)
    n = len(df)
    base = PatternMatch("High-Tight Flag", "NO_PATTERN",
                        "Not enough history (need 40 bars)", 2,
                        {}, [], {"bars": n})
    if n < 40:
        return base
    close = df["close"]
    vol = df["volume"]
    vsma = vol.rolling(50, min_periods=50).mean()
    vsma_now = float(vsma.iloc[-1]) if not bool(vsma.isna().iloc[-1]) else float(vol.tail(50).mean())
    if vsma_now <= 0:
        vsma_now = max(float(vol.tail(50).mean()), 1.0)
    best = None
    for flag_len in (3, 4, 5):
        top = n - flag_len
        for pole_len in range(15, 26):
            start = top - pole_len
            if start < 10:
                continue
            # Volume baseline: up to 50 bars ending at the pole start, so the
            # pole never inflates its own benchmark (a 20-bar pole at 2.5x
            # base volume only reads ~1.6x against a self-inclusive SMA50).
            pre = vol.iloc[max(0, start - 50):start]
            baseline = float(pre.mean()) if len(pre) >= 10 else 0.0
            if baseline <= 0:
                continue
            seg = df.iloc[start:top]
            p0 = float(seg["close"].iloc[0])
            p1 = float(seg["close"].iloc[-1])
            if p0 <= 0:
                continue
            gain = p1 / p0 - 1.0
            pole_vol = float(seg["volume"].mean())
            pole_volx = pole_vol / baseline
            flag = df.iloc[top:]
            fhi = float(flag["high"].max())
            flo = float(flag["low"].min())
            fcl = float(flag["close"].iloc[-1])
            depth = (fhi - flo) / fhi if fhi > 0 else 1.0
            mid = (p0 + p1) / 2.0
            flag_vol = float(flag["volume"].mean())
            flag_volx = flag_vol / baseline if baseline > 0 else 9.0
            holds = fcl > mid
            gain_ok = 0.40 <= gain <= 0.80
            gain_dev = 0.35 <= gain < 0.40 or 0.80 < gain <= 0.95
            depth_ok = depth <= 0.10
            depth_dev = depth <= 0.12
            vol_ok = pole_volx >= 2.0 and flag_volx <= 1.0
            vol_dev = pole_volx >= 1.5 and flag_volx <= 1.1
            score = 0.0
            score += 35.0 if gain_ok else (20.0 if gain_dev else 0.0)
            score += 25.0 if depth_ok else (12.0 if depth_dev else 0.0)
            score += 15.0 if pole_volx >= 2.0 else (8.0 if pole_volx >= 1.5 else 0.0)
            score += 15.0 if flag_volx <= 1.0 else (8.0 if flag_volx <= 1.1 else 0.0)
            score += 10.0 if holds else 0.0
            score = round(min(100.0, max(0.0, score)), 1)
            ok = gain_ok and depth_ok and vol_ok and holds
            near = (gain_ok or gain_dev) and (depth_ok or depth_dev) and vol_dev and holds
            status = "FOUND" if ok else ("DEVELOPING" if near else "NO_PATTERN")
            if best is None or (score > best[0]):
                best = (score, status, gain, pole_len, flag_len, start, top,
                        p0, p1, pole_volx, fhi, flo, fcl, depth, flag_volx, holds)
    score, status, gain, pole_len, flag_len, start, top, p0, p1, pole_volx, \
        fhi, flo, fcl, depth, flag_volx, holds = best
    metrics = {"pole_gain_pct": round(gain * 100, 2),
               "pole_len_bars": pole_len, "pole_start": start,
               "pole_top": top - 1,
               "pole_volx": round(pole_volx, 2),
               "flag_len_bars": flag_len,
               "flag_high": round(fhi, 2), "flag_low": round(flo, 2),
               "flag_depth_pct": round(depth * 100, 2),
               "flag_volx": round(flag_volx, 2),
               "holds_above_midpoint": holds,
               "close": round(float(close.iloc[-1]), 2),
               "confidence_score": score, "bars": n}
    if debug:
        print(f"[HTF] gain={gain:.1%} pole={pole_len} flag={flag_len} "
              f"depth={depth:.1%} pole_volx={pole_volx:.1f} "
              f"flag_volx={flag_volx:.2f} holds={holds} "
              f"status={status} score={score}", flush=True)
    if status == "NO_PATTERN":
        return PatternMatch("High-Tight Flag", "NO_PATTERN",
                            f"No power pole (+40-80%/15-25b): best {gain:.1%}",
                            2, {}, [], metrics)
    stop = flo * 0.98
    risk = compute_risk(fhi, stop, fhi - stop, fhi)
    anchors = {"pole_base": (start, round(p0, 2)),
               "pole_top": (top - 1, round(p1, 2)),
               "flag_high": (n - 1, round(fhi, 2))}
    reason = (f"High-tight flag: +{gain:.0%} pole in {pole_len} bars "
              f"on {pole_volx:.1f}x vol, {flag_len}-bar flag "
              f"{depth:.1%} deep" if status == "FOUND"
              else f"Power pole forming: +{gain:.0%}, flag {depth:.1%} "
              f"(pole_volx={pole_volx:.1f} flag_volx={flag_volx:.2f})")
    return PatternMatch("High-Tight Flag", status, reason, 2,
                        anchors, [], metrics, risk)


def first_pullback_10ema(data, debug=False):
    """First pullback / 10EMA bounce (Phase 15.2).

    Breakout bar 3-8 bars ago: close breaks the prior 50-bar high on
    expansion (>= 1.3x pre-breakout average for FOUND, >= 1.0x for
    DEVELOPING). Pullback (last bar): low touches EMA10 within +/-1%
    (<= 2% DEVELOPING), close in the upper half of the daily range on
    dry volume (<= 1.0x SMA50, <= 1.15x DEVELOPING), and holds above
    pivot - 3%. Stop = min(pullback low, pivot*0.97) - 2% buffer.
    """
    df = _norm(data)
    n = len(df)
    base = PatternMatch("First Pullback 10EMA", "NO_PATTERN",
                        "Not enough history (need 70 bars)", 2,
                        {}, [], {"bars": n})
    if n < 70:
        return base
    close = df["close"]
    high = df["high"]
    low = df["low"]
    vol = df["volume"]
    ema10 = _ema_s(close, 10)
    vsma = vol.rolling(50, min_periods=50).mean()
    vsma_now = float(vsma.iloc[-1]) if not bool(vsma.isna().iloc[-1]) else float(vol.tail(50).mean())
    if vsma_now <= 0:
        vsma_now = max(float(vol.tail(50).mean()), 1.0)
    last_high = float(high.iloc[-1])
    last_low = float(low.iloc[-1])
    last_close = float(close.iloc[-1])
    last_vol = float(vol.iloc[-1])
    ema_now = float(ema10.iloc[-1])
    day_range = last_high - last_low
    upper_ratio = ((last_close - last_low) / day_range
                   if day_range > 0 else 0.5)
    touch_pct = (abs(last_low - ema_now) / ema_now
                 if ema_now > 0 else 1.0)
    pull_volx = last_vol / vsma_now if vsma_now > 0 else 9.0
    best = None
    for k in range(max(50, n - 9), n - 3):
        bars_since = (n - 1) - k
        if not 3 <= bars_since <= 8:
            continue
        prior = df.iloc[max(0, k - 50):k]
        if len(prior) < 20:
            continue
        pivot = float(prior["high"].max())
        if pivot <= 0:
            continue
        bclose = float(close.iloc[k])
        bvol = float(vol.iloc[k])
        pre_avg = float(prior["volume"].mean())
        bvolx = bvol / pre_avg if pre_avg > 0 else 0.0
        broke = bclose > pivot
        broke_dev = pivot * 0.995 <= bclose <= pivot and bvolx >= 1.3
        bvol_ok = bvolx >= 1.3
        bvol_dev = bvolx >= 1.0
        touch_ok = touch_pct <= 0.01
        touch_dev = touch_pct <= 0.02
        upper_ok = upper_ratio >= 0.5
        dry_ok = pull_volx <= 1.0
        dry_dev = pull_volx <= 1.15
        holds = last_low >= pivot * 0.97
        score = 0.0
        score += 15.0 if broke else (7.0 if broke_dev else 0.0)
        score += 15.0 if bvol_ok else (8.0 if bvol_dev else 0.0)
        score += 25.0 if touch_ok else (12.0 if touch_dev else 0.0)
        score += 15.0 if upper_ok else 0.0
        score += 15.0 if dry_ok else (8.0 if dry_dev else 0.0)
        score += 15.0 if holds else 0.0
        score = round(min(100.0, max(0.0, score)), 1)
        ok = broke and bvol_ok and touch_ok and upper_ok and dry_ok and holds
        near = (broke or broke_dev) and (bvol_ok or bvol_dev) and (
            touch_ok or touch_dev) and dry_dev and holds
        status = "FOUND" if ok else ("DEVELOPING" if near else "NO_PATTERN")
        if best is None or score > best[0]:
            best = (score, status, k, bars_since, pivot, bclose, bvolx,
                    broke, broke_dev)
    if best is None:
        m = {"close": round(last_close, 2), "bars": n,
             "confidence_score": 0.0}
        return PatternMatch("First Pullback 10EMA", "NO_PATTERN",
                            "No Donchian breakout 3-8 bars ago", 2,
                            {}, [], m)
    score, status, k, bars_since, pivot, bclose, bvolx, broke, broke_dev = best
    metrics = {"breakout_idx": k,
               "bars_since_breakout": bars_since,
               "pivot": round(pivot, 2),
               "breakout_close": round(bclose, 2),
               "breakout_volx": round(bvolx, 2),
               "ema10": round(ema_now, 2),
               "touch_pct": round(touch_pct * 100, 2),
               "upper_half_ratio": round(upper_ratio, 2),
               "pullback_volx_sma50": round(pull_volx, 2),
               "holds_pivot_minus_3pct": bool(last_low >= pivot * 0.97),
               "close": round(last_close, 2),
               "confidence_score": score, "bars": n}
    if debug:
        print(f"[PB10] breakout={k} ({bars_since}b ago) pivot={pivot:.2f} "
              f"bclose={bclose:.2f} bvolx={bvolx:.1f} ema10={ema_now:.2f} "
              f"touch={touch_pct:.2%} upper={upper_ratio:.2f} "
              f"volx={pull_volx:.2f} status={status} score={score}",
              flush=True)
    if status == "NO_PATTERN":
        return PatternMatch("First Pullback 10EMA", "NO_PATTERN",
                            f"No 10EMA pullback setup (touch={touch_pct:.2%}, "
                            f"upper={upper_ratio:.2f}, volx={pull_volx:.2f})",
                            2, {}, [], metrics)
    stop_base = min(last_low, pivot * 0.97)
    stop = stop_base * 0.98
    risk = compute_risk(last_close, stop, last_close - stop, last_close)
    anchors = {"breakout": (k, round(bclose, 2)),
               "pullback_low": (n - 1, round(last_low, 2))}
    reason = (f"10EMA bounce {bars_since} bars after breakout "
              f"(touch={touch_pct:.2%}, upper-half, vol {pull_volx:.2f}x)"
              if status == "FOUND"
              else f"Pullback forming: touch={touch_pct:.2%} "
              f"upper={upper_ratio:.2f} volx={pull_volx:.2f}")
    return PatternMatch("First Pullback 10EMA", status, reason, 2,
                        anchors, [], metrics, risk)


def donchian_55_high(data, debug=False):
    """Donchian 55-day high + volume expansion (Phase 15.3).

    FOUND: last close is the 55-bar high (touches count), volume >= 1.5x
    SMA50, ATR% (14-bar Wilder) < 4%. DEVELOPING: close within 1% of the
    55-bar high on >= 1.3x volume, ATR% < 5%. Pure systematic breakout
    confirmation; also doubles as the +15 confluence donor (see
    scan_all_patterns) when a Cup/Flag/Pullback fires on the same bar.
    Stop = 55-bar low proxy = close - 2xATR; entry = last close.
    """
    df = _norm(data)
    n = len(df)
    base = PatternMatch("Donchian 55 High", "NO_PATTERN",
                        "Not enough history (need 70 bars)", 2,
                        {}, [], {"bars": n})
    if n < 70:
        return base
    close = df["close"]
    high = df["high"]
    low = df["low"]
    vol = df["volume"]
    win = df.iloc[-55:]
    chan_high = float(win["close"].max())
    chan_low = float(win["low"].min())
    last_close = float(close.iloc[-1])
    last_vol = float(vol.iloc[-1])
    vsma = vol.rolling(50, min_periods=50).mean()
    vsma_now = float(vsma.iloc[-1]) if not bool(vsma.isna().iloc[-1]) else float(vol.tail(50).mean())
    if vsma_now <= 0:
        vsma_now = max(float(vol.tail(50).mean()), 1.0)
    prev = df["close"].shift(1)
    tr = pd.concat([(high - low).abs(), (high - prev).abs(),
                    (low - prev).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean()
    atr_now = float(atr.iloc[-1])
    atr_pct = atr_now / last_close if last_close > 0 else 1.0
    volx = last_vol / vsma_now if vsma_now > 0 else 9.0
    dist = (chan_high - last_close) / chan_high if chan_high > 0 else 1.0
    new_high = last_close >= chan_high
    new_dev = 0.0 <= dist <= 0.01
    vol_ok = volx >= 1.5
    vol_dev = volx >= 1.3
    atr_ok = atr_pct < 0.04
    atr_dev = atr_pct < 0.05
    score = 0.0
    score += 40.0 if new_high else (20.0 if new_dev else 0.0)
    score += 30.0 if vol_ok else (15.0 if vol_dev else 0.0)
    score += 30.0 if atr_ok else (15.0 if atr_dev else 0.0)
    score = round(min(100.0, max(0.0, score)), 1)
    metrics = {"donchian_high_55": round(chan_high, 2),
               "donchian_low_55": round(chan_low, 2),
               "dist_to_high_pct": round(dist * 100, 2),
               "new_55d_high": bool(new_high),
               "volume_x_sma50": round(volx, 2),
               "atr14": round(atr_now, 2),
               "atr_pct": round(atr_pct * 100, 2),
               "close": round(last_close, 2),
               "confidence_score": score, "bars": n}
    if debug:
        print(f"[DON55] high={chan_high:.2f} close={last_close:.2f} "
              f"dist={dist:.2%} volx={volx:.2f} atr%={atr_pct:.2%} "
              f"score={score}", flush=True)
    ok = new_high and vol_ok and atr_ok
    near = (new_high or new_dev) and (vol_ok or vol_dev) and (
        atr_ok or atr_dev)
    if not (ok or near):
        return PatternMatch("Donchian 55 High", "NO_PATTERN",
                            f"No 55d-high breakout (dist={dist:.2%}, "
                            f"volx={volx:.2f}, atr%={atr_pct:.2%})",
                            2, {}, [], metrics)
    stop = last_close - 2.0 * atr_now
    risk = compute_risk(last_close, stop, last_close - stop, last_close)
    anchors = {"donchian_high": (n - 1, round(chan_high, 2))}
    reason = (f"55d-high breakout on {volx:.1f}x volume, "
              f"ATR {atr_pct:.1%}" if ok
              else f"Near 55d high ({dist:.2%} away), vol {volx:.1f}x, "
              f"ATR {atr_pct:.1%}")
    return PatternMatch("Donchian 55 High",
                        "FOUND" if ok else "DEVELOPING",
                        reason, 2, anchors, [], metrics, risk)


def adx_dmi_gate(data, debug=False):
    """ADX(14)/DMI trend gate (Phase 15.4) — filter, not a standalone alert.

    Wilder ADX(14): +DM/-DM and True Range smoothed with alpha=1/14,
    +DI/-DI = 100*sDM/sTR, DX = 100*|+DI−-DI|/(+DI+-DI), ADX = Wilder
    mean of DX. FOUND (trending): ADX > 20 and +DI > -DI -> multiplier
    1.0. DEVELOPING (firming): ADX > 15 -> multiplier 0.8. Otherwise
    chop -> multiplier 0.5. scan_all_patterns multiplies every other
    detected score by this (post-bonus) and never picks this gate as
    best. No trade risk block — a filter has no entry/stop.
    """
    df = _norm(data)
    n = len(df)
    base = PatternMatch("ADX/DMI Gate", "NO_PATTERN",
                        "Not enough history (need 40 bars)", 2,
                        {}, [], {"bars": n})
    if n < 40:
        return base
    high = df["high"]
    low = df["low"]
    close = df["close"]
    prev_high = high.shift(1)
    prev_low = low.shift(1)
    prev_close = close.shift(1)
    up_move = high - prev_high
    down_move = prev_low - low
    plus_dm = up_move.where((up_move > down_move) & (up_move > 0), 0.0)
    minus_dm = down_move.where((down_move > up_move) & (down_move > 0), 0.0)
    tr = pd.concat([(high - low).abs(), (high - prev_close).abs(),
                    (low - prev_close).abs()], axis=1).max(axis=1)
    alpha = 1.0 / 14.0
    str_ = tr.ewm(alpha=alpha, adjust=False).mean().replace(0.0, np.nan)
    splus = plus_dm.ewm(alpha=alpha, adjust=False).mean()
    sminus = minus_dm.ewm(alpha=alpha, adjust=False).mean()
    plus_di = (100.0 * splus / str_).fillna(0.0)
    minus_di = (100.0 * sminus / str_).fillna(0.0)
    di_sum = (plus_di + minus_di).replace(0.0, np.nan)
    dx = (100.0 * (plus_di - minus_di).abs() / di_sum).fillna(0.0)
    adx = dx.ewm(alpha=alpha, adjust=False).mean()
    adx_now = float(adx.iloc[-1])
    plus_now = float(plus_di.iloc[-1])
    minus_now = float(minus_di.iloc[-1])
    trending = bool(adx_now > 20.0 and plus_now > minus_now)
    firming = bool(adx_now > 15.0)
    mult = 1.0 if trending else (0.8 if firming else 0.5)
    score = round(min(100.0, 60.0 * min(1.0, adx_now / 25.0)
                      + (40.0 if plus_now > minus_now else 0.0)), 1)
    metrics = {"adx14": round(adx_now, 2),
               "plus_di14": round(plus_now, 2),
               "minus_di14": round(minus_now, 2),
               "trending": trending,
               "multiplier": mult,
               "close": round(float(close.iloc[-1]), 2),
               "confidence_score": score, "bars": n}
    if debug:
        print(f"[ADX] adx={adx_now:.1f} +DI={plus_now:.1f} "
              f"-DI={minus_now:.1f} trending={trending} x{mult}",
              flush=True)
    if trending:
        return PatternMatch("ADX/DMI Gate", "FOUND",
                            f"Trend filter pass: ADX {adx_now:.1f} > 20, "
                            f"+DI {plus_now:.1f} > -DI {minus_now:.1f} "
                            f"(x{mult})", 2, {}, [], metrics)
    if firming:
        return PatternMatch("ADX/DMI Gate", "DEVELOPING",
                            f"Trend firming: ADX {adx_now:.1f} "
                            f"(+DI {plus_now:.1f}/-DI {minus_now:.1f}, x{mult})",
                            2, {}, [], metrics)
    return PatternMatch("ADX/DMI Gate", "NO_PATTERN",
                        f"Chop filter: ADX {adx_now:.1f} "
                        f"(+DI {plus_now:.1f}/-DI {minus_now:.1f}, x{mult})",
                        2, {}, [], metrics)


QUANT_DETECTORS = (minervini_trend_template, ttm_squeeze, pocket_pivot,
                   vcp_contraction, rs_new_high_mansfield,
                   shakeout_reclaim, high_tight_flag, first_pullback_10ema,
                   donchian_55_high, adx_dmi_gate)
