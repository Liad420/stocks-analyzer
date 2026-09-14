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


def send_text(text: str, parse_mode: str | None = None) -> bool:
    """Plain administrative message — used for self-monitoring alerts.

    ``parse_mode`` is opt-in (default None): self-monitoring/admin text stays
    plain so a stray ``<`` in a ticker or traceback can never break the
    message, while HTML digests (Task 20.4) pass "HTML" explicitly.
    """
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log.warning("Telegram not configured — admin message not sent: %s", text)
        return False
    payload: dict = {"chat_id": chat_id, "text": text[:4096]}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    try:
        resp = requests.post(
            API_BASE.format(token=token, method="sendMessage"),
            json=payload,
            timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        return resp.json().get("ok", False)
    except (requests.RequestException, ValueError) as exc:
        log.warning("Telegram admin message failed: %s", exc)
        return False


def _chunk_html(text: str, limit: int = 4000) -> list:
    """Split an HTML message on newlines so no chunk breaks a row mid-line."""
    chunks, cur = [], []
    cur_len = 0
    for line in text.split("\n"):
        if cur and cur_len + 1 + len(line) > limit:
            chunks.append("\n".join(cur))
            cur, cur_len = [], 0
        cur.append(line)
        cur_len += len(line) + 1
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def format_watchlist_digest(payload: dict, when: str | None = None) -> list:
    """Render the Service A watchlist digest into Telegram-ready HTML chunks.

    Returns a list of message chunks (>= 1): the funnel head + one ranked row
    per line (ticker, RS, ADR%, squeeze high, ATR14). Long tables split on row
    boundaries at <= 4000 chars per chunk (Telegram's hard limit is 4096) and
    every continuation chunk repeats the head so it still makes sense alone.
    Kept separate from the send so the digest can be asserted offline.
    """
    from datetime import datetime

    rows = (payload or {}).get("rows", []) or []
    funnel = (payload or {}).get("funnel", {}) or {}
    when = when or datetime.now().strftime("%Y-%m-%d")
    if not rows:
        return [f"📋 <b>Watchlist {when}</b> — no candidates today."]
    head = (f"📋 <b>Watchlist {when}</b> — "
            f"{funnel.get('stage1', '?')} screened → "
            f"{funnel.get('stage2', len(rows))} selected\n")
    body = [head]
    for r in rows:
        body.append(
            f"{r.get('rank', '?')}. <b>{_esc(r.get('ticker', '?'))}</b> "
            f"RS {r.get('mansfield_rs', 0):.1f} | "
            f"ADR {r.get('adr_pct', 0):.1f}% | "
            f"SQZ ${r.get('squeeze_high', 0):,.2f} | "
            f"ATR {r.get('atr14', 0):,.2f}")
    chunks = _chunk_html("\n".join(body))
    return [chunks[0]] + [head + c for c in chunks[1:]]


def send_watchlist_digest(payload: dict, when: str | None = None) -> bool:
    """Executive summary of a Task 20.3 watchlist (Phase 20, Task 20.4).

    HTML: date, universe -> stage-1 -> stage-2 funnel counts, ranked table
    (ticker, RS, ADR%, squeeze high, ATR14). Empty list -> short "no
    candidates" message. Send failure is non-fatal — the JSON on disk is the
    source of truth, this is just the Telegram view of it.
    """
    ok = True
    for chunk in format_watchlist_digest(payload, when):
        ok = send_text(chunk, parse_mode="HTML") and ok
    return ok


def verify_watchlist_digest_offline() -> None:
    """Offline asserts for send_watchlist_digest (stubbed requests)."""
    import notifier as _self

    import json as _json
    import shutil as _sh
    import tempfile as _tf

    _tmp_dir = _tf.mkdtemp()
    _wl_path = os.path.join(_tmp_dir, "watchlist_latest.json")
    _sent = []
    _modes = []
    _orig_post = requests.post

    class _FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"ok": True}

    def _fake_post(url, json=None, timeout=None):
        _sent.append(json["text"])
        _modes.append(json.get("parse_mode"))
        return _FakeResp()

    requests.post = _fake_post
    try:
        wl = {"funnel": {"stage1": 40, "stage2": 2},
              "rows": [
                  {"rank": 1, "ticker": "AAA", "mansfield_rs": 5.61,
                   "adr_pct": 5.98, "squeeze_high": 115.05, "atr14": 6.86},
                  {"rank": 2, "ticker": "B<B", "mansfield_rs": 4.12,
                   "adr_pct": 3.5, "squeeze_high": 60.0, "atr14": 2.1}]}
        assert _self.send_watchlist_digest(wl, when="2026-09-14") is True
        assert len(_sent) == 1, _sent                       # single chunk
        txt = _sent[0]
        assert "2026-09-14" in txt and "40 screened → 2 selected" in txt, txt
        assert "1. <b>AAA</b>" in txt and "RS 5.6" in txt, txt
        assert "SQZ $115.05" in txt and "ATR 6.86" in txt, txt
        assert "ADR 6.0%" in txt and "ADR 3.5%" in txt, txt
        assert "2. <b>B&lt;B</b>" in txt, txt               # row 2 + escaped
        assert _modes[-1] == "HTML", _modes                 # parse_mode sent

        # Field-by-field vs the JSON on disk: write the payload out, read it
        # back, and assert EVERY field of every row renders in the digest.
        with open(_wl_path, "w", encoding="utf-8") as fh:
            _json.dump(wl, fh)
        back = _json.load(open(_wl_path, encoding="utf-8"))
        rendered = "\n".join(_self.format_watchlist_digest(back, "2026-09-14"))
        assert (f"{back['funnel']['stage1']} screened → "
                f"{back['funnel']['stage2']} selected") in rendered, rendered
        assert "Watchlist 2026-09-14" in rendered, rendered
        for r in back["rows"]:
            assert f"{r['rank']}. <b>{_self._esc(r['ticker'])}</b>" in rendered
            assert f"RS {r['mansfield_rs']:.1f}" in rendered, r
            assert f"ADR {r['adr_pct']:.1f}%" in rendered, r
            assert f"SQZ ${r['squeeze_high']:,.2f}" in rendered, r
            assert f"ATR {r['atr14']:,.2f}" in rendered, r
        _sent.clear()
        assert _self.send_watchlist_digest({"rows": []},
                                           when="2026-09-14") is True
        assert "no candidates" in _sent[0], _sent           # empty path
        _sent.clear()
        big = {"funnel": {"stage1": 400, "stage2": 200},
               "rows": [{"rank": i + 1, "ticker": f"S{i:03d}",
                         "mansfield_rs": 9.9, "adr_pct": 5.0,
                         "squeeze_high": 100.0 + i, "atr14": 3.0}
                        for i in range(200)]}
        assert _self.send_watchlist_digest(big, when="2026-09-14") is True
        assert len(_sent) > 1, len(_sent)                   # chunked
        assert all(len(c) <= 4096 for c in _sent), \
            max(len(c) for c in _sent)                      # each fits
        assert all("Watchlist 2026-09-14" in c for c in _sent), \
            "every chunk keeps the head"                    # context kept
        joined = "\n".join(_sent)
        assert "S000" in joined and "S199" in joined, "no row lost"
        _sent.clear()

        def _boom(url, json=None, timeout=None):
            raise requests.ConnectionError("offline-simulated")

        requests.post = _boom
        assert _self.send_watchlist_digest(wl, when="2026-09-14") is False
    finally:
        requests.post = _orig_post
        _sh.rmtree(_tmp_dir, ignore_errors=True)
    print("notifier.py self-test: watchlist digest offline asserts PASSED")


