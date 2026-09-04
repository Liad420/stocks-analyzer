"""
Telegram notifier — Phase 5
===========================
Sends pattern alerts to a Telegram chat via the Bot API (plain requests,
already installed — the python-telegram-bot library is overkill here).

Config (from .env / environment):
  TELEGRAM_BOT_TOKEN  required — from @BotFather (/newbot)
  TELEGRAM_CHAT_ID    required  — your chat id (self-test below auto-detects it)

Self-check:  "tradingview-mcp\\.venv\\Scripts\\python.exe" notifier.py
  * no token               -> prints how to configure, exits 0
  * token but no chat id   -> auto-detects it via getUpdates and prints it
  * both set               -> live test message, asserts Telegram says ok
"""
from __future__ import annotations

import html
import logging
import os

import requests
from dotenv import load_dotenv

load_dotenv()

API_BASE = "https://api.telegram.org/bot{token}/{method}"
REQUEST_TIMEOUT = 15  # seconds; fail fast so scanning never stalls

log = logging.getLogger(__name__)


def _esc(text) -> str:
    """Escape for Telegram HTML parse mode (None-safe)."""
    return html.escape(str(text)) if text is not None else ""


def format_alert(ticker: str, pattern: str, status: str = "FOUND",
                 price: float | None = None, risk: dict | None = None,
                 news: dict | None = None) -> str:
    """Build the HTML alert text: ticker, pattern, risk levels, news.

    Tolerates partial risk dicts (a BREAKOUT alert may carry whatever the
    watchlist row stored) — every field is optional.
    """
    lines = [f"📈 <b>{_esc(ticker)}</b> — {_esc(pattern)} ({_esc(status)})"]
    if price is not None:
        lines.append(f"💰 Price: ${price:,.2f}")
    if risk:
        stop = risk.get("stop_loss")
        if stop is not None:
            pct = risk.get("risk_pct")
            pct_txt = f" ({pct}%)" if pct is not None else ""
            lines.append(f"🛑 Stop: ${stop:,.2f}{pct_txt}")
        entry = risk.get("entry")
        if entry is not None:
            lines.append(f"🎯 Entry/Breakout: ${entry:,.2f}")
        tp1, tp2 = risk.get("take_profit_1"), risk.get("take_profit_2")
        if tp1 is not None or tp2 is not None:
            tp1_txt = f"✅ TP1: ${tp1:,.2f}" if tp1 is not None else ""
            tp2_txt = f"🚀 TP2: ${tp2:,.2f}" if tp2 is not None else ""
            rr = risk.get("reward_risk")
            rr_txt = f" (R:R {rr})" if rr is not None else ""
            lines.append(" | ".join(x for x in (tp1_txt, tp2_txt) if x) + rr_txt)
    if news:
        lines.append(f"\n📰 {_esc(news['summary'])}")
        if news.get("url"):
            lines.append(f"🔗 {_esc(news['url'])}")
    return "\n".join(lines)


