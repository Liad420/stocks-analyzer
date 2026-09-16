"""
Stage-2 precision pass — Service A daily funnel (Phase 20, Task 20.2).
=====================================================================
Pure functions over daily bars (+ SPY): TTM squeeze levels, raw Mansfield
RS score (for ranking in Task 20.3), ADR% volatility gate, earnings
exclusion. Fail-closed everywhere — an unverifiable stock never passes.

  (a) squeeze_bands(data) -> {"bb_upper","bb_lower","kc_upper","kc_lower",
      "squeeze_on"} and squeeze_range(data) -> (bb_upper, kc_upper, on_bool):
      both delegate to the existing patterns.quantitative.ttm_squeeze
      (BB(20,2.0) inside KC(20,1.5 ATR)) — ONE detector call, no re-derived
      band math. Service B breakout levels: bb_upper is the tight coil top
      (JSON squeeze_high, Task 22.2 "bar high > squeeze_high"), bb_lower the
      coil floor (JSON squeeze_low — inside a squeeze the BB sits INSIDE the
      KC, so kc_upper is ABOVE bb_upper and can never be a "low"), kc_upper
      the wider confirmation level (JSON squeeze_kc_upper).
  (b) mansfield_rs(stock, spy, window=252) -> (score|None, reason): raw
      ((stock/SPY)/SMA(stock/SPY,window)-1)*100. Date-indexed frames are
      inner-joined (need >= MIN_COMMON=200 common bars else drop); plain
      sequences align on the positional tail like the detector. NOTE: the
      existing rs_new_high_mansfield detector smooths RS with SMA200 — the
      funnel score here uses the roadmap's SMA252 (weekly-52 via
      STAGE2_MANSFIELD_WINDOW=52). Detector untouched (per-candle re-eval).
  (c) adr_pct(data) -> float|None: SMA(High-Low,20)/Close*100; NaN -> drop.
  (d) earnings_excluded(earnings_date, today=None) -> (bool, reason): True
      when earnings fall within STAGE2_EARNINGS_DAYS=5 calendar days.
      earnings_date=None (all-null on TradingView america) -> NOT excluded,
      flagged "earnings-unknown-skip" with a warning.

stage2_evaluate(stock, spy, earnings_date=None) combines all four + atr14 /
sma50 (cheap, same frame; Task 20.3 needs them for the JSON).

Inputs accept a date-indexed OHLCV DataFrame (history_service frames) or a
plain candle-dict list (bulk_scanner payloads).

Self-check (offline, zero network):  venv python stage2_precision.py
"""
from __future__ import annotations

import logging
import math
import os
import warnings
from datetime import date, datetime

import numpy as np
import pandas as pd
from dotenv import load_dotenv

from patterns.quantitative import ttm_squeeze

load_dotenv()

log = logging.getLogger(__name__)

MANSFIELD_WINDOW = int(os.environ.get("STAGE2_MANSFIELD_WINDOW", "252"))
MIN_COMMON_BARS = int(os.environ.get("STAGE2_MIN_COMMON", "200"))
ADR_MIN = float(os.environ.get("STAGE2_ADR_MIN", "2.2"))
# Task 27.5: was 3.0. Paired with the squeeze requirement, a 3% ADR floor
# rejected 4,991 bar-days of a top-100 mega-cap book in the 2024 replay
# ("squeeze;adr" was the single biggest Stage-2 leak): the names that pass the
# stack on a liquid leader simply do not range 3% per day. 2.2% keeps the gate
# meaningful (a dead tape still fails it) without demanding mega-cap beta that
# does not exist. The knob is STAGE2_ADR_MIN / the harness's --adr-min.
EARNINGS_DAYS = int(os.environ.get("STAGE2_EARNINGS_DAYS", "5"))


def _norm_frame(data) -> pd.DataFrame:
    """Candle list or OHLCV frame -> float frame (keeps a DatetimeIndex)."""
    if hasattr(data, "iloc"):
        df = data.copy()
        df.columns = [str(c).lower() for c in df.columns]
    else:
        df = pd.DataFrame(list(data))
        df.columns = [str(c).lower() for c in df.columns]
        if "date" in df.columns:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                df["date"] = pd.to_datetime(df["date"], errors="coerce",
                                            format="mixed")
            df = df.sort_values("date").set_index("date")
    for c in ("open", "high", "low", "close"):
        df[c] = df[c].astype(float)
    return df


