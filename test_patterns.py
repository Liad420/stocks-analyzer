"""Quick synthetic smoke test for patterns.py (not a live scan)."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from patterns import evaluate_all, DETECTORS

def _show(label, m):
    """Print the best match, or the skip note when geometric is flag-gated."""
    if m is None:
        print(label, "geometric DISABLED (ENABLE_GEOMETRIC_PATTERNS unset)")
    else:
        print(label, "->", m.name, m.status, "|", m.reason)

def mk(n, price_fn, vol_fn=None):
    out = []
    for i in range(n):
        c = price_fn(i)
        o = c * 0.995
        h = c * 1.008
        l = c * 0.992
        out.append({"date": f"d{i:03d}", "open": o, "high": h, "low": l,
                    "close": c, "volume": vol_fn(i) if vol_fn else 1_000_000})
    return out

# --- synthetic Cup & Handle: uptrend, ~22% cup, handle dip, recovery ---------
n_pre, n_cup, n_handle = 80, 90, 12
import math
def cup_fn(i):
    if i < n_pre:                      # prior uptrend 100 -> ~140 (lip, +27%)
        return 100 + i * 0.5
    if i < n_pre + n_cup:              # round trip down to ~112 and back to lip
        t = (i - n_pre) / n_cup
        lip = 140.0
        return lip - 27.8 * math.sin(math.pi * t)
    t = i - n_pre - n_cup              # handle: dip to ~131 then recover
    if t < 8:
        return 140.0 - t * 1.0
    return 131.0 + (t - 8) * 1.0
candles = mk(n_pre + n_cup + n_handle, cup_fn,
             vol_fn=lambda i: 1_500_000 if i < n_pre + n_cup else 600_000)
best, allr = evaluate_all(candles)
_show("Cup & Handle synthetic ->", best)

# --- flat / quiet series: should find nothing anywhere ---------------------
flat = mk(260, lambda i: 100 + (i % 5) * 0.1)
best2, _ = evaluate_all(flat)
_show("Flat synthetic       ->", best2)

# --- strong pole + shallow drift: bull flag-ish ----------------------------
# (quiet base -> 20% pole on 3x volume -> tight drying flag)
def flag_fn(i):
    if i < 200: return 100 + i * 0.1
    if i < 212: return 120 + (i - 200) * 2.2      # pole +20.6%
    t = i - 212                                    # drift down then recover
    if t < 8: return 144.2 - 0.4 * t
    return 141.0 + (t - 8) * 0.25
def flag_vol(i):
    if i < 200: return 800_000
    if i < 212: return 2_500_000                   # pole expansion ~3x base
    return 800_000 if (i - 212) < 9 else 600_000   # progressive dry-up
flag = mk(230, flag_fn, vol_fn=flag_vol)
best3, _ = evaluate_all(flag)
_show("Flag synthetic       ->", best3)

if not DETECTORS:
    print("   geometric detectors skipped (flag off) — DETECTORS is empty")
for fn in DETECTORS:
    r = fn(flag)
    print(f"   {fn.__name__:<28} {r.status:<10} {r.reason[:60]}")

# --- Task 19.1 verify: quant intact in BOTH flag modes ----------------------
# scan_all_patterns must always emit one unified dict per quant detector;
# geometric dicts appear only when the flag is on. A leaked geometric entry
# with the flag off is a hard failure.
import patterns as _p
from patterns import scan_all_patterns
_unified_best, unified, _legacy = scan_all_patterns(flag)
n_geo = sum(1 for u in unified if u["grade"] in ("Strict", "Loose"))
n_quant = sum(1 for u in unified if u["grade"] == "Quantitative")
assert n_quant == len(_p.QUANT_DETECTORS), (n_quant, len(_p.QUANT_DETECTORS))
assert n_geo == (0 if not _p.ENABLE_GEOMETRIC_PATTERNS else n_geo), \
    f"geometric leaked with flag off: {n_geo} entries"
print(f"scan_all_patterns -> {len(unified)} unified dicts "
      f"({n_geo} geometric, {n_quant} quantitative) — quant intact OK")
