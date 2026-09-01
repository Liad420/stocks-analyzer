# Legacy

Retired modules kept for reference only — **do not run these**.

- `scanner.py` (retired 2026-09-01, Roadmap Task 1.4): the original
  interactive Cup & Handle scanner. It depends on `yfinance` and
  `matplotlib`, neither of which is installed in the project venv, and it
  predates the TradingView MCP architecture. Its living replacement is the
  MCP-native `bulk_scanner.py` + `patterns.py` + `charting.py` stack in the
  project root.
