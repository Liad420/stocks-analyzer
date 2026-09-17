"""decoupled_long - TODO STUB (spec'd strategy, deliberately not implemented).

Spec (Phase 31+ discussion): long setups that are DECOUPLED from the index -
the RSI pullback (36-48 band) near a rising 50-SMA, taken ONLY in sectors
holding their own Bull-Island structure (sector RS turning up while the
index stays broken - see trading_system/filters/universe_scanner.py's TODO
sector map, and macro_regime.py's TODO divergences for the "decoupling"
read itself).

NOTHING is implemented here yet (this file only makes room). Blocked on:
  * the RSI 36-48 band entry (strategies/rsi_pullback.py TODO)
  * the Bull-Island sector map (universe_scanner.py TODO)
It is therefore NOT registered in base_strategy.STRATEGIES.
"""

from __future__ import annotations


def decoupled_long_signal(hist, policy, sector_map=None) -> tuple:
    """TODO: implement the decoupled long (RSI 36-48 pullback + Bull Island).

    Raises for now - loud beats a strategy that silently never fires.
    """
    raise NotImplementedError(
        "decoupled_long is a spec'd stub (Phase 32): RSI 36-48 pullback near "
        "a rising 50-SMA, Bull-Island sectors only. See the module docstring.")
