"""
Strategy core — SINGLE SOURCE OF TRUTH for every trading rule (Phase 24).
==========================================================================
Pure domain logic: no network, no files, no DB, no Telegram, no clock reads.
Everything a trade decision depends on lives HERE and nowhere else, so the
live execution path and the historical replay cannot drift apart:

    Policy            every threshold/knob, env-driven, one place to tune
    MarketEvent       one OHLCV bar (+ sector): the only market input shape
    SignalEvent       what the funnel accepted (same fields as a
                      watchlist_latest.json row — the payload Service B reads)
    OrderProposal     a SignalEvent + its risk plan = what a venue may fill
    Fill / Position / ClosedTrade / Rejection   the book's vocabulary
    plan_order        breakout level -> stop -> target, or a refusal
    trigger_price     next-session breakout rule (gap = never chase)
    exit_decision     stop / target / trailing / time, stop-first on a tie
    cross_sectional_rank   the daily Mansfield-RS watchlist cap (Task 20.8)
    performance       CAGR, Max DD, Sharpe, Profit Factor, sector exposure

Import rules (the whole point of this module):
    strategy_core  MAY import  patterns.*, pandas, stdlib
    strategy_core  MUST NOT import  contracts, backtest_harness, trade_store,
                   notifier, history_service, scanner_query, mcp, requests
Adapters depend on the domain; the domain never depends on an adapter.

Indicators are consumed, never re-derived: ADX/+DI/-DI come out of
patterns.quantitative.adx_dmi_gate's own metrics, the pocket baseline out of
pocket_pivot's own metrics (Rules.md ladder — one implementation), the squeeze
levels out of stage2_precision (which itself delegates to ttm_squeeze).

Historical fidelity: this is the extraction of backtest.py's trade rules, so
the semantics are deliberately identical — signal at bar i, trigger on the
NEXT session's high > level, fill AT the level, gap-open above the level
skipped, stop = entry - stop_atr*ATR14, target = entry + target_r*R, an
ambiguous bar (stop and target both touched) resolves as STOP (the worst
case, since the intra-bar path is unknowable from daily bars), one position
per ticker, whole shares only (a real broker fills no fractions).
One deliberate fix: the legacy path applied entry slippage twice when costs
were on (_net_r re-applied it to an already-slipped entry_fill). Costs now
apply once per side, so a slippage-on report shifts slightly from the old one.

Self-check (offline, zero network):  venv python strategy_core.py
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Mapping, Sequence

import pandas as pd

from patterns.quantitative import adx_dmi_gate, pocket_pivot

SMA_STACK_WINDOW = 200          # live stack + slope series (service_a owns span)
LOOKBACK_252 = 252              # 52-week window
UNCLASSIFIED = "unclassified"   # sector bucket when the feed carries none
# "market cap gate disabled" sentinel: FINITE, so stage1_filter._num() keeps it
# (inf/NaN would fail closed and reject every bar). Same value backtest.py used.
MCAP_OFF_SENTINEL = 1e30


def _env(name: str, default) -> str:
    """Env reader for the ONE module allowed to parse thresholds."""
    return os.environ.get(name, str(default))


@dataclass(frozen=True)
class Policy:
    """Every tunable in one place — the live engine and the replay share it.

    Defaults are the live contract (Roadmap Task 22.2/22.3/22.8). ``from_env``
    is the ONLY env reader: a threshold is never parsed twice in this repo.
    """

    stop_atr: float = 1.5            # stop = entry - stop_atr * ATR14
    target_r: float = 2.5            # target = entry + target_r * risk
    trigger_sessions: int = 3        # Task 27.2: sessions a signal stays armed
    # (was 1: the 2024 replay armed NVDA 8 times and filled NONE because the
    # breakout came on day 2-3 — a one-session window measured latency, not the
    # setup.)
    max_coil_pct: float = 0.0        # coil-tightness cap, 0 = off
    # --- Task 27.10 entry family: v1 squeeze vs v2 pullback/donchian/keltner --
    # squeeze   = shipped v1 (TTM squeeze level, breakout trigger, gap = skip)
    # pullback  = v2: Donchian-style breakout 3-8 bars ago + 10EMA touch on dry
    #             volume, holds pivot -3%; entry = signal close, fills next open
    # donchian  = 55d-high breakout confirmation (close IS the high + volume)
    # keltner   = squeeze coil that already pushed through kc_upper (confirmation,
    #             not containment): level = kc_upper, same trigger as squeeze
    entry_family: str = "squeeze"
    pb_breakout_lookback: int = 50   # prior-high window for the v2 breakout bar
    pb_breakout_min_age: int = 3     # breakout 3-8 bars ago (not today)
    pb_breakout_max_age: int = 8
    pb_breakout_volx: float = 1.3    # breakout volume multiple
    pb_ema_period: int = 10          # which EMA the pullback must touch
    pb_touch_pct: float = 1.0        # low touches EMA within +/- this %
    pb_max_volx: float = 1.0         # pullback-day volume must be dry (vs SMA50)
    pb_hold_pct: float = 3.0         # pullback low holds pivot - this %
    kelt_confirm_days: int = 3       # close above kc_upper within last N bars
    donchian_days: int = 55          # Donchian channel length
    donchian_volx: float = 1.5       # breakout-day volume multiple (vs SMA50)
    donchian_atr_pct: float = 4.0    # ATR% cap so it is a coil, not extended
    trail_atr: float = 2.0           # Task 27.3: ATR distance, 0 = off
    # (was 0.0: the stop never moved, so WDC +1.98R / SHOP +1.69R / SCCO +1.63R
    # of open profit round-tripped into full -1.0R losses.)
    trail_activate_r: float = 1.0    # trail only after this much open profit
    breakeven_at_r: float = 1.0      # Task 27.4: stop -> fill price, 0 = off
    max_hold: int = 60               # time exit in sessions, 0 = hold to end
    watchlist_cap: int = 15          # WATCHLIST_MAX (daily RS ranking)
    risk_pct: float = 0.01           # 1% equity risk per trade (Task 22.3)
    capital: float = 100_000.0
    commission_pct: float = 0.0005   # legacy flat %/side (cost_model="flat")
    # Task 27.1: WHICH cost model the venue charges. "ibkr-tiered" = the real
    # IBKR Pro per-share schedule (contracts.IBKRTieredCostModel: 0.0060/share,
    # $0.35 floor, 1% cap); "flat" = the historical commission_pct of notional,
    # kept so any pre-Phase-27 number can be reproduced and compared.
    cost_model: str = "ibkr-tiered"
    slippage_pct: float = 0.001      # per side, adverse
    max_positions: int = 0           # concurrent positions, 0 = unlimited
    sector_max_positions: int = 0    # Task 22.8 sector cap, 0 = off

    @classmethod
    def from_env(cls) -> "Policy":
        """Env overlay, dataclass defaults as the fallback.

        Names keep the historical BACKTEST_* keys so existing .env files and
        run scripts keep working; the DEFAULT VALUES are live-contract values.
        """
        d = cls()

        def _f(name: str, fallback: float) -> float:
            return float(_env(name, fallback))

        def _i(name: str, fallback: int) -> int:
            return int(_env(name, fallback))

        return cls(
            stop_atr=_f("BACKTEST_STOP_ATR", d.stop_atr),
            target_r=_f("BACKTEST_TARGET_R", d.target_r),
            trigger_sessions=max(1, _i("BACKTEST_TRIGGER_SESSIONS",
                                       d.trigger_sessions)),
            max_coil_pct=_f("BACKTEST_MAX_COIL_PCT", d.max_coil_pct),
            trail_atr=_f("BACKTEST_TRAIL_ATR", d.trail_atr),
            trail_activate_r=_f("BACKTEST_TRAIL_ACTIVATE_R",
                                d.trail_activate_r),
            breakeven_at_r=_f("BACKTEST_BREAKEVEN_AT_R", d.breakeven_at_r),
            max_hold=_i("BACKTEST_MAX_HOLD_DAYS", d.max_hold),
            watchlist_cap=_i("BACKTEST_WATCHLIST_CAP", d.watchlist_cap),
            risk_pct=_f("BACKTEST_RISK_PCT", d.risk_pct),
            capital=_f("BACKTEST_CAPITAL", d.capital),
            commission_pct=_f("BACKTEST_COMMISSION_PCT", d.commission_pct),
            cost_model=_env("BACKTEST_COST_MODEL", d.cost_model),
            slippage_pct=_f("BACKTEST_SLIPPAGE_PCT", d.slippage_pct),
            max_positions=_i("BACKTEST_MAX_POSITIONS", d.max_positions),
            sector_max_positions=_i("BACKTEST_SECTOR_MAX_POSITIONS",
                                    d.sector_max_positions),
            entry_family=_env("BACKTEST_ENTRY_FAMILY",
                               d.entry_family).strip().lower(),
            pb_breakout_lookback=_i("BACKTEST_PB_LOOKBACK",
                                     d.pb_breakout_lookback),
            pb_breakout_min_age=_i("BACKTEST_PB_MIN_AGE",
                                    d.pb_breakout_min_age),
            pb_breakout_max_age=_i("BACKTEST_PB_MAX_AGE",
                                    d.pb_breakout_max_age),
            pb_breakout_volx=_f("BACKTEST_PB_VOLX", d.pb_breakout_volx),
            pb_ema_period=_i("BACKTEST_PB_EMA", d.pb_ema_period),
            pb_touch_pct=_f("BACKTEST_PB_TOUCH_PCT", d.pb_touch_pct),
            pb_max_volx=_f("BACKTEST_PB_MAX_VOLX", d.pb_max_volx),
            pb_hold_pct=_f("BACKTEST_PB_HOLD_PCT", d.pb_hold_pct),
            kelt_confirm_days=_i("BACKTEST_KELT_DAYS", d.kelt_confirm_days),
            donchian_days=_i("BACKTEST_DONCHIAN_DAYS", d.donchian_days),
            donchian_volx=_f("BACKTEST_DONCHIAN_VOLX", d.donchian_volx),
            donchian_atr_pct=_f("BACKTEST_DONCHIAN_ATR_PCT",
                                 d.donchian_atr_pct),
        )
        if policy.entry_family not in (
                "squeeze", "pullback", "donchian", "keltner"):
            raise ValueError(
                "BACKTEST_ENTRY_FAMILY=%r: want squeeze|pullback|donchian|keltner"
                % (policy.entry_family,))
# ---------------------------------------------------------------------------
# The shared vocabulary (the only shapes that cross a boundary)
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class MarketEvent:
    """One session's bar for one instrument — the only market input shape.

    ``sector`` is optional on purpose: the free US screener feed carries no
    sector column, so an event without one must degrade to "unclassified"
    rather than invent a value (trade_store.py uses the same bucket).
    """

    ticker: str
    date: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    sector: str | None = None

    @classmethod
    def from_frame_row(cls, ticker: str, when, row,
                       sector: str | None = None) -> "MarketEvent":
        """Build from one pandas frame row (frame.iloc[i], frame.index[i])."""
        return cls(ticker=ticker, date=pd.Timestamp(when),
                   open=float(row["open"]), high=float(row["high"]),
                   low=float(row["low"]), close=float(row["close"]),
                   volume=float(row.get("volume") or 0.0), sector=sector)

    def to_candle(self) -> dict:
        """The candle-dict shape patterns.* detectors consume."""
        return {"date": self.date, "open": self.open, "high": self.high,
                "low": self.low, "close": self.close, "volume": self.volume}


@dataclass(frozen=True, slots=True)
class EntrySpec:
    kind: str = "breakout"
    level: float = 0.0
    stop_hint: float = 0.0

    @property
    def is_market(self) -> bool:
        return self.kind == "market"


@dataclass(frozen=True, slots=True)
class SignalEvent:
    """A funnel survivor — field-for-field a watchlist_latest.json row.

    Produced by the production gates (stage1_filter + stage2_precision), so
    whatever Service B can read off the live JSON, a replay can read here.
    """

    ticker: str
    signal_date: datetime
    level: float                     # squeeze_high (bb_upper) = breakout level
    atr14: float
    mansfield_rs: float
    adr_pct: float | None = None
    squeeze_low: float | None = None
    squeeze_kc_upper: float | None = None
    coil_pct: float = 0.0
    sector: str | None = None
    rank: int | None = None
    max_down_vol_10d: int | None = None
    bar_index: int | None = None     # bar the signal was read at (replay only)
    entry_kind: str = "breakout"
    stop_hint: float = 0.0

    @property
    def entry_spec(self) -> "EntrySpec":
        return EntrySpec(kind=self.entry_kind, level=self.level,
                         stop_hint=self.stop_hint)


@dataclass(frozen=True, slots=True)
class OrderProposal:
    """A SignalEvent plus its risk plan — the unit a venue can execute."""

    signal: SignalEvent
    entry: float                     # breakout level (nominal, pre-slippage)
    stop: float                      # entry - stop_atr * ATR14
    target: float                    # entry + target_r * risk
    risk_per_share: float
    r_target: float

    @property
    def ticker(self) -> str:
        return self.signal.ticker

    @property
    def signal_date(self) -> datetime:
        return self.signal.signal_date

    @property
    def sector(self) -> str | None:
        return self.signal.sector


@dataclass(frozen=True, slots=True)
class Fill:
    """One execution: entry or exit, always with the reason it happened."""

    ticker: str
    date: datetime
    side: str                        # "buy" | "sell"
    price: float
    shares: int
    commission: float = 0.0
    reason: str = ""
    sector: str | None = None


@dataclass
class Position:
    """An OPEN trade in the book (mutable: it ratchets while it lives)."""

    proposal: OrderProposal
    entry_date: datetime
    entry_fill: float
    shares: int
    stop: float                      # stop in force (ratchets, never loosens)
    stop_initial: float
    risk_per_share: float            # entry_fill - stop_initial
    high_water: float
    commission_paid: float = 0.0
    bars_held: int = 0
    trail_used: bool = False

    @property
    def ticker(self) -> str:
        return self.proposal.ticker

    @property
    def target(self) -> float:
        return self.proposal.target

    @property
    def atr14(self) -> float:
        return self.proposal.signal.atr14

    @property
    def sector(self) -> str:
        return self.proposal.sector or UNCLASSIFIED

    @property
    def risk_dollars(self) -> float:
        """Open risk if the (ratcheted) stop is hit — Task 22.8 sizing input."""
        return self.shares * self.risk_per_share


@dataclass(frozen=True, slots=True)
class ClosedTrade:
    """A settled trade — the row every performance number is built from."""

    ticker: str
    sector: str
    signal_date: datetime
    entry_date: datetime
    exit_date: datetime
    entry: float
    exit: float
    stop_initial: float
    shares: int
    pnl: float                       # currency, costs included
    r: float                         # R multiple, costs included
    exit_reason: str
    bars_held: int
    mfe_r: float = 0.0
    rank: int | None = None


@dataclass(frozen=True, slots=True)
class Rejection:
    """A decision that did NOT become a trade — the audit trail."""

    ticker: str
    date: datetime
    stage: str                       # "risk" | "cash" | "cap" | "trigger" ...
    reason: str
    detail: str = ""
# ---------------------------------------------------------------------------
# Bar -> live-input adapter (the one genuine backtest-vs-live difference)
# ---------------------------------------------------------------------------
def _last_sma(hist: pd.DataFrame, span: int):
    """Close SMA(span) at the last bar, or None when history is too short."""
    if len(hist) < span:
        return None
    return float(hist["close"].iloc[-span:].mean())


def scaled_mcap(mcap_today, close_today, close_at_bar):
    """Today's market cap re-priced to a historical close (constant shares).

    mcap = shares x price, so holding today's share count and moving the price
    is the closest available stand-in for a historical market cap. Still an
    approximation (buybacks/issuance are invisible to us), and reported as one.
    """
    try:
        if not mcap_today or not close_today or not close_at_bar:
            return None
        return float(mcap_today) * (float(close_at_bar) / float(close_today))
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def scanner_row_from_bars(hist: pd.DataFrame, ticker: str,
                          market_cap: float | None = None,
                          mcap_mode: str = "today",
                          close_today: float | None = None) -> dict:
    """Bars up to bar i -> the scanner-row shape stage1_filter consumes.

    The live funnel reads these columns off TradingView; a replay must build
    them from the bars it has, and the only acceptable way is through the same
    indicator family the live path uses — ADX/+DI/-DI come straight out of
    patterns.quantitative.adx_dmi_gate's own metrics (Phase 13.3 ladder). Every
    value is computed on bars 0..i: no look-ahead.

    mcap_mode: "today" (carry the snapshot), "scaled" (constant shares),
    "none" (gate disabled via MCAP_OFF_SENTINEL — a visible degradation, never
    a silent fail-closed rejection of every bar).
    """
    win = hist.iloc[-LOOKBACK_252:]
    adx_m = adx_dmi_gate(hist).metrics or {}
    if mcap_mode == "none":
        _mcap = MCAP_OFF_SENTINEL
    elif mcap_mode == "scaled":
        _mcap = scaled_mcap(market_cap,
                            close_today if close_today
                            else float(hist["close"].iloc[-1]),
                            float(hist["close"].iloc[-1]))
    else:
        _mcap = market_cap
    if _mcap is None:
        # No market cap for this name: the ONE gate we cannot evaluate is
        # skipped and the ticker is reported in mcap_unavailable, rather than
        # letting a fail-closed gate reject every bar over a missing input.
        _mcap = MCAP_OFF_SENTINEL
    return {
        "ticker": ticker,
        "close": float(hist["close"].iloc[-1]),
        "market_cap": _mcap,
        "avg_vol_50d": (float(hist["volume"].iloc[-50:].mean())
                        if len(hist) >= 50 else None),
        "sma50": _last_sma(hist, 50),
        "sma150": _last_sma(hist, 150),
        "sma200": _last_sma(hist, SMA_STACK_WINDOW),
        "adx": adx_m.get("adx14"),
        "plus_di": adx_m.get("plus_di14"),
        "minus_di": adx_m.get("minus_di14"),
        "high_52w": float(win["high"].max()),
        "low_52w": float(win["low"].min()),
        "earnings_date": None,      # all-null upstream (Task 19.3) — as live
    }


def market_stream(frames, sectors=None):
    """Frames -> session-ordered MarketEvents: the ONE replay timeline.

    Yields (session, [MarketEvent, ...]) oldest first, so a sequential walk can
    never see a later bar than the one it is deciding on. Pure — a mapping of
    frames in, events out, no I/O — which is why it belongs in the core and can
    be reused by every adapter (backtest replay, paper replay, a recorder).
    """
    by_day: dict = {}
    for ticker, frame in (frames or {}).items():
        sector = (sectors or {}).get(ticker) if sectors else None
        for when, row in frame.iterrows():
            by_day.setdefault(pd.Timestamp(when), []).append(
                MarketEvent.from_frame_row(ticker, when, row, sector))
    for day in sorted(by_day):
        yield day, by_day[day]


def pocket_baseline(stock_data) -> int | None:
    """max_down_vol_10d via the REAL detector — never hand-rolled twice.

    Monotone drift has NO down-days (baseline 0), which means no usable
    baseline exists yet; 0 maps to None like any unusable input (a later
    pocket trigger on a zero baseline would fire on dust volume).
    """
    try:
        m = pocket_pivot(stock_data).metrics
    except (ValueError, TypeError, KeyError):
        return None
    v = m.get("max_down_vol_10")
    try:
        return int(v) if v is not None and int(v) > 0 else None
    except (TypeError, ValueError):
        return None


def _ema(values, period: int):
    out, k, prev = [], 2.0 / (float(period) + 1.0), None
    for v in values:
        prev = float(v) if prev is None else float(v) * k + prev * (1.0 - k)
        out.append(prev)
    return out


def _atr14_list(highs, lows, closes):
    out, prev = [], None
    for i in range(len(closes)):
        if i == 0:
            prev = float(highs[0]) - float(lows[0])
        else:
            tr = max(float(highs[i]) - float(lows[i]),
                     abs(float(highs[i]) - float(closes[i - 1])),
                     abs(float(lows[i]) - float(closes[i - 1])))
            prev = (prev * 13.0 + tr) / 14.0
        out.append(prev)
    return out


def _sma_list(values, period: int):
    out, run = [], 0.0
    for i, v in enumerate(values):
        run += float(v)
        if i >= period:
            run -= float(values[i - period])
        out.append(run / period if i + 1 >= period else float("nan"))
    return out


def pullback_signal(hist, policy) -> tuple:
    import math
    n = len(hist)
    need = max(int(policy.pb_breakout_lookback),
               int(policy.pb_breakout_max_age) + 5, 60)
    if n < need + 1:
        return False, 0.0, 0.0, "need-%d-bars" % need
    closes = [float(v) for v in hist["close"].iloc[:]]
    highs = [float(v) for v in hist["high"].iloc[:]]
    lows = [float(v) for v in hist["low"].iloc[:]]
    vols = [float(v) for v in hist["volume"].iloc[:]]
    ema = _ema(closes, max(2, int(policy.pb_ema_period)))
    vsma = _sma_list(vols, 50)
    last, ema_now = closes[-1], ema[-1]
    last_low, last_vol = lows[-1], vols[-1]
    if not (math.isfinite(ema_now) and ema_now > 0):
        return False, 0.0, 0.0, "bad-ema"
    touch = abs(last_low - ema_now) / ema_now * 100.0
    if touch > float(policy.pb_touch_pct):
        return False, 0.0, 0.0, "no-ema-touch"
    vbase = vsma[-1]
    if not math.isfinite(vbase) or vbase <= 0:
        return False, 0.0, 0.0, "bad-vol-base"
    if last_vol / vbase > float(policy.pb_max_volx):
        return False, 0.0, 0.0, "vol-wet"
    lb = int(policy.pb_breakout_lookback)
    lo_age, hi_age = int(policy.pb_breakout_min_age), int(policy.pb_breakout_max_age)
    for age in range(lo_age, hi_age + 1):
        k = n - 1 - age
        if k < lb:
            continue
        pivot = max(highs[k - lb:k])
        if not pivot or pivot <= 0:
            continue
        bk_base = sum(vols[k - lb:k]) / float(lb)
        bk_volx = vols[k] / bk_base if bk_base > 0 else 0.0
        if closes[k] > pivot and bk_volx >= float(policy.pb_breakout_volx):
            floor = pivot * (1.0 - float(policy.pb_hold_pct) / 100.0)
            if last_low < floor:
                return False, 0.0, 0.0, "lost-pivot"
            return True, last, min(last_low, floor) * 0.98, "pb-ok"
    return False, 0.0, 0.0, "no-breakout"


def donchian_signal(hist, policy) -> tuple:
    import math
    days = max(10, int(policy.donchian_days))
    if len(hist) < days + 55:
        return False, 0.0, 0.0, "need-bars"
    closes = [float(v) for v in hist["close"].iloc[:]]
    highs = [float(v) for v in hist["high"].iloc[:]]
    lows = [float(v) for v in hist["low"].iloc[:]]
    vols = [float(v) for v in hist["volume"].iloc[:]]
    last = closes[-1]
    if last < max(highs[-days:]) * 0.999:
        return False, 0.0, 0.0, "off-high"
    vbase = _sma_list(vols, 50)[-1]
    if not math.isfinite(vbase) or vbase <= 0:
        return False, 0.0, 0.0, "bad-vol-base"
    if vols[-1] / vbase < float(policy.donchian_volx):
        return False, 0.0, 0.0, "vol-thin"
    atr = _atr14_list(highs, lows, closes)[-1]
    if not math.isfinite(atr) or atr <= 0 or last <= 0:
        return False, 0.0, 0.0, "bad-atr"
    if atr / last * 100.0 > float(policy.donchian_atr_pct):
        return False, 0.0, 0.0, "atr-wide"
    return True, last, last - 2.0 * atr, "donchian-ok"


def keltner_confirm(hist, kc_upper: float, policy) -> tuple:
    import math
    days = max(1, int(policy.kelt_confirm_days))
    if not math.isfinite(kc_upper) or kc_upper <= 0:
        return False, "bad-levels"
    closes = [float(v) for v in hist["close"].iloc[-days:]]
    if any(c >= kc_upper for c in closes):
        return True, "closed-above-kc"
    return False, "no-kc-confirm"


def coil_width_pct(level, low) -> float:
    """Coil width as a % of the coil top (0.0 when either edge is missing)."""
    try:
        return (float(level) - float(low)) / float(level) * 100.0
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0
# ---------------------------------------------------------------------------
# The rules (pure: inputs in, decisions out, no state touched)
# ---------------------------------------------------------------------------
def plan_order(signal: SignalEvent,
               policy: Policy) -> tuple[OrderProposal | None, str]:
    """SignalEvent -> OrderProposal, or (None, refusal-reason).

    Refusing loudly is a feature: an unusable ATR14 (missing / zero / wider
    than the level itself) means no stop can be computed, and the risk engine
    must refuse to guess rather than size a trade with no stop (Task 22.3).
    """
    if policy.max_coil_pct and signal.coil_pct > policy.max_coil_pct:
        return None, (f"coil {signal.coil_pct:.1f}% wide "
                      f"(> {policy.max_coil_pct:g}%)")
    level, atr = float(signal.level or 0.0), float(signal.atr14 or 0.0)
    if level <= 0:
        return None, "unusable breakout level"
    if atr <= 0:
        return None, "unusable ATR14 (refused to size)"
    stop = round(level - policy.stop_atr * atr, 2)
    _hint = float(getattr(signal, "stop_hint", 0.0) or 0.0)
    if math.isfinite(_hint) and 0 < _hint < level:
        stop = round(max(_hint, level - 2.0 * policy.stop_atr * atr), 2)
    if stop <= 0 or stop >= level:
        return None, f"unusable ATR14 ({atr:g}) - no usable stop"
    risk = level - stop
    return OrderProposal(signal=signal, entry=level, stop=stop,
                         target=round(level + policy.target_r * risk, 2),
                         risk_per_share=risk, r_target=policy.target_r), "ok"


def trigger_price(proposal: OrderProposal, event: MarketEvent) -> tuple:
    """One armed session -> (fill_price | None, reason).

    reason == "gap-open" must CANCEL the order: the live trigger skips a gap
    above the level instead of chasing it. "no-breakout" only burns one of the
    ``trigger_sessions`` the order stays armed for; the caller owns that
    countdown, because that state is bookkeeping, not a rule.
    """
    if str(getattr(proposal.signal, "entry_kind", "breakout")) == "market":
        if event.open <= 0:
            return None, "no-market-open"
        return round(event.open, 2), "market open"
    if event.open > proposal.entry:              # gap rule: never chase
        return None, "gap-open"
    if event.open > proposal.entry:              # gap rule: never chase
        return None, "gap-open"
    if event.high > proposal.entry:              # trigger: fill AT the level
        return proposal.entry, "trigger"
    return None, "no-breakout"


def exit_decision(position: Position, event: MarketEvent,
                  policy: Policy) -> tuple:
    """(exit_price | None, reason) for one bar of an open position.

    The trailing stop in force at THIS bar was set by the highs of the PRIOR
    bars: reading this bar's own high first would be look-ahead inside the
    bar. It only ever ratchets UP. An ambiguous bar (both edges touched) is
    resolved as STOP — the worst case — because the intra-bar path is
    unknowable from daily bars.

    ``position.bars_held`` must already equal (this bar - entry bar) when
    called; the caller increments it on a hold. Returns (None, "hold") when
    nothing happened.

    Two floors can raise it, both from data already survived and both only ever
    UP: ``policy.trail_atr`` ratchets behind the high-water mark (Task 27.3) and
    ``policy.breakeven_at_r`` lifts it to the price actually paid once the trade
    has paid for itself (Task 27.4). The higher wins, a tie belongs to the trail
    (the tighter, data-driven rule), and the returned reason names the rule that
    fired — the report and Task 21.2's why-block need to say WHICH stop saved
    the trade.
    """
    eff = position.stop
    open_r = 0.0
    if position.risk_per_share > 0:
        open_r = ((position.high_water - position.proposal.entry)
                  / position.risk_per_share)
    # Task 27.4: break-even floor. entry_fill (slippage included) is the price
    # actually paid for the position and the price the P&L is measured from, so
    # that - not the untouched level - is what break-even has to mean here.
    if (policy.breakeven_at_r and position.risk_per_share > 0
            and open_r >= policy.breakeven_at_r):
        eff = max(eff, position.entry_fill)
    trail = None
    if (policy.trail_atr and position.atr14 and position.risk_per_share > 0
            and open_r >= policy.trail_activate_r):
        trail = round(position.high_water - policy.trail_atr * position.atr14, 2)
        if trail > eff:
            eff = trail
    hit_stop, hit_target = event.low <= eff, event.high >= position.target
    if hit_stop:
        if eff > position.stop_initial:
            moved = ("trailing stop" if trail is not None and trail >= eff
                     else "break-even stop")
            suffix = ("ambiguous bar — trail assumed" if moved == "trailing stop"
                      else "ambiguous bar — stop assumed")
            return eff, f"{moved} ({suffix})" if hit_target else moved
        return eff, ("stop (ambiguous bar — stop assumed)"
                     if hit_target else "stop")
    if hit_target:
        return position.target, "target"
    if policy.max_hold and position.bars_held >= policy.max_hold:
        return event.close, f"time exit ({policy.max_hold} sessions)"
    return None, "hold"


def _rs_of(item, key: str) -> float:
    """Ranking key off a live scanner row (dict) or a SignalEvent."""
    raw = (item.get(key) if isinstance(item, Mapping)
           else getattr(item, key, None))
    try:
        return float(raw or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _day_of(item, key: str):
    """Grouping key: the row's own session, or None for a live (today) row."""
    if isinstance(item, Mapping):
        return item.get(key)
    return getattr(item, key, None)


