"""
Execution contracts — the port between the strategy core and a venue.
=====================================================================
`strategy_core` decides; something has to fill. This module is that seam, and
it is the ONLY place in the system where "where did the bars come from" and
"where did the fill come from" differ between live and replay:

    ExecutionHandler (Protocol)   the port: submit / on_bar / mark / book
    SimulatedBroker               historical fills, slippage, costs, cash,
                                  position sizing, sector caps, equity curve
    LiveBroker                    the production path that already exists:
                                  trade_store's PENDING -> APPROVED ->
                                  EXECUTED ledger + the Telegram approval
                                  prompt, with record_exit on the way out

Both implementations call the SAME rule functions (strategy_core.trigger_price
/ exit_decision) and return the SAME book shape, so a strategy change lands in
one place and both paths move together. Neither one contains a rule.

What is deliberately NOT here
-----------------------------
No broker SDK. This repo has no Alpaca/IBKR dependency and adding one was not
requested, so LiveBroker drives the ledger + approval flow that production
already uses and takes a ``place`` callable as the seam for a real venue
adapter later. A live "fill" is therefore an operator-approved paper fill —
exactly what the codebase did before this refactor, now reachable through the
same interface as the backtest.

Self-check (offline, zero network, temp DB only):  venv python contracts.py
"""

# ---------------------------------------------------------------------------
# Phase 32 modular move: this module was ./contracts.py and moved here
# VERBATIM (no port, broker, cost schedule or report line touched). The root
# contracts.py is now a re-export shim, so historical importers (dashboard,
# the sweep scripts) keep working and  venv python contracts.py  still runs
# the self-check below (via runpy).
# ---------------------------------------------------------------------------
from __future__ import annotations

import json
import os
from datetime import date as _date
from datetime import datetime, timedelta, timezone
from typing import Mapping, Protocol, runtime_checkable

from strategy_core import (UNCLASSIFIED, ClosedTrade, Fill, MarketEvent,
                           OrderProposal, Policy, Position, Rejection,
                           SignalEvent, exit_decision, performance,
                           trigger_price)


@runtime_checkable
class ExecutionHandler(Protocol):
    """What the strategy needs from a venue — and all it is allowed to assume.

    submit()  arm/place an order. It returns a Fill only when the venue filled
              immediately; on daily data the trigger needs the NEXT session, so
              both implementations normally return None here and report the
              fill from on_bar(). A rejected proposal is recorded in book()
              ["rejections"], never raised — one bad name must not stop a scan.
    on_bar()  one market event for ONE ticker. Returns the fill(s) it produced:
              zero, one entry, or an entry plus the same-bar exit.
    mark()    value the book at the given prices -> equity.
    book()    the uniform portfolio view (capital / closed / open / curve /
              rejections) that strategy_core.performance() consumes, so the
              live and replay reports come from the same math.
    """

    def submit(self, proposal: OrderProposal,
               event: MarketEvent) -> Fill | None: ...

    def on_bar(self, event: MarketEvent) -> tuple[Fill, ...]: ...

    def mark(self, when, prices: Mapping[str, float]) -> float: ...

    def book(self) -> dict: ...


def _iso_date(when) -> str:
    """Curve/ledger dates as YYYY-MM-DD (JSON-safe, sortable, comparable)."""
    if when is None:
        return ""
    if isinstance(when, str):
        return when[:10]
    if isinstance(when, _date) and not isinstance(when, datetime):
        return when.isoformat()
    try:
        return when.strftime("%Y-%m-%d")
    except (AttributeError, ValueError):
        return str(when)[:10]


def session_date(now=None) -> str:
    """The US session date (ET) for a timestamp — the ledger's dedup key half.

    trade_store.create_pending requires trade_date to BE the ET session date;
    deriving it inside the store would silently change the dedup rule, so the
    venue adapter derives it here (a 15:00 IDT run is the SAME ET date).
    """
    ref = now or datetime.now(timezone.utc)
    if getattr(ref, "tzinfo", None) is None:
        ref = ref.replace(tzinfo=timezone.utc)
    try:
        from zoneinfo import ZoneInfo

        ref = ref.astimezone(ZoneInfo("America/New_York"))
    except Exception:                    # no tzdata -> fixed EDT offset
        ref = ref.astimezone(timezone(timedelta(hours=-4)))
    return ref.strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# Costs: the venue's schedule, not a flat percentage of notional