def verify_digest_ordering_offline() -> None:
    """Offline ordering check (no Telegram traffic): pattern priority first
    (Cup & Handle before Bull Flag before Flat Base), then FOUND before
    DEVELOPING on equal patterns, then ticker."""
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


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")

    # Offline asserts first — no network, no credentials required.
    verify_digest_ordering_offline()
    verify_watchlist_digest_offline()

    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        print("notifier.py self-test: OFFLINE CHECKS PASSED — live send "
              "SKIPPED (TELEGRAM_BOT_TOKEN not set).\n"
              "Message @BotFather on Telegram -> /newbot -> paste the token "
              "into .env, then re-run for the live delivery check.")
        raise SystemExit(0)

    if not os.getenv("TELEGRAM_CHAT_ID"):
        # Auto-detect: the chat id shows up once you've messaged your bot.
        resp = requests.get(
            API_BASE.format(token=token, method="getUpdates"),
            timeout=REQUEST_TIMEOUT)
        updates = resp.json().get("result", [])
        chats = {u["message"]["chat"]["id"]:
                 u["message"]["chat"].get("username")
                 for u in updates if "message" in u}
        if not chats:
            print("notifier.py self-test: OFFLINE CHECKS PASSED — chat id not "
                  "yet known. Send your bot any message on Telegram first, "
                  "then re-run to auto-detect the chat id.")
        else:
            chat_id, username = next(iter(chats.items()))
            print(f"notifier.py self-test: OFFLINE CHECKS PASSED — chat id "
                  f"detected -> {chat_id}\n"
                  f"Add this line to .env:  TELEGRAM_CHAT_ID={chat_id}  "
                  f"(chat with @{username})")
        raise SystemExit(0)

    # Live delivery smoke test — only runs with token + chat id configured.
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
    assert send_text("🧪 <b>notifier</b> send_text HTML smoke test",
                     parse_mode="HTML"), "send_text HTML send failed"

    # --- Task 20.4 live check: digest the REAL watchlist when one exists ----
    import json as _json

    _wl_file = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "watchlist_latest.json")
    if os.path.exists(_wl_file):
        with open(_wl_file, encoding="utf-8") as fh:
            payload = _json.load(fh)
        source = (f"live watchlist_latest.json — "
                  f"{len(payload.get('rows', []))} row(s)")
    else:
        payload = {"funnel": {"stage1": 42, "stage2": 2}, "note": None,
                   "rows": [
                       {"rank": 1, "ticker": "TEST", "mansfield_rs": 5.61,
                        "adr_pct": 5.98, "squeeze_high": 115.05, "atr14": 6.86,
                        "squeeze_low": 88.0, "squeeze_on": True, "sma50": 105.0,
                        "close": 112.4, "earnings_date": None,
                        "max_down_vol_10d": 8000000},
                       {"rank": 2, "ticker": "TEST2", "mansfield_rs": 4.12,
                        "adr_pct": 3.5, "squeeze_high": 60.0, "atr14": 2.1,
                        "squeeze_low": 50.0, "squeeze_on": False,
                        "sma50": 55.0, "close": 58.2, "earnings_date": None,
                        "max_down_vol_10d": None}]}
        source = "demo payload (no watchlist_latest.json yet)"
    assert send_watchlist_digest(payload), "watchlist digest live send failed"
    print(f"notifier.py self-test: live watchlist digest delivered "
          f"[{source}]")
    print("notifier.py self-test: ALL CHECKS PASSED "
          "(test alert + digest + HTML text + watchlist digest delivered)")
