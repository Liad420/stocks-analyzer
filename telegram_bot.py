"""
telegram_bot.py — approval workflow commands (Phase 8, Task 8.4)
================================================================
Telegram command listener via getUpdates long-polling (plain requests, zero
new deps). Lets you review detections from your phone:

    /list                pending setups awaiting a decision (with levels)
    /scan <watchlist>    scan a screener now — focus hit first, then all hits
                         (e.g. /scan spring, /scan stage2; bare /scan = main)
    /arm <TICKER...>     PENDING -> ARMED (watch for breakout)
    /dismiss <TICKER...> PENDING -> DISMISSED (ignore)
    /armed               currently armed setups
    /history             recent TRIGGERED / INVALIDATED / EXPIRED results
    /graph <TICKER...>   render the pattern chart now, send it as a photo
    /help                this text

Only the whitelisted chat may issue commands.

Config (.env):
  TELEGRAM_BOT_TOKEN  required — from @BotFather (/newbot)
  TELEGRAM_CHAT_ID    required — your chat id (same as notifier.py)

Run:
    python telegram_bot.py --serve     # listener loop (Ctrl+C to stop)
    python telegram_bot.py             # self-test, then exit

Self-check:  "tradingview-mcp\\.venv\\Scripts\\python.exe" telegram_bot.py
  * no token/chat id -> prints how to configure, exits 0
  * both set         -> offline command tests on a throwaway DB + a live
                        "bot online" message, then exits (loop not started)
"""
from __future__ import annotations

import html
import logging
import os
import sys
import threading
import time

import requests
from dotenv import load_dotenv

from database import Database
import bulk_scanner
import charting
import notifier
from patterns import PatternMatch, scan_all_patterns
from watchlists import SCREENER_PATTERNS, WATCHLISTS, get_watchlist

load_dotenv()

API_BASE = "https://api.telegram.org/bot{token}/{method}"
REQUEST_TIMEOUT = 15       # plain HTTP fail-fast (sendMessage)
LONG_POLL_TIMEOUT = 25     # getUpdates long-poll window (seconds)
# Read budget for getUpdates: the long-poll answers at ~LONG_POLL_TIMEOUT, so
# allow headroom for slow networks instead of surfacing benign timeouts (8.8).
POLL_READ_TIMEOUT = LONG_POLL_TIMEOUT + 15

log = logging.getLogger("bot")

HELP = (
    "🤖 <b>Stocks Analyzer bot</b>\n"
    "/list — pending setups awaiting your decision\n"
    "/scan stage2|squeeze|pocket|vcp|leaders|spring|power — scan a screener "
    "now\n"
    "/arm AAPL [MSFT ...] — arm setups (watch for breakout)\n"
    "/dismiss AAPL [MSFT ...] — ignore pending setups\n"
    "/armed — currently armed setups\n"
    "/history — recent triggered/invalidated/expired results\n"
    "/graph AAPL [MSFT ...] — render the pattern chart now"
)


def _esc(text) -> str:
    """Escape for Telegram HTML parse mode (None-safe)."""
    return html.escape(str(text)) if text is not None else ""


# ----------------------------------------------------------------------------
# Formatting helpers
# ----------------------------------------------------------------------------
def _fmt_row(row) -> str:
    """One-line setup summary with the stored risk levels."""
    price = (f" @ ${row['detected_price']:,.2f}"
             if row["detected_price"] is not None else "")
    head = f"\n📈 <b>{_esc(row['ticker'])}</b> — {_esc(row['pattern'])}{price}"
    if row["breakout_level"] is None:
        return head
    bits = [f"🎯 ≥ ${row['breakout_level']:,.2f}"]
    if row["stop_loss"] is not None:
        bits.append(f"🛑 ${row['stop_loss']:,.2f}")
    if row["tp1"] is not None:
        bits.append(f"✅ ${row['tp1']:,.2f}")
    if row["tp2"] is not None:
        bits.append(f"🚀 ${row['tp2']:,.2f}")
    return head + "\n  " + " | ".join(bits)


def fmt_pending(rows) -> str:
    if not rows:
        return "📭 No pending setups — everything is decided."
    body = "\n".join(_fmt_row(r) for r in rows)
    return f"📋 <b>{len(rows)} pending setup(s)</b> — /arm or /dismiss:\n{body}"


