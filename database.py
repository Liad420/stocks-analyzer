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

CREATE INDEX IF NOT EXISTS idx_scanned_tickers_lookup
    ON scanned_tickers (ticker, pattern);
CREATE INDEX IF NOT EXISTS idx_relevant_patterns_ticker
    ON relevant_patterns (ticker);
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

    os.remove(test_path)
    print("database.py self-test: ALL CHECKS PASSED")
