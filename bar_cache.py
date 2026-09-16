"""
Local daily-bar cache — makes FULL-UNIVERSE and MULTI-YEAR backtests feasible
(Phase 20, Task 20.8).

Why this exists
---------------
The live funnel screens the WHOLE US market (~1100-1500 rows), and the
backtest must start from the same place or its profit numbers are wrong: a
"top-15 by market cap" run only ever sees today's mega-caps (survivorship +
look-ahead bias), which is exactly the population least likely to produce
fresh Stage-2 breakouts. Screening the whole market historically means
fetching ~400 tickers x up to 30y of daily bars. Doing that through the MCP
boundary on every run is both slow and rude to the upstream, so bars are
cached once here and reused.

This is a CACHE of the MCP boundary, not a second data source: every row in
these tables was written by history_service.fetch_batch -> tradingview-mcp ->
Yahoo chart (Rules.md data rule intact). Nothing is synthesized; a ticker with
no cache row is fetched, never approximated.

Layout (bars_cache.db, gitignored by the repo's ``*.db`` rule):
    bars(ticker, span, date, open, high, low, close, volume)  PK(ticker,span,date)
    meta(ticker, span, fetched_at, bars, oldest, newest)      PK(ticker,span)

Cache validity for a span:
    * fetched within BAR_CACHE_TTL_DAYS, AND
    * its oldest bar really reaches back over the span (the MCP silently
      downgrades an unknown period to 1y, so "how many bars came back" is NOT
      proof — the same check backtest.verify_span applies to SPY is applied
      here, per ticker).
Anything else is a MISS and gets refetched. A frame shorter than MIN_BARS is
treated as a drop, exactly like history_service does.

Public API (backtest.py consumes fetch_cached):
    fetch_cached(tickers, span, ...) -> {"frames", "dropped", "spy"}  (same
        shape as history_service.fetch_batch, so it is a drop-in fetch)
    stats() -> dict          cache size / coverage (dashboard shows it)
    clear(span=None) -> int  rows deleted

Standalone verification (offline, zero network):  venv python bar_cache.py
    JSON round-trips a synthetic frame exactly, span/TTL invalidation is
    proven, a short frame becomes a drop, and ONE injected fetch serves N
    cached reads.
    Real cache stats:  venv python bar_cache.py --stats
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

from contextlib import contextmanager

import pandas as pd
from dotenv import load_dotenv

load_dotenv()

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.environ.get("BAR_CACHE_PATH",
                            os.path.join(HERE, "bars_cache.db"))
TTL_DAYS = float(os.environ.get("BAR_CACHE_TTL_DAYS", "3"))
MIN_BARS = int(os.environ.get("HISTORY_MIN_BARS", "260"))
SPY_TICKER = "SPY"
_COLS = ("open", "high", "low", "close", "volume")
_LOCK = threading.Lock()          # bot thread vs dashboard thread

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
    ticker TEXT NOT NULL,
    span   TEXT NOT NULL,
    date   TEXT NOT NULL,
    open REAL, high REAL, low REAL, close REAL, volume REAL,
    PRIMARY KEY (ticker, span, date)
);
CREATE TABLE IF NOT EXISTS meta (
    ticker TEXT NOT NULL,
    span   TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    bars INTEGER NOT NULL,
    oldest TEXT, newest TEXT,
    PRIMARY KEY (ticker, span)
);
CREATE INDEX IF NOT EXISTS ix_bars_ticker_span ON bars (ticker, span);
"""


def _con() -> sqlite3.Connection:
    """WAL + busy_timeout; one connection per call (no shared-conn traps)."""
    if os.path.dirname(CACHE_PATH):
        os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
    con = sqlite3.connect(CACHE_PATH, timeout=30.0)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    return con


@contextmanager
def _db():
    """Transactional connection that is really CLOSED afterwards.

    ``with sqlite3.connect(...)`` commits but never closes, which leaks file
    handles — and on Windows an open handle silently defeats the cache file's
    own cleanup (the temp DB survives). Hence an explicit close in ``finally``.
    """
    con = _con()
    try:
        with con:                       # transaction: commit / rollback
            yield con
    finally:
        con.close()


