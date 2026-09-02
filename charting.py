"""
Interactive chart builder — bulk_scanner.py
===========================================

Uses Plotly to render an interactive candlestick + volume chart for every
RELEVANT ticker, with the detected pattern's anchor points annotated and its
key levels drawn as guide lines. Charts are written to charts/<TICKER>.html
and linked from charts/index.html.
"""
from __future__ import annotations

import os

import plotly.graph_objects as go
from plotly.subplots import make_subplots

from patterns import _sma

CHARTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "charts")

_STATUS_COLOR = {"FOUND": "#2ecc71", "DEVELOPING": "#f39c12",
                 "NO_PATTERN": "#95a5a6"}


def _figure(ticker: str, candles: list[dict], match) -> go.Figure:
    dates = [c["date"] for c in candles]
    opens = [float(c["open"]) for c in candles]
    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    closes = [float(c["close"]) for c in candles]
    vols = [float(c.get("volume") or 0.0) for c in candles]

    fig = make_subplots(
        rows=2, cols=1, shared_xaxes=True,
        row_heights=[0.75, 0.25], vertical_spacing=0.03,
        subplot_titles=("Price", "Volume"),
    )

    fig.add_trace(go.Candlestick(
        x=dates, open=opens, high=highs, low=lows, close=closes,
        name=ticker, increasing_line_color="#26a69a",
        decreasing_line_color="#ef5350", showlegend=False,
    ), row=1, col=1)

    for period, color in ((20, "#3498db"), (50, "#9b59b6")):
        sma = _sma(closes, period)
        fig.add_trace(go.Scatter(
            x=dates, y=sma, mode="lines", name=f"SMA{period}",
            line=dict(color=color, width=1),
        ), row=1, col=1)

    vol_colors = ["#26a69a" if c >= o else "#ef5350"
                  for c, o in zip(closes, opens)]
    fig.add_trace(go.Bar(
        x=dates, y=vols, marker_color=vol_colors, name="Volume",
        showlegend=False,
    ), row=2, col=1)

    # --- pattern guide lines (horizontal segments) --------------------------
    for label, i0, i1, price in match.levels:
        i1 = min(i1, len(dates) - 1)
        fig.add_shape(
            type="line", x0=dates[i0], x1=dates[i1], y0=price, y1=price,
            line=dict(color="#e67e22", width=1.5, dash="dash"), row=1, col=1,
        )
        fig.add_annotation(
            x=dates[i0], y=price, text=label, showarrow=False,
            font=dict(size=10, color="#e67e22"),
            yanchor="bottom", row=1, col=1,
        )

    # --- risk management lines (Entry / Stop / Targets) ----------------------
    # Full-width dashed guides for the trade plan (Phase 3, Task 3.1). Drawn
    # only when the detector computed a valid risk block (actionable setups).
    risk = match.risk or {}
    if risk.get("entry") and risk.get("stop_loss"):
        last = dates[-1]
        for label, key, color in (
            ("TP2", "take_profit_2", "#00bcd4"),
            ("TP1", "take_profit_1", "#26a69a"),
            ("Entry", "entry", "#3498db"),
            ("Stop", "stop_loss", "#ef5350"),
        ):
            price = risk.get(key)
            if not price:
                continue
            fig.add_hline(y=price, row=1, col=1,
                          line=dict(color=color, width=1.2, dash="dash"))
            fig.add_annotation(
                x=last, y=price, text=f"{label} ${price:,.2f}",
                showarrow=False, font=dict(size=10, color=color),
                xanchor="right", yanchor="bottom", row=1, col=1,
            )

    # --- pattern anchor markers ---------------------------------------------
    for label, (idx, price) in match.anchors.items():
        idx = min(idx, len(dates) - 1)
        fig.add_trace(go.Scatter(
            x=[dates[idx]], y=[price], mode="markers+text",
            marker=dict(color="#c0392b", size=10, symbol="diamond"),
            text=[label], textposition="top center",
            textfont=dict(size=10, color="#c0392b"),
            name=label, showlegend=False,
        ), row=1, col=1)

    color = _STATUS_COLOR.get(match.status, "#95a5a6")
    fig.update_layout(
        title=(f"{ticker} — {match.name} [{match.status}] — {match.reason}"),
        title_font=dict(color=color),
        template="plotly_dark", height=700,
        xaxis_rangeslider_visible=False,
        margin=dict(l=50, r=30, t=80, b=40),
        legend=dict(orientation="h", y=1.02, yanchor="bottom"),
    )
    fig.update_yaxes(title_text="Price ($)", row=1, col=1)
    fig.update_yaxes(title_text="Volume", row=2, col=1)
    return fig