def _with_rank(item, rank: int):
    """Stamp the rank: rows are mutated in place, frozen events are rebuilt."""
    if isinstance(item, Mapping):
        item["rank"] = rank
        return item
    return replace(item, rank=rank)


def cross_sectional_rank(items: Sequence, cap: int,
                         rs_key: str = "mansfield_rs",
                         date_key: str = "signal_date") -> tuple:
    """Keep the top ``cap`` items PER SESSION by ``rs_key`` desc -> (kept, out).

    This IS the live funnel's truncation: service_a sorts the day's Stage-2
    survivors by Mansfield RS descending, keeps WATCHLIST_MAX and writes THAT
    to watchlist_latest.json, and Service B may only trade rows inside it. A
    replay that trades every survivor over-counts trades and mis-states both
    trade count and profit, so both callers share this function instead of
    each writing the sort. ``cap <= 0`` = off (trade them all, reported).
    """
    items = list(items or [])
    if not cap or cap <= 0:
        return items, []
    groups: dict = {}
    for it in items:
        groups.setdefault(_day_of(it, date_key), []).append(it)
    kept, displaced = [], []
    for day in sorted(groups, key=lambda d: (d is None, str(d))):
        ranked = sorted(groups[day], key=lambda it: -_rs_of(it, rs_key))
        for rank, it in enumerate(ranked, 1):
            it = _with_rank(it, rank)
            (kept if rank <= cap else displaced).append(it)
    return kept, displaced