# ---------------------------------------------------------------------------
class IBKRTieredCostModel:
    """Interactive Brokers **Pro, Tiered** US equities commission — Task 27.1.

    A flat ``commission_pct`` of notional mis-prices both ends of a US equity
    swing book: it over-charges a small order (0.05% of a $3,000 fill = $1.50
    where the venue bills the $0.35 floor) and it bears no relation to the
    per-share schedule the venue actually publishes. This class IS that
    schedule, in dollars — the unit ``Fill.commission`` already carries.

    Parameters (IBKR Pro / Tiered / US stocks)::

        base_per_share          0.0035   broker commission
        pass_through_per_share  0.0025   exchange + clearing + regulatory est.
        total_per_share         0.0060   billed per share, per order
        min_order_fee           0.35     per ORDER floor
        max_order_pct           0.01     1% of trade value ceiling

    The fee for one fill is exactly::

        raw    = shares * 0.0060
        capped = min(raw, shares * price * 0.01)
        fee    = max(0.35, capped)

    ``reg_fees=True`` additionally bills the SELL-side regulatory pass-throughs
    itemised: SEC Section 31 (~0.0000206 x value, sells) and FINRA TAF
    (0.000195/share, sells, capped at 11.90/order). They are deliberately OFF by
    default, because the 0.0025 pass-through above is itself an estimate of
    exchange/clearing/regulatory cost and charging both would count the same
    money twice. The switch exists so the folded and the itemised variant can be
    compared rather than assumed.

    Returns unrounded dollars, like every other cost in this module: rounding is
    a reporting decision, and a self-check must be able to assert the formula.
    """

    def __init__(self, base_per_share: float = 0.0035,
                 pass_through_per_share: float = 0.0025,
                 min_order_fee: float = 0.35, max_order_pct: float = 0.01,
                 reg_fees: bool = False, sec_rate: float = 0.0000206,
                 taf_per_share: float = 0.000195, taf_cap: float = 11.90):
        self.base_per_share = float(base_per_share)
        self.pass_through_per_share = float(pass_through_per_share)
        self.min_order_fee = float(min_order_fee)
        self.max_order_pct = float(max_order_pct)
        self.reg_fees = bool(reg_fees)
        self.sec_rate = float(sec_rate)
        self.taf_per_share = float(taf_per_share)
        self.taf_cap = float(taf_cap)

    @property
    def total_per_share(self) -> float:
        return self.base_per_share + self.pass_through_per_share

    @property
    def charges_anything(self) -> bool:
        """True: a cost-bearing venue. The broker keys its nominal-R shortcut
        off THIS, so the shortcut can never fire on a model that bills."""
        return self.total_per_share > 0 or self.min_order_fee > 0

    def regulatory(self, shares: int, price: float, side: str) -> float:
        """SELL-side SEC + FINRA TAF, itemised (0.0 on a buy, 0.0 when off)."""
        if not self.reg_fees or str(side).lower() != "sell":
            return 0.0
        n, px = abs(int(shares)), abs(float(price))
        taf = min(n * self.taf_per_share, self.taf_cap)
        return n * px * self.sec_rate + taf

    def commission(self, shares: int, price: float, side: str = "buy") -> float:
        """Dollars for ONE fill of ``shares`` at ``price``."""
        n, px = abs(int(shares)), abs(float(price))
        if not n or not px:
            return 0.0
        raw = n * self.total_per_share
        capped = min(raw, n * px * self.max_order_pct)
        return max(self.min_order_fee, capped) + self.regulatory(n, px, side)

    def describe(self) -> dict:
        """The report's cost block: what was charged, and by which rule."""
        return {"model": "ibkr-tiered-pro", "per_share": self.total_per_share,
                "base_per_share": self.base_per_share,
                "pass_through_per_share": self.pass_through_per_share,
                "min_order_fee": self.min_order_fee,
                "max_order_pct": self.max_order_pct, "reg_fees": self.reg_fees}


class FlatPctCostModel:
    """The original ``policy.commission_pct`` of notional (Task 27.1c).

    Kept because it is the honest cost basis of every number produced before
    Phase 27, and because a zero-rate flat model is how the rule self-checks
    isolate strategy behaviour from costs.
    """

    def __init__(self, pct: float = 0.0):
        self.pct = float(pct or 0.0)

    @property
    def charges_anything(self) -> bool:
        return self.pct > 0

    def commission(self, shares: int, price: float, side: str = "buy") -> float:
        return self.pct * abs(float(price)) * abs(int(shares))

    def describe(self) -> dict:
        return {"model": "flat-pct", "commission_pct": self.pct}


def cost_model_for(policy):
    """``policy.cost_model`` -> the venue schedule.

    An unknown value falls back to the flat model (the documented pre-Phase-27
    basis) instead of inventing a fee, and an explicit ``cost_model=`` argument
    on the broker still wins — that is the seam tests and a future real adapter
    use.
    """
    name = str(getattr(policy, "cost_model", "") or "").strip().lower()
    if name in ("", "flat", "flat-pct", "pct"):
        return FlatPctCostModel(getattr(policy, "commission_pct", 0.0))
    return IBKRTieredCostModel()