def fmt_armed(rows) -> str:
    if not rows:
        return "🔭 Nothing armed — /list to see pending setups."
    body = "\n".join(_fmt_row(r) for r in rows)
    return f"🔭 <b>{len(rows)} armed setup(s)</b> (breakout watch):\n{body}"


def fmt_history(rows) -> str:
    if not rows:
        return "🗂 No closed setups yet."
    out = []
    emoji = {"TRIGGERED": "🚀", "INVALIDATED": "🛑", "EXPIRED": "⌛"}
    for r in rows:
        closed = (f" @ ${r['closed_price']:,.2f}"
                  if r["closed_price"] is not None else "")
        out.append(f"{emoji.get(r['state'], '•')} <b>{_esc(r['ticker'])}</b> "
                   f"{_esc(r['pattern'])} → {r['state']}{closed}")
    return "🗂 <b>Recent results</b>:\n" + "\n".join(out)


# ----------------------------------------------------------------------------
# Command handling (pure DB work — unit-testable, no network)
# ----------------------------------------------------------------------------
def _scan_job_factory():
    """Return the callable /scan runs per ticker.

    Monkeypatch hook for tests: ``telegram_bot._SCAN_JOB = fake``.
    """
    return _run_one_scan_job


def _run_one_scan_job(name: str, ticker: str) -> dict:
    """Scan ONE ticker with all patterns; rank the focus hit(s) first."""
    candles = bulk_scanner.fetch_histories_sync([ticker]).get(ticker, [])
    if not candles:
        return {"ticker": ticker, "error": "no data"}
    best, all_unified, _legacy = scan_all_patterns(candles)
    hits = [u for u in all_unified if u.get("detected")]
    focus = SCREENER_PATTERNS.get(name)
    focus_names = (
        set(focus) if isinstance(focus, tuple)
        else ({focus} if focus else set())
    )
    focus_hits = [u for u in hits if u["pattern"] in focus_names]
    other_hits = sorted(
        (u for u in hits if u["pattern"] not in focus_names),
        key=lambda u: u.get("score", 0.0), reverse=True,
    )
    ordered = (sorted(focus_hits, key=lambda u: u.get("score", 0.0),
                      reverse=True) + other_hits)
    return {"ticker": ticker, "candles": candles, "best": best,
            "hits": ordered, "focus_hits": focus_hits}


_SCAN_JOB = _scan_job_factory()


def handle_scan_command(text: str, db) -> str:
    """Handle /scan — resolve the screener, scan every ticker, digest hits.

    Heavy path: resolves via watchlists.get_watchlist, fetches 1y daily
    history per ticker (one MCP session per ticker), runs scan_all_patterns
    (ALL detectors), upserts every hit into pattern_watchlist, and returns
    a Telegram-sized digest with the focus hit first per ticker. Runs on
    the caller's thread — run_listener offloads it to a daemon thread.
    """
    parts = text.split()
    name = (parts[1] if len(parts) > 1 else "main").strip().lower()
    if name not in WATCHLISTS:
        return (f"⚠️ unknown screener {_esc(name)} — known: "
                f"{', '.join(sorted(WATCHLISTS))}")
    try:
        tickers = get_watchlist(name)
    except Exception as exc:
        return f"⚠️ screener {_esc(name)} failed: {_esc(exc)}"
    if not tickers:
        return f"ℹ️ screener {_esc(name)} returned no tickers."
    focus = SCREENER_PATTERNS.get(name)
    focus_label = (
        "all patterns" if focus is None
        else (", ".join(focus) if isinstance(focus, tuple) else focus)
    )
    scanned, focus_found, other_found, errors = 0, 0, 0, 0
    digest_rows: list[dict] = []
    for ticker in tickers:
        try:
            job = _SCAN_JOB(name, ticker)
        except Exception:
            errors += 1
            continue
        if job.get("error"):
            errors += 1
            continue
        scanned += 1
        price = (job["candles"][-1]["close"] if job.get("candles") else None)
        for u in job.get("hits", []):
            risk = {"entry": u.get("pivot_price"),
                    "stop_loss": u.get("stop_loss")}
            db.upsert_watch(ticker, u["pattern"], price, risk,
                            u.get("metrics"), "FOUND")
            digest_rows.append({"ticker": ticker, "pattern": u["pattern"],
                                "price": price, "risk": risk,
                                "status": ("FOUND" if u.get("score", 0) >= 75
                                           else "DEVELOPING")})
            if u in job.get("focus_hits", []):
                focus_found += 1
            else:
                other_found += 1
    lines = [f"🔎 <b>scan {_esc(name)}</b> ({_esc(focus_label)}): "
             f"{scanned}/{len(tickers)} tickers"]
    if not digest_rows:
        lines.append("no FOUND/DEVELOPING setups — nothing upserted.")
        if errors:
            lines.append(f"({errors} ticker(s) failed to fetch)")
        return "\n".join(lines)
    shown = digest_rows[:20]
    for r in shown:
        price_txt = f" @ ${r['price']:,.2f}" if r["price"] else ""
        lines.append(f"• <b>{_esc(r['ticker'])}</b> — "
                     f"{_esc(r['pattern'])}{price_txt} ({r['status']})")
    if len(digest_rows) > len(shown):
        lines.append(f"… +{len(digest_rows) - len(shown)} more (in /list)")
    lines.append(f"✅ {focus_found} focus hit(s), "
                 f"{other_found} other hit(s) → /list to review")
    if errors:
        lines.append(f"({errors} ticker(s) failed to fetch)")
    return "\n".join(lines[:30])