# ---------------------------------------------------------------------------
# Performance (pure: a book in, numbers out)
# ---------------------------------------------------------------------------
def sector_exposure(closed=(), curve=(), open_positions=(),
                    equity=None) -> dict:
    """Per-sector exposure: realized result AND live risk concentration.

    Two different questions, both asked by Task 22.8: what has this sector
    already cost/made me, and how much of my equity is riding on it RIGHT NOW
    (a 5-position Technology book is one bet, whatever the tickers are).
    ``pct_sessions`` = share of sessions holding that sector at all — a
    concentration measure that does not care about position size.
    """
    out: dict = {}

    def _bucket(sector) -> dict:
        return out.setdefault(str(sector or UNCLASSIFIED), {
            "trades": 0, "wins": 0, "pnl": 0.0, "total_r": 0.0,
            "sessions_held": 0, "pct_sessions": 0.0,
            "open_positions": 0, "open_risk_dollars": 0.0,
            "open_risk_pct_equity": None})

    for t in closed or ():
        b = _bucket(t.sector)
        b["trades"] += 1
        b["wins"] += 1 if t.r > 0 else 0
        b["pnl"] += float(t.pnl)
        b["total_r"] += float(t.r)
    n_sessions = len(curve or ())
    for row in curve or ():
        for sector in set(row.get("sectors") or ()):
            _bucket(sector)["sessions_held"] += 1
    for p in open_positions or ():
        b = _bucket(p.sector)
        b["open_positions"] += 1
        b["open_risk_dollars"] += float(p.risk_dollars)
    for b in out.values():
        b["pnl"] = round(b["pnl"], 2)
        b["total_r"] = round(b["total_r"], 3)
        b["open_risk_dollars"] = round(b["open_risk_dollars"], 2)
        b["pct_sessions"] = (round(b["sessions_held"] / n_sessions * 100.0, 2)
                             if n_sessions else 0.0)
        if equity:
            b["open_risk_pct_equity"] = round(
                b["open_risk_dollars"] / float(equity) * 100.0, 3)
    return dict(sorted(out.items(),
                       key=lambda kv: -(kv[1]["trades"]
                                        + kv[1]["open_positions"])))


