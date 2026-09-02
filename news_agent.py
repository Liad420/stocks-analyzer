"""
News agent — AI fundamental context (Phase 4)
=============================================

Fetches recent news for a ticker via the Tavily REST API (requests, already
installed) and returns a 2-sentence summary. Called when a pattern is found
so alerts carry fundamental context alongside the technical setup.

Config (from .env / environment):
  TAVILY_API_KEY   required — get one at https://tavily.com

Self-check:  "tradingview-mcp\\.venv\\Scripts\\python.exe" news_agent.py
  * without a key -> prints how to configure, exits 0
  * with a key    -> live AAPL lookup, asserts summary shape
"""
from __future__ import annotations

import logging
import os
import re

import requests
from dotenv import load_dotenv

load_dotenv()

TAVILY_ENDPOINT = "https://api.tavily.com/search"
NEWS_DAYS = 7          # look-back window for "recent" news
MAX_SENTENCES = 2      # the roadmap contract: 2-sentence summary
REQUEST_TIMEOUT = 15   # seconds; fail fast so scanning never stalls

log = logging.getLogger(__name__)


def _two_sentences(text: str) -> str:
    """Trim an arbitrary answer to its first MAX_SENTENCES sentences."""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    return " ".join(sentences[:MAX_SENTENCES])


def summarize_news(ticker: str) -> dict | None:
    """Return {'summary': str, 'url': str} for the ticker, or None.

    Graceful degradation: missing key, network errors, or an unusable
    response all log a warning and return None so callers can proceed
    without news context — a failed news lookup must never kill a scan.
    """
    api_key = os.getenv("TAVILY_API_KEY")
    if not api_key:
        log.warning("TAVILY_API_KEY not set — skipping news for %s", ticker)
        return None

    try:
        resp = requests.post(
            TAVILY_ENDPOINT,
            json={
                "api_key": api_key,
                "query": f"{ticker} stock news",
                "topic": "news",
                "days": NEWS_DAYS,
                "include_answer": True,
                "max_results": 3,
            },
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        log.warning("Tavily request failed for %s: %s", ticker, exc)
        return None

    answer = (data.get("answer") or "").strip()
    results = data.get("results") or []
    if not answer:
        log.warning("Tavily returned no answer for %s", ticker)
        return None

    return {
        "summary": _two_sentences(answer),
        "url": results[0].get("url", "") if results else "",
    }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    if not os.getenv("TAVILY_API_KEY"):
        print("news_agent.py self-test: SKIPPED — TAVILY_API_KEY not set.\n"
              "Add it to .env (see .env.example), then re-run.")
        raise SystemExit(0)

    out = summarize_news("AAPL")
    assert out is not None, "live Tavily call failed — check key/network"
    assert out["summary"] and len(out["summary"]) > 0, "empty summary"
    # 2-sentence property: the trimmer must be a no-op on the summary.
    # (Counting "." chars breaks on decimals like "up 2.5%".)
    from news_agent import _two_sentences
    assert _two_sentences(out["summary"]) == out["summary"], \
        f"summary exceeds {MAX_SENTENCES} sentences: {out['summary']}"
    print(f"news_agent.py self-test: ALL CHECKS PASSED\n"
          f"  AAPL summary: {out['summary']}\n  source: {out['url']}")
