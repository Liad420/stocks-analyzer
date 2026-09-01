"""
Interactive Technical Chart Scanner — Modular Edition
=====================================================
An interactive, modular chart-pattern tool: the user types tickers one at a
time, and every ticker is analyzed with a full TradingView-style technical
chart that always shows:

  * OHLC candlesticks (hollow green up / filled red down)
  * Moving averages: SMA 20/50/150/200 + EMA 9/21 overlays
  * Daily volume bars (green up / red down)
  * RSI(14) with overbought/oversold guides, and ATR(14) panels
  * Current trend assessment (UPTREND / DOWNTREND / NEUTRAL) from SMA
    alignment, plus 1-month price momentum.

On top of that, each ticker is checked for William O'Neil's classic
"Cup with Handle" pattern (live setups only):
  * Cup depth between 12% and 33% (from the left lip to the bottom).
  * Left and right lips within 5% of each other (symmetry).
  * Handle pullback no more than 15% from the right lip.
  * Average volume during the handle MUST be lower than the average volume
    of the cup formation (volume dries up in the handle).
  * Handle low within the last HANDLE_RECENCY trading days (live/forming).

Every confirmed Cup & Handle hit is logged into a local SQLite database
(screener_results.db, table live_patterns) BEFORE the chart is drawn.

Architecture (modular / extensible):
  * ``detect_cup_and_handle`` is an isolated detector with the shared
    contract  df -> dict (pattern description) | None.
  * ``assess_trend`` is an isolated analysis helper (same spirit).
  * New patterns (e.g. ``detect_channel``) can be added as module-level
    functions following the same contract and wired into ``analyze_ticker``.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

import numpy as np
import pandas as pd
import yfinance as yf
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker

# (Watch list removed — tickers are entered interactively at runtime.)

# ----------------------------------------------------------------------------
# Pattern detection parameters (geometry of a textbook cup & handle)
# ----------------------------------------------------------------------------
CUP_MIN_DEPTH        = 0.12   # O'Neil: cup depth between 12%
CUP_MAX_DEPTH        = 0.33   #   ... and 33%
LIP_SYMMETRY_TOL     = 0.05   # O'Neil: right lip within 5% of the left lip
CUP_MIN_SPAN         = 30     # min bars from a lip down to / up from the bottom
CUP_MAX_SPAN         = 200    # max bars between the left lip and the right lip
HANDLE_WINDOW        = 60     # the handle low must appear within this many bars
                              #   after the right lip
HANDLE_MIN_DROP      = 0.02   # handle must pull back at least 2%
HANDLE_MAX_DROP      = 0.15   # O'Neil: handle pullback capped at 15%
HANDLE_SHOULDER      = 0.20   # handle low must stay above bottom + 20% of the
                              #   cup height (upper portion of the cup)
HANDLE_RECENCY       = 10     # *** LIVE SETUP: handle low must be within the
                              #   last 10 trading days (forming or breaking out)
EXTREMA_ORDER        = 5      # +/- bars used to label local peaks / valleys
VOL_HANDLE_MAX_RATIO = 1.0    # O'Neil: handle avg volume MUST be strictly
                              #   lower than cup avg volume (drying up)

# ----------------------------------------------------------------------------
# Technical indicators (drawn / computed on the chart)
# ----------------------------------------------------------------------------
# Moving averages — SMA stack + fast EMAs. Wilder-smoothed RSI & ATR.
SMA_WINDOWS = [                       # (window, color, label)
    (20,   "#b8860b", "SMA 20"),
    (50,   "#2e86c1", "SMA 50"),
    (150,  "#32cd32", "SMA 150"),
    (200,  "#8a2be2", "SMA 200"),
]
EMA_WINDOWS = [                       # (window, color, label)
    (9,    "#ff6b35", "EMA 9"),
    (21,   "#e91e63", "EMA 21"),
]
TREND_SHORT_SMA = 50                  # short SMA used for trend classification
TREND_LONG_SMA  = 200                 # long SMA used for trend classification
RSI_PERIOD      = 14                  # Wilder's RSI lookback
RSI_OVERBOUGHT  = 70                  # overbought threshold
RSI_OVERSOLD    = 30                  # oversold threshold
ATR_PERIOD      = 14                  # Wilder's ATR lookback
# ----------------------------------------------------------------------------
# Local SQLite database (screener_results.db)
# ----------------------------------------------------------------------------
DB_PATH = "screener_results.db"


def init_db(db_path: str = DB_PATH) -> sqlite3.Connection:
    """Create the local SQLite database + ``live_patterns`` table if missing."""
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS live_patterns (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            date_scanned    TEXT    NOT NULL,
            ticker          TEXT    NOT NULL,
            cup_depth_pct   REAL    NOT NULL,
            handle_drop_pct REAL    NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def log_pattern(conn: sqlite3.Connection, ticker: str,
                cup_depth_pct: float, handle_drop_pct: float) -> None:
    """Insert one confirmed live pattern into ``live_patterns``."""
    conn.execute(
        "INSERT INTO live_patterns (date_scanned, ticker, cup_depth_pct, handle_drop_pct)"
        " VALUES (?, ?, ?, ?)",
        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
         ticker,
         round(float(cup_depth_pct), 2),
         round(float(handle_drop_pct), 2)),
    )
    conn.commit()


# ----------------------------------------------------------------------------
# Local extrema
# ----------------------------------------------------------------------------
def _run_centers(mask: pd.Series) -> list[int]:
    """Return the middle index of each consecutive block of True values."""
    centers: list[int] = []
    run: list[int] = []
    for i, flag in enumerate(mask.tolist()):
        if flag:
            run.append(i)
        elif run:
            centers.append(run[len(run) // 2])
            run = []
    if run:
        centers.append(run[len(run) // 2])
    return centers


def find_local_extrema(series: pd.Series, order: int = EXTREMA_ORDER) -> tuple[list[int], list[int]]:
    """
    Indices of local maxima (peaks) and local minima (valleys).

    A bar is a local peak when its Close equals the rolling maximum of a
    centered ``2*order + 1`` window (and analogously for valleys).  Runs of
    consecutive True values (plateaus) collapse to their middle index.
    """
    window = 2 * order + 1
    roll_max = series.rolling(window, center=True).max()
    roll_min = series.rolling(window, center=True).min()

    peaks = _run_centers(series == roll_max)
    valleys = _run_centers(series == roll_min)
    return peaks, valleys


# ----------------------------------------------------------------------------
# Pattern detection
# ----------------------------------------------------------------------------
# Detectors are isolated module-level functions with a shared contract:
#     df: pd.DataFrame  ->  dict (pattern description) | None (not found)
# Add new patterns here (e.g. def detect_channel(df) -> dict | None) and
# wire them into ``analyze_ticker`` below.
# ----------------------------------------------------------------------------
def detect_cup_and_handle(df: pd.DataFrame) -> dict | None:
    """
    Mathematically detect a Cup with Handle in ``df`` (must contain 'Close'
    and 'Volume' columns).  Returns a dict describing the structure, or None.

    William O'Neil's strict rules are applied:
      * cup depth must be between CUP_MIN_DEPTH (12%) and CUP_MAX_DEPTH (33%)
        measured from the left lip down to the cup bottom;
      * the left and right lips must be within LIP_SYMMETRY_TOL (5%) of each
        other (symmetry);
      * the handle pullback from the right lip must be no more than
        HANDLE_MAX_DROP (15%);
      * average volume in the handle MUST be strictly lower than average
        volume in the cup formation (volume dries up in the handle).

    Geometric structure:
      * every local valley is tried as the cup bottom (newest first);
      * the left lip is the highest local peak before the bottom;
      * the right lip is the most recent local peak after the bottom within
        the symmetry tolerance;
      * the handle is the pullback after the right lip that has already begun
        to recover.

    LIVE-SETUP filter:
      * the handle low must be within the last HANDLE_RECENCY trading days
        (pattern currently forming or just breaking out).  Old, historical
        patterns are rejected.
    """
    closes = df["Close"].astype(float)
    n = len(closes)
    if n < CUP_MIN_SPAN * 2 + HANDLE_WINDOW + EXTREMA_ORDER:
        return None

    peaks, valleys = find_local_extrema(closes)
    peaks = np.asarray(peaks, dtype=int)
    valleys = np.asarray(valleys, dtype=int)
    if len(peaks) < 2 or len(valleys) == 0:
        return None

    last_idx = n - 1

    for bi in valleys[::-1]:  # try the most recent cup bottoms first
        bottom = float(closes.iloc[bi])
        if not np.isfinite(bottom) or bottom <= 0:
            continue

        # ---- left lip: highest peak in [bi-CUP_MAX_SPAN, bi-CUP_MIN_SPAN] ----
        left_cands = peaks[(peaks >= bi - CUP_MAX_SPAN) & (peaks <= bi - CUP_MIN_SPAN)]
        if len(left_cands) == 0:
            continue
        li = int(left_cands[int(np.argmax(closes.iloc[left_cands].to_numpy()))])
        left_lip = float(closes.iloc[li])
        if left_lip <= bottom:
            continue

        # ---- O'Neil: cup depth must be a healthy 12%-33% --------------------
        cup_depth = (left_lip - bottom) / left_lip
        if not (CUP_MIN_DEPTH <= cup_depth <= CUP_MAX_DEPTH):
            continue

        # ---- right lip: candidate peaks on the right side of the cup --------
        right_cands = peaks[(peaks >= bi + CUP_MIN_SPAN) & (peaks <= bi + CUP_MAX_SPAN)]
        if len(right_cands) == 0:
            continue

        for ri in right_cands[::-1]:  # try the most recent right lips first
            right_lip = float(closes.iloc[ri])
            # O'Neil: left and right lips must be within 5% of each other
            if abs(right_lip - left_lip) / left_lip > LIP_SYMMETRY_TOL:
                continue
            if float(closes.iloc[li:ri + 1].min()) < bottom * 0.995:
                continue  # the bottom must be the deepest point of the cup
# ---- handle: pullback after the right lip ------------------------
            seg_end = min(ri + 1 + HANDLE_WINDOW, n)
            if seg_end <= ri + 1:
                continue
            seg = closes.iloc[ri + 1:seg_end]
            argmin = int(np.argmin(seg.to_numpy()))
            h_low_idx = int(ri + 1 + argmin)
            handle_low = float(closes.iloc[h_low_idx])

            drop = (right_lip - handle_low) / right_lip
            cup_height = right_lip - bottom
            if not (HANDLE_MIN_DROP <= drop <= HANDLE_MAX_DROP):
                continue
            if handle_low <= bottom + HANDLE_SHOULDER * cup_height:
                continue  # handle reached too deep into the cup
            if handle_low <= bottom:
                continue
            if last_idx - h_low_idx > HANDLE_RECENCY:
                continue  # too old — historical pattern, not actionable now
            if float(closes.iloc[last_idx]) <= handle_low:
                continue  # no recovery after the pullback yet

            # ---- Volume check: volume should dry up in the handle -------------
            vol = df["Volume"].astype(float)
            if vol.notna().sum() > 0:
                cup_avg_vol = float(vol.iloc[li:ri + 1].mean())
                handle_avg_vol = float(vol.iloc[ri + 1:h_low_idx + 1].mean())
                vol_ratio = handle_avg_vol / cup_avg_vol if cup_avg_vol > 0 else 1.0
            else:
                vol_ratio = 1.0
            if vol_ratio >= VOL_HANDLE_MAX_RATIO:
                continue  # O'Neil: handle volume MUST be strictly lower (dry-up)

            return {
                "left_lip_idx": int(li),
                "left_lip": left_lip,
                "bottom_idx": int(bi),
                "bottom": bottom,
                "right_lip_idx": int(ri),
                "right_lip": right_lip,
                "handle_low_idx": h_low_idx,
                "handle_low": handle_low,
                "cup_depth": cup_depth,
                "handle_depth": drop,
                "vol_ratio": vol_ratio,
                "last_idx": last_idx,
            }

    return None


# ----------------------------------------------------------------------------
# Trend assessment
# ----------------------------------------------------------------------------
def assess_trend(df: pd.DataFrame,
                 short: int = TREND_SHORT_SMA,
                 long: int = TREND_LONG_SMA) -> dict:
    """
    Classify the current trend from short/long SMA alignment.

    UPTREND   : price > SMA(short) > SMA(long), and SMA(short) rising.
    DOWNTREND : price < SMA(short) < SMA(long).
    NEUTRAL   : everything else.
    Returns a dict with the classification + the values used to decide.
    """
    closes = df["Close"].astype(float)
    n = len(closes)
    price = float(closes.iloc[-1])
    sma_short = closes.rolling(short).mean()
    sma_long = closes.rolling(long).mean()
    v_short = float(sma_short.iloc[-1]) if n >= short else float("nan")
    v_long = float(sma_long.iloc[-1]) if n >= long else float("nan")

    if pd.isna(v_short) or pd.isna(v_long):
        return {"trend": "INSUFFICIENT DATA", "close": price,
                "sma_short": v_short, "sma_long": v_long,
                "price_above_short": False, "short_above_long": False,
                "short_slope_up": False}

    slope_up = float(sma_short.iloc[-1]) > float(sma_short.iloc[-6])
    bullish = price > v_short and v_short > v_long and slope_up
    bearish = price < v_short and v_short < v_long
    trend = "UPTREND" if bullish else ("DOWNTREND" if bearish else "NEUTRAL")

    return {"trend": trend, "close": price,
            "sma_short": v_short, "sma_long": v_long,
            "price_above_short": price > v_short,
            "short_above_long": v_short > v_long,
            "short_slope_up": slope_up}


# ----------------------------------------------------------------------------
# Technical indicators
# ----------------------------------------------------------------------------
def calc_rsi(series: pd.Series, period: int = RSI_PERIOD) -> pd.Series:
    """Wilder's RSI (Relative Strength Index), 0-100 scale.
    Edge cases: no losses -> 100, no gains -> 0, flat -> 50."""
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = avg_gain / avg_loss
    rsi = 100.0 - (100.0 / (1.0 + rs))
    rsi = rsi.mask((avg_loss == 0) & (avg_gain > 0), 100.0)   # only gains
    rsi = rsi.mask((avg_loss > 0) & (avg_gain == 0), 0.0)     # only losses
    return rsi.clip(0, 100).fillna(50.0)


def calc_atr(df: pd.DataFrame, period: int = ATR_PERIOD) -> pd.Series:
    """Wilder's ATR (Average True Range). Requires High/Low/Close columns."""
    high = df["High"].astype(float)
    low = df["Low"].astype(float)
    close = df["Close"].astype(float)
    prev_close = close.shift(1)
    tr = pd.concat(
        [high - low,
         (high - prev_close).abs(),
         (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()


# ----------------------------------------------------------------------------
# Downloading
# ----------------------------------------------------------------------------
def fetch_history(ticker: str) -> pd.DataFrame | None:
    """Download ~1 year of daily OHLCV data for ``ticker`` (flat columns)."""
    df = yf.download(ticker, period="1y", interval="1d", progress=False)
    if df is None or df.empty:
        return None
    if isinstance(df.columns, pd.MultiIndex):  # single-ticker safety net
        df.columns = df.columns.get_level_values(0)
    df = df.dropna(subset=["Close"])
    return df
# ----------------------------------------------------------------------------
# Plotting
# ----------------------------------------------------------------------------
def plot_candles(ax, df: pd.DataFrame, width: float = 0.65) -> None:
    """Draw OHLC candlesticks on ``ax`` using integer x = row index.
    Hollow green body = bullish (Close >= Open); filled red = bearish."""
    opens = df["Open"].astype(float).to_numpy()
    highs = df["High"].astype(float).to_numpy()
    lows = df["Low"].astype(float).to_numpy()
    closes = df["Close"].astype(float).to_numpy()
    x = np.arange(len(df))
    up = closes >= opens
    up_col, dn_col = "#26a69a", "#ef5350"
    colors = np.where(up, up_col, dn_col)
    ax.vlines(x, lows, highs, color=colors, linewidth=1.0)            # wicks
    body_low = np.minimum(opens, closes)
    body_hi = np.maximum(opens, closes)
    body_hi = np.where(body_hi == body_low, body_hi + 1e-9, body_hi)  # min height
    ax.bar(x, body_hi - body_low, bottom=body_low, width=width,
           color=np.where(up, "none", dn_col),
           edgecolor=colors, linewidth=1.0)                            # bodies


def plot_technical_chart(ticker: str, df: pd.DataFrame,
                         pattern: dict | None = None,
                         trend: dict | None = None) -> None:
    """Draw a TradingView-style technical chart: OHLC candlesticks, SMA/EMA
    overlays, and volume + RSI + ATR indicator panels.  When a Cup & Handle
    ``pattern`` is supplied it is highlighted with pivot markers & rim line."""
    dates = df.index
    n = len(df)
    x = np.arange(n)
    closes = df["Close"].astype(float)
    vol = df["Volume"].astype(float)
    rsi = calc_rsi(closes)
    atr = calc_atr(df)

    # ---- 4-row layout: price / volume / RSI / ATR --------------------------
    fig, (ax_price, ax_vol, ax_rsi, ax_atr) = plt.subplots(
        4, 1, figsize=(14, 12),
        gridspec_kw={"height_ratios": [5, 1.2, 1.2, 1.2]},
        sharex=True,
    )

    # ---- price panel: candlesticks + moving averages -----------------------
    plot_candles(ax_price, df)

    for window, color, label in SMA_WINDOWS:
        ax_price.plot(x, closes.rolling(window).mean(), color=color,
                      lw=1.5, label=label)
    for window, color, label in EMA_WINDOWS:
        ax_price.plot(x, closes.ewm(span=window, adjust=False).mean(),
                      color=color, lw=1.3, ls="--", label=label)

    if pattern:
        li, bi, ri, hi = (pattern["left_lip_idx"], pattern["bottom_idx"],
                          pattern["right_lip_idx"], pattern["handle_low_idx"])
        # cup path: left lip -> bottom -> right lip (bold orange)
        ax_price.plot(x[li:ri + 1], closes.iloc[li:ri + 1],
                      color="#ff8c00", lw=2.8, label="Cup (left lip → right lip)")
        # handle path: right lip -> pullback (bold magenta)
        ax_price.plot(x[ri:hi + 1], closes.iloc[ri:hi + 1],
                      color="#c71585", lw=2.8, label="Handle (pullback)")

        # pivot markers + price labels
        pivots = [
            (li, "Left lip",    "tab:green",  "o",  8),
            (bi, "Cup bottom",  "tab:purple", "o",  8),
            (ri, "Right lip",   "tab:green",  "o", -14),
            (hi, "Handle low",  "tab:red",    "*", -16),
        ]
        for idx, name, color, marker, dy in pivots:
            ax_price.scatter(x[idx], closes.iloc[idx], s=130, color=color,
                             marker=marker, zorder=6, label=name)
            ax_price.annotate(f"{float(closes.iloc[idx]):.1f}",
                              (x[idx], float(closes.iloc[idx])),
                              xytext=(0, dy), textcoords="offset points",
                              ha="center", fontsize=9, color=color,
                              fontweight="bold")
        # rim reference line
        rim = (pattern["left_lip"] + pattern["right_lip"]) / 2.0
        ax_price.axhline(rim, color="gray", ls="--", lw=1.2, alpha=0.85)
        ax_price.text(x[0], rim, "  rim (lips) ≈ $%.1f" % rim,
                      fontsize=9, color="gray", va="bottom")

    # title: trend badge + cup & handle stats when present
    trend_str = trend["trend"] if trend else "—"
    if pattern:
        title = (f"{ticker} · {trend_str} · LIVE CUP & HANDLE   |   cup depth "
                 f"{pattern['cup_depth']:.0%}   |   handle drop "
                 f"{pattern['handle_depth']:.0%}")
    else:
        title = f"{ticker} · {trend_str}"
    ax_price.set_title(title, fontsize=13)
    ax_price.set_ylabel("Price (USD)")
    ax_price.legend(loc="best", fontsize=9, ncol=3)
    ax_price.grid(True, alpha=0.3)

    # ---- volume panel ------------------------------------------------------
    colors = np.where(closes.diff().fillna(0) >= 0, "#26a69a", "#ef5350")
    ax_vol.bar(x, vol, color=colors, width=0.8, alpha=0.85)
    if pattern:
        ax_vol.axvspan(ri, hi, color="#c71585", alpha=0.12)
    ax_vol.set_ylabel("Vol", fontsize=9)
    ax_vol.yaxis.set_major_locator(mticker.MaxNLocator(nbins=3))
    ax_vol.grid(True, alpha=0.3)

    # ---- RSI panel ---------------------------------------------------------
    ax_rsi.plot(x, rsi, color="#7b1fa2", lw=1.2)
    ax_rsi.axhline(RSI_OVERBOUGHT, color="#ef5350", ls="--", lw=1.0)
    ax_rsi.axhline(50.0, color="gray", ls=":", lw=0.8)
    ax_rsi.axhline(RSI_OVERSOLD, color="#26a69a", ls="--", lw=1.0)
    ax_rsi.fill_between(x, RSI_OVERSOLD, RSI_OVERBOUGHT,
                        color="gray", alpha=0.08)
    ax_rsi.set_ylabel(f"RSI {RSI_PERIOD}", fontsize=9)
    ax_rsi.set_ylim(0, 100)
    ax_rsi.yaxis.set_major_locator(mticker.MaxNLocator(nbins=3))
    ax_rsi.grid(True, alpha=0.3)

    # ---- ATR panel ---------------------------------------------------------
    ax_atr.plot(x, atr, color="#d32f2f", lw=1.3)
    ax_atr.fill_between(x, atr, color="#d32f2f", alpha=0.15)
    ax_atr.set_ylabel(f"ATR {ATR_PERIOD}", fontsize=9)
    ax_atr.yaxis.set_major_locator(mticker.MaxNLocator(nbins=3))
    ax_atr.grid(True, alpha=0.3)

    # ---- shared date axis labels -------------------------------------------
    step = max(1, n // 10)
    ticks = list(range(0, n, step))
    ax_atr.set_xticks(ticks)
    ax_atr.set_xticklabels([d.strftime("%Y-%m-%d") for d in dates[ticks]],
                           rotation=30, ha="right", fontsize=8)

    fig.tight_layout()
    plt.show()


# ----------------------------------------------------------------------------
# Interactive loop
# ----------------------------------------------------------------------------
def analyze_ticker(ticker: str, conn: sqlite3.Connection) -> bool:
    """Analyze one ticker: download 1y of daily data, assess the trend, run
    the Cup & Handle detector, log any confirmed live hit to the DB, and
    ALWAYS draw the full technical chart (price + SMAs + volume, with the
    cup & handle overlay when detected).

    Returns True when a live Cup & Handle was found, False otherwise.
    """
    ticker = ticker.strip().upper()
    df = fetch_history(ticker)
    if df is None or len(df) < 60:
        print(f"Could not retrieve enough data for {ticker} (skipping).")
        return False

    pattern = detect_cup_and_handle(df)  # isolated detector
    trend = assess_trend(df)             # isolated trend helper

    # ---- console summary: trend + momentum + key indicators ----------------
    close = float(df["Close"].iloc[-1])
    ret_1m = (close / float(df["Close"].iloc[-21]) - 1) * 100 if len(df) >= 21 else 0.0
    rsi_now = float(calc_rsi(df["Close"]).iloc[-1])
    atr_now = float(calc_atr(df).iloc[-1])
    s_short = (f"{trend['sma_short']:.2f}" if not pd.isna(trend["sma_short"]) else "n/a")
    s_long = (f"{trend['sma_long']:.2f}" if not pd.isna(trend["sma_long"]) else "n/a")
    print(f"{ticker}: Trend = {trend['trend']} | Close ${close:.2f} | "
          f"1-mo {ret_1m:+.1f}% | SMA50 ${s_short} | SMA200 ${s_long} | "
          f"RSI14 {rsi_now:.1f} | ATR14 ${atr_now:.2f}")

    if pattern:
        # Log the confirmed live pattern BEFORE plotting.
        log_pattern(conn, ticker,
                    pattern["cup_depth"] * 100,
                    pattern["handle_depth"] * 100)
        print(f"{ticker}: LIVE Cup & Handle detected | cup depth "
              f"{pattern['cup_depth']:.0%} | handle drop "
              f"{pattern['handle_depth']:.0%} | handle/cup vol "
              f"{pattern['vol_ratio']:.2f}x | bottom ${pattern['bottom']:.2f} "
              f"| logged to DB")
    else:
        print(f"No valid Live Cup & Handle found for {ticker}")

    # ---- always show the full technical chart ------------------------------
    plot_technical_chart(ticker, df, pattern, trend)
    return pattern is not None


def main() -> None:
    print("Interactive Technical Scanner — Candles · SMA/EMA · Trend · "
          "Volume · RSI · ATR\n")
    print("Every ticker gets a full chart. Type 'q' to quit.\n")

    # Create / open the local SQLite database for logging confirmed hits.
    conn = init_db(DB_PATH)
    try:
        while True:
            raw = input("Enter a ticker symbol to analyze (or 'q' to quit): ").strip()
            if not raw:
                continue
            if raw.lower() == "q":
                print("Goodbye!")
                break
            analyze_ticker(raw, conn)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