def performance(closed=(), curve=(), initial_equity: float = 100_000.0,
                risk_pct: float = 0.01, open_positions=()) -> dict:
    """Book -> headline metrics. The equity curve is marked DAILY.

    CAGR / Max DD / Sharpe need a time series, so they read the marked curve;
    Profit Factor and the R statistics read settled trades only (marking open
    trades to market would flatter the win rate with unrealised R). Open
    positions are reported separately and ARE included in final equity, so the
    drawdown a live book is really carrying is visible.

    Sharpe: mean/std of daily equity returns, annualised by sqrt(252), rf = 0.
    None whenever it is not computable (< 2 returns, zero variance) — an
    unknown is reported as unknown, never as a number. ``sessions`` is the
    annualisation count (marked curve points - 1: one interval per session
    transition), which is why a two-point curve reports one session.
    """
    eqs = [float(r["equity"]) for r in (curve or ())]
    initial = float(initial_equity or 0.0)
    final = eqs[-1] if eqs else initial
    sessions = max(1, len(eqs) - 1)
    # CAGR needs a curve to measure: with no marks at all the answer is
    # "unknown" (None), never a comforting 0.0.
    cagr = None
    if initial > 0 and final > 0 and len(eqs) >= 2:
        cagr = (final / initial) ** (252.0 / sessions) - 1.0
    peak, mdd = initial, 0.0
    for eq in eqs:
        peak = max(peak, eq)
        if peak > 0:
            mdd = max(mdd, (peak - eq) / peak)
    rets = [eqs[i] / eqs[i - 1] - 1.0 for i in range(1, len(eqs))
            if eqs[i - 1] > 0]
    sharpe = None
    if len(rets) > 1:
        mean = sum(rets) / len(rets)
        var = sum((x - mean) ** 2 for x in rets) / (len(rets) - 1)
        sd = math.sqrt(var)
        if sd > 0:
            sharpe = mean / sd * math.sqrt(252.0)
    closed = list(closed or ())
    wins = [t for t in closed if t.r > 0]
    losses = [t for t in closed if t.r < 0]
    rs = [float(t.r) for t in closed]
    gross_profit = sum(float(t.pnl) for t in closed if t.pnl > 0)
    gross_loss = -sum(float(t.pnl) for t in closed if t.pnl < 0)
    exps = []
    for row in curve or ():
        eq = float(row["equity"])
        if eq > 0:
            exps.append(float(row.get("invested") or 0.0) / eq * 100.0)
    return {
        "closed": len(rs), "open": len(list(open_positions or ())),
        "wins": len(wins), "losses": len(losses),
        "win_rate": (round(len(wins) / len(rs), 4) if rs else None),
        "avg_r": (round(sum(rs) / len(rs), 4) if rs else None),
        "expectancy_r": (round(sum(rs) / len(rs), 4) if rs else None),
        "total_r": (round(sum(rs), 3) if rs else 0.0),
        "avg_win_r": (round(sum(t.r for t in wins) / len(wins), 3)
                      if wins else None),
        "avg_loss_r": (round(sum(t.r for t in losses) / len(losses), 3)
                       if losses else None),
        "avg_hold_days": (round(sum(t.bars_held for t in closed) / len(rs), 1)
                          if rs else None),
        "gross_profit": round(gross_profit, 2),
        "gross_loss": round(gross_loss, 2),
        "profit_factor": (round(gross_profit / gross_loss, 3)
                          if gross_loss > 0 else None),
        "profit_factor_no_losses": bool(rs and not losses),
        "initial_equity": round(initial, 2),
        "final_equity": round(final, 2),
        "total_return_pct": (round((final / initial - 1.0) * 100.0, 2)
                             if initial > 0 and len(eqs) >= 2 else None),
        "cagr_pct": (round(cagr * 100.0, 2) if cagr is not None else None),
        "max_drawdown_pct": round(mdd * 100.0, 2),
        "sharpe": (round(sharpe, 3) if sharpe is not None else None),
        "sessions": sessions,
        "risk_pct": float(risk_pct),
        "avg_exposure_pct": (round(sum(exps) / len(exps), 2) if exps else 0.0),
        "max_exposure_pct": (round(max(exps), 2) if exps else 0.0),
        "sector_exposure": sector_exposure(closed, curve, open_positions,
                                          equity=final),
        "equity_curve": list(curve or ()),
    }