def _is_dt_index(df) -> bool:
    return isinstance(df.index,
                      pd.DatetimeIndex) and len(df) and df.index.notna().all()


def squeeze_bands(data) -> dict:
    """All four band edges + the squeeze flag from ONE ttm_squeeze call.

    In a squeeze the Bollinger bands sit INSIDE the Keltner channel, so
    ``kc_lower < bb_lower < bb_upper < kc_upper`` — that containment IS the
    definition of the setup. bb_upper is the tight coil top (the early
    breakout level Service B triggers on: Task 22.2 "bar high > squeeze_high"),
    bb_lower the coil floor, kc_upper the wider confirmation level. The bands
    are never re-derived here — the detector owns that math.
    """
    m = ttm_squeeze(data).metrics
    return {"bb_upper": float(m["bb_upper"]), "bb_lower": float(m["bb_lower"]),
            "kc_upper": float(m["kc_upper"]), "kc_lower": float(m["kc_lower"]),
            "squeeze_on": bool(m["squeeze_on"])}


def squeeze_range(data) -> tuple:
    """(bb_upper, kc_upper, on_bool) via the existing ttm_squeeze detector."""
    b = squeeze_bands(data)
    return (b["bb_upper"], b["kc_upper"], b["squeeze_on"])


def _rs_aligned(stock: pd.Series, spy: pd.Series,
                window: int) -> tuple:
    """Inner-join (date frames) or tail-align (plain lists) -> (s, b, why)."""
    if _is_dt_index(stock.to_frame()) and _is_dt_index(spy.to_frame()):
        both = pd.concat({"s": stock, "b": spy}, axis=1, join="inner").dropna()
        if len(both) < MIN_COMMON_BARS:
            return None, None, (f"only {len(both)} common bars "
                                f"(< {MIN_COMMON_BARS})")
        return both["s"], both["b"], None
    m = min(len(stock), len(spy))          # positional tail approximation
    if m < window + 1:
        return None, None, (f"only {m} overlapping bars "
                            f"(need {window + 1})")
    return (stock.iloc[-m:].reset_index(drop=True),
            spy.iloc[-m:].reset_index(drop=True), None)


def mansfield_rs(stock_data, spy_data,
                 window: int | None = None) -> tuple:
    """Raw roadmap score ((s/SPY)/SMA252(s/SPY)-1)*100 -> (score|None, why)."""
    window = window or MANSFIELD_WINDOW
    try:
        s = _norm_frame(stock_data)["close"]
        b = _norm_frame(spy_data)["close"]
    except (KeyError, TypeError, ValueError) as exc:
        return None, f"bad-frame ({exc})"
    if (s <= 0).any() or (b <= 0).any():
        return None, "non-positive-close"
    s, b, why = _rs_aligned(s, b, window)
    if why:
        return None, why
    rs = (s / b.replace(0.0, np.nan)).ffill()
    sma = rs.rolling(window, min_periods=window).mean()
    if bool(pd.isna(sma.iloc[-1])) or float(sma.iloc[-1]) <= 0:
        return None, "rs-warmup-short"
    score = float(rs.iloc[-1] / sma.iloc[-1] - 1.0) * 100.0
    if not math.isfinite(score):
        return None, "rs-non-finite"
    if score > 0:
        return score, "mansfield-positive"
    return None, "mansfield-not-positive"


def adr_pct(data) -> tuple:
    """(ADR%|None, reason). NaN/degenerate -> (None, drop-reason)."""
    try:
        df = _norm_frame(data)
    except (KeyError, TypeError, ValueError) as exc:
        return None, f"bad-frame ({exc})"
    if len(df) < 21:
        return None, f"only {len(df)} bars (need 21)"
    ranges = (df["high"] - df["low"]).iloc[-20:]
    close = float(df["close"].iloc[-1])
    if not math.isfinite(close) or close <= 0:
        return None, "bad-close"
    if ranges.isna().any() or (ranges < 0).any():
        return None, "bad-high-low"
    adr = float(ranges.mean()) / close * 100.0
    if not math.isfinite(adr):
        return None, "adr-non-finite"
    if adr < ADR_MIN:
        return None, f"adr {adr:.2f}% < {ADR_MIN:g}%"
    return adr, "adr-ok"