def handle_command(text: str, db: Database) -> str:
    """Parse one bot message and return the reply text (HTML)."""
    parts = text.strip().split()
    if not parts:
        return HELP
    cmd, args = parts[0].lower(), [a.upper().strip(",") for a in parts[1:]]

    if cmd in ("/start", "/help"):
        return HELP

    if cmd == "/list":
        return fmt_pending(db.list_pending())

    if cmd == "/scan":
        return handle_scan_command(text, db)

    if cmd == "/armed":
        return fmt_armed(db.list_armed())

    if cmd == "/history":
        return fmt_history(db.list_history(limit=10))

    if cmd in ("/arm", "/dismiss"):
        if not args:
            return f"Usage: {cmd} TICKER [TICKER ...]\n(TIP: /list first)"
        verb = "armed" if cmd == "/arm" else "dismissed"
        fn = db.arm if cmd == "/arm" else db.dismiss
        lines = []
        for ticker in args:
            ok = fn(ticker)              # arms/dismisses every PENDING row
            lines.append(("✅" if ok else "⚠️")
                         + f" {ticker} — "
                         + (verb if ok else "no pending setup found"))
        return "\n".join(lines)

    if cmd == "/graph":
        if not args:
            return "Usage: /graph TICKER [TICKER ...]\n(e.g. /graph AAPL MSFT)"
        return ("⏳ Rendering " + ", ".join(args) +
                " — fetching candles, building chart(s)...")

    return f"Unknown command <b>{_esc(cmd)}</b>.\n\n{HELP}"


# ----------------------------------------------------------------------------
# /graph — on-demand chart rendering (Task 8.11, command half)
# ----------------------------------------------------------------------------
GRAPH_MAX_TICKERS = 6   # per command: each render = one MCP fetch + kaleido PNG


def _plain_match() -> PatternMatch:
    """Neutral PatternMatch — charting then draws a clean candles+volume chart."""
    return PatternMatch(name="-", status="NO_PATTERN",
                        reason="no qualifying pattern — plain chart",
                        priority=0)


