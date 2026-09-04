"""
main.py — autonomous entry point (Phase 8)
==========================================
Connects Scanner -> Watchlist DB -> Telegram bot into a two-stage pipeline:

  discover_cycle  — every detection is UPSERTED silently into the
                    pattern_watchlist (PENDING). ONE digest message per scan
                    lists the new setups; no per-ticker alert spam.
  monitor_cycle   — only ARMED setups are watched: close >= breakout fires a
                    BREAKOUT alert (+ marks TRIGGERED), close <= stop marks
                    INVALIDATED, stale rows expire. Telegram bot commands
                    (/arm /dismiss — telegram_bot.py, Task 8.4) move rows
                    from PENDING to ARMED.

Usage (run with the tradingview-mcp venv python):
    python main.py                          # one discover + monitor cycle
    python main.py --loop                   # weekdays at SCAN_TIMES + intraday
                                            # breakout checkpoints at
                                            # MONITOR_TIMES (8.6) + Telegram
                                            # bot listener (8.5)
    python main.py --monitor                # one intraday breakout checkpoint
    python main.py --dry-run                # log actions, send/write nothing
    python main.py --tickers AAPL,NVDA      # small universe (also the test path)

Config (.env): SCAN_TIMES="15:00,23:05" full scans (local time);
MONITOR_TIMES="17:00,19:00,22:00" intraday breakout checkpoints (Task 8.6).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta

from dotenv import load_dotenv
from mcp import ClientSession
from mcp.client.stdio import stdio_client

import bulk_scanner
import telegram_bot
from database import Database
from notifier import send_alert, send_digest, send_text
from watchlists import get_watchlist

load_dotenv()

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "logs")
SCAN_TIME = os.getenv("SCAN_TIME", "16:05")   # legacy single time, still honored
# One or more daily scan times (local), e.g. "15:00,23:05" for a morning brief
# + an after-close scan. Cooldown dedupes, so two runs never double-alert.
SCAN_TIMES = sorted(t.strip() for t in
                    (os.getenv("SCAN_TIMES") or SCAN_TIME).split(",")
                    if t.strip())
ALERT_PAUSE_SEC = 1.1                          # Telegram throttle headroom
POLL_SEC = 60                                  # scheduler wake-up granularity
# Task 8.6: intraday breakout checkpoints (LOCAL times). At each slot the
# ARMED setups get ONE cheap quote check — live price >= breakout fires the
# BREAKOUT alert immediately instead of waiting for the close-based scan.
# Breakout-only by design: a mid-session dip under the stop that recovers by
# the close must not kill the setup, so invalidation + expiry stay with the
# authoritative close-based monitor_cycle. Pick times inside the US session
# (16:30-23:00 Israel time); set MONITOR_TIMES="" to disable the checkpoints.
_MONITOR_DEFAULT_TIMES = "17:00,19:00,22:00"
_raw_monitor = os.getenv("MONITOR_TIMES")
# Unset -> the default; explicitly set to "" -> checkpoints off. A bare
# `or` default would wrongly treat "" as "use default", so branch on None.
MONITOR_TIMES = sorted(
    t.strip() for t in
    (_raw_monitor if _raw_monitor is not None else _MONITOR_DEFAULT_TIMES)
    .split(",") if t.strip())
QUOTE_PERIOD = "1mo"   # short lookback for quote checks — last candle = live

log = logging.getLogger("main")


def setup_logging() -> None:
    """Console + daily file (logs/) — console output vanishes overnight."""
    os.makedirs(LOG_DIR, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = logging.FileHandler(
        os.path.join(LOG_DIR, f"scan_{datetime.now():%Y%m%d}.log"),
        encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logging.basicConfig(level=logging.INFO, handlers=[fh, sh])


def is_trading_day(d: datetime) -> bool:
    # ponytail: naive weekday check — NYSE holidays are not skipped, a scan on
    # those days just re-alerts nothing new (cooldown absorbs it). Upgrade
    # path: pandas-market-calendars.
    return d.weekday() < 5


def next_run(now: datetime) -> datetime:
    """Next trading-day slot among SCAN_TIMES (today counts if still ahead)."""
    best = None
    for spec in SCAN_TIMES:
        hh, mm = map(int, spec.split(":"))
        cand = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        while not (is_trading_day(cand) and cand > now):
            cand += timedelta(days=1)
        if best is None or cand < best:
            best = cand
    return best


def next_event(now: datetime) -> tuple[datetime, str]:
    """Next scheduled event as (when, kind) — kind is "scan" or "monitor".

    Task 8.6: merges SCAN_TIMES and MONITOR_TIMES into one schedule. On the
    (theoretical) same-minute collision a scan wins — the full discover +
    monitor cycle already contains everything a checkpoint does.
    """
    best: tuple[datetime, str] | None = None
    slots = ([(s, "scan") for s in SCAN_TIMES]
             + [(s, "monitor") for s in MONITOR_TIMES])
    for spec, kind in slots:
        hh, mm = map(int, spec.split(":"))
        cand = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        while not (is_trading_day(cand) and cand > now):
            cand += timedelta(days=1)
        if best is None or cand < best[0]:
            best = (cand, kind)
    return best


def discover_cycle(relevant: list[dict], dry_run: bool, db: Database) -> int:
    """Silent discovery: upsert detections into pattern_watchlist + 1 digest.

    FOUND and DEVELOPING rows both land in the watchlist (DEVELOPING marked
    "forming" in the digest). Re-detections only refresh levels and never
    re-digest. Returns the number of NEW setups digested.
    """
    fresh: list[dict] = []
    if dry_run:
        # Read-only: report what WOULD be digested without writing anything.
        for r in sorted(relevant, key=lambda x: x["ticker"]):
            if r.get("match") is None:
                continue
            if not db.watch_exists(r["ticker"], r["pattern"]):
                log.info("(dry-run) would digest %s %s (%s) @ $%s",
                         r["ticker"], r["pattern"], r["status"], r.get("price"))
                fresh.append(r["ticker"])
        log.info("discover: %d new setup(s) (dry-run)", len(fresh))
        return len(fresh)
    for r in sorted(relevant, key=lambda x: x["ticker"]):
        if r.get("match") is None:
            continue
        risk = getattr(r["match"], "risk", None) or {}
        is_new = db.upsert_watch(r["ticker"], r["pattern"], r.get("price"),
                                 risk, r.get("details"), r["status"])
        if is_new:
            fresh.append({"ticker": r["ticker"], "pattern": r["pattern"],
                          "price": r.get("price"), "risk": risk,
                          "status": r["status"]})
    if not fresh:
        log.info("discover: %d detection(s), nothing new", len(relevant))
        return 0
    if not send_digest(fresh):
        log.warning("digest not delivered — setups stay PENDING in the DB")
        return 0
    for d in fresh:                    # keep the relevant_patterns history
        db.log_pattern(d["ticker"], d["price"], d["pattern"], d["status"],
                       "watchlist", {})
    log.info("discover: %d new setup(s) digested", len(fresh))
    return len(fresh)


async def fetch_closes(tickers: list[str],
                       period: str = bulk_scanner.HISTORY_PERIOD
                       ) -> dict[str, float]:
    """Latest close for the ARMED tickers only — one MCP session.

    Only ever called with the handful of armed symbols, never the universe.
    Task 8.6 passes period=QUOTE_PERIOD ("1mo"): a small payload whose last
    candle is the live price while the US session is open.
    """
    closes: dict[str, float] = {}
    params = bulk_scanner._server_params()
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            for t in tickers:
                try:
                    candles = await bulk_scanner.fetch_daily_history(session, t,
                                                                     period)
                    if candles:
                        closes[t] = candles[-1]["close"]
                except Exception as exc:
                    log.warning("monitor: candle fetch failed for %s: %s",
                                t, exc)
    return closes


def monitor_cycle(db: Database, dry_run: bool) -> int:
    """Close-based backstop for ARMED setups (Phase 8).

    close >= breakout -> BREAKOUT alert -> TRIGGERED (cooldown dedupes the
    alert; the row closes regardless so it can never alert twice).
    close <= stop     -> INVALIDATED + one quiet notice.
    stale armed rows  -> EXPIRED via expire_stale.
    Returns the number of BREAKOUT alerts sent.
    """
    armed = db.list_armed()
    if not armed:
        return 0
    tickers = sorted({r["ticker"] for r in armed})
    log.info("monitor: watching %d armed setup(s): %s",
             len(armed), ", ".join(tickers))
    closes = asyncio.run(fetch_closes(tickers))
    sent = 0
    for row in armed:
        ticker, pattern = row["ticker"], row["pattern"]
        close = closes.get(ticker)
        if close is None:
            continue
        # ponytail: monitor alerts are text-only (no chart PNG) — the PNG
        # pipeline needs the live PatternMatch; the discover digest already
        # showed the chart setup. Upgrade path: re-run evaluate_ticker here.
        if row["breakout_level"] is not None \
                and close >= row["breakout_level"]:
            risk = json.loads(row["risk_json"] or "{}")
            if db.is_in_cooldown(ticker, pattern):
                log.info("monitor: %s %s breakout already alerted today",
                         ticker, pattern)
            elif dry_run:
                log.info("(dry-run) would alert BREAKOUT %s %s — "
                         "close $%.2f >= breakout $%.2f",
                         ticker, pattern, close, row["breakout_level"])
            elif send_alert(ticker, pattern, "BREAKOUT", close, risk):
                db.record_alert(ticker, pattern)
                sent += 1
                time.sleep(ALERT_PAUSE_SEC)
            db.mark_triggered(ticker, pattern, close)   # close it for good
            log.info("monitor: %s %s TRIGGERED at $%.2f", ticker, pattern, close)
        elif row["stop_loss"] is not None and close <= row["stop_loss"]:
            log.info("monitor: %s %s INVALIDATED — close $%.2f <= stop $%.2f",
                     ticker, pattern, close, row["stop_loss"])
            if db.mark_invalidated(ticker, pattern, close) and not dry_run:
                send_text(f"ℹ️ <b>{ticker}</b> {pattern} invalidated — "
                          f"close ${close:,.2f} fell below stop "
                          f"${row['stop_loss']:,.2f}. Disarmed.")

    for ticker, pattern in db.expire_stale():
        log.info("monitor: %s %s EXPIRED (stale)", ticker, pattern)
        if not dry_run:
            send_text(f"ℹ️ <b>{ticker}</b> {pattern} expired — armed too "
                      f"long without a breakout. Disarmed.")
    return sent


def check_breakouts(db: Database, dry_run: bool) -> int:
    """Task 8.6: intraday checkpoint — live quotes for ARMED tickers only.

    One MCP session fetching a short history (QUOTE_PERIOD) per armed ticker;
    the last candle's close IS the live price while the session is open.
    quote >= breakout -> the same BREAKOUT alert + TRIGGERED the close-based
    monitor sends (cooldown dedupes; the row closes so it can never
    double-alert). Deliberately breakout-ONLY: a mid-session dip under the
    stop that recovers by the close must not kill the setup, so invalidation
    and expiry remain the daily monitor_cycle's job (authoritative backstop).
    Returns the number of BREAKOUT alerts sent.
    """
    armed = db.list_armed()
    if not armed:
        log.info("checkpoint: no armed setups — nothing to check")
        return 0
    tickers = sorted({r["ticker"] for r in armed})
    log.info("checkpoint: quote check on %d armed setup(s): %s",
             len(armed), ", ".join(tickers))
    closes = asyncio.run(fetch_closes(tickers, period=QUOTE_PERIOD))
    sent = 0
    for row in armed:
        ticker, pattern = row["ticker"], row["pattern"]
        quote = closes.get(ticker)
        if quote is None or row["breakout_level"] is None:
            continue
        if quote < row["breakout_level"]:
            log.info("checkpoint: %s $%.2f still below breakout $%.2f",
                     ticker, quote, row["breakout_level"])
            continue
        risk = json.loads(row["risk_json"] or "{}")
        if db.is_in_cooldown(ticker, pattern):
            log.info("checkpoint: %s %s breakout already alerted today",
                     ticker, pattern)
        elif dry_run:
            log.info("(dry-run) would alert BREAKOUT %s %s — "
                     "quote $%.2f >= breakout $%.2f",
                     ticker, pattern, quote, row["breakout_level"])
        elif send_alert(ticker, pattern, "BREAKOUT", quote, risk):
            db.record_alert(ticker, pattern)
            sent += 1
            time.sleep(ALERT_PAUSE_SEC)
        db.mark_triggered(ticker, pattern, quote)   # close it for good
        log.info("checkpoint: %s %s TRIGGERED at $%.2f", ticker, pattern, quote)
    return sent


def monitor_only(dry_run: bool = False) -> int:
    """Run one intraday breakout checkpoint against the live DB (Task 8.6)."""
    with Database() as db:
        return check_breakouts(db, dry_run)


def run_once(dry_run: bool = False, tickers: list[str] | None = None) -> None:
    log.info("scan started%s", " (dry-run)" if dry_run else "")
    relevant, irrelevant = asyncio.run(bulk_scanner.run_scan(universe=tickers))
    log.info("scan done: %d relevant / %d irrelevant",
             len(relevant), len(irrelevant))
    with Database() as db:
        fresh = discover_cycle(relevant, dry_run, db)
        breakouts = monitor_cycle(db, dry_run)
    log.info("discover: %d new setup(s)%s — monitor: %d breakout(s)%s",
             fresh, " (dry-run)" if dry_run else "",
             breakouts, " (dry-run)" if dry_run else "")


def _start_bot_listener() -> None:
    """Task 8.5: run the Telegram command listener in a daemon thread so
    /list /arm /dismiss work 24/7 between scan times. The thread opens its
    own Database connection per command — no cross-thread sqlite handles."""
    if not os.getenv("TELEGRAM_BOT_TOKEN") or not os.getenv("TELEGRAM_CHAT_ID"):
        log.info("telegram bot listener disabled — TELEGRAM_BOT_TOKEN/"
                 "TELEGRAM_CHAT_ID not set in .env")
        return
    threading.Thread(target=telegram_bot.run_listener,
                     name="telegram-bot", daemon=True).start()
    log.info("telegram bot listener started (background thread, "
             "whitelisted chat only)")


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Automated stock scanner + Telegram alerter")
    ap.add_argument("--loop", action="store_true",
                    help="run continuously, weekdays at SCAN_TIME")
    ap.add_argument("--monitor", action="store_true",
                    help="run one intraday breakout checkpoint (Task 8.6) "
                         "for the currently ARMED setups and exit")
    ap.add_argument("--dry-run", action="store_true",
                    help="log alerts without sending or writing cooldown")
    ap.add_argument("--tickers",
                    help="comma-separated universe override, e.g. AAPL,NVDA")
    ap.add_argument("--watchlist",
                    help="dynamic screener watchlist name (pullback | highvol) "
                         "— resolved live from TradingView each run")
    args = ap.parse_args()

    setup_logging()
    tickers = ([t.strip().upper() for t in args.tickers.split(",")]
               if args.tickers else None)
    if tickers is None and args.watchlist:
        tickers = get_watchlist(args.watchlist)
        log.info("watchlist %r resolved: %d tickers", args.watchlist, len(tickers))
    if tickers is None:
        # WATCHLIST in .env (comma-separated) = persistent small universe;
        # Task 8.9: unset/empty -> the "main" screener (uptrend pullback
        # candidates) instead of the raw top-100; screener failure falls
        # back to the full top-100 universe.
        tickers = ([t.strip().upper() for t in
                    os.getenv("WATCHLIST", "").split(",") if t.strip()]
                   or None)
        if tickers is None:
            try:
                tickers = get_watchlist("main")
                log.info("main screener resolved: %d tickers "
                         "(set WATCHLIST in .env to override)", len(tickers))
            except Exception as exc:
                log.warning("main screener failed (%s) — "
                            "falling back to full top-100 universe", exc)

    if args.monitor:
        sent = monitor_only(args.dry_run)
        log.info("checkpoint done: %d breakout alert(s)%s", sent,
                 " (dry-run)" if args.dry_run else "")
        return

    if not args.loop:
        run_once(args.dry_run, tickers)
        return

    if args.dry_run:
        # 8.3 promise: --dry-run writes nothing — bot commands mutate the
        # watchlist by design, so keep the listener out of dry-run loops.
        log.info("--dry-run: telegram bot listener disabled (commands would "
                 "write watchlist state)")
    else:
        _start_bot_listener()

    log.info("scheduler started — scans at %s, breakout checks at %s local "
             "(Ctrl+C to stop)",
             ", ".join(SCAN_TIMES), ", ".join(MONITOR_TIMES))
    while True:
        target, kind = next_event(datetime.now())
        log.info("next %s: %s", "scan" if kind == "scan" else "breakout check",
                 target)
        time.sleep(max(1.0, (target - datetime.now()).total_seconds()))
        try:
            if kind == "scan":
                run_once(args.dry_run, tickers)
            else:
                monitor_only(args.dry_run)
        except Exception as exc:           # self-monitoring: never die silently
            log.exception("scheduled %s failed", kind)
            send_text(f"❌ Stocks Analyzer run failed: {exc}")
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
