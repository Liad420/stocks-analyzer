"""Backward-compat shim (Phase 32 modular move).

The module moved verbatim to trading_system/core/execution.py; the names are
re-exported so the historical importers (test_harness, dashboard, _sweep*)
keep working and the documented self-check still runs:

    venv python contracts.py                              # same as always
    venv python -m trading_system.core.execution          # the moved module
"""
from trading_system.core.execution import (  # noqa: F401
    ExecutionHandler, FlatPctCostModel, IBKRTieredCostModel, LiveBroker,
    SimulatedBroker, benchmark_returns, cost_model_for, format_report,
    report_from_book, session_date, write_report)

if __name__ == "__main__":
    import runpy
    import warnings

    # re-running a module we just imported is the shim's whole point; runpy
    # warns about exactly that. Silence the one warning, not everything.
    warnings.filterwarnings("ignore", message=".*found in sys.modules.*")
    runpy.run_module("trading_system.core.execution", run_name="__main__")
