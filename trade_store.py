"""
Trade store - the PENDING -> APPROVED -> EXECUTED ledger (Phase 21, Task 21.1).
==============================================================================
`trades.db` (SEPARATE from scanner_results.db: the scanner DB is a scan log,
this is an accounting ledger). stdlib `sqlite3` only, parameterized SQL
everywhere (Rules.md).

Why a store and not a dict: the Telegram bot thread writes the decision while
the executor thread reads it, and Service B (Phase 22) restarts mid-flight.
So the state machine, the "one live trade per ticker per session" rule and the
crash recovery all live HERE, in one place, instead of being re-guessed by
every caller.

State machine (illegal transitions raise IllegalTransition):
    PENDING  -> APPROVED | REJECTED | EXPIRED
    APPROVED -> EXECUTED | EXPIRED
    EXECUTED -> (terminal: exit_price/exit_time/pnl_r are filled later by the
                 Task 22.6 reconcile / Phase 24 profitability gate)
    REJECTED, EXPIRED -> terminal (never leave)

Uniqueness (Task 21.1): "UNIQUE non-terminal trade per (ticker, trade_date)" is
enforced by a PARTIAL unique index - one live trade per ticker per session,
where live = PENDING | APPROVED | EXECUTED-with-no-exit. A REJECTED/EXPIRED row
frees the slot, and so does closing an EXECUTED row, so a later signal the same
session is not blocked by a dead row. Cross-SESSION carry ("an EXECUTED swing
position from a prior day") is a different question and is answered by
open_position(ticker) - Task 22.2's trigger calls it before firing a new signal.

Concurrency: WAL journal + busy_timeout (cross-process) + a module lock
(in-process, bot thread vs executor thread). Every public call opens its own
connection inside the lock - no shared connection and no check_same_thread
surprises.

Public API:
    init_db(path=None)                     create tables/indexes (idempotent)
    create_pending(ticker, trade_date, breakout_price, stop_price,
                   target_price, shares=0, rvol=None, sector=None, ttl=None,
                   now=None, path=None) -> dict        raises DuplicateTrade
    get(trade_id, path=None) -> dict | None
    set_state(trade_id, state, now=None, note=None, path=None) -> dict
        raises TradeNotFound / IllegalTransition
    approve(...) / reject(...) / expire(...) / mark_executed(...)
    record_exit(trade_id, exit_price, pnl_r, exit_time=None, path=None)
    sweep_expired(now=None, notify=None, path=None) -> list[dict]
        PENDING whose approval TTL ran out -> EXPIRED (Task 21.3's sweeper)
    recover_orphans(notify=None, path=None) -> list[dict]
        startup recovery: an APPROVED row (crash before placement) -> EXPIRED
        + ONE Telegram notice. Never raises on a failed message.
    open_position(ticker, path=None) -> dict | None     (Task 22.2 carry check)
    active_trades(ticker=None, path=None) -> list[dict]  (Task 22.8 sector cap)
    pending_for_message(message_id, ...) -> dict | None  (Task 21.3 edit path)

Self-check (offline, zero network, incl. the 2-process stress):
    venv python trade_store.py
Startup recovery (real Telegram notice):
    venv python trade_store.py --recover
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

load_dotenv()

log = logging.getLogger(__name__)

HERE = os.path.dirname(os.path.abspath(__file__))
TRADES_PATH = os.environ.get("TRADES_DB", os.path.join(HERE, "trades.db"))
APPROVAL_TTL_S = int(os.environ.get("TRADE_APPROVAL_TTL_S", "180"))
BUSY_TIMEOUT_MS = int(os.environ.get("TRADES_BUSY_TIMEOUT_MS", "5000"))

STATES = ("PENDING", "APPROVED", "REJECTED", "EXECUTED", "EXPIRED")
LIVE_STATES = ("PENDING", "APPROVED", "EXECUTED")   # + exit_price IS NULL
DECIDED_BY = {
    "PENDING": ("APPROVED", "REJECTED", "EXPIRED"),
    "APPROVED": ("EXECUTED", "EXPIRED"),
    "EXECUTED": (),
    "REJECTED": (),
    "EXPIRED": (),
}

_LOCK = threading.Lock()          # in-process: bot thread vs executor thread

_DDL = """
CREATE TABLE IF NOT EXISTS trades (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_date     TEXT    NOT NULL,
    ticker         TEXT    NOT NULL,
    signal_id      TEXT,
    state          TEXT    NOT NULL CHECK (state IN
                   ('PENDING','APPROVED','REJECTED','EXECUTED','EXPIRED')),
    breakout_price REAL    NOT NULL,
    stop_price     REAL    NOT NULL,
    target_price   REAL    NOT NULL,
    shares         INTEGER NOT NULL DEFAULT 0,
    rvol           REAL,
    message_id     INTEGER,
    sector         TEXT,
    created_at     TEXT    NOT NULL,
    decided_at     TEXT,
    expires_at     TEXT,
    exit_price     REAL,
    exit_time      TEXT,
    pnl_r          REAL,
    note           TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_trades_live_ticker_day
    ON trades(ticker, trade_date)
    WHERE state IN ('PENDING','APPROVED','EXECUTED') AND exit_price IS NULL;
CREATE INDEX IF NOT EXISTS ix_trades_ticker_state ON trades(ticker, state);
CREATE INDEX IF NOT EXISTS ix_trades_state_expires ON trades(state, expires_at);
"""


class TradeStoreError(RuntimeError):
    """Base class for every store failure (never a bare sqlite3 error)."""


class DuplicateTrade(TradeStoreError):
    """A live trade already exists for this (ticker, trade_date)."""


class IllegalTransition(TradeStoreError):
    """The requested state change is not in the state machine."""


class TradeNotFound(TradeStoreError):
    """No such trade id."""


_COLUMNS = ("trade_date", "ticker", "signal_id", "state", "breakout_price",
            "stop_price", "target_price", "shares", "rvol", "message_id",
            "sector", "created_at", "decided_at", "expires_at", "exit_price",
            "exit_time", "pnl_r", "note")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(ts: datetime | None) -> str | None:
    """Timestamps are stored as ISO-8601 seconds in UTC (lexicographic sort)."""
    return None if ts is None else ts.isoformat(timespec="seconds")


def connect(path: str | None = None) -> sqlite3.Connection:
    """A fresh connection: WAL + busy_timeout, row_factory = sqlite3.Row."""
    conn = sqlite3.connect(path or TRADES_PATH, timeout=BUSY_TIMEOUT_MS / 1000.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db(path: str | None = None) -> None:
    """Create the table + indexes. Idempotent; safe to call on every start."""
    with _LOCK:
        conn = connect(path)
        try:
            conn.executescript(_DDL)
            conn.commit()
        finally:
            conn.close()


def _fetch(conn, sql, params) -> dict | None:
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row is not None else None


def _rows(conn, sql, params) -> list:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get(trade_id: int, path: str | None = None) -> dict | None:
    """One trade as a dict (None when unknown) - never raises."""
    with _LOCK:
        conn = connect(path)
        try:
            conn.executescript(_DDL)          # self-heal on a cold db
            return _fetch(conn, "SELECT * FROM trades WHERE id = ?", (trade_id,))
        finally:
            conn.close()


def create_pending(ticker: str, trade_date: str, breakout_price: float,
                   stop_price: float, target_price: float, shares: int = 0,
                   rvol: float | None = None, sector: str | None = None,
                   ttl: int | None = None, now: datetime | None = None,
                   message_id: int | None = None,
                   path: str | None = None) -> dict:
    """Insert a PENDING approval request; returns the stored row.

    ``trade_date`` is REQUIRED and must be the ET session date - it is half of
    the uniqueness key, so deriving it from a clock in here would silently
    change the dedup rule. ``expires_at`` = now + APPROVAL_TTL_S (Task 21.2's
    3 min). Raises DuplicateTrade when a live trade owns this ticker/session.
    """
    created = now or _now()
    expires = created + timedelta(seconds=APPROVAL_TTL_S if ttl is None else ttl)
    with _LOCK:
        conn = connect(path)
        try:
            conn.executescript(_DDL)
            try:
                cur = conn.execute(
                    "INSERT INTO trades (trade_date, ticker, state, "
                    "breakout_price, stop_price, target_price, shares, rvol, "
                    "sector, message_id, created_at, expires_at) "
                    "VALUES (?, ?, 'PENDING', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (trade_date, ticker, float(breakout_price),
                     float(stop_price), float(target_price), int(shares),
                     rvol, sector, message_id, _iso(created), _iso(expires)))
            except sqlite3.IntegrityError as exc:
                raise DuplicateTrade(
                    f"{ticker} already has a live trade on {trade_date} "
                    f"({exc})") from exc
            rid = int(cur.lastrowid)
            # signal_id is the Task 21.3 callback token (approve:<signal_id>):
            # the row id, written in the same transaction as the insert.
            conn.execute("UPDATE trades SET signal_id = ? WHERE id = ?",
                         (str(rid), rid))
            conn.commit()
            return _fetch(conn, "SELECT * FROM trades WHERE id = ?", (rid,))
        finally:
            conn.close()


def set_state(trade_id: int, state: str, now: datetime | None = None,
              note: str | None = None, path: str | None = None,
              **fields) -> dict:
    """Move a trade to ``state`` (validated) + optional extra columns.

    Raises TradeNotFound for an unknown id and IllegalTransition when the move
    is not in the state machine. ``decided_at`` is stamped the moment a PENDING
    row leaves PENDING - i.e. when the decision was made.
    """
    if state not in STATES:
        raise IllegalTransition(f"unknown state {state!r}")
    with _LOCK:
        conn = connect(path)
        try:
            conn.executescript(_DDL)
            row = _fetch(conn, "SELECT * FROM trades WHERE id = ?", (trade_id,))
            if row is None:
                raise TradeNotFound(f"trade {trade_id} not found")
            if state not in DECIDED_BY[row["state"]]:
                raise IllegalTransition(
                    f"trade {trade_id}: {row['state']} -> {state} not allowed "
                    f"(allowed: {', '.join(DECIDED_BY[row['state']]) or 'none'})")
            sets, params = ["state = ?"], [state]
            if row["state"] == "PENDING":
                sets.append("decided_at = ?")
                params.append(_iso(now or _now()))
            for col, val in fields.items():
                if col not in _COLUMNS:
                    raise TradeStoreError(f"unknown column {col!r}")
                sets.append(f"{col} = ?")
                params.append(val)
            if note is not None:
                sets.append("note = ?")
                params.append(note)
            params.append(trade_id)
            conn.execute(f"UPDATE trades SET {', '.join(sets)} WHERE id = ?",
                         params)
            conn.commit()
            return _fetch(conn, "SELECT * FROM trades WHERE id = ?", (trade_id,))
        finally:
            conn.close()


def approve(trade_id: int, **kw) -> dict:
    """PENDING -> APPROVED (the user pressed the button in time)."""
    return set_state(trade_id, "APPROVED", **kw)


def reject(trade_id: int, **kw) -> dict:
    """PENDING -> REJECTED (the user declined)."""
    return set_state(trade_id, "REJECTED", **kw)


def expire(trade_id: int, **kw) -> dict:
    """PENDING/APPROVED -> EXPIRED (TTL ran out, crash, or orphan recovery)."""
    return set_state(trade_id, "EXPIRED", **kw)


def mark_executed(trade_id: int, **kw) -> dict:
    """APPROVED -> EXECUTED (broker confirmed the entry: Task 22.5)."""
    return set_state(trade_id, "EXECUTED", **kw)


def record_exit(trade_id: int, exit_price: float, pnl_r: float,
                exit_time: datetime | None = None, note: str | None = None,
                path: str | None = None) -> dict:
    """Fill the closed-trade columns of an EXECUTED row (Task 22.6 / 24 gate).

    Setting exit_price also frees the (ticker, trade_date) slot: the partial
    unique index only covers rows whose exit_price IS NULL.
    """
    with _LOCK:
        conn = connect(path)
        try:
            conn.executescript(_DDL)
            row = _fetch(conn, "SELECT * FROM trades WHERE id = ?", (trade_id,))
            if row is None:
                raise TradeNotFound(f"trade {trade_id} not found")
            if row["state"] != "EXECUTED":
                raise IllegalTransition(
                    f"trade {trade_id}: exit recorded on {row['state']} (only "
                    f"an EXECUTED trade can be closed)")
            conn.execute("UPDATE trades SET exit_price = ?, exit_time = ?, "
                         "pnl_r = ?, note = COALESCE(?, note) WHERE id = ?",
                         (float(exit_price), _iso(exit_time or _now()),
                          float(pnl_r), note, trade_id))
            conn.commit()
            return _fetch(conn, "SELECT * FROM trades WHERE id = ?", (trade_id,))
        finally:
            conn.close()


def _notify(notify, text: str) -> bool:
    """Send through an injected callable; NEVER raise (message != state)."""
    try:
        notify(text)
        return True
    except Exception as exc:                      # network/API failure
        log.warning("trade_store notify failed (%s): %s", type(exc).__name__,
                    exc)
        return False


def _expire_quietly(row: dict, now: datetime | None, path: str | None,
                    note: str) -> dict | None:
    """Expire ONE row, tolerating a decision that landed mid-sweep.

    The bot thread can decide a row between the read and the write (the classic
    tap-at-the-TTL-boundary race). That is a race, not an error: skip the row
    and let the decision stand, instead of killing an unattended sweep with an
    IllegalTransition.
    """
    try:
        return set_state(row["id"], "EXPIRED", now=now, path=path, note=note)
    except (IllegalTransition, TradeNotFound) as exc:
        log.info("skipping expiry of trade %s: %s", row.get("id"), exc)
        return None


def sweep_expired(now: datetime | None = None, notify=None,
                  path: str | None = None) -> list:
    """PENDING rows past ``expires_at`` -> EXPIRED (+ optional batch notice).

    The Task 21.3 sweeper calls this every 30s, so a request the user never
    tapped cannot stay approvable after the price moved.
    """
    now = now or _now()
    with _LOCK:
        conn = connect(path)
        try:
            conn.executescript(_DDL)
            stale = _rows(conn, "SELECT * FROM trades WHERE state = 'PENDING' "
                                "AND expires_at IS NOT NULL AND "
                                "expires_at <= ?", (_iso(now),))
        finally:
            conn.close()
    done = [r for r in (_expire_quietly(row, now, path,
                                        "approval TTL expired (sweeper)")
                        for row in stale) if r]
    if done and notify is not None:
        _notify(notify, f"Expired {len(done)} unapproved trade request(s) - "
                        f"the price moved, nothing was placed.")
    return done


def recover_orphans(notify=None, now: datetime | None = None,
                    path: str | None = None) -> list:
    """Startup recovery: an APPROVED trade whose placement never happened.

    Service B crashed between the approval and the broker call (Task 22.4), so
    the row is a promise nobody will keep: expire it and tell the user, rather
    than leaving an APPROVED ghost that blocks the ticker's slot forever. A
    PENDING row is deliberately NOT touched here - the TTL sweeper owns it.
    """
    with _LOCK:
        conn = connect(path)
        try:
            conn.executescript(_DDL)
            orphans = _rows(conn, "SELECT * FROM trades "
                                  "WHERE state = 'APPROVED'", ())
        finally:
            conn.close()
    done = [r for r in (_expire_quietly(
        row, now or _now(), path,
        "orphan APPROVED recovered at startup (no placement)")
        for row in orphans) if r]
    if done and notify is not None:
        tickers = ", ".join(sorted({r["ticker"] for r in done}))
        _notify(notify, f"Recovered {len(done)} orphaned APPROVED trade(s) "
                        f"-> EXPIRED (crash before placement): {tickers}. "
                        f"Nothing was sent to the broker.")
    return done


def open_position(ticker: str, path: str | None = None) -> dict | None:
    """The live EXECUTED position in ``ticker`` (None when flat).

    Task 22.2's no-pyramiding check: an EXECUTED swing carry from a PRIOR day
    is invisible to the (ticker, trade_date) index, so the trigger asks here.
    """
    with _LOCK:
        conn = connect(path)
        try:
            conn.executescript(_DDL)
            return _fetch(conn, "SELECT * FROM trades WHERE ticker = ? AND "
                                "state = 'EXECUTED' AND exit_price IS NULL "
                                "ORDER BY id DESC LIMIT 1", (ticker,))
        finally:
            conn.close()


def active_trades(ticker: str | None = None,
                  path: str | None = None) -> list:
    """Every live trade (PENDING / APPROVED / open EXECUTED), newest first.

    Feeds the Task 22.8 exposure + sector caps: the caller counts these rows
    (and their ``sector`` values) before sizing a new position.
    """
    sql = ("SELECT * FROM trades WHERE state IN ("
           + ",".join("?" for _ in LIVE_STATES) + ") AND exit_price IS NULL")
    params: tuple = tuple(LIVE_STATES)
    if ticker:
        sql += " AND ticker = ?"
        params = params + (ticker,)
    sql += " ORDER BY id DESC"
    with _LOCK:
        conn = connect(path)
        try:
            conn.executescript(_DDL)
            return _rows(conn, sql, params)
        finally:
            conn.close()


def pending_for_message(message_id: int,
                        path: str | None = None) -> dict | None:
    """The PENDING trade that owns a Telegram message (Task 21.3 edit path)."""
    with _LOCK:
        conn = connect(path)
        try:
            conn.executescript(_DDL)
            return _fetch(conn, "SELECT * FROM trades WHERE message_id = ? "
                                "AND state = 'PENDING' ORDER BY id DESC "
                                "LIMIT 1", (message_id,))
        finally:
            conn.close()


def _stress_worker(path: str, wid: int, n: int) -> None:
    """One contender process: n unique creates + state churn (Task 21.1).

    Each op is a unique (ticker, date) pair, so the unique index is exercised
    (not tripped) while two processes fight over the same WAL db.
    """
    init_db(path)
    for i in range(n):
        ticker = f"W{wid}-{i:03d}"
        row = create_pending(ticker, "2026-09-15", 100.0, 95.0, 112.5, rvol=2.0,
                             sector="Technology", path=path)
        approve(row["id"], path=path)
        if i % 3 == 0:
            mark_executed(row["id"], path=path)
        elif i % 3 == 1:
            expire(row["id"], path=path, note="stress")
        if i % 25 == 0:
            active_trades(path=path)      # read while the other one writes
    print(f"stress worker {wid}: {n} ops ok", flush=True)


def _stress_parent(n: int, path: str | None = None) -> dict:
    """Spawn 2 x n concurrent ops -> report (Task 21.1 'no database is locked').

    Cross-process serialization is WAL + busy_timeout (the module lock only
    covers this process), so this is the real concurrency test: any lock
    failure surfaces as a non-zero exit / traceback in a worker.
    """
    import subprocess
    import sys
    import tempfile

    path = path or os.path.join(tempfile.mkdtemp(prefix="trades-stress-"),
                                "trades.db")
    procs = [subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--stress-worker", path,
         str(w), str(n)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True) for w in (1, 2)]
    outs = [p.communicate()[0] for p in procs]
    with _LOCK:
        conn = connect(path)
        try:
            conn.executescript(_DDL)
            total = int(conn.execute("SELECT COUNT(*) FROM trades"
                                     ).fetchone()[0])
            by_state = {s: int(conn.execute(
                "SELECT COUNT(*) FROM trades WHERE state = ?",
                (s,)).fetchone()[0]) for s in STATES}
            journal = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
        finally:
            conn.close()
    return {"path": path, "ops": 2 * n, "total": total, "by_state": by_state,
            "journal": journal, "exit_codes": [p.returncode for p in procs],
            "outputs": outs,
            "locked": any("locked" in o.lower() for o in outs),
            "traceback": any("Traceback" in o for o in outs)}


if __name__ == "__main__":
    import sys

    if "--recover" in sys.argv:            # Service B startup recovery path
        logging.basicConfig(level=logging.INFO,
                            format="%(levelname)s %(name)s: %(message)s")
        import notifier

        init_db()
        _orphans = recover_orphans(notify=notifier.send_text)
        print(f"recover_orphans: {len(_orphans)} row(s) -> EXPIRED "
              f"({TRADES_PATH})")
        for _r in _orphans:
            print(f"  trade {_r['id']} {_r['ticker']} {_r['trade_date']} "
                  f"breakout {_r['breakout_price']}")
        raise SystemExit(0)

    if "--stress-worker" in sys.argv:      # internal: one contender process
        _i = sys.argv.index("--stress-worker")
        _stress_worker(sys.argv[_i + 1], int(sys.argv[_i + 2]),
                       int(sys.argv[_i + 3]))
        raise SystemExit(0)

    if "--stress" in sys.argv:             # manual 2-process stress run
        _n = int(sys.argv[sys.argv.index("--stress") + 1])
        _rep = _stress_parent(_n)
        print(_rep["outputs"][0].strip())
        print(_rep["outputs"][1].strip())
        print(f"stress: {_rep['ops']} ops -> {_rep['total']} rows "
              f"{_rep['by_state']} journal={_rep['journal']} "
              f"locked={_rep['locked']} exit={_rep['exit_codes']}")
        raise SystemExit(1 if (_rep["locked"] or _rep["traceback"]
                               or any(_rep["exit_codes"])) else 0)

    # ---------------------------------------------------------------- offline
    # Self-check (zero network): schema + uniqueness + the state machine + the
    # TTL sweeper + orphan recovery + the 2-process 200-op stress.
    import tempfile

    _tmp = tempfile.mkdtemp(prefix="trades-selftest-")
    _db = os.path.join(_tmp, "t1.db")
    _DAY = "2026-09-15"
    _T0 = datetime(2026, 9, 15, 12, 0, tzinfo=timezone.utc)
    init_db(_db)

    # --- schema: the roadmap's columns, TTL and the signal_id token ---------
    _row = create_pending("AVGO", _DAY, 435.32, 413.21, 490.60, shares=22,
                          rvol=2.2, sector="Technology", now=_T0, path=_db)
    assert set(_row) == {"id", *_COLUMNS}, sorted(set(_row))
    assert _row["state"] == "PENDING" and _row["signal_id"] == str(_row["id"])
    assert _row["trade_date"] == _DAY and _row["ticker"] == "AVGO"
    assert _row["created_at"] == "2026-09-15T12:00:00+00:00", _row["created_at"]
    assert _row["expires_at"] == "2026-09-15T12:03:00+00:00", _row["expires_at"]
    assert _row["decided_at"] is None and _row["exit_price"] is None
    assert (_row["shares"], _row["rvol"]) == (22, 2.2), _row
    assert _row["sector"] == "Technology"
    assert get(_row["id"], _db)["ticker"] == "AVGO"
    assert get(999999, _db) is None

    # --- uniqueness: ONE live trade per (ticker, trade_date) ---------------
    try:
        create_pending("AVGO", _DAY, 440.0, 420.0, 490.0, path=_db)
    except DuplicateTrade as _exc:
        assert "AVGO" in str(_exc) and _DAY in str(_exc), _exc
    else:
        raise AssertionError("duplicate live trade was accepted")
    create_pending("NVDA", _DAY, 200.0, 190.0, 225.0, path=_db)
    create_pending("AVGO", "2026-09-16", 440.0, 420.0, 490.0, path=_db)

    # ... and a DEAD row frees the slot (the index is partial on purpose)
    expire(_row["id"], path=_db, note="user never tapped")
    _re = create_pending("AVGO", _DAY, 441.0, 421.0, 492.0, path=_db)
    assert _re["state"] == "PENDING" and _re["id"] != _row["id"]
    reject(_re["id"], path=_db)
    _re2 = create_pending("AVGO", _DAY, 442.0, 422.0, 493.0, path=_db)
    assert _re2["state"] == "PENDING"

    # --- state machine: the legal moves and every illegal one --------------
    _appr = approve(_re2["id"], now=_T0, path=_db)
    assert _appr["state"] == "APPROVED", _appr
    assert _appr["decided_at"] == "2026-09-15T12:00:00+00:00", _appr
    assert mark_executed(_re2["id"], path=_db)["state"] == "EXECUTED"
    _closed = record_exit(_re2["id"], 495.0, 2.5, exit_time=_T0, path=_db)
    assert (_closed["exit_price"], _closed["pnl_r"]) == (495.0, 2.5), _closed
    for _bad in ("PENDING", "APPROVED", "EXECUTED", "REJECTED", "EXPIRED"):
        try:
            set_state(_re2["id"], _bad, path=_db)
        except IllegalTransition as _exc:
            assert "not allowed" in str(_exc), _exc
        else:
            raise AssertionError(f"EXECUTED -> {_bad} was accepted")
    _p = create_pending("MSFT", _DAY, 500.0, 480.0, 550.0, path=_db)
    try:
        mark_executed(_p["id"], path=_db)
    except IllegalTransition as _exc:
        assert "PENDING -> EXECUTED not allowed" in str(_exc), _exc
    else:
        raise AssertionError("PENDING -> EXECUTED was accepted")
    reject(_p["id"], path=_db)
    try:
        approve(_p["id"], path=_db)
    except IllegalTransition as _exc:
        assert "REJECTED -> APPROVED not allowed" in str(_exc), _exc
    else:
        raise AssertionError("REJECTED -> APPROVED was accepted")
    try:
        set_state(424242, "APPROVED", path=_db)
    except TradeNotFound as _exc:
        assert "424242" in str(_exc), _exc
    else:
        raise AssertionError("unknown trade id accepted")
    try:
        set_state(_p["id"], "BANANA", path=_db)
    except IllegalTransition as _exc:
        assert "unknown state" in str(_exc), _exc
    else:
        raise AssertionError("unknown state accepted")
    try:
        record_exit(_p["id"], 1.0, 0.0, path=_db)
    except IllegalTransition as _exc:
        assert "only an EXECUTED trade" in str(_exc), _exc
    else:
        raise AssertionError("exit recorded on a REJECTED trade")
    _typed = create_pending("TSLA", _DAY, 300.0, 290.0, 325.0, path=_db)
    try:
        set_state(_typed["id"], "APPROVED", path=_db, BOGUS=1)
    except TradeStoreError as _exc:
        assert "unknown column" in str(_exc), _exc
    else:
        raise AssertionError("unknown column accepted")
    assert get(_typed["id"], _db)["state"] == "PENDING"   # nothing half-written

    # --- live positions: Task 22.2 carry check + Task 22.8 sector cap -------
    _db2 = os.path.join(_tmp, "t2.db")
    init_db(_db2)
    _lly = create_pending("LLY", _DAY, 1165.29, 1113.75, 1294.14,
                          sector="Healthcare", now=_T0, path=_db2)
    create_pending("NVDA", _DAY, 200.0, 190.0, 225.0, sector="Technology",
                   now=_T0, path=_db2)
    create_pending("XYZ", _DAY, 50.0, 45.0, 62.5, now=_T0, path=_db2)
    assert open_position("LLY", _db2) is None        # PENDING is not a position
    mark_executed(approve(_lly["id"], now=_T0, path=_db2)["id"], path=_db2)
    assert open_position("LLY", _db2)["id"] == _lly["id"]
    assert open_position("NVDA", _db2) is None
    assert len(active_trades(path=_db2)) == 3        # 2 PENDING + 1 EXECUTED
    assert [r["ticker"] for r in active_trades("NVDA", _db2)] == ["NVDA"]
    _sectors = {}
    for _r in active_trades(path=_db2):
        _k = _r["sector"] or "unclassified"
        _sectors[_k] = _sectors.get(_k, 0) + 1
    assert _sectors == {"Healthcare": 1, "Technology": 1,
                        "unclassified": 1}, _sectors
    record_exit(_lly["id"], 1294.14, 2.5, path=_db2)
    assert open_position("LLY", _db2) is None        # closed -> flat
    assert len(active_trades(path=_db2)) == 2
    _again = create_pending("LLY", _DAY, 1170.0, 1120.0, 1300.0, path=_db2)
    assert _again["state"] == "PENDING"              # closing freed the slot
    # cross-SESSION carry: the (ticker, date) index cannot see yesterday, so
    # Task 22.2 asks open_position() - that is exactly this check
    _carry = create_pending("LLY", "2026-09-14", 1100.0, 1050.0, 1225.0,
                            now=_T0, path=_db2)
    mark_executed(approve(_carry["id"], path=_db2)["id"], path=_db2)
    assert open_position("LLY", _db2)["id"] == _carry["id"]
    assert open_position("XYZ", _db2) is None
    # Task 21.3 edit path: find the PENDING row that owns a message id
    _msg = create_pending("AMZN", _DAY, 100.0, 95.0, 112.5, message_id=777,
                          now=_T0, path=_db2)
    assert pending_for_message(777, _db2)["id"] == _msg["id"]
    reject(_msg["id"], path=_db2)
    assert pending_for_message(777, _db2) is None    # only PENDING rows match

    # --- TTL sweeper: a PENDING past expires_at -> EXPIRED + ONE notice -----
    _db3 = os.path.join(_tmp, "t3.db")
    init_db(_db3)
    _sweepme = create_pending("SNOW", _DAY, 347.54, 330.0, 390.0, now=_T0,
                              path=_db3)
    _notes = []
    assert sweep_expired(now=datetime(2026, 1, 1, tzinfo=timezone.utc),
                         notify=_notes.append, path=_db3) == []
    assert _notes == [] and get(_sweepme["id"], _db3)["state"] == "PENDING"
    _due = _T0 + timedelta(seconds=APPROVAL_TTL_S + 1)
    _swept = sweep_expired(now=_due, notify=_notes.append, path=_db3)
    assert [_r["id"] for _r in _swept] == [_sweepme["id"]], _swept
    assert _swept[0]["state"] == "EXPIRED" and "TTL" in _swept[0]["note"]
    assert _swept[0]["decided_at"] == _due.isoformat(timespec="seconds")
    assert _notes == [f"Expired 1 unapproved trade request(s) - the price "
                      f"moved, nothing was placed."], _notes
    assert sweep_expired(now=_due, notify=_notes.append, path=_db3) == []
    assert len(_notes) == 1                          # nothing due -> no notice
    # race guard: a row DECIDED between the sweeper's read and its write is
    # skipped (a tap at the TTL boundary must not kill an unattended sweep)
    _race = create_pending("RACE", _DAY, 10.0, 9.0, 12.5, now=_T0, path=_db3)
    reject(_race["id"], path=_db3)
    assert _expire_quietly(get(_race["id"], _db3), _T0, _db3, "lost race") is None
    assert get(_race["id"], _db3)["state"] == "REJECTED", "decision was overwritten"
    assert _expire_quietly({"id": 987654}, _T0, _db3, "gone") is None

    # --- orphan recovery: APPROVED but never placed (crash window) ---------
    _db4 = os.path.join(_tmp, "t4.db")
    init_db(_db4)

    def _boom_notify(_text):
        raise RuntimeError("offline-simulated Telegram outage")

    _notes4 = []
    _pend = create_pending("AAPL", _DAY, 200.0, 190.0, 225.0, now=_T0,
                           path=_db4)
    assert recover_orphans(notify=_notes4.append, path=_db4) == []
    assert _notes4 == []                             # PENDING = sweeper's job
    assert get(_pend["id"], _db4)["state"] == "PENDING"
    _ghost = create_pending("MSFT", _DAY, 500.0, 480.0, 550.0, now=_T0,
                            path=_db4)
    approve(_ghost["id"], now=_T0, path=_db4)        # user tapped...
    _rec = recover_orphans(notify=_notes4.append, now=_T0, path=_db4)
    assert [r["id"] for r in _rec] == [_ghost["id"]], _rec
    assert _rec[0]["state"] == "EXPIRED" and "orphan APPROVED" in _rec[0]["note"]
    assert len(_notes4) == 1 and "1 orphaned APPROVED trade(s)" in _notes4[0]
    assert "MSFT" in _notes4[0], _notes4[0]
    _ghost2 = create_pending("GOOGL", _DAY, 300.0, 290.0, 325.0, now=_T0,
                             path=_db4)
    approve(_ghost2["id"], path=_db4)
    _rec2 = recover_orphans(notify=_boom_notify, path=_db4)
    assert len(_rec2) == 1, _rec2
    assert get(_ghost2["id"], _db4)["state"] == "EXPIRED"   # state is sacred
    assert recover_orphans(notify=_boom_notify, path=_db4) == []

    # --- 2-process 200-op stress: no 'database is locked', no lost row -----
    _n = 100
    _stress = _stress_parent(_n, os.path.join(_tmp, "t5.db"))
    assert _stress["exit_codes"] == [0, 0], (_stress["exit_codes"],
                                             _stress["outputs"])
    assert not _stress["locked"], _stress["outputs"]
    assert not _stress["traceback"], _stress["outputs"]
    assert all("ops ok" in _o for _o in _stress["outputs"]), _stress["outputs"]
    assert _stress["ops"] == 200 and _stress["total"] == 200, _stress
    assert _stress["journal"].lower() == "wal", _stress["journal"]
    _expected = {"PENDING": 0, "REJECTED": 0,
                 "EXECUTED": 2 * sum(1 for i in range(_n) if i % 3 == 0),
                 "EXPIRED": 2 * sum(1 for i in range(_n) if i % 3 == 1),
                 "APPROVED": 2 * sum(1 for i in range(_n) if i % 3 == 2)}
    assert _stress["by_state"] == _expected, (_stress["by_state"], _expected)

    print("trade_store.py self-test: ALL CHECKS PASSED")