def init_db() -> None:
    with _LOCK, _db() as con:
        con.executescript(_SCHEMA)
    _INIT["path"] = CACHE_PATH


_INIT = {"path": None}


def _ensure() -> None:
    """Create the tables before any read/write, once per cache FILE.

    Keyed on the path rather than a plain bool: the self-check points
    CACHE_PATH at a throwaway file, and a bool would skip the create for the
    new file - every read would then die with "no such table: meta", which is
    exactly what the first live run hit.
    """
    if _INIT["path"] != CACHE_PATH:
        init_db()


def _span_years(span: str) -> float | None:
    """'20y' -> 20.0; anything without a year suffix -> None (1mo/1y style)."""
    s = str(span or "").strip().lower()
    return float(s[:-1]) if s.endswith("y") and s[:-1].isdigit() else None


def _norm(ticker: str) -> str:
    return str(ticker).strip().upper()


def put(ticker: str, span: str, frame: pd.DataFrame) -> int:
    """Store one frame (must be a date-indexed OHLCV DataFrame)."""
    if frame is None or not len(frame):
        return 0
    _ensure()
    t, now = _norm(ticker), datetime.now(timezone.utc).isoformat(
        timespec="seconds")
    rows = []
    for ts, r in frame.iterrows():
        rows.append((t, span, pd.Timestamp(ts).strftime("%Y-%m-%d"),
                     float(r["open"]), float(r["high"]), float(r["low"]),
                     float(r["close"]), float(r.get("volume") or 0.0)))
    meta = (t, span, now, len(rows), rows[0][2], rows[-1][2])
    with _LOCK, _db() as con:
        con.executemany(
            "INSERT OR REPLACE INTO bars (ticker, span, date, open, high, "
            "low, close, volume) VALUES (?,?,?,?,?,?,?,?)", rows)
        con.execute(
            "INSERT OR REPLACE INTO meta (ticker, span, fetched_at, bars, "
            "oldest, newest) VALUES (?,?,?,?,?,?)", meta)
    return len(rows)


def get(ticker: str, span: str) -> pd.DataFrame | None:
    """Cached frame for (ticker, span) or None. Same shape as a fetched one."""
    _ensure()
    with _db() as con:
        rows = con.execute(
            "SELECT date, open, high, low, close, volume FROM bars "
            "WHERE ticker=? AND span=? ORDER BY date", (_norm(ticker), span)
        ).fetchall()
    if not rows:
        return None
    df = pd.DataFrame(rows, columns=("date",) + _COLS)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df = df.dropna(subset=["date"]).set_index("date").sort_index()
    for c in _COLS:
        df[c] = df[c].astype(float)
    return df


def meta_of(ticker: str, span: str) -> dict | None:
    _ensure()
    with _db() as con:
        r = con.execute(
            "SELECT fetched_at, bars, oldest, newest FROM meta "
            "WHERE ticker=? AND span=?", (_norm(ticker), span)).fetchone()
    return (dict(zip(("fetched_at", "bars", "oldest", "newest"), r))
            if r else None)


def _is_fresh(meta: dict, span: str, now=None) -> bool:
    """Fresh = fetched recently AND its history really covers the span.

    The coverage half is the important one: the deployed MCP rewrites an
    unknown period to 1y, so a "20y" cache holding 250 bars is a lie that would
    silently become wrong backtest numbers.
    """
    try:
        age_d = ((now or datetime.now(timezone.utc))
                 - datetime.fromisoformat(meta["fetched_at"])).total_seconds() \
            / 86400.0
    except (KeyError, TypeError, ValueError):
        return False
    if age_d > TTL_DAYS or age_d < 0:
        return False
    yrs = _span_years(span)
    if yrs is None or not meta.get("oldest"):
        return yrs is None                 # non-year spans: age alone decides
    try:
        have = ((now or datetime.now(timezone.utc))
                - datetime.fromisoformat(meta["oldest"] + "T00:00:00+00:00")
                ).total_seconds() / (365.25 * 86400.0)
    except ValueError:
        return False
    return have >= 0.85 * yrs