def atr14(data) -> float | None:
    """Wilder ATR14 (matches the detector's KC math) or None when unusable."""
    try:
        df = _norm_frame(data)
    except (KeyError, TypeError, ValueError):
        return None
    if len(df) < 16:
        return None
    tr = np.maximum(df["high"] - df["low"],
                    np.maximum((df["high"] - df["close"].shift(1)).abs(),
                               (df["low"] - df["close"].shift(1)).abs()))
    atr = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean()
    v = float(atr.iloc[-1])
    return v if math.isfinite(v) and v > 0 else None


def sma50_last(data) -> float | None:
    """Last SMA50 close or None (needs 50 bars)."""
    try:
        df = _norm_frame(data)
    except (KeyError, TypeError, ValueError):
        return None
    if len(df) < 50:
        return None
    v = float(df["close"].rolling(50, min_periods=50).mean().iloc[-1])
    return v if math.isfinite(v) else None


def earnings_excluded(earnings_date, today=None) -> tuple:
    """(excluded_bool, reason). None date -> (False, unknown-skip) + warn."""
    if earnings_date in (None, ""):
        log.warning("earnings date unknown — exclusion skipped (fail-open, "
                    "TradingView america carries no earnings_date)")
        return False, "earnings-unknown-skip"
    try:
        if isinstance(earnings_date, datetime):
            ed = earnings_date.date()
        elif isinstance(earnings_date, date):
            ed = earnings_date
        else:
            ed = datetime.fromisoformat(str(earnings_date)[:10]).date()
        td = today or date.today()
        if isinstance(td, datetime):
            td = td.date()
        elif not isinstance(td, date):
            td = datetime.fromisoformat(str(td)[:10]).date()
    except (ValueError, TypeError) as exc:
        return False, f"earnings-unparseable ({exc})"
    if abs((ed - td).days) <= EARNINGS_DAYS:
        return True, f"earnings {ed.isoformat()} within {EARNINGS_DAYS}d"
    return False, "earnings-clear"


def stage2_evaluate(ticker: str, stock_data, spy_data,
                    earnings_date=None, today=None,
                    mansfield_window: int | None = None) -> dict:
    """Run all four gates -> verdict dict (pass_bool + every raw number)."""
    bands = squeeze_bands(stock_data)
    bb_up, kc_up, sqz_on = (bands["bb_upper"], bands["kc_upper"],
                            bands["squeeze_on"])
    score, rs_why = mansfield_rs(stock_data, spy_data, mansfield_window)
    adr, adr_why = adr_pct(stock_data)
    excl, earn_why = earnings_excluded(earnings_date, today)
    gates = {"squeeze": sqz_on, "mansfield": score is not None,
             "adr": adr is not None, "earnings": not excl}
    fails = [k for k, v in gates.items() if not v]
    return {"ticker": ticker, "pass": not fails, "fail_gates": fails,
            "mansfield_rs": score, "rs_reason": rs_why,
            "adr_pct": adr, "adr_reason": adr_why,
            "squeeze_on": sqz_on, "squeeze_high": bb_up,
            # COIL FLOOR (bb_lower) — NOT kc_upper: both Keltner edges are
            # ABOVE the Bollinger top inside a squeeze, so using kc_upper here
            # produced squeeze_low > squeeze_high in the live JSON (caught
            # 2026-09-14 by the Service A E2E run). kc_upper is the wider
            # confirmation level and stays available via squeeze_bands().
            "squeeze_low": bands["bb_lower"] if sqz_on else None,
            "squeeze_kc_upper": kc_up if sqz_on else None,
            "earnings_excluded": excl, "earnings_reason": earn_why,
            "atr14": atr14(stock_data), "sma50": sma50_last(stock_data)}