class SimulatedBroker:
    """A venue made of arithmetic: costs, slippage, cash, caps, marks.

    Fills follow the live order lifecycle, not a hindsight shortcut: an order
    armed on a signal only fills when a LATER session trades through the level
    (a gap above the level cancels it — the live trigger never chases) and the
    entry can stop out on its own bar, exactly as the intraday path can.

    Sizing is the Task 22.3 contract: ``risk_pct`` of CURRENT equity divided by
    the stop distance, rounded DOWN to whole shares (no fractional fills), then
    clipped by available cash. A trade too small to be taken is refused with a
    stated reason rather than silently rounded up into a bigger bet.
    """

    def __init__(self, policy: Policy | None = None, cost_model=None):
        self.policy = policy or Policy.from_env()
        # Task 27.1: the venue's own schedule (per-share tiered) unless the
        # caller injects one — a check that only cares about the RULES passes a
        # zero-rate FlatPctCostModel, so strategy behaviour stays isolated from
        # cost behaviour instead of being entangled with it.
        self.cost_model = (cost_model if cost_model is not None
                           else cost_model_for(self.policy))
        self.cash = float(self.policy.capital)
        self.equity = float(self.policy.capital)
        self.positions: dict[str, Position] = {}
        self.pending: dict[str, dict] = {}
        self.closed: list[ClosedTrade] = []
        self.rejections: list[Rejection] = []
        self.displaced: list = []          # watchlist-cap audit (set by caller)
        self.curve: list[dict] = []
        self._last: dict[str, float] = {}   # last seen close, per ticker

    # --- the port ---------------------------------------------------------
    def submit(self, proposal: OrderProposal,
               event: MarketEvent) -> Fill | None:
        """Arm the breakout order. Never fills here — that is on_bar's job."""
        t = proposal.ticker
        if t in self.positions:
            self._reject(t, event.date, "position", "position already open "
                         "(no pyramiding)", "one position per ticker")
            return None
        if t in self.pending:
            return None                     # already armed; not an error
        if (self.policy.max_positions
                and len(self.positions) >= self.policy.max_positions):
            self._reject(t, event.date, "exposure", "max concurrent positions",
                         f"{len(self.positions)} open "
                         f"(cap {self.policy.max_positions})")
            return None
        sector = proposal.sector or UNCLASSIFIED
        cap = self.policy.sector_max_positions
        if cap and sum(1 for p in self.positions.values()
                       if p.sector == sector) >= cap:
            self._reject(t, event.date, "sector", f"sector cap ({sector})",
                         f"{cap} position(s) already in {sector} (Task 22.8)")
            return None
        self.pending[t] = {"proposal": proposal,
                           "left": self.policy.trigger_sessions}
        return None

    def on_bar(self, event: MarketEvent) -> tuple[Fill, ...]:
        """Exit management first, then the armed trigger — one bar, one ticker."""
        self._last[event.ticker] = event.close
        fills: list[Fill] = []
        pos = self.positions.get(event.ticker)
        if pos is None:
            pos = self._maybe_enter(event)
            if pos is not None:
                fills.append(Fill(pos.ticker, event.date, "buy",
                                  pos.entry_fill, pos.shares,
                                  pos.commission_paid, "breakout trigger",
                                  pos.sector))
        if pos is not None:                 # the entry bar can also exit
            out = self._maybe_exit(pos, event)
            if out is not None:
                fills.append(out)
        return tuple(fills)

    def mark(self, when, prices: Mapping[str, float]) -> float:
        """Value the book: cash + every open position at its mark.

        A ticker missing from ``prices`` falls back to its last seen close
        (never to zero, which would fake a catastrophic drawdown).
        """
        invested, sectors, equity = 0.0, set(), self.cash
        for t, pos in self.positions.items():
            px = prices.get(t) or self._last.get(t) or pos.entry_fill
            invested += px * pos.shares
            sectors.add(pos.sector)
            equity += px * pos.shares
        self.equity = equity
        self.curve.append({"date": _iso_date(when), "equity": round(equity, 2),
                           "invested": round(invested, 2),
                           "positions": len(self.positions),
                           "sectors": tuple(sorted(sectors))})
        return equity

    def book(self) -> dict:
        return {"capital": self.policy.capital, "risk_pct": self.policy.risk_pct,
                "cash": round(self.cash, 2), "equity": round(self.equity, 2),
                "closed": self.closed, "open": list(self.positions.values()),
                "curve": self.curve, "pending": sorted(self.pending),
                "rejections": self.rejections, "displaced": self.displaced}

    # --- fill mechanics (private: the rules themselves live in the core) ---
    def _reject(self, ticker: str, when, stage: str, reason: str,
                detail: str = "") -> None:
        self.rejections.append(Rejection(ticker, when, stage, reason, detail))

    def _maybe_enter(self, event: MarketEvent) -> Position | None:
        """One armed session: fill, burn a session, or cancel on a gap."""
        t = event.ticker
        order = self.pending.get(t)
        if order is None:
            return None
        prop: OrderProposal = order["proposal"]
        price, why = trigger_price(prop, event)
        if why == "gap-open":
            del self.pending[t]                    # the live trigger never chases
            self._reject(t, event.date, "trigger", "gap open above the level",
                         f"opened above {prop.entry:.2f} — skipped, not chased")
            return None
        if price is None:
            order["left"] -= 1
            if order["left"] <= 0:
                del self.pending[t]
                self._reject(t, event.date, "trigger", "no breakout (expired)",
                             f"high never traded through {prop.entry:.2f} in "
                             f"{self.policy.trigger_sessions} session(s)")
            return None
        del self.pending[t]
        p = self.policy
        entry = price * (1 + p.slippage_pct) if p.slippage_pct else price
        risk_ps = entry - prop.stop
        if risk_ps <= 0:
            self._reject(t, event.date, "risk", "unusable stop after slippage",
                         f"entry {entry:.2f} vs stop {prop.stop:.2f}")
            return None
        shares = int((self.equity * p.risk_pct) // risk_ps)   # whole shares
        if shares < 1:
            self._reject(t, event.date, "risk", "risk budget too small",
                         f"{p.risk_pct:.2%} of {self.equity:,.0f} buys no share "
                         f"at risk {risk_ps:.2f}/share")
            return None
        affordable = int(self.cash // entry)
        if affordable < 1:
            self._reject(t, event.date, "cash", "insufficient cash",
                         f"cash {self.cash:,.2f} < one share at {entry:.2f}")
            return None
        shares = min(shares, affordable)         # cash is a hard cap, risk is not
        commission = self.cost_model.commission(shares, entry, "buy")
        self.cash -= entry * shares + commission
        pos = Position(proposal=prop, entry_date=event.date, entry_fill=entry,
                       shares=shares, stop=prop.stop, stop_initial=prop.stop,
                       risk_per_share=risk_ps, high_water=event.high,
                       commission_paid=commission)
        self.positions[t] = pos
        return pos

    def _maybe_exit(self, pos: Position, event: MarketEvent) -> Fill | None:
        """Stop / target / trail / time for one bar; a hold just ratchets."""
        price, why = exit_decision(pos, event, self.policy)
        if price is None:
            pos.high_water = max(pos.high_water, event.high)
            pos.bars_held += 1
            return None
        p = self.policy
        exit_fill = price * (1 - p.slippage_pct) if p.slippage_pct else price
        exit_commission = self.cost_model.commission(pos.shares, exit_fill,
                                                     "sell")
        gross = (exit_fill - pos.entry_fill) * pos.shares
        pnl = gross - pos.commission_paid - exit_commission
        risk_dollars = pos.risk_per_share * pos.shares
        r = gross / risk_dollars if risk_dollars else 0.0
        if not self.cost_model.charges_anything and not p.slippage_pct \
                and why == "target":
            # zero-cost runs report the NOMINAL multiple: rounding the target
            # price to 2dp would otherwise leak a 2.4999 into the statistics.
            r = pos.proposal.r_target
        self.cash += exit_fill * pos.shares - exit_commission
        del self.positions[pos.ticker]
        self.closed.append(ClosedTrade(
            ticker=pos.ticker, sector=pos.sector,
            signal_date=pos.proposal.signal_date, entry_date=pos.entry_date,
            exit_date=event.date, entry=pos.entry_fill, exit=exit_fill,
            stop_initial=pos.stop_initial, shares=pos.shares,
            pnl=round(pnl, 2), r=round(r, 4), exit_reason=why,
            bars_held=pos.bars_held,
            mfe_r=(round((max(pos.high_water, event.high) - pos.entry_fill)
                         / pos.risk_per_share, 3) if pos.risk_per_share else 0.0),
            rank=pos.proposal.signal.rank))
        return Fill(pos.ticker, event.date, "sell", exit_fill, pos.shares,
                    exit_commission, why, pos.sector)


class LiveBroker:
    """The production ExecutionHandler: same rules, real side effects.

    It drives the live path this repo already has — trade_store's
    PENDING -> APPROVED -> EXECUTED ledger plus the Telegram approval prompt —
    and records exits back into the same ledger. Nothing about the trade rules
    is re-implemented here: an armed proposal simply BECOMES a PENDING row, and
    on_bar() asks strategy_core.exit_decision() about the open row.

    ``place`` is the seam for a real broker adapter (Alpaca/IBKR) whenever one
    is added: call it with the APPROVED row and it returns the fill price.
    Without it a live fill is exactly what production does today — an
    operator-approved paper fill — which is why submit() returns None (a human
    still has to say yes).

    Known limits, deliberately not papered over:
      * book()["curve"] is [] — a live equity curve is the reconcile job's
        (Task 22.6); inventing marks from an unknown cash balance would be a
        number, not a measurement;
      * the ledger stores the plan, not the ATR, so a live trailing stop
        cannot be recomputed here (the stored stop is used as-is).
    """

    def __init__(self, policy: Policy | None = None, path: str | None = None,
                 notify=None, place=None, now=None):
        self.policy = policy or Policy.from_env()
        self.path = path
        self.place = place
        self._now = now
        self.rejections: list[Rejection] = []
        self.notify = notify if notify is not None else _default_notify()

    # --- the port ---------------------------------------------------------
    def submit(self, proposal: OrderProposal,
               event: MarketEvent) -> Fill | None:
        """Arm in the ledger: create the PENDING approval row + tell the user."""
        import trade_store

        day = session_date(event.date or self._now)
        try:
            row = trade_store.create_pending(
                ticker=proposal.ticker, trade_date=day,
                breakout_price=proposal.entry, stop_price=proposal.stop,
                target_price=proposal.target, shares=0,
                rvol=proposal.signal.max_down_vol_10d,
                sector=proposal.sector, path=self.path)
        except trade_store.DuplicateTrade as exc:
            self.rejections.append(Rejection(
                proposal.ticker, event.date, "venue", "duplicate live trade",
                str(exc)))
            return None
        except Exception as exc:                     # never kill a whole scan
            self.rejections.append(Rejection(
                proposal.ticker, event.date, "venue",
                f"ledger error: {type(exc).__name__}", str(exc)[:200]))
            return None
        self.notify(_approval_text(row))
        return None                                 # filled only after approval

    def on_bar(self, event: MarketEvent) -> tuple[Fill, ...]:
        """Exit management for the EXECUTED position in this ticker, if any."""
        import trade_store

        row = trade_store.open_position(event.ticker, path=self.path)
        if row is None or row.get("state") != "EXECUTED":
            return ()                    # not filled yet -> nothing to manage
        pos = _position_from_row(row)
        price, why = exit_decision(pos, event, self.policy)
        if price is None:
            return ()
        exit_fill = (price * (1 - self.policy.slippage_pct)
                     if self.policy.slippage_pct else price)
        r = ((exit_fill - pos.entry_fill) / pos.risk_per_share
             if pos.risk_per_share else 0.0)
        try:
            trade_store.record_exit(int(row["id"]), exit_fill, r,
                                    exit_time=event.date, note=why,
                                    path=self.path)
        except Exception as exc:
            self.rejections.append(Rejection(
                event.ticker, event.date, "venue",
                f"record_exit failed: {type(exc).__name__}", str(exc)[:200]))
            return ()
        self.notify(f"EXIT {event.ticker}: {why} at {exit_fill:.2f} "
                    f"({r:+.2f}R) — ledger updated")
        return (Fill(event.ticker, event.date, "sell", exit_fill, pos.shares,
                     0.0, why, pos.sector),)

    def drain_approved(self) -> tuple:
        """Approved-but-unfilled rows -> ``place`` (the real venue, if wired).

        An explicit step rather than an on_bar side effect: an approval is a
        human decision that may arrive at any moment, and a replay must never
        trigger one.
        """
        import trade_store

        if self.place is None:
            return ()
        fills = []
        for row in trade_store.active_trades(path=self.path):
            if row.get("state") != "APPROVED":
                continue
            try:
                price = float(self.place(row))
            except Exception as exc:
                self.rejections.append(Rejection(
                    row["ticker"], self._now, "venue",
                    f"place failed: {type(exc).__name__}", str(exc)[:200]))
                continue
            trade_store.mark_executed(int(row["id"]), note=f"filled {price}",
                                      path=self.path)
            fills.append(Fill(row["ticker"], self._now, "buy", price,
                              int(row["shares"]), 0.0, "approved fill",
                              row.get("sector")))
        return tuple(fills)

    def mark(self, when, prices: Mapping[str, float]) -> float:
        """Marked value of the OPEN ledger positions (NOT account equity).

        Live cash sits at the broker, so this is gross exposure at the given
        prices — the honest number this process can actually know.
        """
        import trade_store

        total = 0.0
        for row in trade_store.active_trades(path=self.path):
            px = prices.get(row["ticker"])
            if px is None or row.get("state") != "EXECUTED":
                continue
            total += float(px) * int(row["shares"])
        return round(total, 2)

    def book(self) -> dict:
        """The live ledger view; closed-trade history belongs to the reconcile."""
        import trade_store

        active = trade_store.active_trades(path=self.path)
        return {"capital": self.policy.capital,
                "risk_pct": self.policy.risk_pct,
                "cash": None,               # at the broker, not in this process
                "equity": self.mark(self._now, {}),
                "closed": [],               # Task 22.6 reconcile owns this
                "open": [_position_from_row(r) for r in active
                         if r.get("state") == "EXECUTED"],
                "curve": [],                # no live equity history recorded yet
                "pending": sorted(r["ticker"] for r in active
                                  if r.get("state") == "PENDING"),
                "rejections": self.rejections, "displaced": []}


def report_from_book(book: Mapping) -> dict:
    """Any venue's book() -> the shared metric report.

    The dashboard, the harness and (later) the live reconcile all call THIS,
    so a live report and a backtest report are produced by the same code from
    the same shape — the last place drift could hide.
    """
    return performance(book.get("closed") or (), book.get("curve") or (),
                       book.get("capital") or 0.0,
                       book.get("risk_pct") or 0.0,
                       book.get("open") or ())


def _universe_text(rep: Mapping) -> str:
    """`universe` is a plain row count in a bare book report and a dict
    (mode / requested / kept) in a harness report - print whichever arrived."""
    u = rep.get("universe")
    if isinstance(u, Mapping):
        return (f"{u.get('mode', '?')} {u.get('requested', '?')} rows -> "
                f"{u.get('kept', '?')} kept")
    return f"{u if u is not None else '?'} rows"


def benchmark_returns(rep: Mapping) -> dict:
    """{symbol: % change} over the report's window, rebased on its first close.

    A report stores RAW benchmark closes on purpose (one series serves every
    window), so rebasing is a display decision and lives with the formatter -
    the dashboard's comparison chart calls THIS, so the CLI text and the graph
    can never disagree about a number.
    """
    start = (rep.get("window") or {}).get("start")
    cut = str(start)[:10] if start else None
    out = {}
    for sym, rows in (rep.get("benchmarks") or {}).items():
        pts = [r for r in (rows or []) if r.get("close")
               and (cut is None or str(r.get("date"))[:10] >= cut)]
        if not pts:
            out[sym] = None
            continue
        base, last = float(pts[0]["close"]), float(pts[-1]["close"])
        out[sym] = (round((last / base - 1.0) * 100.0, 2) if base else None)
    return out


def format_report(rep: Mapping) -> str:
    """A book report -> the headline block a human reads (live or replay).

    One formatter for both venues on purpose: the numbers already come from one
    function (report_from_book), so the text around them must not drift either.
    An optional metric prints as "n/a" — an unknown is never rendered as a 0.
    """
    def _n(v, spec=".2f", dash="n/a"):
        return format(v, spec) if v is not None else dash

    out = [f"PERFORMANCE  {rep.get('closed', 0)} closed / {rep.get('open', 0)} "
           f"open  |  {rep.get('sessions', 0)} sessions  |  equity "
           f"{_n(rep.get('initial_equity'), ',.0f')} -> "
           f"{_n(rep.get('final_equity'), ',.0f')} "
           f"({_n(rep.get('total_return_pct'))}%)",
           f"  CAGR {_n(rep.get('cagr_pct'))}%   Max DD "
           f"{_n(rep.get('max_drawdown_pct'))}%   Sharpe "
           f"{_n(rep.get('sharpe'), '.3f')}   Profit factor "
           f"{_n(rep.get('profit_factor'), '.3f')}   win rate "
           f"{_n(rep.get('win_rate'), '.1%')}   expectancy "
           f"{_n(rep.get('expectancy_r'), '+.2f')}R   total "
           f"{_n(rep.get('total_r'), '+.2f')}R",
           f"  exposure avg {_n(rep.get('avg_exposure_pct'))}% / max "
           f"{_n(rep.get('max_exposure_pct'))}%   universe "
           f"{_universe_text(rep)} / "
           f"{len(rep.get('tickers') or ())} frames / "
           f"{len(rep.get('dropped') or ())} dropped"]
    out.append("SECTOR EXPOSURE")
    for name, s in (rep.get("sector_exposure") or {}).items():
        out.append(f"  {name:<18} trades {s['trades']:>3}  open "
                   f"{s['open_positions']:>2}  pnl {s['pnl']:>11,.0f}  "
                   f"totalR {s['total_r']:>6.2f}  sessions "
                   f"{s['pct_sessions']:>5.1f}%  open risk "
                   f"{_n(s['open_risk_pct_equity'], '.2f', '0.00')}%")
    bench = benchmark_returns(rep)
    if bench:
        bot = rep.get("total_return_pct")
        out.append("BENCHMARKS (same window, rebased to its first close)")
        out += [f"  {name:<10} {_n(pct):>8}%   bot {_n(bot)}%"
                for name, pct in sorted(bench.items(),
                                        key=lambda kv: -(kv[1] or 0.0))]
    hist = rep.get("gate_rejections")
    if isinstance(hist, Mapping) and hist:
        out.append("FUNNEL (why names did not trade; # stands for a number)")
        out += [f"  {n:>6}x  {why}" for why, n in list(hist.items())[:5]]
    never = rep.get("trade_rejections") or []
    if never:
        out.append(f"  {len(never)} gate-passed signal(s) never filled "
                   f"(see the report's trade_rejections)")
    out.append("Informational only - not financial advice.")
    return "\n".join(out)


def write_report(rep: Mapping, path: str) -> str:
    """Persist a report dict as JSON (utf-8, str-fallback). Returns the path."""
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(rep, fh, indent=2, default=str)
    return path


def _default_notify():
    """Telegram text sender (imported late: notifier reads env at import)."""
    def _send(text: str) -> None:
        try:
            import notifier

            notifier.send_text(text)
        except Exception as exc:                     # a message is not state
            print(f"[LiveBroker] notify failed ({type(exc).__name__}): {exc}",
                  flush=True)
    return _send


def _approval_text(row: Mapping) -> str:
    """The operator prompt: what, at what price, and what it risks."""
    entry = float(row["breakout_price"])
    stop = float(row["stop_price"])
    target = float(row["target_price"])
    risk_pct = (entry - stop) / entry * 100.0 if entry else 0.0
    return (f"APPROVE {row['ticker']} ({row.get('sector') or UNCLASSIFIED}): "
            f"entry {entry:.2f} / stop {stop:.2f} / target {target:.2f} "
            f"(risk {risk_pct:.2f}% per share) — {row['trade_date']}")


def _position_from_row(row: Mapping) -> Position:
    """Rebuild a Position from a ledger row (the plan is what the ledger has)."""
    entry, stop = float(row["breakout_price"]), float(row["stop_price"])
    prop = OrderProposal(
        signal=SignalEvent(ticker=str(row["ticker"]),
                           signal_date=str(row.get("trade_date") or ""),
                           level=entry, atr14=0.0, mansfield_rs=0.0,
                           sector=row.get("sector")),
        entry=entry, stop=stop, target=float(row["target_price"]),
        risk_per_share=max(entry - stop, 1e-9), r_target=0.0)
    return Position(proposal=prop, entry_date=str(row.get("created_at") or ""),
                    entry_fill=entry, shares=int(row.get("shares") or 0),
                    stop=stop, stop_initial=stop,
                    risk_per_share=max(entry - stop, 1e-9), high_water=entry)
if __name__ == "__main__":            # offline, zero network, temp DB only
    import tempfile
    from dataclasses import replace

    import pandas as pd

    from strategy_core import plan_order

    def _ev(ticker, o, h, l, c, day="2024-06-04"):
        return MarketEvent(ticker, pd.Timestamp(day), o, h, l, c, 1_000_000.0)

    sig = SignalEvent(ticker="AAA", signal_date=pd.Timestamp("2024-06-03"),
                      level=110.0, atr14=2.0, mansfield_rs=42.0, adr_pct=5.0,
                      sector="Technology")
    # cost_model="flat" at a zero rate: these checks are about the RULES, so
    # they run on a venue that charges nothing. Task 27.1's IBKR schedule is
    # asserted separately, against its own published formula.
    _pol = Policy(capital=100_000.0, risk_pct=0.01, commission_pct=0.0,
                  slippage_pct=0.0, cost_model="flat")
    prop, why = plan_order(sig, _pol)
    assert why == "ok", why

    # --- both implementations satisfy the port ------------------------------
    assert isinstance(SimulatedBroker(_pol), ExecutionHandler), "port mismatch"
    assert isinstance(LiveBroker(_pol, notify=lambda _t: None, now="x"),
                      ExecutionHandler), "port mismatch (live)"

    # --- SimulatedBroker: the full order lifecycle --------------------------
    b = SimulatedBroker(_pol)
    day1 = _ev("AAA", 108.0, 111.0, 107.5, 110.5, "2024-06-04")   # signal bar
    assert b.submit(prop, day1) is None, "submit must NOT fill on the signal bar"
    assert b.book()["pending"] == ["AAA"], b.book()["pending"]
    # ... a bar that never trades through the level burns ONE armed session -
    # and Task 27.2 arms THREE, so the order stays live past the first miss
    _slow = _ev("AAA", 109.0, 109.5, 108.0, 109.0, "2024-06-05")
    assert b.on_bar(_slow) == (), "no breakout -> no fill"
    assert b.book()["pending"] == ["AAA"], "miss 1 of 3 must not expire it"
    assert b.on_bar(replace(_slow, date=pd.Timestamp("2024-06-06"))) == ()
    assert b.book()["pending"] == ["AAA"], "miss 2 of 3 must not expire it"
    assert b.on_bar(replace(_slow, date=pd.Timestamp("2024-06-07"))) == ()
    assert b.book()["pending"] == [] and not b.positions, "miss 3 of 3 expires it"
    assert b.rejections[-1].reason == "no breakout (expired)", b.rejections[-1]
    assert "3 session(s)" in b.rejections[-1].detail, b.rejections[-1]
    # ... a gap above the level CANCELS (the live trigger never chases)
    b.submit(prop, day1)
    b.on_bar(_ev("AAA", 111.0, 113.0, 110.5, 112.0, "2024-06-05"))
    assert not b.pending and not b.positions, "a gap must cancel the order"
    assert b.rejections[-1].reason == "gap open above the level", b.rejections[-1]
    # ... and the real path: trigger on the next session, fill AT the level
    b.submit(prop, day1)
    fills = b.on_bar(_ev("AAA", 109.8, 112.0, 109.0, 111.5, "2024-06-05"))
    assert len(fills) == 1 and fills[0].side == "buy", fills
    pos = b.positions["AAA"]
    assert fills[0].price == 110.0, fills[0]              # filled AT the level
    assert pos.shares == 333, pos.shares                  # 1% of 100k / 3.00
    assert pos.risk_per_share == 3.0 and pos.stop == 107.0, pos
    assert abs(b.cash - (100_000.0 - 110.0 * 333)) < 1e-9, b.cash
    # bars_held is bumped on a hold, so at any exit it equals (exit - entry):
    # the entry bar itself is 0, the session after it is 1.
    assert pos.bars_held == 1 and pos.high_water == 112.0, pos
    # no pyramiding while the position is live
    b.submit(prop, day1)
    assert b.rejections[-1].reason.startswith("position already open"), \
        b.rejections[-1]
    assert b.mark("2024-06-05", {"AAA": 111.5}) == \
        100_000.0 - 110.0 * 333 + 111.5 * 333, "cash + mark of the open book"
    assert b.curve[-1]["positions"] == 1 and b.curve[-1]["sectors"] == \
        ("Technology",), b.curve[-1]
    # target hit -> +target_r exactly, and the book settles
    out = b.on_bar(_ev("AAA", 112.0, 118.0, 111.0, 117.0, "2024-06-06"))
    assert len(out) == 1 and out[0].reason == "target", out
    trade = b.closed[0]
    assert trade.r == _pol.target_r, trade        # nominal, not 2.4999
    assert trade.exit == 117.5 and trade.bars_held == 1, trade
    assert abs(trade.pnl - (117.5 - 110.0) * 333) < 1e-9, trade
    assert not b.positions, "the position must be closed"
    assert abs(b.cash - b.mark("2024-06-06", {})) < 1e-9, "flat book = cash"
    assert b.book()["closed"][0] is trade, b.book()

    # --- sizing limits and caps: every refusal is stated, never silent ------
    _trigger = _ev("AAA", 109.8, 112.0, 109.0, 111.5, "2024-06-05")
    _tiny = Policy(capital=100.0, risk_pct=0.001)
    tb = SimulatedBroker(_tiny)
    _p, _ = plan_order(sig, _tiny)
    tb.submit(_p, day1)
    tb.on_bar(_trigger)
    assert tb.rejections[-1].reason == "risk budget too small", tb.rejections[-1]
    # cash is a HARD cap even when the risk budget wants more shares
    _poor = Policy(capital=2_000.0, risk_pct=0.50)
    cb = SimulatedBroker(_poor)
    cb.submit(plan_order(sig, _poor)[0], day1)
    cb.on_bar(_trigger)
    assert cb.positions["AAA"].shares == int(2_000.0 // 110.0), cb.positions
    assert cb.positions["AAA"].shares < 333, "cash must bind before risk here"
    # sector cap (Task 22.8) and a global concurrent-position cap
    _capped = Policy(capital=100_000.0, risk_pct=0.01, sector_max_positions=1)
    xb = SimulatedBroker(_capped)
    xb.submit(plan_order(sig, _capped)[0], day1)
    xb.on_bar(_trigger)
    _other = replace(sig, ticker="BBB")
    xb.submit(plan_order(_other, _capped)[0], day1)
    assert xb.rejections[-1].reason.startswith("sector cap"), xb.rejections[-1]
    assert "BBB" not in xb.pending, "a sector-capped name must not be armed"
    _one = Policy(capital=100_000.0, risk_pct=0.01, max_positions=1)
    yb = SimulatedBroker(_one)
    yb.submit(plan_order(sig, _one)[0], day1)
    yb.on_bar(_trigger)
    yb.submit(plan_order(replace(sig, ticker="CCC", sector="Energy"),
                         _one)[0], day1)
    assert yb.rejections[-1].reason == "max concurrent positions", yb.rejections

    # --- costs: slippage widens the risk and cuts the R multiple ------------
    _costly = Policy(capital=100_000.0, risk_pct=0.01, commission_pct=0.001,
                     slippage_pct=0.001)
    kb = SimulatedBroker(_costly)
    kb.submit(plan_order(sig, _costly)[0], day1)
    kb.on_bar(_trigger)
    kpos = kb.positions["AAA"]
    assert abs(kpos.entry_fill - 110.0 * 1.001) < 1e-9, kpos.entry_fill
    assert kpos.risk_per_share > 3.0, "slippage must widen the risk taken"
    kb.on_bar(_ev("AAA", 112.0, 118.0, 111.0, 117.0, "2024-06-06"))
    ktrade = kb.closed[0]
    assert 0 < ktrade.r < _pol.target_r, ktrade    # costs are never free
    assert ktrade.pnl < (117.5 - 110.0) * kpos.shares, ktrade

    # --- Task 27.1: the IBKR Pro Tiered schedule, asserted at its edges -----
    ibkr = IBKRTieredCostModel()
    assert abs(ibkr.total_per_share - 0.0060) < 1e-12, ibkr.total_per_share
    assert abs(ibkr.commission(100, 50.0) - 0.60) < 1e-12, "per-share raw fee"
    assert ibkr.commission(1, 20.0) == 0.35, "the $0.35 per-order floor"
    assert abs(ibkr.commission(100_000, 0.10) - 100.0) < 1e-9, \
        "1% of the $10,000 trade value caps $600 of per-share fees"
    assert ibkr.commission(0, 50.0) == 0.0 and ibkr.commission(10, 0.0) == 0.0
    assert ibkr.charges_anything, "a cost-bearing venue says so"
    assert not FlatPctCostModel(0.0).charges_anything, "zero rate = free"
    # regulatory pass-throughs are OFF by default (the $0.0025 already covers
    # them) and itemise on SELLS only, when asked
    assert ibkr.regulatory(1_000, 50.0, "sell") == 0.0, "folded by default"
    _reg = IBKRTieredCostModel(reg_fees=True)
    _sec = 1_000 * 50.0 * 0.0000206
    assert abs(_reg.regulatory(1_000, 50.0, "sell") - (_sec + 0.195)) < 1e-12
    assert _reg.regulatory(1_000, 50.0, "buy") == 0.0, "a buy pays no SEC/TAF"
    assert abs(_reg.regulatory(100_000, 50.0, "sell")
               - (100_000 * 50.0 * 0.0000206 + 11.90)) < 1e-6, "TAF caps at 11.90"
    # ... and the broker bills through the model on BOTH sides of a round trip
    _ib = SimulatedBroker(Policy(capital=100_000.0, risk_pct=0.01,
                                 slippage_pct=0.0))
    assert isinstance(_ib.cost_model, IBKRTieredCostModel), _ib.cost_model
    _ib.submit(plan_order(sig, _ib.policy)[0], day1)
    _entry = _ib.on_bar(_trigger)[0]
    assert _entry.commission == _ib.cost_model.commission(_entry.shares,
                                                          _entry.price, "buy")
    _exit = _ib.on_bar(_ev("AAA", 112.0, 118.0, 111.0, 117.0, "2024-06-06"))[0]
    assert _exit.commission == _ib.cost_model.commission(_exit.shares,
                                                         _exit.price, "sell")
    assert _ib.closed[0].pnl < (117.5 - 110.0) * _entry.shares, \
        "the round trip pays two real fees, not one percentage"
    assert _ib.closed[0].exit_reason == "target", _ib.closed[0]
    assert _ib.cost_model.describe()["model"] == "ibkr-tiered-pro"

    # --- one metrics entry point for any venue's book -----------------------
    rep = report_from_book(b.book())
    assert rep["closed"] == 1 and rep["profit_factor"] is None, rep
    assert rep["profit_factor_no_losses"] is True, rep
    assert rep["sector_exposure"]["Technology"]["trades"] == 1, rep
    assert rep["sector_exposure"]["Technology"]["pnl"] > 0, rep
    # "sessions" is the annualization count = curve points - 1 (one interval
    # between the two marks the broker took)
    assert rep["sessions"] == len(rep["equity_curve"]) - 1 == 1, rep
    assert rep["max_drawdown_pct"] == 0.0, rep
    assert rep["max_exposure_pct"] == round(37_129.5 / 100_499.5 * 100, 2), rep
    assert rep["final_equity"] == round(b.cash, 2), (rep, b.cash)

    # --- LiveBroker: the production ledger path, on a TEMP db ---------------
    import trade_store

    _db = os.path.join(tempfile.mkdtemp(), "trades_selftest.db")
    _told: list = []
    live = LiveBroker(_pol, path=_db, notify=_told.append, now="2024-06-04")
    assert live.submit(prop, day1) is None, "an approval request is not a fill"
    assert _told and "APPROVE AAA" in _told[0], _told
    assert live.book()["pending"] == ["AAA"], live.book()["pending"]
    assert live.on_bar(day1) == (), "a PENDING row is not a position yet"
    row = trade_store.active_trades(path=_db)[0]
    trade_store.approve(int(row["id"]), path=_db)
    trade_store.mark_executed(int(row["id"]), shares=100, path=_db)
    assert live.book()["open"][0].ticker == "AAA", live.book()["open"]
    # a live (ticker, session) slot is unique: no second arm while it stands
    live.submit(prop, day1)
    assert live.rejections[-1].reason == "duplicate live trade", live.rejections
    # the SAME rule function decides the live exit ...
    out = live.on_bar(_ev("AAA", 100.0, 101.0, 99.0, 99.5, "2024-06-05"))
    assert len(out) == 1 and out[0].reason == "stop", out
    assert out[0].price == 107.0, out                     # the ledger's stop
    # ... and the ledger really is updated (exit_price frees the slot)
    settled = trade_store.get(int(row["id"]), path=_db)
    assert settled["exit_price"] == 107.0 and settled["pnl_r"] == -1.0, settled
    assert not live.book()["open"], "the ledger position must be closed"
    assert "EXIT AAA" in _told[-1], _told
    # the APPROVED -> filled path, with a venue callable wired in
    _db2 = os.path.join(tempfile.mkdtemp(), "trades_place.db")
    live2 = LiveBroker(_pol, path=_db2, notify=lambda _t: None,
                       now="2024-06-04", place=lambda _row: 110.25)
    live2.submit(prop, day1)
    trade_store.approve(int(trade_store.active_trades(path=_db2)[0]["id"]),
                        path=_db2)
    placed = live2.drain_approved()
    assert len(placed) == 1 and placed[0].price == 110.25, placed
    assert trade_store.active_trades(path=_db2)[0]["state"] == "EXECUTED"
    assert live2.book()["open"][0].shares == 0, "shares arrive with the fill"
    # the ledger knows what the replay knows: one report shape, one math
    assert report_from_book(live.book())["closed"] == 0, "no live curve yet"
    print("contracts.py self-test: ALL CHECKS PASSED")
