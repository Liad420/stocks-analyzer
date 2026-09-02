"""
main.py — autonomous entry point (Phase 6)
==========================================
Connects Scanner -> Database (cooldown) -> News Agent -> Notifier into one
unattended run, plus an optional scheduling loop.

Usage (run with the tradingview-mcp venv python):
    python main.py                          # one scan + alert cycle
    python main.py --loop                   # weekdays at SCAN_TIME, forever
    python main.py --dry-run                # log alerts, send/write nothing
    python main.py --tickers AAPL,NVDA      # small universe (also the test path)

Config (.env): SCAN_TIME="16:05" local time, after the US close (optional).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import time
from datetime import datetime, timedelta

from dotenv import load_dotenv

import bulk_scanner
import charting
from database import Database
from news_agent import summarize_news
from notifier import send_alert, send_text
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


def alert_cycle(relevant: list[dict], dry_run: bool, db: Database) -> int:
    """Alert every FOUND pattern not in cooldown. Returns alerts sent."""
    sent = 0
    for r in sorted(relevant, key=lambda x: x["ticker"]):
        if r["status"] != "FOUND" or r.get("match") is None:
            continue                       # DEVELOPING stays chart-only, no spam
        ticker, pattern = r["ticker"], r["pattern"]
        if db.is_in_cooldown(ticker, pattern):
            log.info("%s %s — in cooldown, skipped", ticker, pattern)
            continue
        risk = getattr(r["match"], "risk", None)
        if dry_run:
            log.info("(dry-run) would alert %s %s @ $%s risk=%s",
                     ticker, pattern, r.get("price"), bool(risk))
            continue
        news = summarize_news(ticker)
        png = None
        if r.get("candles"):
            try:
                png = charting.save_chart_png(ticker, r["candles"], r["match"])
            except Exception as exc:
                log.warning("chart PNG failed for %s: %s", ticker, exc)
        if send_alert(ticker, pattern, r["status"], r.get("price"),
                      risk, news, png):
            db.record_alert(ticker, pattern)
            db.log_pattern(ticker, r.get("price"), pattern, r["status"],
                           r["reason"], r.get("details"))
            sent += 1
            time.sleep(ALERT_PAUSE_SEC)    # Telegram throttle headroom
    return sent


def run_once(dry_run: bool = False, tickers: list[str] | None = None) -> None:
    log.info("scan started%s", " (dry-run)" if dry_run else "")
    relevant, irrelevant = asyncio.run(bulk_scanner.run_scan(universe=tickers))
    log.info("scan done: %d relevant / %d irrelevant",
             len(relevant), len(irrelevant))
    with Database() as db:
        n = alert_cycle(relevant, dry_run, db)
    log.info("%d alert(s) %s", n, "would send (dry-run)" if dry_run else "sent")


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Automated stock scanner + Telegram alerter")
    ap.add_argument("--loop", action="store_true",
                    help="run continuously, weekdays at SCAN_TIME")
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
        # unset/empty -> full top-100 screener universe.
        tickers = ([t.strip().upper() for t in
                    os.getenv("WATCHLIST", "").split(",") if t.strip()]
                   or None)

    if not args.loop:
        run_once(args.dry_run, tickers)
        return

    log.info("scheduler started — weekdays at %s local (Ctrl+C to stop)",
             ", ".join(SCAN_TIMES))
    while True:
        target = next_run(datetime.now())
        log.info("next run: %s", target)
        time.sleep(max(1.0, (target - datetime.now()).total_seconds()))
        try:
            run_once(args.dry_run, tickers)
        except Exception as exc:           # self-monitoring: never die silently
            log.exception("scheduled run failed")
            send_text(f"❌ Stocks Analyzer run failed: {exc}")
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
