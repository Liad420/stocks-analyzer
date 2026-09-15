"""
History Service for tradingview-mcp — daily OHLCV candles.

Exposes raw daily price history (open / high / low / close / volume) so
clients that need the underlying series — pattern scanners, chart builders,
backtest previews — can get it without leaving the MCP boundary.

The fetcher itself is shared with the backtest service (same Yahoo chart
endpoint, same User-Agent, same proxy fallback), so caching, rate-limit and
resilience behaviour stay identical across tools.
"""
from __future__ import annotations

from typing import Optional

from tradingview_mcp.core.services.backtest_service import _fetch_ohlcv

_VALID_PERIODS = {"1mo", "3mo", "6mo", "1y", "2y"}
# Project patch (2026-09-15, mirrored in the deployed tradingview-mcp copy):
# the backtest needs multi-year daily windows so ONE wide fetch can be sliced
# into any calendar year. Yahoo's chart endpoint serves these ranges (verified
# for SPY: 5y -> 1254 bars, 10y -> 2512, 20y -> 5029). "max" is deliberately
# absent - Yahoo returns a partial series for it (405 bars), so it cannot be
# trusted.
_VALID_PERIODS |= {"5y", "10y", "20y", "30y"}


def get_daily_history(symbol: str, period: str = "1y") -> dict:
    """Fetch daily OHLCV candles for ``symbol`` over ``period``.

    Returns a dict envelope: symbol, period, count and the candle list
    (date, open, high, low, close, volume). Raises RuntimeError on failure —
    callers (server layer) convert that to a structured error envelope.
    """
    period = (period or "1y").strip().lower()
    if period not in _VALID_PERIODS:
        period = "1y"

    symbol = (symbol or "").strip()
    if not symbol:
        raise ValueError("symbol must not be empty")

    candles = _fetch_ohlcv(symbol, period, "1d")
    if not candles:
        raise RuntimeError(f"No daily data returned for {symbol} ({period})")

    return {
        "symbol": symbol,
        "period": period,
        "interval": "1d",
        "count": len(candles),
        "first_date": candles[0]["date"],
        "last_date": candles[-1]["date"],
        "latest_close": candles[-1]["close"],
        "candles": candles,
    }
