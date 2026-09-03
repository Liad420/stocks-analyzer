"""
SQLite persistence layer - STOCKS ANALYZER
==========================================
Consolidated home for every database interaction in the project
(Roadmap Phase 1, Task 1.3). Parameterized queries only, stdlib only.

Tables
------
scanned_tickers    cooldown registry - one row per (ticker, pattern) alert
                   with the last-alert timestamp; stops duplicate alerts
                   within ALERT_COOLDOWN_HOURS.
relevant_patterns  history of every FOUND/DEVELOPING pattern; schema matches
                   what bulk_scanner.py already writes to scanner_results.db.
pattern_watchlist  Phase 8 approval workflow - every detected setup lands
                   here as PENDING; the user ARMs it (Telegram bot / CLI)
                   and the monitor flips it to TRIGGERED on breakout,
                   INVALIDATED below the stop, or EXPIRED when stale.

Usage
-----
    from database import Database

    with Database() as db:
        if not db.is_in_cooldown("AAPL", "Cup & Handle"):
            db.record_alert("AAPL", "Cup & Handle")
            db.log_pattern("AAPL", 512.3, "Cup & Handle", "FOUND",
                           "reason...", {"cup_depth_pct": 22.5})

Smoke test:  python database.py
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB_PATH = os.path.join(HERE, "scanner_results.db")
DEFAULT_COOLDOWN_HOURS = float(os.environ.get("ALERT_COOLDOWN_HOURS", "24"))
_TS_FORMAT = "%Y-%m-%d %H:%M:%S"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS scanned_tickers (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker       TEXT    NOT NULL,
    pattern      TEXT    NOT NULL,
    last_alerted TEXT    NOT NULL,
    alert_count  INTEGER NOT NULL DEFAULT 1,
    UNIQUE (ticker, pattern)
);

CREATE TABLE IF NOT EXISTS relevant_patterns (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    date_scanned    TEXT    NOT NULL,
    ticker          TEXT    NOT NULL,
    price           REAL,
    cup_depth_pct   REAL,
    handle_drop_pct REAL,
    vol_ratio       REAL,
    pattern         TEXT    NOT NULL,
    status          TEXT    NOT NULL,
    reason          TEXT,
    metrics_json    TEXT
);

CREATE TABLE IF NOT EXISTS pattern_watchlist (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker         TEXT    NOT NULL,
    pattern        TEXT    NOT NULL,
    state          TEXT    NOT NULL DEFAULT 'PENDING',
                   -- PENDING / ARMED / TRIGGERED / INVALIDATED / EXPIRED / DISMISSED
    detected_status TEXT   NOT NULL DEFAULT 'FOUND',  -- FOUND / DEVELOPING
    detected_at    TEXT    NOT NULL,
    detected_price REAL,
    breakout_level REAL,
    stop_loss      REAL,
    tp1            REAL,
    tp2            REAL,
    risk_json      TEXT,
    metrics_json   TEXT,
    armed_at       TEXT,
    triggered_at   TEXT,
    closed_price   REAL,
    updated_at     TEXT    NOT NULL,
    UNIQUE (ticker, pattern)
);

CREATE INDEX IF NOT EXISTS idx_scanned_tickers_lookup
    ON scanned_tickers (ticker, pattern);
CREATE INDEX IF NOT EXISTS idx_relevant_patterns_ticker
    ON relevant_patterns (ticker);
CREATE INDEX IF NOT EXISTS idx_pattern_watchlist_state
    ON pattern_watchlist (state);
"""