def graph_job(token: str, chat_id: str, tickers: list[str]) -> None:
    """Render charts for tickers and send each as a photo (background thread).

    Fetches candles via the scanner MCP path, picks the best PatternMatch,
    exports the chart PNG and reuses notifier.send_alert — the photo arrives
    with the same format_alert risk caption as scan alerts. Never raises:
    every failure is reported back to the chat instead.
    """
    tickers = tickers[:GRAPH_MAX_TICKERS]
    try:
        histories = bulk_scanner.fetch_histories_sync(tickers)
    except Exception as exc:
        log.warning("/graph MCP fetch failed: %s", exc)
        _send(token, chat_id, f"⚠️ Chart render failed: {_esc(str(exc)[:200])}")
        return

    sent, failed = [], []
    for ticker in tickers:
        candles = histories.get(ticker) or []
        if not candles:
            failed.append(f"{ticker} (no data)")
            continue
        try:
            best, _unified, matches = scan_all_patterns(candles)
            match = None
            if best is not None:
                match = next((m for m in matches
                              if m.name == best["pattern"]), None)
            if match is None:
                match = _plain_match()
            if match is None:
                match = _plain_match()
            png = charting.save_chart_png(ticker, candles, match)
            ok = notifier.send_alert(
                ticker, match.name, match.status,
                price=candles[-1]["close"], risk=match.risk, png_path=png)
        except Exception as exc:
            log.warning("/graph render failed for %s: %s", ticker, exc)
            ok = False
        (sent if ok else failed).append(ticker)

    lines = []
    if sent:
        lines.append(f"✅ Chart(s) sent: {', '.join(sent)}")
    if failed:
        lines.append(f"⚠️ Could not render: {', '.join(failed)}")
    if lines:
        _send(token, chat_id, "\n".join(lines))