if __name__ == "__main__":                       # offline, zero network
    import os as _os

    def _frame(rows, start="2024-01-01"):
        """[(open, high, low, close)] -> OHLCV frame (business days)."""
        idx = pd.date_range(start, periods=len(rows), freq="B")
        return pd.DataFrame(
            {"open": [r[0] for r in rows], "high": [r[1] for r in rows],
             "low": [r[2] for r in rows], "close": [r[3] for r in rows],
             "volume": [2_000_000.0] * len(rows)}, index=idx)

    def _ramp(n, px, drift, band=0.03, start="2024-01-01"):
        idx = pd.date_range(start, periods=n, freq="B")
        cl = [px + i * drift for i in range(n)]
        return pd.DataFrame(
            {"open": cl, "high": [c * (1 + band) for c in cl],
             "low": [c * (1 - band) for c in cl], "close": cl,
             "volume": [2_000_000.0] * n}, index=idx)

    def _ev(o, h, l, c, ticker="AAA"):
        return MarketEvent(ticker, pd.Timestamp("2024-06-04"), o, h, l, c, 1e6)

    # --- Policy: env-driven, defaults are the live contract -----------------
    _p = Policy.from_env()
    # The live contract as of Phase 27: three armed sessions, an ATR trail, a
    # break-even floor and the venue's own per-share cost model.
    assert (_p.stop_atr, _p.target_r, _p.trigger_sessions) == (1.5, 2.5, 3), _p
    assert (_p.trail_atr, _p.trail_activate_r) == (2.0, 1.0), _p
    assert _p.breakeven_at_r == 1.0 and _p.cost_model == "ibkr-tiered", _p
    assert _p.max_hold == 60 and _p.watchlist_cap == 15, _p
    # ... and every one of them is still one env var away from the old rule
    _os.environ["BACKTEST_TRIGGER_SESSIONS"] = "1"
    assert Policy.from_env().trigger_sessions == 1, "27.2 is a default, not a lock"
    del _os.environ["BACKTEST_TRIGGER_SESSIONS"]
    _os.environ["BACKTEST_COST_MODEL"] = "flat"
    assert Policy.from_env().cost_model == "flat", "27.1's model is selectable"
    del _os.environ["BACKTEST_COST_MODEL"]
    _os.environ["BACKTEST_BREAKEVEN_AT_R"] = "0"
    assert Policy.from_env().breakeven_at_r == 0.0, "27.4 can be switched off"
    del _os.environ["BACKTEST_BREAKEVEN_AT_R"]
    _os.environ["BACKTEST_STOP_ATR"] = "2.0"
    assert Policy.from_env().stop_atr == 2.0, "env overlay must win"
    del _os.environ["BACKTEST_STOP_ATR"]
    assert Policy.from_env().stop_atr == 1.5, "env must not stick"

    # --- scanner_row_from_bars: the live column shape, off bars --------------
    _bars = _ramp(300, 100.0, 0.30)
    row = scanner_row_from_bars(_bars, "AAA", 5e9)
    assert set(row) >= {"ticker", "close", "market_cap", "avg_vol_50d", "sma50",
                        "sma150", "sma200", "adx", "plus_di", "minus_di",
                        "high_52w", "low_52w", "earnings_date"}, row
    assert row["close"] == float(_bars["close"].iloc[-1])
    assert row["close"] > row["sma50"] > row["sma150"] > row["sma200"], row
    assert row["adx"] is not None and row["plus_di"] > row["minus_di"], row
    assert row["high_52w"] == float(_bars["high"].iloc[-252:].max()), row
    assert row["low_52w"] == float(_bars["low"].iloc[-252:].min()), row
    assert row["avg_vol_50d"] == 2_000_000.0 and row["earnings_date"] is None
    _short = _ramp(30, 100.0, 0.30)
    _rs = scanner_row_from_bars(_short, "BBB", 5e9)
    assert _rs["sma50"] is None and _rs["sma200"] is None, _rs
    # a missing market cap must SKIP that one gate, never fail-close on it
    assert scanner_row_from_bars(_bars, "AAA", None)["market_cap"] == \
        MCAP_OFF_SENTINEL
    assert scanner_row_from_bars(_bars, "AAA", 1e9, "none")["market_cap"] == \
        MCAP_OFF_SENTINEL
    _sc = scanner_row_from_bars(_bars, "AAA", 1e10, "scaled",
                                close_today=200.0)["market_cap"]
    assert abs(_sc - 1e10 * (float(_bars["close"].iloc[-1]) / 200.0)) < 1.0, _sc

    # --- pocket_baseline: the real detector, 0 down-volume -> None -----------
    # 60 bars is pocket_pivot's own minimum; the down days sit inside the
    # 10-bar window the baseline is taken over (a down day OUTSIDE it would
    # also give 0 and prove nothing).
    assert pocket_baseline(_bars) is None, "monotone ramp has no down day"
    _dn = _frame([(100, 101, 99, 100)] * 50 + [(100, 101, 98, 99)] * 2
                 + [(100, 101, 99, 100)] * 8)
    assert pocket_baseline(_dn) == 2_000_000, \
        "a down day in the window must give its volume as the baseline"
    assert pocket_baseline(_dn[:50]) is None, "too short -> no baseline"
    assert pocket_baseline(None) is None, "unusable input -> None, never raise"

    # --- coil_width_pct ------------------------------------------------------
    assert abs(coil_width_pct(100.0, 95.0) - 5.0) < 1e-9
    assert coil_width_pct(None, 95.0) == 0.0 and coil_width_pct(0.0, 0.0) == 0.0

    # --- plan_order: refusals + exact arithmetic -----------------------------
    sig = SignalEvent(ticker="AAA", signal_date=pd.Timestamp("2024-06-03"),
                      level=110.0, atr14=2.0, mansfield_rs=42.0, adr_pct=5.0,
                      squeeze_low=104.0, coil_pct=coil_width_pct(110.0, 104.0))
    prop, why = plan_order(sig, _p)
    assert why == "ok", why
    assert prop.stop == round(110.0 - 1.5 * 2.0, 2) == 107.0, prop
    assert prop.risk_per_share == 3.0, prop
    assert prop.target == round(110.0 + 2.5 * 3.0, 2) == 117.5, prop
    assert (prop.ticker, prop.sector) == ("AAA", None), prop
    assert plan_order(replace(sig, atr14=0.0), _p) == \
        (None, "unusable ATR14 (refused to size)")
    assert plan_order(replace(sig, atr14=100.0), _p)[0] is None, "bad stop"
    assert plan_order(sig, Policy(max_coil_pct=3.0))[0] is None, "coil cap"
    assert plan_order(sig, Policy(max_coil_pct=10.0))[0] is not None, "in cap"
    assert plan_order(replace(sig, level=0.0), _p)[0] is None, "no level"

    # --- trigger_price: a gap never chases, a high fills AT the level --------
    assert trigger_price(prop, _ev(109.0, 109.5, 108.0, 109.0)) == \
        (None, "no-breakout")
    assert trigger_price(prop, _ev(109.0, 110.5, 108.0, 110.2)) == \
        (110.0, "trigger")
    assert trigger_price(prop, _ev(110.8, 112.0, 110.0, 111.0)) == \
        (None, "gap-open")
    assert trigger_price(prop, _ev(110.0, 113.0, 109.0, 112.0)) == \
        (110.0, "trigger"), "touching the level still fills"

    # --- exit_decision: stop / target / ambiguity / trail / time ------------
    pos = Position(proposal=prop, entry_date=pd.Timestamp("2024-06-04"),
                   entry_fill=110.0, shares=100, stop=107.0,
                   stop_initial=107.0, risk_per_share=3.0, high_water=112.0)
    assert exit_decision(pos, _ev(110.5, 111.0, 108.5, 110.0), _p) == \
        (None, "hold")
    pos.bars_held = 1
    assert exit_decision(pos, _ev(110.0, 111.0, 106.0, 106.5), _p) == \
        (107.0, "stop")
    assert exit_decision(pos, _ev(110.0, 118.0, 109.9, 117.0), _p) == \
        (117.5, "target")
    # ambiguous bar -> STOP, and the reason says so out loud
    _amb = exit_decision(pos, _ev(110.0, 118.0, 106.0, 112.0), _p)
    assert _amb == (107.0, "stop (ambiguous bar — stop assumed)"), _amb
    # trailing stop: armed only past trail_activate_r, from the PRIOR high
    _tp = Policy(trail_atr=2.0, trail_activate_r=1.0)
    pos.high_water = 114.0            # +4/3R open -> trail armed
    _tr = exit_decision(pos, _ev(111.0, 111.5, 108.0, 110.0), _tp)
    assert _tr == (round(114.0 - 2.0 * 2.0, 2), "trailing stop"), _tr
    assert _tr[0] > pos.stop_initial, "the trail ratchets UP, never down"
    pos.high_water = 111.5            # +0.5R open -> trail not armed yet
    assert exit_decision(pos, _ev(111.0, 111.5, 108.0, 110.0), _tp) == \
        (None, "hold"), "the trail must not arm under trail_activate_r"
    # ... and an ambiguous bar while the trail is armed still says which edge
    pos.high_water = 114.0
    assert exit_decision(pos, _ev(111.0, 118.0, 108.0, 112.0), _tp) == \
        (110.0, "trailing stop (ambiguous bar — trail assumed)"), "ambiguous"
    # break-even floor (Task 27.4): once the trade is >= breakeven_at_r in
    # profit the stop leaves its initial level and parks at the FILL price -
    # but only when the trail is not already tighter.
    _be = Policy(trail_atr=0.0, breakeven_at_r=1.0)
    pos.high_water = 113.0            # exactly +1.0R of open profit
    _br = exit_decision(pos, _ev(111.0, 112.0, 108.0, 109.0), _be)
    assert _br == (110.0, "break-even stop"), _br
    assert _br[0] == pos.entry_fill > pos.stop_initial, "floor above the stop"
    pos.high_water = 112.9            # under +1R -> the original stop still rules
    assert exit_decision(pos, _ev(111.0, 112.0, 106.0, 106.5), _be) == \
        (107.0, "stop"), "the floor must not arm early"
    pos.high_water = 114.0            # floor armed -> the ambiguous bar is real
    assert exit_decision(pos, _ev(111.0, 118.0, 108.0, 112.0), _be) == \
        (110.0, "break-even stop (ambiguous bar — stop assumed)"), "ambiguous"
    _off = Policy(trail_atr=0.0, breakeven_at_r=0.0)   # 0 = the old behaviour
    pos.high_water = 114.0
    assert exit_decision(pos, _ev(111.0, 112.0, 106.0, 106.5), _off) == \
        (107.0, "stop"), "breakeven_at_r=0 restores the initial stop"
    # the trail wins a tie with the floor (it is the tighter, data-driven rule)
    _tie = Policy(trail_atr=2.0, trail_activate_r=1.0, breakeven_at_r=1.0)
    pos.high_water = 114.0            # floor 110.00, trail 114 - 4 = 110.00
    assert exit_decision(pos, _ev(111.0, 112.0, 109.0, 110.0), _tie) == \
        (110.0, "trailing stop"), "a tie belongs to the trail"
    pos.high_water = 112.0
    pos.bars_held = _p.max_hold
    assert exit_decision(pos, _ev(110.0, 111.0, 109.5, 110.5), _p) == \
        (110.5, f"time exit ({_p.max_hold} sessions)"), "time exit at close"
    assert exit_decision(pos, _ev(110.0, 111.0, 109.5, 110.5),
                         Policy(max_hold=0)) == (None, "hold"), "0 = hold"

    # --- cross_sectional_rank: live rows (dicts) and events (frozen) --------
    _rows = [{"ticker": t, "mansfield_rs": rs} for t, rs in
             (("A", 10.0), ("B", 30.0), ("C", 20.0))]
    kept, out = cross_sectional_rank(_rows, 2)
    assert [r["ticker"] for r in kept] == ["B", "C"] and len(out) == 1, kept
    assert [r["rank"] for r in kept] == [1, 2], kept
    assert out[0]["ticker"] == "A", out
    assert cross_sectional_rank(_rows, 0) == (_rows, [])       # cap off
    assert cross_sectional_rank([], 5) == ([], []), "empty is empty"
    _sigs = [replace(sig, ticker=t, mansfield_rs=rs) for t, rs in
             (("A", 5.0), ("B", 9.0))]
    _kept_ev, _out_ev = cross_sectional_rank(_sigs, 1)
    assert [_s.ticker for _s in _kept_ev] == ["B"], _kept_ev
    assert _kept_ev[0].rank == 1 and _out_ev[0].rank == 2, (_kept_ev, _out_ev)
    assert _sigs[0].rank is None, "frozen events are rebuilt, never mutated"
    # two sessions are ranked INDEPENDENTLY (the live rule is per day)
    _two = [replace(sig, ticker=t, mansfield_rs=rs, signal_date=d)
            for t, rs, d in (("A", 1.0, pd.Timestamp("2024-06-03")),
                             ("B", 9.0, pd.Timestamp("2024-06-03")),
                             ("C", 2.0, pd.Timestamp("2024-06-04")))]
    _k2, _o2 = cross_sectional_rank(_two, 1)
    assert [_s.ticker for _s in _k2] == ["B", "C"], _k2
    assert [_s.ticker for _s in _o2] == ["A"], _o2