def _now() -> datetime:
    """Current UTC time (naive, for consistent string storage/comparison)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Database:
    """Thin, safe wrapper around the project's SQLite database."""

    def __init__(self, db_path: str = DEFAULT_DB_PATH) -> None:
        self.db_path = db_path
        try:
            self.conn = sqlite3.connect(db_path)
            self.conn.row_factory = sqlite3.Row
            self.conn.executescript(_SCHEMA)
            self.conn.commit()
            logger.info("Database ready at %s", db_path)
        except sqlite3.Error as exc:
            logger.error("Failed to initialise database %s: %s", db_path, exc)
            raise

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying connection (idempotent)."""
        if getattr(self, "conn", None) is not None:
            self.conn.close()
            self.conn = None  # type: ignore[assignment]

    # ------------------------------------------------------------------
    # Cooldown registry - scanned_tickers
    # ------------------------------------------------------------------
    def is_in_cooldown(
        self,
        ticker: str,
        pattern: str,
        cooldown_hours: float = DEFAULT_COOLDOWN_HOURS,
    ) -> bool:
        """True if this (ticker, pattern) combo alerted within the cooldown."""
        try:
            row = self.conn.execute(
                "SELECT last_alerted FROM scanned_tickers "
                "WHERE ticker = ? AND pattern = ?",
                (ticker.upper(), pattern),
            ).fetchone()
        except sqlite3.Error as exc:
            # Fail-open: a cooldown lookup error must never block an alert.
            logger.error("Cooldown lookup failed for %s/%s: %s",
                         ticker, pattern, exc)
            return False
        if row is None:
            return False
        try:
            last = datetime.strptime(row["last_alerted"], _TS_FORMAT)
        except (ValueError, TypeError):
            return False
        return _now() - last < timedelta(hours=cooldown_hours)

    def record_alert(self, ticker: str, pattern: str) -> None:
        """Insert or refresh the cooldown row for one (ticker, pattern) alert."""
        try:
            self.conn.execute(
                "INSERT INTO scanned_tickers (ticker, pattern, last_alerted,"
                " alert_count) VALUES (?, ?, ?, 1) "
                "ON CONFLICT (ticker, pattern) DO UPDATE SET "
                "last_alerted = excluded.last_alerted, "
                "alert_count = scanned_tickers.alert_count + 1",
                (ticker.upper(), pattern, _now().strftime(_TS_FORMAT)),
            )
            self.conn.commit()
        except sqlite3.Error as exc:
            logger.error("Failed to record alert for %s/%s: %s",
                         ticker, pattern, exc)

    def cooldown_report(self) -> list:
        """All cooldown rows, most recent first (diagnostics / debugging)."""
        return list(self.conn.execute(
            "SELECT ticker, pattern, last_alerted, alert_count "
            "FROM scanned_tickers ORDER BY last_alerted DESC"
        ))

    # ------------------------------------------------------------------
    # Pattern watchlist - pattern_watchlist (Phase 8)
    # ------------------------------------------------------------------
    def upsert_watch(
        self,
        ticker: str,
        pattern: str,
        price: float | None,
        risk: dict | None,
        metrics: dict | None = None,
        detected_status: str = "FOUND",
    ) -> bool:
        """Insert a detected setup, or refresh levels if it already exists.

        Returns True when the row is NEW (so main.py's discover_cycle only
        digests genuinely fresh detections, not re-detections of the same
        setup). Existing rows get their levels/price refreshed but keep
        their state — an ARMED setup is never reset to PENDING by a rescan.
        """
        risk = risk or {}
        ts = _now().strftime(_TS_FORMAT)
        ticker = ticker.upper()
        try:
            exists = self.conn.execute(
                "SELECT 1 FROM pattern_watchlist WHERE ticker = ? AND pattern = ?",
                (ticker, pattern)).fetchone() is not None
            if exists:
                self.conn.execute(
                    "UPDATE pattern_watchlist SET"
                    " detected_status = ?, detected_price = ?,"
                    " breakout_level = ?, stop_loss = ?, tp1 = ?, tp2 = ?,"
                    " risk_json = ?, metrics_json = ?, updated_at = ?"
                    " WHERE ticker = ? AND pattern = ?",
                    (detected_status,
                     round(price, 4) if price is not None else None,
                     risk.get("entry"), risk.get("stop_loss"),
                     risk.get("take_profit_1"), risk.get("take_profit_2"),
                     json.dumps(risk, default=str),
                     json.dumps(metrics or {}, default=str),
                     ts, ticker, pattern))
            else:
                self.conn.execute(
                    "INSERT INTO pattern_watchlist (ticker, pattern, state,"
                    " detected_status, detected_at, detected_price,"
                    " breakout_level, stop_loss, tp1, tp2,"
                    " risk_json, metrics_json, updated_at)"
                    " VALUES (?, ?, 'PENDING', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (ticker, pattern, detected_status, ts,
                     round(price, 4) if price is not None else None,
                     risk.get("entry"), risk.get("stop_loss"),
                     risk.get("take_profit_1"), risk.get("take_profit_2"),
                     json.dumps(risk, default=str),
                     json.dumps(metrics or {}, default=str),
                     ts))
            self.conn.commit()
            return not exists      # True only when a NEW row was created
        except sqlite3.Error as exc:
            logger.error("Failed to upsert watch %s/%s: %s", ticker, pattern, exc)
            return False

    def watch_exists(self, ticker: str, pattern: str) -> bool:
        """Read-only freshness check — used by dry-run (no writes allowed)."""
        try:
            return self.conn.execute(
                "SELECT 1 FROM pattern_watchlist WHERE ticker = ? AND pattern = ?",
                (ticker.upper(), pattern)).fetchone() is not None
        except sqlite3.Error:
            return False

    def _watch_rows(self, where: str, params: tuple = (),
                    order: str = "detected_at DESC",
                    limit: int | None = None) -> list:
        """Shared row fetcher for the watchlist list_* helpers."""
        sql = f"SELECT * FROM pattern_watchlist WHERE {where}"
        if order:
            sql += f" ORDER BY {order}"
        if limit:
            sql += f" LIMIT {int(limit)}"
        try:
            return list(self.conn.execute(sql, params))
        except sqlite3.Error as exc:
            logger.error("Watchlist query failed (%s): %s", where, exc)
            return []

    def list_pending(self) -> list:
        """All PENDING setups (awaiting the user's arm/dismiss decision)."""
        return self._watch_rows("state = 'PENDING'")

    def list_armed(self) -> list:
        """All ARMED setups (watching for the breakout)."""
        return self._watch_rows("state = 'ARMED'")

    def list_history(self, limit: int = 20) -> list:
        """Recently closed rows (TRIGGERED / INVALIDATED / EXPIRED)."""
        return self._watch_rows(
            "state IN ('TRIGGERED', 'INVALIDATED', 'EXPIRED')",
            order="COALESCE(triggered_at, updated_at) DESC", limit=limit)

    def _set_state(
        self,
        state: str,
        ticker: str,
        pattern: str | None,
        from_states: tuple,
        closed_price: float | None = None,
        stamp_triggered: bool = False,
    ) -> bool:
        """Single-row state transition; returns True when a row updated."""
        ts = _now().strftime(_TS_FORMAT)
        try:
            cur = self.conn.execute(
                "UPDATE pattern_watchlist SET state = ?, updated_at = ?,"
                " armed_at = CASE WHEN ? = 'ARMED' THEN ? ELSE armed_at END,"
                " triggered_at = CASE WHEN ? THEN ? ELSE triggered_at END,"
                " closed_price = COALESCE(?, closed_price)"
                " WHERE ticker = ? AND pattern = ? AND state IN "
                + ("(" + ",".join("?" * len(from_states)) + ")"),
                (state, ts, state, ts, stamp_triggered, ts,
                 closed_price, ticker.upper(), pattern, *from_states))
            self.conn.commit()
            return cur.rowcount > 0
        except sqlite3.Error as exc:
            logger.error("Failed to set state %s for %s/%s: %s",
                         state, ticker, pattern or "*", exc)
            return False

    def _transition_all(self, state: str, ticker: str,
                        pattern: str | None) -> bool:
        """Transition every matching PENDING row of this ticker (bot form)."""
        rows = [r for r in self.list_pending() if r["ticker"] == ticker.upper()
                and (pattern is None or r["pattern"] == pattern)]
        changed = False
        for r in rows:
            changed |= self._set_state(state, r["ticker"], r["pattern"],
                                       ("PENDING",))
        return changed

    def arm(self, ticker: str, pattern: str | None = None) -> bool:
        """PENDING -> ARMED. Pattern None arms every PENDING row of ticker."""
        return self._transition_all("ARMED", ticker, pattern)

    def dismiss(self, ticker: str, pattern: str | None = None) -> bool:
        """PENDING -> DISMISSED. Pattern None dismisses every PENDING row."""
        return self._transition_all("DISMISSED", ticker, pattern)

    def mark_triggered(self, ticker: str, pattern: str,
                       breakout_price: float | None = None) -> bool:
        """ARMED -> TRIGGERED (the breakout fired; never alerts again)."""
        return self._set_state("TRIGGERED", ticker, pattern, ("ARMED",),
                               closed_price=breakout_price,
                               stamp_triggered=True)

    def mark_invalidated(self, ticker: str, pattern: str,
                         price: float | None = None) -> bool:
        """ARMED -> INVALIDATED (closed below stop before breaking out)."""
        return self._set_state("INVALIDATED", ticker, pattern, ("ARMED",),
                               closed_price=price)

    def expire_stale(self, max_days: int = 40) -> list:
        """ARMED -> EXPIRED for setups armed more than max_days ago.

        Returns the expired (ticker, pattern) pairs so the caller can notify.
        ponytail: calendar-day approximation of trading bars (~28 bars over
        40 days); upgrade path: count actual sessions from daily candles.
        """
        cutoff = (_now() - timedelta(days=max_days)).strftime(_TS_FORMAT)
        expired: list = []
        try:
            rows = list(self.conn.execute(
                "SELECT ticker, pattern FROM pattern_watchlist "
                "WHERE state = 'ARMED' AND armed_at < ?", (cutoff,)))
            for r in rows:
                if self._set_state("EXPIRED", r["ticker"], r["pattern"],
                                   ("ARMED",)):
                    expired.append((r["ticker"], r["pattern"]))
            return expired
        except sqlite3.Error as exc:
            logger.error("expire_stale failed: %s", exc)
            return []

    # ------------------------------------------------------------------
    # Pattern history - relevant_patterns
    # ------------------------------------------------------------------
    def log_pattern(
        self,
        ticker: str,
        price: float | None,
        pattern: str,
        status: str,
        reason: str,
        details: dict | None = None,
    ) -> None:
        """Log one FOUND/DEVELOPING pattern (schema matches bulk_scanner's)."""
        details = details or {}
        depth = (details.get("cup_depth_pct") or details.get("depth_pct")
                 or details.get("retrace_pct")
                 or details.get("pole_gain_pct") or 0.0)
        try:
            self.conn.execute(
                "INSERT INTO relevant_patterns (date_scanned, ticker, price,"
                " cup_depth_pct, handle_drop_pct, vol_ratio,"
                " pattern, status, reason, metrics_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    _now().strftime(_TS_FORMAT),
                    ticker.upper(),
                    round(price, 4) if price is not None else None,
                    round(depth, 2),
                    round(details.get("handle_drop_pct") or 0.0, 2),
                    round(details.get("vol_ratio") or 0.0, 3),
                    pattern, status, reason,
                    json.dumps(details, default=str),
                ),
            )
            self.conn.commit()
        except sqlite3.Error as exc:
            logger.error("Failed to log pattern %s/%s: %s",
                         ticker, pattern, exc)


