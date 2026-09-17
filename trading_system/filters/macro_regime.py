"""
Macro regime - the market-wide gate (Phase 32 modular move).

Moved VERBATIM from stage1_filter.py::spy_regime_ok (Phase 20 / Task 20.1),
semantics untouched: SPY close > SMA50 over the last 50 closes, fail-closed
on any bad input. It stays the FIRST gate of the funnel - when it is shut,
the whole screening day aborts (stage1_filter keeps the same public name and
delegates here, so its importers and self-check are unchanged).

TODO (spec'd, not implemented yet - make room only; do NOT fill in):
    breadth_pct_above_sma50(members_closes) -> float
        % of S&P-500 members above their own 50-SMA - the breadth series the
        regime brain wants. Needs a constituents feed the repo does not have.
    zbt(breadth_series) -> bool
        Zweig Breadth Thrust over that breadth series.
    top_divergences(index_closes, breadth_series) -> list
        index-vs-breadth divergences for the regime dashboard.
Implementing any of these changes when the whole funnel runs, so each needs
its own roadmap task + data source; until then the shipped gate is exactly
the SPY/SMA50 rule below.
"""

from __future__ import annotations

import math

REGIME_SMA = 50        # SPY gate window (moved with the rule; stage1_filter
                       # keeps its own copy for its remaining constants)

def spy_regime_ok(spy_closes) -> tuple:
    """SPY close > SMA50 over the last 50 closes. Fail-closed on bad data."""
    try:
        closes = [float(c) for c in (spy_closes or [])][-REGIME_SMA:]
    except (TypeError, ValueError):
        return False, "spy-history-unusable"
    if (len(closes) < REGIME_SMA
            or any(not math.isfinite(c) or c <= 0 for c in closes)):
        return False, f"spy-history-short({len(closes)}/{REGIME_SMA})"
    sma = math.fsum(closes) / len(closes)
    if closes[-1] > sma:
        return True, "spy-above-sma50"
    return False, "spy-below-sma50"




# ---------------------------------------------------------------------------
# TODO (spec'd, not implemented yet - make room only; do NOT fill in)
# ---------------------------------------------------------------------------
def breadth_pct_above_sma50(members_closes) -> float:
    """TODO: % of S&P-500 members above their own 50-SMA (the breadth series).

    Raises for now: there is no constituents feed in this repo, and guessing
    one silently would fabricate the regime input every other gate trusts.
    """
    raise NotImplementedError(
        "breadth_pct_above_sma50 is a spec'd stub (Phase 32) - see module "
        "docstring; needs a constituents data source first.")


def zbt(breadth_series) -> bool:
    """TODO: Zweig Breadth Thrust over the breadth series (see above)."""
    raise NotImplementedError(
        "zbt is a spec'd stub (Phase 32) - blocked on the breadth series.")


def top_divergences(index_closes, breadth_series=None) -> list:
    """TODO: index-vs-breadth divergences (see above)."""
    raise NotImplementedError(
        "top_divergences is a spec'd stub (Phase 32) - blocked on the "
        "breadth series.")
