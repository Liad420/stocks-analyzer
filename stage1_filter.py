"""
Stage-1 macro filter — Service A daily funnel (Phase 20, Task 20.1).
====================================================================
Pure functions over TradingView scanner rows (scanner_query.py dicts):
SPY REGIME GATE first, then per-ticker Minervini-stack gates. Fail-closed
on any missing/NaN input — a row we cannot verify never passes.

Row keys consumed (numeric): ticker, close, market_cap, avg_vol_50d,
sma50, sma150, sma200, adx, plus_di, minus_di, high_52w, low_52w.

Thresholds (env-overridable, defaults per the roadmap): STAGE1_MIN_PRICE=15,
STAGE1_MIN_VOL=1000000, STAGE1_MIN_MCAP=1e9, STAGE1_ADX_MIN=20.

Deliberate deviations from patterns/quantitative.py::minervini_trend_template:
  * off-low floor is 30% (roadmap Task 20.1 text), not the detector's 25%;
  * volume-confirm is NOT a gate here (it only feeds the detector's score);
  * the SMA200 slope needs a 21-point series supplied per ticker via
    sma200_series — missing/short history FAILS closed. PIPELINE NOTE for
    Task 20.3: Stage-1 needs 21 SMA200 points from somewhere (cheap history
    pre-pass) or this gate rejects the whole universe by design. The runner
    (service_a.run_daily) therefore runs prefilter_row on the scanner rows
    FIRST, fetches 2y bars only for those survivors, and feeds the resulting
    SMA200 series into filter_universe.

Public API:
  spy_regime_ok(spy_closes) -> (bool, reason)
  filter_row(row, sma200_series=None) -> (bool, reason)
  prefilter_row(row) -> (bool, reason)
      History-free gate subset — every gate EXCEPT the SMA200 slope. This is
      the cheap pre-pass of the Service A pipeline: it tells the runner which
      tickers deserve 2y of daily bars (the 21-point SMA200 series the slope
      gate needs) BEFORE any history is fetched. Never a substitute for
      filter_row — a pre-pass survivor still has to clear the slope gate.
  filter_universe(rows, spy_closes, sma200_by_ticker=None, notify=None)
      -> {"aborted", "message"/"reason", "passed", "rejected"}

Self-check (offline, zero network):  venv python stage1_filter.py
"""
from __future__ import annotations

import logging
import math
import os

from dotenv import load_dotenv

load_dotenv()

log = logging.getLogger(__name__)

MIN_PRICE = float(os.environ.get("STAGE1_MIN_PRICE", "15"))
MIN_AVG_VOL = float(os.environ.get("STAGE1_MIN_VOL", "1000000").replace("_", ""))
MIN_MCAP = float(os.environ.get("STAGE1_MIN_MCAP", "1e9").replace("_", ""))
ADX_MIN = float(os.environ.get("STAGE1_ADX_MIN", "20"))
REGIME_SMA = 50        # SPY gate window
TREND_SPAN = 20        # SMA200 must rise over this many sessions (needs +1 pts)
OFF_LOW_MIN = 0.30     # >= 30% above the 52w low (roadmap text)
NEAR_HIGH_MAX = 0.25   # within 25% of the 52w high

ABORT_MESSAGE = "Market in downtrend. Cash is safe. Screening aborted."


