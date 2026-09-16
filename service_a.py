"""
Service A runner — ranked funnel + atomic watchlist (Phase 20, Task 20.3).
=========================================================================
Thin glue, no new logic: stage1_filter -> history_service.fetch_batch ->
stage2_precision.stage2_evaluate -> rank by Mansfield RS desc -> atomic
watchlist_latest.json (temp file + os.replace — NEVER half-written).
Reuses the max_down_vol_10d pocket-pivot baseline STRAIGHT from the
pocket_pivot detector's own metrics key (Phase 13.3; Rules.md ladder —
no second implementation): the detector already defines the baseline as
max down-day volume over the prior 10 bars, which is EXACTLY the Task
22.2 trigger's comparison baseline (projected session volume >
max_down_vol_10d); we call the detector once per survivor and read the
number out of its metrics. Not a recommendation to trade it: Task 20.3
carries the number so a later pocket trigger on a STALE 10-bar window
cannot pass with washed-out volume.

Public API:
  build_watchlist(stage1_rows, spy_closes, sma200_by_ticker=None,
                  spy_frame=None, fetch=None, today=None, notify=None,
                  cap=15, min_cap=10, path=WATCHLIST_PATH) -> dict

  * stage1_rows: scanner_query dicts (must include earnings_date or None).
  * spy_closes: ≥50 SPY closes for the regime gate.
  * spy_frame / fetch: injectable history seam (default = SPY from
    history_service.fetch_batch — one MCP session; TESTS MUST INJECT,
    zero network in self-test).
  run_daily(universe=None, fetch=None, notify_text=None, notify_digest=None,
            path=None, today=None, stale_hours=None) -> dict
      The live E2E runner (Task 20.3 seam; Task 23.2 will schedule it at
      15:00 IDT): scanner universe -> SPY regime gate (SPY bars only) ->
      stage1_filter.prefilter_row -> 2y history for the pre-pass survivors
      only -> build_watchlist -> digest read back from the JSON on disk.
      Screener outage -> stale-watchlist reuse + Telegram banner.
  sma200_series(frame, span=None) -> list
      Last 21 SMA200 values off a daily frame ([] when history is too short
      — fail-closed, so a recent IPO can never skip the slope check).

* 0 candidates -> {"rows": []} + "no candidates" notify + exit-payload.
  * > cap survivors -> top by RS desc. JSON valid + rank monotonic;
    kill mid-write leaves the previous file intact (os.replace).

Self-check (offline, zero network):  venv python service_a.py
Live run (scanner + MCP history + Telegram digest):  venv python service_a.py --live
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

load_dotenv()

import stage1_filter
import stage2_precision
import strategy_core

log = logging.getLogger(__name__)

HERE = os.path.dirname(os.path.abspath(__file__))
WATCHLIST_PATH = os.path.join(HERE, "watchlist_latest.json")
WATCHLIST_MAX = int(os.environ.get("WATCHLIST_MAX", "15"))
WATCHLIST_MIN = int(os.environ.get("WATCHLIST_MIN", "10"))
STALE_MAX_HOURS = float(os.environ.get("WATCHLIST_STALE_HOURS", "20"))
SESSION_GUARD = os.environ.get(
    "SERVICE_A_SESSION_GUARD", "true").strip().lower() not in ("0", "false",
                                                               "no")
_ET_FALLBACK = timezone(timedelta(hours=-4))   # EDT — only if tzdata is absent


def _pocket_baseline(stock_data) -> int | None:
    """max_down_vol_10d — the rule lives in strategy_core (ONE implementation).

    Service B's trigger compares projected volume against this baseline; the
    number must be identical in the live JSON and in a replay, so this is a
    delegation, not a second copy of the detector call.
    """
    return strategy_core.pocket_baseline(stock_data)


def _default_fetch(tickers):
    """history_service seam (one MCP session, SPY inside frames['SPY'])."""
    import history_service

    out = history_service.fetch_batch(tickers)
    frames = dict(out["frames"])
    spy = out.get("spy")
    if spy is not None:
        frames.setdefault("SPY", spy)
    return frames


def _atomic_write_json(path: str, payload: dict) -> None:
    """Write via temp file + os.replace — a kill mid-write keeps the old."""
    folder = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(prefix=".watchlist-", suffix=".tmp",
                               dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

WATCHLIST_PATH = os.path.join(HERE, "watchlist_latest.json")
WATCHLIST_MAX = int(os.environ.get("WATCHLIST_MAX", "15"))


def build_watchlist(stage1_rows, spy_closes, sma200_by_ticker=None,
                    spy_frame=None, fetch=None, today=None, notify=None,
                    cap: int | None = None, min_cap: int | None = None,
                    path: str | None = None) -> dict:
    """Full funnel -> ranked rows -> atomic JSON. Returns the payload dict."""
    cap = WATCHLIST_MAX if cap is None else cap
    min_cap = WATCHLIST_MIN if min_cap is None else min_cap
    path = WATCHLIST_PATH if path is None else path
    gate = stage1_filter.filter_universe(stage1_rows, spy_closes,
                                         sma200_by_ticker)
    if gate["aborted"]:
        if notify is not None:
            notify(stage1_filter.ABORT_MESSAGE)
        else:
            log.warning("Service A aborted — %s",
                        stage1_filter.ABORT_MESSAGE)
        return {"aborted": True, "message": gate["message"],
                "reason": gate["reason"], "rows": []}
    stage1 = gate["passed"]
    if not stage1:
        msg = "Service A: no Stage-1 candidates today."
        if notify is not None:
            notify(msg)
        else:
            log.info(msg)
        payload = {"rows": [], "funnel": {"stage1": 0, "stage2": 0}}
        _atomic_write_json(path, payload)
        return {"aborted": False, "message": msg, "rows": [],
                "funnel": payload["funnel"], "path": path}
    tickers = [r["ticker"] for r in stage1]
    earn = {r["ticker"]: r.get("earnings_date") for r in stage1}
    frames = (fetch or _default_fetch)(tickers)
    spy = spy_frame if spy_frame is not None else frames.get("SPY")
    if spy is None:
        raise RuntimeError("SPY frame missing — Mansfield RS needs a "
                           "benchmark; aborting instead of ranking blind")
    rows = []
    for cand in stage1:
        t = cand["ticker"]
        frame = frames.get(t)
        if frame is None:
            continue
        verdict = stage2_precision.stage2_evaluate(
            t, frame, spy, earn.get(t), today)
        if not verdict["pass"]:
            continue
        rows.append({
            "ticker": t, "mansfield_rs": verdict["mansfield_rs"],
            "adr_pct": verdict["adr_pct"], "squeeze_high": verdict[
                "squeeze_high"], "squeeze_low": verdict["squeeze_low"],
            "squeeze_on": verdict["squeeze_on"], "atr14": verdict["atr14"],
            # kc_upper (wider confirmation level) rides along for Service B —
            # Task 20.2 exposes it as a breakout level and B only has the JSON
            "squeeze_kc_upper": verdict.get("squeeze_kc_upper"),
            "sma50": verdict["sma50"], "close": float(cand["close"]),
            "earnings_date": earn.get(t),
            # Task 22.8 exposure + the backtest's sector report read this; it is
            # None when the screener feed stops carrying a sector column.
            "sector": cand.get("sector"),
            "max_down_vol_10d": _pocket_baseline(frame),
        })
    # The daily RS truncation is strategy_core's rule (same call a replay
    # makes): rank the day's survivors by Mansfield RS desc, keep ``cap``.
    rows, _displaced = strategy_core.cross_sectional_rank(rows, cap)
    note = None
    if len(rows) < min_cap:
        note = (f"thin watchlist: {len(rows)} survivors (< {min_cap}) — "
                f"size positions down, demand A+ triggers only")
        log.warning(note)
    payload = {"rows": rows,
               "funnel": {"stage1": len(stage1), "stage2": len(rows)},
               "note": note}
    _atomic_write_json(path, payload)
    return {"aborted": False, "rows": rows, "funnel": payload["funnel"],
            "note": note, "path": path}


_SMA200_WINDOW = 200


def market_session_ok(now=None) -> tuple:
    """(ok_bool, reason) — will the US market trade this ET calendar date?

    A 15:00 IDT run is 08:00 ET on the SAME ET date, so the ET date decides
    whether a session exists at all. Weekend ET dates are refused here so
    Service B can never be handed a watchlist that looks fresh on a day the
    market never traded. US holidays are deliberately NOT guessed at: the real
    holiday calendar belongs to the scheduler (Task 23.2) — one source of
    truth, not two half-calendars.
    """
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:                       # naive -> treat as UTC
        ref = ref.replace(tzinfo=timezone.utc)
    try:
        from zoneinfo import ZoneInfo

        et = ref.astimezone(ZoneInfo("America/New_York"))
    except Exception:                            # no tzdata on a bare install
        et = ref.astimezone(_ET_FALLBACK)
    if et.weekday() >= 5:
        return False, f"US market closed ({et:%A %Y-%m-%d} ET — no session)"
    return True, f"US session day {et:%Y-%m-%d} ET"


def sma200_series(frame, span: int | None = None) -> list:
    """Last ``span+1`` SMA200 values off a daily frame ([] = fail-closed).

    Feeds stage1_filter's slope gate (needs TREND_SPAN+1 = 21 points). A frame
    with fewer than 200 bars — or no usable close column — yields [] and the
    slope gate then rejects the ticker, so a recent IPO can never sneak into
    the watchlist on a missing trend check.
    """
    import pandas as pd

    span = (stage1_filter.TREND_SPAN + 1) if span is None else span
    try:
        close = pd.to_numeric(frame["close"], errors="coerce").astype(float)
        sma = close.rolling(_SMA200_WINDOW, min_periods=_SMA200_WINDOW).mean()
    except (KeyError, TypeError, ValueError):
        return []
    vals = [float(v) for v in sma.dropna().iloc[-span:]]
    return vals if len(vals) >= span else []


def _read_payload(path: str) -> dict:
    """Read the watchlist back — the digest must mirror the FILE on disk."""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:  # pragma: no cover
        log.error("watchlist unreadable after write (%s): %s", path, exc)
        return {"rows": [], "funnel": {}}


def _outage_fallback(exc, path, notify_text, notify_digest, stale_hours=None):
    """Screener outage (Task 19.3 edge): banner + reuse the last good file."""
    import scanner_query

    hours = STALE_MAX_HOURS if stale_hours is None else stale_hours
    rows, age_h = scanner_query.load_stale_watchlist(hours)
    if not rows:
        notify_text(f"⚠️ Service A: screener outage ({exc}) and no fresh "
                    f"watchlist to fall back on — nothing to trade today.")
        return {"outage": True, "error": str(exc), "rows": [],
                "age_hours": age_h, "path": path}
    age_txt = f"{age_h:.1f}h old" if age_h is not None else "age unknown"
    notify_text(f"⚠️ Service A: screener outage ({exc}) — reusing the last "
                f"watchlist ({age_txt}). No new scan today.")
    notify_digest(_read_payload(path))
    return {"outage": True, "error": str(exc), "rows": rows,
            "age_hours": age_h, "path": path}


def run_daily(universe=None, fetch=None, notify_text=None, notify_digest=None,
              path=None, today=None, stale_hours=None, now=None) -> dict:
    """Public Service A entrypoint: session guard + crash notice around the funnel.

    Two unattended-run safety nets live HERE rather than in the pipeline:
      * US-session guard (SERVICE_A_SESSION_GUARD, default on): a weekend ET
        date skips the whole run — Service B must never receive a watchlist
        that looks fresh on a day the market never traded. ``now`` is
        injectable so the guard is deterministic in tests.
      * crash notice: any unexpected failure is reported to Telegram (the
        scheduler only ever sees an exit code) and then re-raised.
    """
    if notify_text is None or notify_digest is None:
        import notifier
        notify_text = notify_text or notifier.send_text
        notify_digest = notify_digest or notifier.send_watchlist_digest
    if SESSION_GUARD:
        ok, why = market_session_ok(now)
        if not ok:
            notify_text(f" Service A skipped — {why}. No watchlist today.")
            log.warning("session guard: %s", why)
            return {"skipped": True, "reason": why, "rows": []}
    try:
        return _run_pipeline(universe, fetch, notify_text, notify_digest,
                             path, today, stale_hours)
    except Exception as exc:
        notify_text(f" Service A run failed: {type(exc).__name__}: {exc}")
        raise


def _run_pipeline(universe, fetch, notify_text, notify_digest, path, today,
                  stale_hours) -> dict:
    """The funnel itself — see run_daily() for the safety nets around it.

    Ordering IS the design (Task 20.1): the SPY regime gate runs FIRST on SPY
    bars alone — a downtrend day costs one history fetch, zero per-stock
    screens, zero Stage-2 calls and sends exactly ONE message. The pre-pass
    (stage1_filter.prefilter_row) then decides which tickers deserve 2y of
    daily bars, because the SMA200 slope gate needs 21 SMA200 points that only
    history can supply; few survivors -> few bars fetched. The JSON file on
    disk is the source of truth — the digest mirrors the file just written.
    """
    path = WATCHLIST_PATH if path is None else path
    fetch = fetch or _default_fetch

    if universe is None:
        import scanner_query
        try:
            universe = scanner_query.query_stage1_universe()
        except scanner_query.ScreenerQueryError as exc:
            log.warning("scanner outage: %s", exc)
            return _outage_fallback(exc, path, notify_text, notify_digest,
                                    stale_hours)
    rows = list((universe or {}).get("rows") or [])

    spy = (fetch(["SPY"]) or {}).get("SPY")
    if spy is None:
        raise RuntimeError("SPY frame missing — the regime gate cannot run; "
                           "aborting instead of screening blind")
    spy_closes = [float(v) for v in spy["close"].tolist()]
    regime_ok, why = stage1_filter.spy_regime_ok(spy_closes)
    if not regime_ok:
        notify_text(stage1_filter.ABORT_MESSAGE)
        log.warning("regime gate %s — %s", why, stage1_filter.ABORT_MESSAGE)
        return {"aborted": True, "reason": why, "rows": [],
                "message": stage1_filter.ABORT_MESSAGE, "path": path}

    pre = [r for r in rows if stage1_filter.prefilter_row(r)[0]]
    print(f"[service_a] universe {len(rows)} -> pre-pass {len(pre)} "
          f"(history-free gates only)", flush=True)
    if not pre:
        out = build_watchlist([], spy_closes, {}, spy_frame=spy,
                              fetch=lambda t: {"SPY": spy}, today=today,
                              notify=None, path=path)
        notify_digest(_read_payload(path))
        return {**out, "prefiltered": 0,
                "universe": (universe or {}).get("universe_count")}

    frames = dict(fetch([r["ticker"] for r in pre]) or {})
    frames.setdefault("SPY", spy)
    sma200_map = {}
    for t, frame in frames.items():
        if t == "SPY":
            continue
        series = sma200_series(frame)
        if series:
            sma200_map[t] = series
    out = build_watchlist(pre, spy_closes, sma200_map, spy_frame=spy,
                          fetch=lambda tickers: frames, today=today,
                          notify=None, path=path)
    if out.get("note"):
        notify_text(f"⚠️ {out['note']}")
    notify_digest(_read_payload(path))     # field-for-field vs the JSON on disk
    return {**out, "prefiltered": len(pre),
            "universe": (universe or {}).get("universe_count")}


if __name__ == "__main__":
    import sys

    if "--live" in sys.argv:               # real run: scanner + MCP history
        logging.basicConfig(level=logging.INFO,
                            format="%(levelname)s %(name)s: %(message)s")
        _summary = run_daily()
        print(json.dumps(_summary, indent=2, default=str)[:4000])
        raise SystemExit(0)

    import pandas as pd

    _T0 = __import__("datetime").date(2026, 9, 14)
    _TREND = [float(60 + i) for i in range(21)]
    _SPY_UP = [float(400 + i) for i in range(60)]
    _SPY_DOWN = [float(460 - i) for i in range(60)]

    def _row(t, **kw):
        r = {"ticker": t, "close": 100.0, "market_cap": 5e9,
             "avg_vol_50d": 2e6, "sma50": 90.0, "sma150": 80.0,
             "sma200": 70.0, "adx": 25.0, "plus_di": 22.0, "minus_di": 15.0,
             "high_52w": 110.0, "low_52w": 60.0, "earnings_date": "2027-01-01"}
        r.update(kw)
        return r

    def _frame6(n, px, drift, shake_at=None, shake_vol=8_000_000.0):
        idx = pd.date_range("2024-01-01", periods=n, freq="B")
        closes, vols = [], []
        for i in range(n):
            c = px + i * drift
            v = 2_000_000.0
            if shake_at is not None and i == shake_at:  # one down-day with
                c = px + i * drift - 1.5                # real volume forms
                v = shake_vol                           # the 10-bar baseline
            closes.append(c)
            vols.append(v)
        opens = [c * 0.999 if v == 2_000_000.0 else c * 1.01
                 for c, v in zip(closes, vols)]
        return pd.DataFrame(
            {"open": opens, "high": [c * 1.03 for c in closes],
             "low": [c * 0.97 for c in closes], "close": closes,
             "volume": vols}, index=idx)

    _SPY_SLOW = _frame6(300, 400.0, 0.005)
    _GOOD = _frame6(300, 100.0, 0.05, shake_at=289)  # down-day in the window
    _LAGGARD = _frame6(300, 100.0, 0.001)

    def _fetch_ok(tickers):
        return {"AAA": _GOOD, "BBB": _LAGGARD, "SPY": _SPY_SLOW}

    # --- abort path: SPY down -> no file, exact message, zero fetch ---------
    import tempfile as _tf

    _tmp = _tf.mkdtemp()
    _p = os.path.join(_tmp, "wl.json")
    _calls = []
    out = build_watchlist([_row("AAA")], _SPY_DOWN, {"AAA": _TREND},
                          fetch=lambda t: (_ for _ in ()).throw(
                              AssertionError("fetch on abort day")),
                          notify=_calls.append, path=_p)
    assert out["aborted"] and out["rows"] == [], out
    assert _calls == [stage1_filter.ABORT_MESSAGE], _calls
    assert not os.path.exists(_p)

    # --- 0 candidates -> empty JSON + message -------------------------------
    _calls.clear()
    out = build_watchlist([_row("ZZZ", close=5.0)], _SPY_UP,
                          {"ZZZ": _TREND}, fetch=_fetch_ok,
                          notify=_calls.append, path=_p, today=_T0)
    assert out["rows"] == [] and "no Stage-1" in out["message"], out
    assert _calls == [out["message"]]
    payload = json.load(open(_p, encoding="utf-8"))
    assert payload == {"rows": [], "funnel": {"stage1": 0, "stage2": 0}}, \
        payload

    # --- full funnel: AAA passes, BBB fails RS -> ranked, monotonic ---------
    out = build_watchlist([_row("AAA"), _row("BBB")], _SPY_UP,
                          {"AAA": _TREND, "BBB": _TREND}, fetch=_fetch_ok,
                          today=_T0, path=_p)
    assert out["funnel"] == {"stage1": 2, "stage2": 1}, out
    (only,) = out["rows"]
    assert only["ticker"] == "AAA" and only["rank"] == 1, only
    for k in ("mansfield_rs", "adr_pct", "squeeze_high", "squeeze_low",
              "atr14", "sma50", "close", "earnings_date",
              "max_down_vol_10d"):
        assert only[k] is not None, (k, only)
    assert only["squeeze_on"] is True and only["close"] == 100.0
    assert only["max_down_vol_10d"] == 8000000, only
    assert _pocket_baseline(_frame6(60, 100.0, 0.05)) is None  # no down-days
    assert "thin watchlist" in (out["note"] or ""), out  # 1 < 10 floor
    fresh = json.load(open(_p, encoding="utf-8"))        # fresh-reader check
    assert [r["ticker"] for r in fresh["rows"]] == ["AAA"], fresh
    rss = [r["mansfield_rs"] for r in fresh["rows"]]
    assert rss == sorted(rss, reverse=True), rss

    # --- > cap survivors -> top-by-RS; kill mid-write keeps the old ---------
    _many = [_row(f"S{i:02d}") for i in range(18)]
    _hist = {r["ticker"]: _TREND for r in _many}
    _frames = {r["ticker"]: _frame6(300, 100.0, 0.05 + i * 0.002)
               for i, r in enumerate(_many)}
    _frames["SPY"] = _SPY_SLOW
    out = build_watchlist(_many, _SPY_UP, _hist,
                          fetch=lambda t: _frames, today=_T0, path=_p,
                          cap=15)
    assert len(out["rows"]) == 15, len(out["rows"])
    rss = [r["mansfield_rs"] for r in out["rows"]]
    assert rss == sorted(rss, reverse=True), rss
    assert [r["rank"] for r in out["rows"]] == list(range(1, 16))
    _before = open(_p, encoding="utf-8").read()
    _real_replace = os.replace

    def _boom(*a, **k):
        raise KeyboardInterrupt("fault-injected kill")

    os.replace = _boom
    try:
        try:
            build_watchlist([_row("AAA")], _SPY_UP, {"AAA": _TREND},
                            fetch=_fetch_ok, today=_T0, path=_p)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("kill not raised")
    finally:
        os.replace = _real_replace
    assert open(_p, encoding="utf-8").read() == _before  # previous intact
    assert not [f for f in os.listdir(_tmp) if f.endswith(".tmp")]  # no orphans

    # --- missing SPY -> loud abort, never a blind ranking --------------------
    try:
        build_watchlist([_row("AAA")], _SPY_UP, {"AAA": _TREND},
                        fetch=lambda t: {"AAA": _GOOD}, today=_T0, path=_p)
    except RuntimeError as exc:
        assert "SPY frame missing" in str(exc), exc
    else:
        raise AssertionError("blind ranking not blocked")
    # --- sma200_series: fail-closed off short/missing history --------------
    _ser = sma200_series(_SPY_SLOW)
    assert len(_ser) == stage1_filter.TREND_SPAN + 1, len(_ser)
    assert _ser == sorted(_ser), _ser                      # rising trend
    assert sma200_series(_frame6(150, 100.0, 0.05)) == []  # < 200 bars
    assert sma200_series(_frame6(210, 100.0, 0.05)) == []  # < 21 SMA pts
    assert sma200_series(None) == [] and sma200_series({}) == []

    # --- run_daily: regime abort = ONE fetch, ONE message, no file ---------
    import scanner_query as _sq

    _p3 = os.path.join(_tmp, "wl3.json")
    _dl, _dig, _calls = [], [], []
    _SPY_DOWN_LONG = _frame6(300, 460.0, -0.05)           # close < SMA50
    # deterministic clock for the US-session guard: 12:00 UTC = 08:00 ET, i.e.
    # exactly when Service A runs (15:00 IDT)
    _MON = datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc)   # Monday
    _SAT = datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc)   # Saturday
    _SUN = datetime(2026, 9, 13, 12, 0, tzinfo=timezone.utc)   # Sunday
    out = run_daily(universe={"rows": [_row("AAA")], "universe_count": 1},
                    fetch=lambda t: (_calls.append(list(t)),
                                     {"SPY": _SPY_DOWN_LONG})[1],
                    notify_text=_dl.append, notify_digest=_dig.append,
                    path=_p3, now=_MON)
    assert out["aborted"] and out["rows"] == [], out
    assert _dl == [stage1_filter.ABORT_MESSAGE], _dl      # single message
    assert _dig == [], _dig                               # no digest on abort
    assert _calls == [["SPY"]], _calls                    # zero per-stock bars
    assert not os.path.exists(_p3), "abort day must not write a watchlist"

    # --- run_daily: full funnel -> JSON written -> digest = the file --------
    _dl.clear()
    _dig.clear()
    _uni = {"rows": [_row("AAA"), _row("BBB", close=5.0)], "universe_count": 2}
    _frames = {"AAA": _GOOD, "BBB": _LAGGARD}
    out = run_daily(universe=_uni,
                    fetch=lambda t: ({"SPY": _SPY_SLOW} if list(t) == ["SPY"]
                                     else _frames),
                    notify_text=_dl.append, notify_digest=_dig.append,
                    path=_p3, today=_T0, now=_MON)
    assert out["prefiltered"] == 1, out                   # BBB fails price
    assert [r["ticker"] for r in out["rows"]] == ["AAA"], out
    assert out["funnel"] == {"stage1": 1, "stage2": 1}, out
    assert len(_dig) == 1, _dig                           # one digest message
    assert _dig[0] == json.load(open(_p3, encoding="utf-8")), _dig
    assert any("thin watchlist" in m for m in _dl), _dl   # note sent as text
    assert json.load(open(_p3, encoding="utf-8"))["rows"][0]["rank"] == 1

    # --- run_daily: nothing survives the pre-pass -> empty JSON + digest ---
    _dl.clear()
    _dig.clear()
    out = run_daily(universe={"rows": [_row("ZZZ", close=5.0)],
                              "universe_count": 1},
                    fetch=lambda t: {"SPY": _SPY_SLOW}, notify_text=_dl.append,
                    notify_digest=_dig.append, path=_p3, today=_T0, now=_MON)
    assert out["rows"] == [] and out["prefiltered"] == 0, out
    assert _dl == [] and len(_dig) == 1 and _dig[0]["rows"] == [], (_dl, _dig)
    assert json.load(open(_p3, encoding="utf-8"))["rows"] == []

    # --- run_daily: screener outage -> stale banner + digest from file ----
    with open(_p3, "w", encoding="utf-8") as _fh:          # a good file to reuse
        json.dump({"rows": [{"rank": 1, "ticker": "AAA", "mansfield_rs": 5.0}],
                   "funnel": {"stage1": 4, "stage2": 1}}, _fh)
    _orig_q, _orig_wl = _sq.query_stage1_universe, _sq.WATCHLIST_PATH

    def _boom_query():
        raise _sq.ScreenerQueryError("offline-simulated outage")

    _sq.query_stage1_universe, _sq.WATCHLIST_PATH = _boom_query, _p3
    try:
        _dl.clear()
        _dig.clear()
        out = run_daily(fetch=lambda t: {"SPY": _SPY_SLOW},
                        notify_text=_dl.append, notify_digest=_dig.append,
                        path=_p3, now=_MON)
        assert out["outage"] and out["rows"], out
        assert len(_dl) == 1 and "reusing the last watchlist" in _dl[0], _dl
        assert _dig and _dig[0]["rows"][0]["ticker"] == "AAA", _dig
        _dl.clear()
        _dig.clear()
        _sq.WATCHLIST_PATH = os.path.join(_tmp, "missing.json")
        out = run_daily(fetch=lambda t: {"SPY": _SPY_SLOW},
                        notify_text=_dl.append, notify_digest=_dig.append,
                        path=os.path.join(_tmp, "missing.json"), now=_MON)
        assert out["outage"] and out["rows"] == [] and _dig == [], out
        assert len(_dl) == 1 and "no fresh watchlist" in _dl[0], _dl
    finally:
        _sq.query_stage1_universe, _sq.WATCHLIST_PATH = _orig_q, _orig_wl

    # --- market_session_ok: ET weekday gate (Task 23.2 owns holidays) ------
    assert market_session_ok(_MON) == (True, "US session day 2026-09-14 ET"), \
        market_session_ok(_MON)
    ok_sun, why_sun = market_session_ok(_SUN)
    assert not ok_sun and "US market closed" in why_sun and "Sunday" in why_sun
    ok_sat, why_sat = market_session_ok(_SAT)
    assert not ok_sat and "Saturday" in why_sat, why_sat
    assert market_session_ok(datetime(2026, 9, 14, 12, 0))[0]  # naive -> UTC

    # --- run_daily: weekend ET -> skipped, ONE message, zero work ----------
    _dl.clear()
    _dig.clear()
    _calls.clear()
    # fresh path: _p3 already holds the outage fixture above, so a stale file
    # would make the "must not write" assertion meaningless
    _p4 = os.path.join(_tmp, "wl_skip.json")
    out = run_daily(universe={"rows": [_row("AAA")], "universe_count": 1},
                    fetch=lambda t: (_calls.append(list(t)), {})[1],
                    notify_text=_dl.append, notify_digest=_dig.append,
                    path=_p4, now=_SUN)
    assert out["skipped"] and out["rows"] == [], out
    assert _calls == [] and _dig == [], (_calls, _dig)   # no fetch, no digest
    assert not os.path.exists(_p4), "skip day must not write a watchlist"
    assert len(_dl) == 1 and "skipped" in _dl[0] and "Sunday" in _dl[0], _dl

    # ... and a manual/weekend back-test can turn the guard off (env-driven)
    _guard_was = SESSION_GUARD
    globals()["SESSION_GUARD"] = False
    try:
        _dl.clear()
        _dig.clear()
        out = run_daily(universe={"rows": [_row("AAA")], "universe_count": 1},
                        fetch=lambda t: {"SPY": _SPY_SLOW},
                        notify_text=_dl.append, notify_digest=_dig.append,
                        path=_p4, today=_T0, now=_SUN)
        assert not out.get("skipped") and len(_dig) == 1, (out, _dig)
        assert os.path.exists(_p4), "guard off must write the watchlist"
    finally:
        globals()["SESSION_GUARD"] = _guard_was

    # --- run_daily: unexpected crash -> Telegram notice, then re-raise ------
    _dl.clear()

    def _boom_fetch(tickers):
        raise RuntimeError("offline-simulated crash")

    try:
        run_daily(universe={"rows": [_row("AAA")], "universe_count": 1},
                  fetch=_boom_fetch, notify_text=_dl.append,
                  notify_digest=_dig.append, path=_p3, now=_MON)
    except RuntimeError as exc:
        assert "offline-simulated crash" in str(exc), exc
    else:
        raise AssertionError("crash swallowed instead of re-raised")
    assert len(_dl) == 1 and "Service A run failed" in _dl[0], _dl

    print("service_a.py self-test: ALL CHECKS PASSED")