if __name__ == "__main__":
    import math as _m

    def _mk(n, px, vol=2_000_000.0, drift=0.0):
        out = []
        for i in range(n):
            c = px + i * drift
            out.append({"date": f"d{i:04d}", "open": c * 0.999,
                        "high": c * 1.01, "low": c * 0.99,
                        "close": c, "volume": vol})
        return out

    # --- squeeze_range: flat 200-bar fixture -> BB inside KC, known edges ----
    _flat = _mk(200, 100.0)
    bb, kc, on = squeeze_range(_flat)
    assert on is True, (bb, kc, on)
    _df = _norm_frame(_flat)
    _basis = float(_df["close"].rolling(20, min_periods=20).mean().iloc[-1])
    _sd = float(_df["close"].rolling(20, min_periods=20).std(ddof=0).iloc[-1])
    assert abs(bb - (_basis + 2.0 * _sd)) < 1e-4, (bb, _basis, _sd)
    _tr = np.maximum(
        _df["high"] - _df["low"],
        np.maximum((_df["high"] - _df["close"].shift(1)).abs(),
                   (_df["low"] - _df["close"].shift(1)).abs()))
    _atr = float(_tr.ewm(alpha=1.0 / 14.0, adjust=False).mean().iloc[-1])
    assert abs(kc - (_basis + 1.5 * _atr)) < 1e-4, (kc, _basis, _atr)
    _bands = squeeze_bands(_flat)                # all four edges, one call
    assert _bands["squeeze_on"] is True, _bands
    assert abs(_bands["bb_upper"] - bb) < 0.01, (_bands, bb)
    assert abs(_bands["bb_lower"] - (_basis - 2.0 * _sd)) < 0.01, _bands
    assert abs(_bands["kc_upper"] - kc) < 0.01, (_bands, kc)
    # Containment (the definition of a squeeze: KC wraps BB). `<=` on purpose:
    # a perfectly flat fixture has a zero-width BB (bb_upper == bb_lower).
    assert _bands["kc_lower"] <= _bands["bb_lower"] <= _bands["bb_upper"] \
        <= _bands["kc_upper"], _bands
    _trend = _mk(200, 100.0, drift=0.6)     # ramping drift -> BB outside KC
    assert squeeze_range(_trend)[2] is False

    # --- mansfield_rs: linear outperformance -> exact score ------------------
    _n = 300
    _spy = _mk(_n, 400.0, drift=0.10)
    _win = _mk(_n, 100.0, drift=0.25)       # outruns SPY the whole way
    score, why = mansfield_rs(_win, _spy)
    assert score is not None and why == "mansfield-positive", (score, why)
    _s = pd.Series([c["close"] for c in _win], dtype=float)
    _b = pd.Series([c["close"] for c in _spy], dtype=float)
    _rs = _s / _b
    _expect = float(_rs.iloc[-1] / _rs.rolling(252).mean().iloc[-1] - 1) * 100
    assert abs(score - _expect) < 1e-6, (score, _expect)
    _lag = _mk(_n, 100.0, drift=0.02)       # trails SPY -> excluded
    assert mansfield_rs(_lag, _spy) == (None, "mansfield-not-positive")
    _same = _mk(_n, 100.0, drift=0.10)      # tracks SPY -> ~0, excluded
    assert mansfield_rs(_same, _mk(_n, 100.0, drift=0.10))[0] is None
    _short = _mk(100, 100.0, drift=0.3)     # < 253 bars -> warmup drop
    assert mansfield_rs(_short, _mk(100, 400.0))[1].startswith("only ")
    # date-indexed frames: inner-join + 200-common-bar floor
    _idx = pd.date_range("2024-01-01", periods=_n, freq="B")
    _f_win = _norm_frame(_win).set_index(_idx[:len(_win)])
    _f_spy = _norm_frame(_spy).set_index(_idx[:len(_spy)])
    assert mansfield_rs(_f_win, _f_spy)[0] is not None
    _f_few = _f_win.iloc[:150]
    assert mansfield_rs(_f_few, _f_spy)[1].startswith("only 150 common")

    # --- adr_pct: flat 2% wide -> 2.0% excluded; 10% wide -> passes ----------
    _adr, _why = adr_pct(_mk(60, 100.0))
    assert _adr is None and _why == f"adr 2.00% < {ADR_MIN:g}%", (_adr, _why)
    _wide = [{"date": f"d{i:03d}", "open": 100.0, "high": 105.0,
              "low": 95.0, "close": 100.0, "volume": 1e6} for i in range(60)]
    _adr2, _why2 = adr_pct(_wide)
    assert _adr2 is not None and abs(_adr2 - 10.0) < 1e-9, (_adr2, _why2)
    assert _why2 == "adr-ok", _why2
    _flat0 = [{"date": f"d{i:03d}", "open": 100.0, "high": 100.0,
               "low": 100.0, "close": 100.0, "volume": 1e6} for i in range(60)]
    assert adr_pct(_flat0) == (None, f"adr 0.00% < {ADR_MIN:g}%")
    assert adr_pct(_mk(10, 100.0))[1].startswith("only 10 bars")
    _nan = _mk(60, 100.0)
    _nan[59]["high"] = float("nan")
    assert adr_pct(_nan) == (None, "bad-high-low")
    assert adr_pct([])[1].startswith("bad-frame")

    # --- earnings_excluded ----------------------------------------------------
    _t0 = date(2026, 9, 14)
    assert earnings_excluded(None, _t0) == (False, "earnings-unknown-skip")
    assert earnings_excluded("", _t0) == (False, "earnings-unknown-skip")
    assert earnings_excluded(date(2026, 9, 18), _t0)[0] is True     # +4d
    assert earnings_excluded("2026-09-09", _t0)[0] is True          # -5d edge
    assert earnings_excluded(date(2026, 9, 20), _t0) == (False, "earnings-clear")
    assert earnings_excluded("not-a-date", _t0)[1].startswith(
        "earnings-unparseable")

    # --- stage2_evaluate: full pass + each gate's failure ---------------------
    # 6%-wide bars: ADR ~6% >= 3 gate, gentle drift keeps the squeeze on.
    def _mk6(n, px, drift):
        out = []
        for i in range(n):
            c = px + i * drift
            out.append({"date": f"e{i:04d}", "open": c, "high": c * 1.03,
                        "low": c * 0.97, "close": c, "volume": 2_000_000.0})
        return out

    _cand = _mk6(300, 100.0, 0.05)
    got = stage2_evaluate("AAA", _cand, _mk(300, 400.0, drift=0.005),
                          "2027-01-01", _t0)
    assert got["pass"] and got["fail_gates"] == [], got
    assert got["mansfield_rs"] is not None and got["mansfield_rs"] > 0
    assert got["adr_pct"] is not None and got["squeeze_high"] > 0
    assert got["atr14"] is not None and got["sma50"] is not None
    # the squeeze pair must be a real RANGE (live E2E regression: kc_upper as
    # squeeze_low produced low > high in watchlist_latest.json)
    assert got["squeeze_low"] < got["squeeze_high"], got
    assert got["squeeze_kc_upper"] > got["squeeze_high"], got  # wider envelope
    assert float(_cand[-1]["close"]) < got["squeeze_kc_upper"], got
    bad_spy = _mk(300, 400.0, drift=0.5)    # SPY outruns stock -> RS fail
    got = stage2_evaluate("BBB", _cand, bad_spy, "2027-01-01", _t0)
    assert not got["pass"] and "mansfield" in got["fail_gates"], got
    got = stage2_evaluate("CCC", _flat0 * 5, _mk(300, 400.0), "2027-01-01",
                          _t0)
    assert not got["pass"] and "adr" in got["fail_gates"], got
    got = stage2_evaluate("DDD", _cand, _mk(300, 400.0, drift=0.005),
                          date(2026, 9, 15), _t0)
    assert not got["pass"] and "earnings" in got["fail_gates"], got
    got = stage2_evaluate("EEE", _trend * 2, _mk(400, 400.0, drift=0.005),
                          "2027-01-01", _t0)
    assert "squeeze" in got["fail_gates"], got
    _spy_slow = _mk(300, 400.0, drift=0.005)
    got = stage2_evaluate("FFF", _mk(300, 100.0, drift=0.05), _spy_slow,
                          "2027-01-01", _t0)
    assert "adr" in got["fail_gates"], got   # 2%-wide bars fail the ADR gate
    print("stage2_precision.py self-test: ALL CHECKS PASSED")
