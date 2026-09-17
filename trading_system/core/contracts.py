"""
Domain contracts - the shared trade vocabulary (Phase 32 modular move).

MOVED VERBATIM from strategy_core.py (a new single home; no dataclass, field,
default or metric touched):

    Policy / MarketEvent / EntrySpec / SignalEvent / OrderProposal /
    Fill / Position / ClosedTrade / Rejection
    _ema / _atr14_list / _sma_list        (the shared indicator primitives)
    sector_exposure / performance

Import rules (strategy_core's Phase 24 contract, unchanged):
    this module  MAY import   pandas, stdlib, trading_system.config.settings
    this module  MUST NOT import  execution, backtest_harness, trade_store,
                  notifier, history_service, scanner_query, mcp, requests

Self-checks for every one of these moved pieces still run through the root
file's own suite:  venv python strategy_core.py  (which imports THIS module).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

import pandas as pd

from trading_system.config.settings import env as _env

SMA_STACK_WINDOW = 200          # live stack + slope series (service_a owns span)
LOOKBACK_252 = 252              # 52-week window
UNCLASSIFIED = "unclassified"   # sector bucket when the feed carries none
# "market cap gate disabled" sentinel: FINITE, so stage1_filter._num() keeps it
# (inf/NaN would fail closed and reject every bar). Same value backtest.py used.
MCAP_OFF_SENTINEL = 1e30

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
# The shared indicator primitives (moved verbatim from strategy_core.py:
# the EMA/ATR/SMA rolling lists the entry-family signals consume - one home,
# no strategy re-derives them)
# ---------------------------------------------------------------------------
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


# ---------------------------------------------------------------------------
# TODO (spec'd, not implemented yet - make room only; do NOT fill in)
# ---------------------------------------------------------------------------
# The spec wants the macro regime as first-class DATA (breadth % above the
# 50-SMA, the Zweig Breadth Thrust, top divergences) instead of the
# (bool, reason) tuple stage1_filter.spy_regime_ok returns today. That tuple
# is the live contract across service_a / backtest_harness / the dashboard,
# so a Regime enum/dataclass must be introduced by its own roadmap task (with
# the breadth inputs that do not exist yet - see
# trading_system/filters/macro_regime.py's TODO stubs), never by this move.
