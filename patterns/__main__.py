"""Standalone verification: python -m patterns."""
from __future__ import annotations

from . import evaluate_all
# Standalone verification (Task 9.5): python patterns.py [--live SYMBOL]
# ----------------------------------------------------------------------------
def _synthetic_cup_and_handle():
    """U-cup + handle fixture (mirrors test_patterns.py)."""
    import math
    n_pre, n_cup, n_handle = 80, 90, 12
    out = []

    def cup_fn(i):
        if i < n_pre:
            return 100 + i * 0.5
        if i < n_pre + n_cup:
            t = (i - n_pre) / n_cup
            return 140.0 - 27.8 * math.sin(math.pi * t)
        t = i - n_pre - n_cup
        if t < 8:
            return 140.0 - t * 1.0
        return 131.0 + (t - 8) * 1.0

    total = n_pre + n_cup + n_handle
    for i in range(total):
        c = cup_fn(i)
        vol = 1_500_000 if i < n_pre + n_cup else 600_000
        out.append({"date": f"d{i:03d}", "open": c * 0.995,
                    "high": c * 1.008, "low": c * 0.992,
                    "close": c, "volume": vol})
    return out


def _synthetic_bull_flag():
    """Pole-on-expansion + tight drying flag fixture (mirrors tests)."""
    out = []

    def flag_fn(i):
        if i < 200:
            return 100 + i * 0.1
        if i < 212:
            return 120 + (i - 200) * 2.2
        t = i - 212
        if t < 8:
            return 144.2 - 0.4 * t
        return 141.0 + (t - 8) * 0.25

    def flag_vol(i):
        if i < 200:
            return 800_000
        if i < 212:
            return 2_500_000
        return 800_000 if (i - 212) < 9 else 600_000

    for i in range(230):
        c = flag_fn(i)
        out.append({"date": f"d{i:03d}", "open": c * 0.995,
                    "high": c * 1.008, "low": c * 0.992,
                    "close": c, "volume": flag_vol(i)})
    return out


def _run_debug_block(title, candles):
    print(f"\n===== {title} ({len(candles)} bars) =====", flush=True)
    best, results = evaluate_all(candles, debug=True)
    for r in results:
        line = f"  {r.name:<20} {r.status:<10} {r.reason}"
        dist = (r.risk or {}).get("dist_to_pivot_pct")
        if dist is not None:
            line += (f" | {abs(dist):.1f}% "
                     f"{'below pivot' if dist > 0 else 'above pivot'}")
        print(line, flush=True)
    if best is not None:
        print(f"  --> BEST: {best.name} {best.status} -- {best.reason}",
              flush=True)
    return best


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 3 and sys.argv[1] == "--live":
        symbol = sys.argv[2].upper()
        print(f"[patterns] live debug scan: {symbol}", flush=True)
        try:
            from bulk_scanner import fetch_histories_sync
            histories = fetch_histories_sync([symbol])
            live = histories.get(symbol, [])
        except Exception as exc:
            print(f"[patterns] live fetch failed: {exc}", flush=True)
            live = []
        if not live:
            print("[patterns] no live candles; falling back to synthetic",
                  flush=True)
            _run_debug_block("synthetic Cup & Handle",
                             _synthetic_cup_and_handle())
            _run_debug_block("synthetic Bull Flag", _synthetic_bull_flag())
        else:
            _run_debug_block(f"live {symbol}", live)
    else:
        _run_debug_block("synthetic Cup & Handle",
                         _synthetic_cup_and_handle())
        _run_debug_block("synthetic Bull Flag", _synthetic_bull_flag())
        print("\nTip: python patterns.py --live AAPL", flush=True)