def fetch_cached(tickers, span: str, refresh: bool = False, fetch=None,
                 include_spy: bool = True, printer=None) -> dict:
    """Cached drop-in replacement for ``history_service.fetch_batch``.

    Returns the SAME shape: {"frames": {ticker: DataFrame}, "dropped":
    {ticker: reason}, "spy": DataFrame}. Only cache MISSES hit the network
    (one batched MCP session via ``fetch``, default fetch_batch).

    ``fetch`` is injectable so the self-check runs with zero network.
    """
    say = printer or (lambda *_a: None)
    _ensure()
    want = [_norm(t) for t in dict.fromkeys(tickers or []) if t]
    if include_spy:
        want = list(dict.fromkeys(want + [SPY_TICKER]))
    t0 = time.perf_counter()
    frames: dict[str, pd.DataFrame] = {}
    dropped: dict[str, str] = {}
    missing = []
    for t in want:
        if refresh:
            missing.append(t)
            continue
        meta = meta_of(t, span)
        if meta and _is_fresh(meta, span):
            fr = get(t, span)
            if fr is not None and len(fr) >= MIN_BARS:
                frames[t] = fr
                continue
            if fr is not None:             # cached but too thin -> real drop
                dropped[t] = (f"only {len(fr)} bars (< {MIN_BARS}) "
                              f"— recent IPO / thin history")
                continue
        missing.append(t)
    if missing:
        say(f"[bar_cache] {len(frames)} cached, {len(missing)} to fetch "
            f"(span {span})")
        payload = (fetch or _default_fetch)(missing, span)
        for t, fr in (payload.get("frames") or {}).items():
            if fr is None or not len(fr):
                continue
            # history_service already applies this rule, but the cache must not
            # TRUST that: a short frame written here would become a silent
            # short frame on every later run.
            if len(fr) < MIN_BARS:
                dropped[_norm(t)] = (f"only {len(fr)} bars (< {MIN_BARS}) "
                                     f"— recent IPO / thin history")
                continue
            put(t, span, fr)
            frames[_norm(t)] = fr
        for t, why in (payload.get("dropped") or {}).items():
            dropped[_norm(t)] = why
        spy_new = payload.get("spy")
        if spy_new is not None and len(spy_new) and SPY_TICKER not in frames:
            put(SPY_TICKER, span, spy_new)
            frames[SPY_TICKER] = spy_new
    else:
        say(f"[bar_cache] all {len(frames)} frames from cache (span {span})")
    spy = frames.pop(SPY_TICKER, None)
    say(f"[bar_cache] {len(frames)} kept / {len(dropped)} dropped in "
        f"{time.perf_counter() - t0:.1f}s (span {span}, "
        f"{'refreshed' if refresh else 'cache-first'})")
    for t, why in dropped.items():
        say(f"  drop {t}: {why}")
    if include_spy and spy is None:
        raise RuntimeError(
            f"SPY history missing after retries "
            f"({dropped.get(SPY_TICKER, 'not fetched')}) — Mansfield RS needs "
            f"a benchmark; aborting instead of ranking blind")
    return {"frames": frames, "dropped": dropped, "spy": spy}


def _default_fetch(tickers, span):
    """The real boundary: one batched MCP session. Import kept local so this
    module stays importable without the MCP client loaded."""
    import history_service

    return history_service.fetch_batch(list(tickers), period=span,
                                      include_spy=False)


def stats() -> dict:
    """Cache coverage/size — the dashboard's provenance strip shows this."""
    if not os.path.exists(CACHE_PATH):
        return {"path": CACHE_PATH, "exists": False, "rows": 0,
                "tickers": 0, "size_mb": 0.0, "oldest": None, "newest": None}
    init_db()
    with _db() as con:
        rows, tickers, oldest, newest = con.execute(
            "SELECT COUNT(*), COUNT(DISTINCT ticker), MIN(date), MAX(date) "
            "FROM bars").fetchone()
    return {"path": CACHE_PATH, "exists": True, "rows": rows,
            "tickers": tickers, "oldest": oldest, "newest": newest,
            "size_mb": round(os.path.getsize(CACHE_PATH) / 1e6, 2)}