# --- performance: CAGR / Max DD / Sharpe / PF / sector exposure ---------
    _curve = [{"date": "2024-01-02", "equity": 100_000.0, "invested": 0.0,
               "sectors": ()},
              {"date": "2024-01-03", "equity": 110_000.0, "invested": 50_000.0,
               "sectors": ("Technology",)},
              {"date": "2024-01-04", "equity": 105_000.0, "invested": 30_000.0,
               "sectors": ("Technology",)},
              {"date": "2024-01-05", "equity": 121_000.0, "invested": 0.0,
               "sectors": ()}]

    def _trade(r, pnl, sector="Technology"):
        return ClosedTrade(
            ticker="AAA", sector=sector, signal_date=_curve[0]["date"],
            entry_date=_curve[1]["date"], exit_date=_curve[2]["date"],
            entry=100.0, exit=100.0 + 3.0 * r, stop_initial=97.0, shares=100,
            pnl=pnl, r=r, exit_reason="target", bars_held=5, mfe_r=r)

    rep = performance([_trade(2.5, 750.0), _trade(-1.0, -300.0)], _curve,
                      100_000.0)
    assert rep["final_equity"] == 121_000.0 and rep["closed"] == 2, rep
    assert rep["total_return_pct"] == 21.0, rep
    assert abs(rep["max_drawdown_pct"] - (110_000 - 105_000) / 110_000 * 100) \
        < 0.01, rep
    assert abs(rep["cagr_pct"] - ((1.21 ** (252.0 / 3) - 1) * 100)) < 0.05, rep
    _dr = [0.10, 105 / 110 - 1, 121 / 105 - 1]        # independent recompute
    _mu = sum(_dr) / 3
    _sd = math.sqrt(sum((x - _mu) ** 2 for x in _dr) / 2)
    assert abs(rep["sharpe"] - _mu / _sd * math.sqrt(252)) < 0.01, rep["sharpe"]
    assert rep["profit_factor"] == 2.5 and rep["win_rate"] == 0.5, rep
    assert rep["gross_profit"] == 750.0 and rep["gross_loss"] == 300.0, rep
    assert rep["total_r"] == 1.5 and rep["sessions"] == 3, rep
    # exposure is measured per SESSION against that session's equity:
    # 50,000 / 110,000 = 45.45% peak, 30,000 / 105,000 = 28.57% next
    assert rep["max_exposure_pct"] == 45.45, rep
    assert rep["avg_exposure_pct"] == round((0 + 45.45 + 28.57 + 0) / 4, 2), \
        rep["avg_exposure_pct"]
    _sec = rep["sector_exposure"]["Technology"]
    assert _sec["trades"] == 2 and _sec["sessions_held"] == 2, _sec
    assert abs(_sec["pct_sessions"] - 50.0) < 0.01 and _sec["wins"] == 1, _sec
    # nothing open in Technology -> its open risk is a real, known zero
    assert _sec["open_risk_pct_equity"] == 0.0, _sec
    # no losses -> PF is unknown (None), and says so instead of printing a lie
    _clean = performance([_trade(2.5, 750.0)], _curve, 100_000.0)
    assert _clean["profit_factor"] is None and \
        _clean["profit_factor_no_losses"] is True, _clean
    # nothing to measure -> None, never a made-up number
    _empty = performance([], [], 100_000.0)
    assert (_empty["sharpe"], _empty["win_rate"], _empty["cagr_pct"]) == \
        (None, None, None), _empty
    assert _empty["max_drawdown_pct"] == 0.0, _empty
    # a flat curve -> zero variance is NOT a Sharpe of infinity
    _flat = [{"date": "d1", "equity": 100_000.0, "invested": 0.0},
             {"date": "d2", "equity": 100_000.0, "invested": 0.0}]
    assert performance([], _flat, 100_000.0)["sharpe"] is None, "0 variance"
    # unclassified bucket + open risk concentration (Task 22.8)
    _open = Position(proposal=replace(prop, signal=replace(sig, ticker="ZZZ")),
                     entry_date="2024-01-05", entry_fill=110.0, shares=50,
                     stop=107.0, stop_initial=107.0, risk_per_share=3.0,
                     high_water=110.0)
    assert _open.sector == UNCLASSIFIED and _open.risk_dollars == 150.0, _open
    _exp = sector_exposure([], _curve, [_open], equity=121_000.0)
    assert _exp[UNCLASSIFIED]["open_positions"] == 1, _exp
    assert _exp[UNCLASSIFIED]["open_risk_dollars"] == 150.0, _exp
    assert abs(_exp[UNCLASSIFIED]["open_risk_pct_equity"]
               - 150 / 121_000 * 100) < 0.01, _exp
    assert _exp[UNCLASSIFIED]["pct_sessions"] == 0.0, _exp
    print("strategy_core.py self-test: ALL CHECKS PASSED")