def _num(v):
    """float-or-None (None/NaN/non-numeric -> None = fail-closed)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def spy_regime_ok(spy_closes) -> tuple:
    """SPY close > SMA50 over the last 50 closes. Fail-closed on bad data."""
    try:
        closes = [float(c) for c in (spy_closes or [])][-REGIME_SMA:]
    except (TypeError, ValueError):
        return False, "spy-history-unusable"
    if (len(closes) < REGIME_SMA
            or any(not math.isfinite(c) or c <= 0 for c in closes)):
        return False, f"spy-history-short({len(closes)}/{REGIME_SMA})"
    sma = math.fsum(closes) / len(closes)
    if closes[-1] > sma:
        return True, "spy-above-sma50"
    return False, "spy-below-sma50"


def _sma200_up(series) -> tuple:
    """SMA200 slope over exactly TREND_SPAN sessions (needs SPAN+1 points)."""
    if not series:
        return False, "sma200-trend-unavailable"
    try:
        vals = [float(v) for v in series]
    except (TypeError, ValueError):
        return False, "sma200-trend-unavailable"
    if len(vals) < TREND_SPAN + 1 or any(not math.isfinite(v) for v in vals):
        return False, "sma200-trend-unavailable"
    if vals[-1] > vals[-(TREND_SPAN + 1)]:
        return True, "sma200-up-20d"
    return False, "sma200-not-up-20d"


def _pre_slope_gates(row: dict) -> tuple:
    """Gates that need ONLY scanner columns: price/vol/mcap + Minervini stack.

    Split out of filter_row so the Service A pre-pass (prefilter_row) can run
    every history-free gate without duplicating one threshold or reason.
    """
    r = row or {}
    close = _num(r.get("close"))
    if close is None:
        return False, "bad-close"
    if close < MIN_PRICE:
        return False, f"price {close:g} < {MIN_PRICE:g}"
    vol = _num(r.get("avg_vol_50d"))
    if vol is None:
        return False, "bad-avg-vol"
    if vol < MIN_AVG_VOL:
        return False, f"avg-vol {vol:g} < {MIN_AVG_VOL:g}"
    mcap = _num(r.get("market_cap"))
    if mcap is None:
        return False, "bad-mcap"
    if mcap < MIN_MCAP:
        return False, f"mcap {mcap:g} < {MIN_MCAP:g}"
    smas = {}
    for key in ("sma50", "sma150", "sma200"):
        smas[key] = _num(r.get(key))
        if smas[key] is None:
            return False, f"bad-{key}"
    if not close > smas["sma50"]:
        return False, "stack close<=sma50"
    if not smas["sma50"] > smas["sma150"]:
        return False, "stack sma50<=sma150"
    if not smas["sma150"] > smas["sma200"]:
        return False, "stack sma150<=sma200"
    return True, "pre-slope-pass"


def _post_slope_gates(row: dict) -> tuple:
    """Gates that need ONLY scanner columns, evaluated AFTER the slope gate."""
    r = row or {}
    close = _num(r.get("close"))
    if close is None:
        return False, "bad-close"
    hi = _num(r.get("high_52w"))
    lo = _num(r.get("low_52w"))
    if hi is None or lo is None or hi <= 0 or lo <= 0:
        return False, "bad-52w-range"
    if close / lo - 1.0 < OFF_LOW_MIN:
        return False, "too-close-to-52w-low"
    if (hi - close) / hi > NEAR_HIGH_MAX:
        return False, "too-far-from-52w-high"
    adx = _num(r.get("adx"))
    pdi = _num(r.get("plus_di"))
    mdi = _num(r.get("minus_di"))
    if adx is None or pdi is None or mdi is None:
        return False, "bad-adx-dmi"
    if adx < ADX_MIN:
        return False, f"adx {adx:g} < {ADX_MIN:g}"
    if not pdi > mdi:
        return False, "+di<=-di"
    return True, "stage1-pass"


def filter_row(row: dict, sma200_series=None) -> tuple:
    """(pass_bool, reason) for one scanner row. Fail-closed on any bad field.

    Gate order is deliberate (and unchanged by the pre-pass split): cheap
    scanner-column gates -> SMA200 slope (needs caller-supplied history) ->
    52w range / ADX-DMI. A missing/short series FAILS closed.
    """
    ok, why = _pre_slope_gates(row)
    if not ok:
        return False, why
    ok, why = _sma200_up(sma200_series)
    if not ok:
        return False, why
    return _post_slope_gates(row)


def prefilter_row(row: dict) -> tuple:
    """(pass_bool, reason) for the history-free gate subset (no slope gate).

    The cheap Service A pre-pass: True means "this ticker is worth 2y of daily
    bars" (so the caller can build the 21-point SMA200 series the slope gate
    needs), never "Stage-1 passed". Same gates, same reasons, same
    fail-closed semantics as filter_row minus the slope.
    """
    ok, why = _pre_slope_gates(row)
    if not ok:
        return False, why
    return _post_slope_gates(row)


def filter_universe(rows, spy_closes, sma200_by_ticker=None, notify=None) -> dict:
    """Regime gate first (abort + message, zero row evals), then per-ticker.

    ``notify`` is an injectable send-text callable (notifier.send_text in
    production, a stub in tests) — this module never touches the network.
    """
    ok, why = spy_regime_ok(spy_closes)
    if not ok:
        if notify is not None:
            notify(ABORT_MESSAGE)
        else:
            log.warning("SPY regime gate (%s) — %s", why, ABORT_MESSAGE)
        return {"aborted": True, "message": ABORT_MESSAGE, "reason": why,
                "passed": [], "rejected": []}
    hist = sma200_by_ticker or {}
    passed, rejected = [], []
    for row in rows or []:
        ticker = (row or {}).get("ticker", "?")
        good, reason = filter_row(row, hist.get(ticker))
        if good:
            passed.append(row)
        else:
            rejected.append((ticker, reason))
    return {"aborted": False, "passed": passed, "rejected": rejected}


if __name__ == "__main__":
    _GOOD = {"ticker": "AAA", "close": 100.0, "market_cap": 5e9,
             "avg_vol_50d": 2e6, "sma50": 90.0, "sma150": 80.0,
             "sma200": 70.0, "adx": 25.0, "plus_di": 22.0, "minus_di": 15.0,
             "high_52w": 110.0, "low_52w": 60.0}
    _TREND = [float(60 + i) for i in range(21)]          # up 20 sessions
    _T19 = [90.0] + [float(70 + i) for i in range(20)]   # up 19, not 20
    _SPY_UP = [float(400 + i) for i in range(60)]
    _SPY_DOWN = [float(460 - i) for i in range(60)]

    ok, why = filter_row(_GOOD, _TREND)
    assert ok, why                                       # perfect stack PASS
    cases = [  # (label, row-mutation, series, reason-needle)
        ("price", {"close": 14.99}, _TREND, "price"),
        ("vol", {"avg_vol_50d": 999999.0}, _TREND, "avg-vol"),
        ("mcap", {"market_cap": 999999999.0}, _TREND, "mcap"),
        ("stack-s50", {"sma50": 101.0}, _TREND, "stack"),
        ("stack-s150", {"sma150": 95.0}, _TREND, "stack"),
        ("stack-s200", {"sma200": 85.0}, _TREND, "stack"),
        ("off-low", {"low_52w": 80.0}, _TREND, "52w-low"),
        ("near-high", {"high_52w": 140.0}, _TREND, "52w-high"),
        ("adx", {"adx": 19.9}, _TREND, "adx"),
        ("di", {"plus_di": 10.0, "minus_di": 12.0}, _TREND, "+di"),
        ("nan-sma150", {"sma150": float("nan")}, _TREND, "bad-sma150"),
        ("trend-19", {}, _T19, "sma200-not-up-20d"),
        ("trend-missing", {}, None, "sma200-trend-unavailable"),
        ("trend-short", {}, [70.0] * 20, "sma200-trend-unavailable"),
    ]
    for label, mut, series, needle in cases:
        row = dict(_GOOD)
        row.update(mut)
        ok, why = filter_row(row, series)
        assert not ok and needle in why, (label, ok, why)
    # --- pre-pass (history-free subset): which rows deserve 2y of bars ------
    assert prefilter_row(_GOOD)[0], prefilter_row(_GOOD)  # no series needed
    for label, mut, series, needle in cases:
        row = dict(_GOOD)
        row.update(mut)
        ok_pf, why_pf = prefilter_row(row)
        if needle.startswith("sma200"):                  # slope cases are the
            assert ok_pf, (label, why_pf)                # ONLY ones the
        else:                                            # pre-pass can't see
            assert not ok_pf and needle in why_pf, (label, why_pf)
    assert prefilter_row(None) == (False, "bad-close")   # fail-closed
    assert filter_row(_GOOD, None)[1] == "sma200-trend-unavailable"
    # every filter_row survivor is a prefilter survivor (the pre-pass is a
    # superset — never a filter that could drop a Stage-1 name)
    for series in (_TREND, _T19, None, [70.0] * 20):
        for label, mut, _s, _n in cases:
            row = dict(_GOOD)
            row.update(mut)
            if filter_row(row, series)[0]:
                assert prefilter_row(row)[0], (label, series)
    assert spy_regime_ok(_SPY_UP)[0]                     # gate open
    assert not spy_regime_ok(_SPY_DOWN)[0]               # gate shut
    assert not spy_regime_ok(_SPY_UP[:49])[0]            # short history aborts
    assert not spy_regime_ok(None)[0]
    calls = []                                           # abort: exact text,
    out = filter_universe([_GOOD], _SPY_DOWN,            # notify once,
                          {"AAA": _TREND}, calls.append)  # zero row evals
    assert out["aborted"] and out["message"] == ABORT_MESSAGE, out
    assert calls == [ABORT_MESSAGE], calls
    assert out["passed"] == [] and out["rejected"] == []
    out = filter_universe([_GOOD], _SPY_DOWN)            # no-notify path
    assert out["aborted"] and out["message"] == ABORT_MESSAGE
    out = filter_universe([_GOOD, dict(_GOOD, ticker="BBB", close=5.0)],
                          _SPY_UP, {"AAA": _TREND, "BBB": _TREND})
    assert (not out["aborted"] and len(out["passed"]) == 1
            and len(out["rejected"]) == 1), out
    assert out["rejected"][0][0] == "BBB"
    assert filter_universe(None, _SPY_UP) == {
        "aborted": False, "passed": [], "rejected": []}
    print("stage1_filter.py self-test: ALL CHECKS PASSED")