def clear(span: str | None = None) -> int:
    """Drop cache rows (all spans, or one span). Returns rows deleted."""
    init_db()
    with _LOCK, _db() as con:
        if span:
            n = con.execute("SELECT COUNT(*) FROM bars WHERE span=?",
                            (span,)).fetchone()[0]
            con.execute("DELETE FROM bars WHERE span=?", (span,))
            con.execute("DELETE FROM meta WHERE span=?", (span,))
        else:
            n = con.execute("SELECT COUNT(*) FROM bars").fetchone()[0]
            con.execute("DELETE FROM bars")
            con.execute("DELETE FROM meta")
    return n


# ---------------------------------------------------------------- offline
def _self_check(cache_path: str) -> None:
    """Offline self-check against a THROWAWAY cache file (zero network)."""
    global CACHE_PATH
    keep, CACHE_PATH = CACHE_PATH, cache_path
    try:
        _run_checks()
    finally:
        CACHE_PATH = keep


def _run_checks() -> None:
    clear()
    init_db()
    assert stats()["rows"] == 0, stats()

    # --- round-trip is EXACT (same cents, same dates, same columns) ---------
    # Span "5y" with ~6 years of bars: the fixture must HONESTLY cover the span
    # (a 300-bar frame under "5y" is refused by _is_fresh, as it should be).
    N = 1500
    idx = pd.date_range("2015-01-01", periods=N, freq="B")
    fr = pd.DataFrame({
        "open": [100.0 + i for i in range(N)],
        "high": [101.0 + i for i in range(N)],
        "low": [99.0 + i for i in range(N)],
        "close": [100.5 + i for i in range(N)],
        "volume": [2_000_000.0] * N}, index=idx)
    assert put("AAPL", "5y", fr) == N
    back = get("AAPL", "5y")
    assert back is not None and len(back) == N, back
    assert list(back.columns) == list(_COLS), list(back.columns)
    assert isinstance(back.index, pd.DatetimeIndex), back.index
    for c in _COLS:
        assert back[c].tolist() == fr[c].tolist(), c
    assert back.index[0] == fr.index[0] and back.index[-1] == fr.index[-1]
    assert meta_of("AAPL", "5y")["bars"] == N
    assert get("aapl", "5y") is not None        # case-insensitive
    assert get("AAPL", "20y") is None           # span is part of the key
    assert get("MSFT", "5y") is None

    # --- re-writing REPLACES: no duplicate bars -----------------------------
    put("AAPL", "5y", fr)
    assert stats()["rows"] == N and stats()["tickers"] == 1, stats()

    # --- span coverage: a 1y payload stored under a 5y key is NOT fresh -----
    short_idx = pd.date_range(end=datetime.now(timezone.utc).date(),
                              periods=260, freq="B")
    short = pd.DataFrame({c: [1.0] * 260 for c in _COLS}, index=short_idx)
    put("LIAR", "5y", short)
    meta = meta_of("LIAR", "5y")
    assert not _is_fresh(meta, "5y"), meta       # ~1y of bars under a 5y key
    assert _is_fresh(meta, "1y"), meta           # ...honestly fresh as 1y

    # --- TTL / clock-skew / missing meta ------------------------------------
    _now = datetime.now(timezone.utc)
    old = dict(meta, fetched_at=(_now - timedelta(days=TTL_DAYS + 1)
                                 ).isoformat(timespec="seconds"))
    assert not _is_fresh(old, "1y"), old
    future = dict(meta, fetched_at=(_now + timedelta(days=1)
                                    ).isoformat(timespec="seconds"))
    assert not _is_fresh(future, "1y"), future
    assert not _is_fresh({}, "1y")

    # --- fetch_cached: ONE injected fetch serves N cached reads -------------
    calls = []

    def _fake_fetch(tickers, span):
        calls.append((tuple(sorted(tickers)), span))
        out = {}
        for t in tickers:
            if t == "TINY":
                out[t] = short.iloc[:10]          # < MIN_BARS -> drop
                continue
            if t == "IPO":
                out[t] = short                    # 260 bars -> fine
                continue
            out[t] = fr
        return {"frames": out, "dropped": {}, "spy": fr}

    r1 = fetch_cached(["AAPL", "MSFT", "TINY", "IPO"], "5y",
                      fetch=_fake_fetch, refresh=True)
    assert len(calls) == 1, calls
    assert set(calls[0][0]) == {"AAPL", "MSFT", "TINY", "IPO", "SPY"}, calls
    assert calls[0][1] == "5y", calls
    # TINY (10 bars) is a DROP, never a short frame; IPO (260 bars) is legal.
    assert set(r1["frames"]) == {"AAPL", "IPO", "MSFT"}, sorted(r1["frames"])
    assert "only 10 bars" in r1["dropped"]["TINY"], r1["dropped"]
    assert r1["spy"] is not None and "spy" not in r1["frames"]
    calls.clear()
    r2 = fetch_cached(["AAPL", "MSFT", "TINY", "IPO"], "5y", fetch=_fake_fetch)
    # AAPL/MSFT come from cache; TINY is never stored (it is a drop) and IPO's
    # 1y-deep history is not fresh under a 5y key, so both are refetched.
    assert len(calls) == 1 and set(calls[0][0]) == {"TINY", "IPO"}, calls
    assert set(r2["frames"]) == {"AAPL", "IPO", "MSFT"}, sorted(r2["frames"])

    # --- a thin CACHED frame is a drop, never a silent short frame ----------
    put("THIN", "5y", fr.iloc[:10])
    r3 = fetch_cached(["THIN"], "5y", fetch=_fake_fetch)
    assert "only 10 bars" in r3["dropped"]["THIN"], r3
    assert "THIN" not in r3["frames"], r3

    # --- missing SPY is fatal, exactly like history_service -----------------
    # A REAL SPY failure means SPY is absent from frames AND carries a drop
    # reason (returning SPY inside frames would be a success, not a failure).
    def _no_spy(tickers, span):
        return {"frames": {t: fr for t in tickers if t != SPY_TICKER},
                "dropped": {SPY_TICKER: "mcp fetch failed x3: timeout"},
                "spy": None}

    try:
        fetch_cached(["AAPL"], "5y", fetch=_no_spy, refresh=True)
    except RuntimeError as exc:
        assert "SPY history missing" in str(exc), exc
    else:
        raise AssertionError("missing SPY swallowed instead of raised")

    # --- clear() ------------------------------------------------------------
    before = stats()["rows"]
    assert before > 0, before
    assert clear("5y") == before, (clear("5y"), before)
    assert clear() == 0, clear()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Local daily-bar cache for the backtest (Task 20.8).")
    ap.add_argument("--stats", action="store_true", help="print cache stats")
    ap.add_argument("--clear", action="store_true", help="drop cache rows")
    ap.add_argument("--span", default=None, help="with --clear: one span only")
    ap.add_argument("--check", action="store_true",
                    help="offline self-check (default with no flags)")
    ap.add_argument("--keep", action="store_true",
                    help="with --check: use the REAL cache file")
    args = ap.parse_args(argv)

    if args.stats:
        print(json.dumps(stats(), indent=2))
        return 0
    if args.clear:
        print(f"cleared {clear(args.span)} cache rows"
              f"{' for span ' + args.span if args.span else ''}")
        return 0
    path = CACHE_PATH if args.keep else CACHE_PATH + ".selftest"
    try:
        _self_check(path)
        print("ALL CHECKS PASSED  (offline: exact round-trip, span/TTL "
              "invalidation, thin-frame drop, one-fetch-many-reads, "
              "missing-SPY abort, clear)")
        return 0
    finally:
        for suffix in ("", "-wal", "-shm"):
            p = path + suffix
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


if __name__ == "__main__":
    raise SystemExit(main())