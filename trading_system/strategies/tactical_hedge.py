"""tactical_hedge - TODO STUB (spec'd strategy, deliberately not implemented).

Spec (Phase 31+ discussion): when the macro regime turns (SPY below its
50-SMA / the breadth break - see trading_system/filters/macro_regime.py),
fade short-term rallies with SQQQ as a tactical hedge, with a HARD STOP at
-7% (no averaging, no widening), sized outside the long risk budget so the
hedge can never displace a primary position.

NOTHING is implemented here yet, on purpose: per the move-don't-rewrite
protocol this file only makes room. The hedge must NOT trade until
  * the breadth/ZBT regime inputs exist (macro_regime.py TODOs), and
  * the -7% hard stop has a settings knob + a self-check
    (candidate: trading_system/config/settings.py::hedge_hard_stop_pct).
It is therefore NOT registered in base_strategy.STRATEGIES.
"""

from __future__ import annotations


def tactical_hedge_signal(hist, policy) -> tuple:
    """TODO: implement the SQQQ short-rally fade (hard stop -7%).

    Raises for now - a silent (False, 0.0, 0.0, ...) would look like a
    working strategy that never fires, which is a lie; loud beats quiet.
    """
    raise NotImplementedError(
        "tactical_hedge is a spec'd stub (Phase 32): SQQQ short-rally fade, "
        "hard stop -7%. See the module docstring; do not wire it live yet.")