def save_chart(ticker: str, candles: list[dict], match) -> str:
    """Render one ticker's chart to charts/<TICKER>.html; return the path."""
    os.makedirs(CHARTS_DIR, exist_ok=True)
    path = os.path.join(CHARTS_DIR, f"{ticker}.html")
    _figure(ticker, candles, match).write_html(
        path, include_plotlyjs="cdn", full_html=True,
    )
    return path


def save_chart_png(ticker: str, candles: list[dict], match) -> str:
    """Render one ticker's chart to charts/<TICKER>.png via kaleido (bundled
    with plotly 7) alongside the interactive HTML. This is the static image
    Telegram will attach in Phase 5."""
    os.makedirs(CHARTS_DIR, exist_ok=True)
    path = os.path.join(CHARTS_DIR, f"{ticker}.png")
    _figure(ticker, candles, match).write_image(path, width=1400, height=700)
    return path


def write_index(results: list[dict]) -> str:
    """Write charts/index.html linking every relevant ticker's chart."""
    os.makedirs(CHARTS_DIR, exist_ok=True)
    rows = sorted(results, key=lambda r: r["ticker"])
    items = "\n".join(
        f'<tr><td><a href="{r["ticker"]}.html">{r["ticker"]}</a></td>'
        f'<td>${r["price"]:,.2f}</td>'
        f'<td class="{r["status"].lower()}">{r["pattern"]}</td>'
        f'<td class="{r["status"].lower()}">{r["status"]}</td>'
        f'<td>{r["reason"]}</td></tr>'
        for r in rows if r.get("price") is not None
    )
    html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Bulk Scanner — Pattern Charts</title>
<style>
body {{ font-family: Segoe UI, sans-serif; background:#111; color:#eee;
       margin:2rem; }}
h1 {{ color:#eee; }}
table {{ border-collapse: collapse; width: 100%; }}
td, th {{ border:1px solid #333; padding:8px 12px; text-align:left; }}
th {{ background:#222; }}
a {{ color:#3498db; }}
.found {{ color:#2ecc71; }}
.developing {{ color:#f39c12; }}
</style></head><body>
<h1>Bulk Scanner — Detected Patterns ({len(rows)} tickers)</h1>
<table><tr><th>Ticker</th><th>Price</th><th>Pattern</th><th>Status</th>
<th>Reason</th></tr>
{items}
</table></body></html>"""
    path = os.path.join(CHARTS_DIR, "index.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    return path


if __name__ == "__main__":
    # Self-check (matches database.py convention): render a synthetic pattern
    # to both HTML and PNG and assert non-empty output.
    from datetime import date, timedelta
    from patterns import PatternMatch

    start = date(2026, 1, 1)
    candles = [
        {"date": (start + timedelta(days=i)).isoformat(),
         "open": 100.0, "high": 102.0, "low": 99.0,
         "close": 101.0 + (i % 5), "volume": 1_000_000}
        for i in range(60)
    ]
    match = PatternMatch(
        name="Cup & Handle", status="FOUND", reason="self-test", priority=5,
        anchors={"L lip": (10, 110.0), "Cup low": (40, 88.0)},
        levels=[("Handle low", 55, 59, 105.0)],
        risk={"entry": 108.0, "stop_loss": 102.5,
              "take_profit_1": 115.0, "take_profit_2": 120.0,
              "risk_pct": 5.09, "reward_risk": 2.0, "rr_ok": True},
    )
    html = save_chart("SELFTEST", candles, match)
    png = save_chart_png("SELFTEST", candles, match)
    assert os.path.getsize(html) > 0 and os.path.getsize(png) > 0, \
        "chart export produced empty files"
    print(f"charting.py self-test: ALL CHECKS PASSED ({html}, {png})")