def send_alert(ticker: str, pattern: str, status: str = "FOUND",
               price: float | None = None, risk: dict | None = None,
               news: dict | None = None, png_path: str | None = None) -> bool:
    """Send one alert (photo caption if a chart PNG exists, else message).

    Graceful degradation: missing config or a Telegram error logs a warning
    and returns False — a failed notification must never kill a scan.
    """
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log.warning("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not set — "
                    "skipping alert for %s", ticker)
        return False

    text = format_alert(ticker, pattern, status, price, risk, news)
    method = "sendPhoto" if png_path and os.path.exists(png_path) \
        else "sendMessage"
    payload: dict = {"chat_id": chat_id, "parse_mode": "HTML"}
    if method == "sendPhoto":
        payload["caption"] = text[:1024]  # Telegram caption limit
    else:
        payload["text"] = text[:4096]     # Telegram message limit

    try:
        if method == "sendPhoto":
            with open(png_path, "rb") as fh:
                resp = requests.post(
                    API_BASE.format(token=token, method=method),
                    data=payload, files={"photo": fh},
                    timeout=REQUEST_TIMEOUT)
        else:
            resp = requests.post(
                API_BASE.format(token=token, method=method),
                json=payload, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        ok = resp.json().get("ok", False)
    except (requests.RequestException, ValueError) as exc:
        log.warning("Telegram send failed for %s: %s", ticker, exc)
        return False

    if not ok:
        log.warning("Telegram rejected alert for %s: %s", ticker, resp.text)
    return ok


# Digest display order (user preference): most actionable layouts first,
# then confirmed setups before forming ones, then alphabetical. Unknown
# patterns sort last so a renamed detector can never crash the digest.
DIGEST_PATTERN_ORDER = ("Cup & Handle", "Bull Flag", "Double Bottom",
                        "Ascending Triangle", "Flat Base")

def _digest_sort_key(d: dict) -> tuple:
    """Sort key for digest rows — pure, unit-testable."""
    pattern = d.get("pattern") or ""
    return (
        (DIGEST_PATTERN_ORDER.index(pattern)
         if pattern in DIGEST_PATTERN_ORDER else len(DIGEST_PATTERN_ORDER)),
        0 if (d.get("status") or "FOUND") == "FOUND" else 1,
        d.get("ticker") or "",
    )

def send_digest(detections: list[dict]) -> bool:
    """ONE grouped message per scan listing new PENDING setups (Phase 8).

    ``detections``: dicts with ticker, pattern, price, risk (the usual risk
    dict) and optional status. Replaces the per-ticker alert spam: detection
    is silent, this is the only discovery-stage notification the user gets. Rows are grouped by pattern priority (most actionable layouts first), confirmed (FOUND) before forming (DEVELOPING), then alphabetically — see `_digest_sort_key`.
    Graceful degradation like send_alert — never raises.
    """
    if not detections:
        return True                    # nothing to digest is not a failure
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log.warning("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not set — "
                    "skipping digest of %d setups", len(detections))
        return False

    lines = [f"🕵️ <b>{len(detections)} new setup(s) detected</b> — "
             f"reply /arm TICKER to watch or /dismiss TICKER to ignore:"]
    for d in sorted(detections, key=_digest_sort_key):
        risk = d.get("risk") or {}
        status = d.get("status") or "FOUND"
        head = (f"\n📈 <b>{_esc(d['ticker'])}</b> — {_esc(d['pattern'])}"
                + (" (forming)" if status != "FOUND" else "")
                + (f" @ ${d['price']:,.2f}" if d.get("price") is not None
                   else ""))
        lines.append(head)
        if risk.get("entry") is not None:
            lines.append(
                f"  🎯 Breakout ≥ ${risk['entry']:,.2f} | "
                f"🛑 SL ${risk['stop_loss']:,.2f} | "
                f"✅ TP1 ${risk['take_profit_1']:,.2f} | "
                f"🚀 TP2 ${risk['take_profit_2']:,.2f}")
    text = "\n".join(lines)[:4096]     # Telegram message limit

    try:
        resp = requests.post(
            API_BASE.format(token=token, method="sendMessage"),
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        return resp.json().get("ok", False)
    except (requests.RequestException, ValueError) as exc:
        log.warning("Telegram digest send failed: %s", exc)
        return False


def send_text(text: str) -> bool:
    """Plain administrative message — used for self-monitoring alerts."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log.warning("Telegram not configured — admin message not sent: %s", text)
        return False
    try:
        resp = requests.post(
            API_BASE.format(token=token, method="sendMessage"),
            json={"chat_id": chat_id, "text": text[:4096]},
            timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        return resp.json().get("ok", False)
    except (requests.RequestException, ValueError) as exc:
        log.warning("Telegram admin message failed: %s", exc)
        return False


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        print("notifier.py self-test: SKIPPED — TELEGRAM_BOT_TOKEN not set.\n"
              "Message @BotFather on Telegram -> /newbot -> paste the token "
              "into .env, then re-run.")
        raise SystemExit(0)

    if not os.getenv("TELEGRAM_CHAT_ID"):
        # Auto-detect: the chat id shows up once you've messaged your bot.
        resp = requests.get(
            API_BASE.format(token=token, method="getUpdates"),
            timeout=REQUEST_TIMEOUT)
        updates = resp.json().get("result", [])
        chats = {u["message"]["chat"]["id"]: u["message"]["chat"]["username"]
                 for u in updates if "message" in u}
        if not chats:
            print("notifier.py self-test: BLOCKED — send your bot any message "
                  "on Telegram first, then re-run to auto-detect the chat id.")
        else:
            chat_id, username = next(iter(chats.items()))
            print(f"notifier.py self-test: chat id detected -> {chat_id}\n"
                  f"Add this line to .env:  TELEGRAM_CHAT_ID={chat_id}  "
                  f"(chat with @{username})")
        raise SystemExit(0)

    # Offline ordering check (no Telegram traffic): pattern priority
    # first (Cup & Handle before Bull Flag before Flat Base), then
    # FOUND before DEVELOPING on equal patterns, then ticker.
    sample_rows = [
        {"ticker": "ZZ", "pattern": "Flat Base", "status": "FOUND"},
        {"ticker": "AA", "pattern": "Cup & Handle", "status": "DEVELOPING"},
        {"ticker": "MM", "pattern": "Bull Flag", "status": "FOUND"},
        {"ticker": "BB", "pattern": "Cup & Handle", "status": "FOUND"},
    ]
    order = [d["ticker"] for d in sorted(sample_rows, key=_digest_sort_key)]
    assert order == ["BB", "AA", "MM", "ZZ"], \
        f"digest ordering broken: got {order}"
    print(f"notifier.py self-test: digest ordering OK -> {order}")

    demo_risk = {"entry": 520.10, "stop_loss": 495.20, "risk_pct": 4.79,
                 "take_profit_1": 560.00, "take_profit_2": 590.10,
                 "reward_risk": 2.02, "rr_ok": True}
    assert send_alert("TEST", "Cup & Handle", price=512.30, risk=demo_risk), \
        "Telegram live send failed — check token/chat id"
    assert send_digest([
        {"ticker": "TEST", "pattern": "Cup & Handle", "price": 512.30,
         "risk": demo_risk, "status": "FOUND"},
        {"ticker": "TEST2", "pattern": "Bull Flag", "price": 98.10,
         "risk": {"entry": 101.00, "stop_loss": 94.50,
                  "take_profit_1": 108.00, "take_profit_2": 115.00},
         "status": "DEVELOPING"},
    ]), "digest send failed — check token/chat id"
    print("notifier.py self-test: ALL CHECKS PASSED "
          "(test alert + digest delivered to Telegram)")