# ---------------------------------------------------------------------------
# Smoke test: python database.py
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    test_path = os.path.join(HERE, "_database_selftest.db")
    if os.path.exists(test_path):
        os.remove(test_path)

    with Database(test_path) as db:
        tables = [r[0] for r in db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        print("tables created:", tables)

        assert not db.is_in_cooldown("AAPL", "Cup & Handle")
        db.record_alert("AAPL", "Cup & Handle")
        assert db.is_in_cooldown("AAPL", "Cup & Handle")
        assert not db.is_in_cooldown("AAPL", "Bull Flag")
        assert not db.is_in_cooldown("MSFT", "Cup & Handle")

        db.record_alert("AAPL", "Cup & Handle")   # second alert bumps count
        row = db.conn.execute(
            "SELECT alert_count FROM scanned_tickers "
            "WHERE ticker='AAPL' AND pattern='Cup & Handle'").fetchone()
        assert row["alert_count"] == 2, row["alert_count"]

        db.log_pattern("AAPL", 512.34567, "Cup & Handle", "FOUND",
                       "self-test entry", {"cup_depth_pct": 22.5,
                                           "handle_drop_pct": 6.1,
                                           "vol_ratio": 0.83})
        n = db.conn.execute(
            "SELECT COUNT(*) FROM relevant_patterns").fetchone()[0]
        assert n == 1

        # --- Phase 8: pattern_watchlist lifecycle ----------------------------
        risk = {"entry": 530.10, "stop_loss": 495.20, "risk_pct": 4.79,
                "take_profit_1": 560.00, "take_profit_2": 590.10,
                "reward_risk": 2.02, "rr_ok": True}

        assert db.upsert_watch("NVDA", "Cup & Handle", 512.30, risk,
                               {"cup_depth_pct": 22.5}), "new row must return True"
        assert not db.upsert_watch("NVDA", "Cup & Handle", 514.00, risk,
                                   {}), "re-detection must return False"
        assert len(db.list_pending()) == 1
        row = db.list_pending()[0]
        assert row["ticker"] == "NVDA" and row["state"] == "PENDING"
        assert row["breakout_level"] == 530.10 and row["detected_price"] == 514.00
        assert row["tp2"] == 590.10
        assert db.watch_exists("NVDA", "Cup & Handle")
        assert not db.watch_exists("NVDA", "Nope")

        assert db.arm("NVDA") and not db.arm("NVDA")   # second arm is a no-op
        assert len(db.list_armed()) == 1
        assert db.list_armed()[0]["armed_at"] is not None
        assert not db.arm("NOPE")                       # unknown ticker -> False

        # DISMISSED path
        db.upsert_watch("TSLA", "Bull Flag", 248.0,
                        {"entry": 252.0, "stop_loss": 240.0})
        assert db.dismiss("TSLA", "Bull Flag")
        assert len(db.list_pending()) == 0              # NVDA armed, TSLA gone

        # Breakout fires once, then the row is closed forever
        assert db.mark_triggered("NVDA", "Cup & Handle", 531.45)
        assert not db.mark_triggered("NVDA", "Cup & Handle", 535.00)
        hist = db.list_history()
        assert hist and hist[0]["state"] == "TRIGGERED"
        assert hist[0]["closed_price"] == 531.45
        assert hist[0]["triggered_at"] is not None
        assert db.list_armed() == [] and db.list_pending() == []

        # Invalidation + expiry paths
        db.upsert_watch("AMD", "Flat Base", 140.0,
                        {"entry": 145.0, "stop_loss": 136.0})
        db.arm("AMD", "Flat Base")
        assert db.mark_invalidated("AMD", "Flat Base", 135.2)
        assert db.list_history()[0]["state"] == "INVALIDATED"

        db.upsert_watch("META", "Ascending Triangle", 500.0,
                        {"entry": 510.0, "stop_loss": 490.0})
        db.arm("META", "Ascending Triangle")
        db.conn.execute(
            "UPDATE pattern_watchlist SET armed_at = ? WHERE ticker = 'META'",
            ((_now() - timedelta(days=45)).strftime(_TS_FORMAT),))
        db.conn.commit()
        expired = db.expire_stale(max_days=40)
        assert ("META", "Ascending Triangle") in expired, expired
        assert db.list_history()[0]["state"] == "EXPIRED"
        assert db.expire_stale(max_days=40) == []       # nothing left to expire

        tables = [r[0] for r in db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        assert "pattern_watchlist" in tables, tables

    os.remove(test_path)
    print("database.py self-test: ALL CHECKS PASSED")