# ----------------------------------------------------------------------------
# Telegram transport + listener loop
# ----------------------------------------------------------------------------
def _send(token: str, chat_id: str, text: str) -> bool:
    try:
        resp = requests.post(
            API_BASE.format(token=token, method="sendMessage"),
            json={"chat_id": chat_id, "text": text[:4096],
                  "parse_mode": "HTML"},
            timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        return resp.json().get("ok", False)
    except (requests.RequestException, ValueError) as exc:
        log.warning("bot reply failed: %s", exc)
        return False


def run_listener() -> None:
    """Long-poll getUpdates forever; whitelist-check, mutate DB, reply."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log.error("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not set — "
                  "cannot start the bot listener")
        return
    offset = 0
    log.info("bot listener started (whitelisted chat %s, Ctrl+C to stop)",
             chat_id)
    while True:
        try:
            resp = requests.get(
                API_BASE.format(token=token, method="getUpdates"),
                params={"offset": offset, "timeout": LONG_POLL_TIMEOUT},
                timeout=POLL_READ_TIMEOUT)
            resp.raise_for_status()
            for upd in resp.json().get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message")
                if not msg or "text" not in msg:
                    continue
                if str(msg["chat"]["id"]) != str(chat_id):
                    log.warning("ignored message from unauthorized chat %s",
                                msg["chat"]["id"])
                    continue
                parts = msg["text"].strip().split()
                if parts and parts[0].lower() == "/graph":
                    # Task 8.11: placeholder goes out immediately; the render
                    # runs in a background thread so the listener keeps
                    # answering other commands meanwhile.
                    with Database() as db:
                        reply = handle_command(msg["text"], db)
                    _send(token, chat_id, reply)
                    args = [a.upper().strip(",") for a in parts[1:]]
                    if args:
                        threading.Thread(
                            target=graph_job, args=(token, chat_id, args),
                            daemon=True, name="graph-job").start()
                    continue
                with Database() as db:
                    reply = handle_command(msg["text"], db)
                _send(token, chat_id, reply)
        except requests.Timeout:
            # Task 8.8: the long-poll occasionally outlives the read budget —
            # expected, nothing lost, retry on the next cycle quietly.
            log.debug("getUpdates poll timed out — retrying")
        except (requests.RequestException, ValueError) as exc:
            log.warning("getUpdates failed: %s", exc)
            time.sleep(5)


# ---------------------------------------------------------------------------
# Self-test / entry: python telegram_bot.py
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    if "--serve" in sys.argv:          # standalone listener entry (Task 8.5
        run_listener()                 # wires it into main.py --loop too)
        raise SystemExit(0)
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        print("telegram_bot.py self-test: SKIPPED — TELEGRAM_BOT_TOKEN not "
              "set.\nMessage @BotFather on Telegram -> /newbot -> paste the "
              "token into .env (TELEGRAM_BOT_TOKEN=..., TELEGRAM_CHAT_ID=...),"
              " then re-run.")
        raise SystemExit(0)
    if not os.getenv("TELEGRAM_CHAT_ID"):
        print("telegram_bot.py self-test: BLOCKED — TELEGRAM_CHAT_ID not set."
              "\nRun notifier.py once (it auto-detects your chat id) or add "
              "TELEGRAM_CHAT_ID=<id> to .env.")
        raise SystemExit(0)

    # Offline command tests on a throwaway DB — proves parsing + DB mutations.
    test_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "_bot_selftest.db")
    if os.path.exists(test_path):
        os.remove(test_path)
    with Database(test_path) as db:
        db.upsert_watch("NVDA", "Cup & Handle", 229.88,
                        {"entry": 240.00, "stop_loss": 220.00,
                         "take_profit_1": 260.00, "take_profit_2": 280.00})
        db.upsert_watch("AAPL", "Flat Base", 326.96,
                        {"entry": 335.00, "stop_loss": 310.00,
                         "take_profit_1": 355.00, "take_profit_2": 370.00})
        assert "/arm" in handle_command("/help", db)
        assert "2 pending" in handle_command("/list", db)
        reply = handle_command("/arm NVDA", db)
        assert "✅ NVDA" in reply, reply
        assert db.list_armed()[0]["ticker"] == "NVDA"
        assert db.list_pending()[0]["ticker"] == "AAPL"
        reply = handle_command("/dismiss AAPL", db)
        assert "✅ AAPL" in reply, reply
        assert db.list_pending() == []
        assert "No closed" in handle_command("/history", db)
        assert "⚠️ NOPE" in handle_command("/arm NOPE", db)
        # Task 8.11: /graph parses offline — usage + placeholder only.
        assert "Usage" in handle_command("/graph", db)
        assert "⏳" in handle_command("/graph NVDA AAPL", db)
        assert "Unknown command" in handle_command("/frobnicate", db)
        # Task 18.2: /scan offline tests — stub the network at both seams.
        # NOTE: this self-test runs as __main__, so patch THIS module's
        # globals directly (import telegram_bot would bind a second copy).
        _orig_job, _orig_wl = _SCAN_JOB, get_watchlist
        _focus_hit = {"pattern": "Shakeout Reclaim", "detected": True,
                      "grade": "Quantitative", "score": 90.0,
                      "pivot_price": 100.0, "stop_loss": 95.0, "metrics": {}}
        _other_hit = {"pattern": "Bull Flag", "detected": True,
                      "grade": "Strict", "score": 80.0,
                      "pivot_price": 101.0, "stop_loss": 96.0, "metrics": {}}

        def _fake_job(name, ticker):
            if ticker == "AAA":
                return {"ticker": ticker, "candles": [{"close": 100.0}],
                        "hits": [_focus_hit, _other_hit],
                        "focus_hits": [_focus_hit]}
            return {"ticker": ticker, "candles": [{"close": 100.0}],
                    "hits": [_other_hit], "focus_hits": []}

        try:
            globals()["get_watchlist"] = (
                lambda name="main", limit=40: ["AAA", "BBB"])
            globals()["_SCAN_JOB"] = _fake_job
            reply = handle_command("/scan nosuch", db)
            assert "unknown screener" in reply, reply
            reply = handle_command("/scan spring", db)
            assert "focus hit(s)" in reply and "other hit(s)" in reply, reply
            assert reply.index("Shakeout Reclaim") < reply.index("Bull Flag"), \
                reply  # focus hit ranked first
            assert "3 pending" in handle_command("/list", db), \
                handle_command("/list", db)
            globals()["get_watchlist"] = lambda name="main", limit=40: []
            assert "no tickers" in handle_command("/scan main", db)
        finally:
            globals()["_SCAN_JOB"] = _orig_job
            globals()["get_watchlist"] = _orig_wl
    os.remove(test_path)
    print("telegram_bot.py self-test: command handling ALL CHECKS PASSED")

    assert _send(token, os.getenv("TELEGRAM_CHAT_ID", ""),
                 "🤖 Stocks Analyzer bot is online — send /help"), \
        "Telegram live send failed — check token/chat id"
    print("telegram_bot.py self-test: ALL CHECKS PASSED "
          "(bot online message delivered — start the listener via main.py "
          "--loop or python telegram_bot.py)")

