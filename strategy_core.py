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
    (Phase 32 modular move: Policy + the shared vocabulary + the
    performance math live in trading_system/core/contracts.py;
    universe selection (scanner_row_from_bars, market_stream,
    pocket_baseline, cross_sectional_rank) in
    trading_system/filters/universe_scanner.py; the v2 entry
    families in trading_system/strategies/. This file keeps the
    trade RULES - plan_order / trigger_price / exit_decision /
    coil_width_pct - and re-exports the moved pieces under their
    historical names.
    performance       CAGR, Max DD, Sharpe, Profit Factor, sector exposure

Import rules (the whole point of this module):
    strategy_core  MAY import  patterns.*, pandas, stdlib + the
                   moved SSOT pieces (trading_system.core.contracts /
                   trading_system.filters.universe_scanner)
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
from dataclasses import replace

import pandas as pd



# ---------------------------------------------------------------------------
# Phase 32 modular move - single homes, re-exported here so every existing
# importer (service_a, backtest_harness, contracts, tests, sweeps) keeps its
# import line. The RULES below are the only code left in this file.
# ---------------------------------------------------------------------------
from trading_system.core.contracts import (MCAP_OFF_SENTINEL, LOOKBACK_252,
                                           SMA_STACK_WINDOW, UNCLASSIFIED,
                                           ClosedTrade, EntrySpec, Fill,
                                           MarketEvent, OrderProposal, Policy,
                                           Position, Rejection, SignalEvent,
                                           performance, sector_exposure)
from trading_system.filters.universe_scanner import (cross_sectional_rank,
                                                     market_stream,
                                                     pocket_baseline,
                                                     scaled_mcap,
                                                     scanner_row_from_bars)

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