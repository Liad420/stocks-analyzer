"""
Read-only web dashboard for the scanner/backtest project (Phase 25 Task 25.1
+ Phase 21 Task 21.6/26.5 control screen). Streamlit, local, no writes.

Views:
  1. Backtest - pick a report JSON (single window or a multi-year run) and see
     the metrics, equity curve, TRADES TAKEN, SIGNALS REJECTED with reasons
     and the PER-TICKER FUNNEL (who never traded, and why).
  2. Live - trades.db opened READ-ONLY (sqlite URI mode=ro) so the dashboard
     can never lock the DB Service B writes to.
  3. Manager - the control screen: run backtest.py with your own settings
     (universe, span, years, thresholds, stop/target/trigger knobs), save and
     load presets, manage the report files the dashboard shows, set UI prefs.

Every run is a plain `backtest_harness.py --live ...` subprocess (the legacy
`backtest.py` stays switchable in the Manager) carrying the same env
knobs the strategy core reads, so anything shown here is reproducible in a
terminal (the Manager prints the exact command + env).

Run (PowerShell, from this folder):
  & "tradingview-mcp/.venv/Scripts/python.exe" -m streamlit run dashboard.py
"""
from __future__ import annotations

import glob
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import time

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from trading_system.core.execution import benchmark_returns   # ONE rebasing rule: chart == CLI text

HERE = os.path.dirname(os.path.abspath(__file__))
REPORT_GLOB = os.environ.get("DASH_REPORT_GLOB", "backtest_report*.json")
TRADES_DB = os.environ.get("DASH_TRADES_DB", os.path.join(HERE, "trades.db"))
PRESETS_PATH = os.path.join(HERE, "dashboard_presets.json")
SETTINGS_PATH = os.path.join(HERE, "dashboard_settings.json")
RUN_TIMEOUT = int(os.environ.get("DASH_RUN_TIMEOUT", "2400"))
# The engine this screen drives. The SSOT harness (backtest_harness.py) reuses
# the LIVE strategy core - strategy_core + contracts - and reports in this very
# screen's shape; the legacy script stays selectable for one release so any
# number can be compared side by side before it is retired.
ENGINES = {"harness (SSOT)": "backtest_harness.py",
           "legacy backtest.py": "backtest.py"}
ENGINE_DEFAULT = "harness (SSOT)"
BACKTEST_PY = os.path.join(HERE, ENGINES[ENGINE_DEFAULT])

# env knobs the backtest module already reads (UI field -> env var)
KNOB_ENV = {
    "min_price": "STAGE1_MIN_PRICE",
    "min_vol": "STAGE1_MIN_VOL",
    "min_mcap": "STAGE1_MIN_MCAP",
    "adx_min": "STAGE1_ADX_MIN",
    "adr_min": "STAGE2_ADR_MIN",
    "mansfield_window": "STAGE2_MANSFIELD_WINDOW",
    "max_coil_pct": "BACKTEST_MAX_COIL_PCT",
    "trigger_sessions": "BACKTEST_TRIGGER_SESSIONS",
    "stop_atr": "BACKTEST_STOP_ATR",
    "target_r": "BACKTEST_TARGET_R",
    "commission_pct": "BACKTEST_COMMISSION_PCT",
    "slippage_pct": "BACKTEST_SLIPPAGE_PCT",
    "trail_atr": "BACKTEST_TRAIL_ATR",
    "trail_activate_r": "BACKTEST_TRAIL_ACTIVATE_R",
    "breakeven_at_r": "BACKTEST_BREAKEVEN_AT_R",
    "cost_model": "BACKTEST_COST_MODEL",
    "watchlist_cap": "BACKTEST_WATCHLIST_CAP",
    "mcap_mode": "BACKTEST_MCAP_MODE",
}

# `limit` is the backtest's UNIVERSE SAMPLE (today's top-mcap names), NOT the
# daily watchlist cap - policy.watchlist_cap (15) is that, and it is applied
# AFTER the gates. LIVE scans the screener page (SCREENER_UNIVERSE_CAP = 1500)
# and only then keeps the top 15 by RS, so a 15-25 name sample is ~1-2% of live
# breadth, which is exactly what makes a 0-2 trade year statistically normal
# (measured 2026-09-16, same 2024 window, same engine, gates and costs:
# 25 names -> 20 signals / 2 fills, 100 names -> 71 signals / 8 fills).
DEFAULT_CFG = {
    "limit": 100, "span": "20y", "warmup": 260, "step": 1,
    "capital": 100000.0, "risk_pct": 0.01, "max_hold": 60,
    "tickers": "", "years": "2023,2024", "year": "",
    "date_from": "", "date_to": "",
    "engine": ENGINE_DEFAULT,
    # comparison lines for the equity chart: any symbol the history feed knows
    # (ETF proxies by default; ^GSPC/^IXIC/^RUT/GLD/BTC-USD all work too).
    "bench": "SPY,QQQ,IWM",
    "min_price": 15.0, "min_vol": 1000000.0, "min_mcap": 1e9,
    "adx_min": 20.0, "adr_min": 2.2, "mansfield_window": 252,
    "max_coil_pct": 0.0, "trigger_sessions": 3,
    "stop_atr": 1.5, "target_r": 2.5,
    # pipeline fidelity (Task 20.8): mirror service_a daily watchlist,
    # pay real costs, trail the stop - the live engine does all three.
    "universe_mode": "top-n",      # top-n | all | file
    "universe_file": "",
    "mcap_mode": "today",          # today | scaled | none
    "watchlist_cap": 15,
    "commission_pct": 0.0005, "slippage_pct": 0.001,
    "trail_atr": 2.0, "trail_activate_r": 1.0, "breakeven_at_r": 1.0,
    # Task 27.1: the venue schedule, not a percentage of notional. "flat" =
    # the historical commission_pct above (kept for pre-Phase-27 comparison).
    "cost_model": "ibkr-tiered",
    "use_cache": True, "refresh_cache": False,
    "show_rationale": False, "compact": True, "max_rows": 200,
}


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as exc:                     # a half-written report, etc.
        return {"_error": f"{type(exc).__name__}: {exc}"}


def list_reports():
    """[(path, mtime, payload)] newest first - single or multi-window runs."""
    out = []
    for p in glob.glob(os.path.join(HERE, REPORT_GLOB)):
        try:
            out.append((p, os.path.getmtime(p), _read_json(p)))
        except OSError:
            continue
    return sorted(out, key=lambda t: -t[1])


def report_windows(payload):
    """A report is one window, or {"windows": [...]}, or {"windows": {...}}."""
    if not isinstance(payload, dict) or payload.get("_error"):
        return []
    win = payload.get("windows")
    if isinstance(win, list):
        return [w for w in win if isinstance(w, dict)]
    if isinstance(win, dict):
        return [w for w in win.values() if isinstance(w, dict)]
    return [payload] if ("trades_detail" in payload or "window" in payload) \
        else []


def trades_frame(rep):
    """TRADES TAKEN -> flat table (open trades labelled, R kept as reported)."""
    rows = []
    for t in rep.get("trades_detail") or []:
        rows.append({
            "entry_date": str(t.get("entry_date"))[:10],
            "exit_date": str(t.get("exit_date"))[:10],
            "ticker": t.get("ticker"),
            "entry": t.get("entry"), "stop": t.get("stop"),
            "target": t.get("target"), "exit": t.get("exit"),
            "R": t.get("r"), "held": t.get("sessions_held"),
            "exit_reason": t.get("exit_reason"),
            "status": "OPEN" if t.get("open") else "closed",
            "rs": t.get("rs"), "adr_pct": t.get("adr_pct"),
            "atr14": t.get("atr14"),
        })
    return pd.DataFrame(rows)


def rejected_frame(rep):
    """Signals that passed every gate but never filled, with the reason."""
    rows = []
    for r in rep.get("trades_rejected") or []:
        rows.append({"signal_date": str(r.get("signal_date"))[:10],
                     "ticker": r.get("ticker"), "level": r.get("level"),
                     "atr14": r.get("atr14"), "reason": r.get("reason"),
                     "detail": r.get("detail")})
    return pd.DataFrame(rows)


def funnel_frame(rep):
    """PER-TICKER FUNNEL + the top gate reason that explains an absent name."""
    rows = []
    for tkr, d in sorted((rep.get("per_ticker") or {}).items()):
        gates = d.get("gate_rejections") or {}
        top = max(gates.items(), key=lambda kv: kv[1])[0] if gates else ""
        rows.append({"ticker": tkr, "signals": d.get("signals", 0),
                     "trades": d.get("trades", 0),
                     "closed": d.get("closed", 0), "open": d.get("open", 0),
                     "wins": d.get("wins", 0), "avg_R": d.get("avg_r"),
                     "total_R": d.get("total_r"),
                     "why_no_trade": d.get("why_no_trade") or "",
                     "top_gate_rejection": top,
                     "gate_rejections": sum(gates.values())})
    return pd.DataFrame(rows)


def reject_hist_frame(rep):
    hist = rep.get("reject_hist") or {}
    return pd.DataFrame([{"reason": k, "count": v} for k, v in hist.items()])


def read_trades_db():
    """READ-ONLY trades.db. mode=ro so a live Service B write is never locked.

    Returns (DataFrame|None, error|None).
    """
    if not os.path.exists(TRADES_DB):
        return None, f"no trades.db yet at {TRADES_DB}"
    uri = "file:" + pathlib.Path(TRADES_DB).as_posix() + "?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=3)
        try:
            df = pd.read_sql_query("SELECT * FROM trades ORDER BY id DESC",
                                   con)
        finally:
            con.close()
        return df, None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def load_presets():
    data = _read_json(PRESETS_PATH)
    return data if isinstance(data, dict) and not data.get("_error") else {}


def save_presets(presets):
    with open(PRESETS_PATH, "w", encoding="utf-8") as fh:
        json.dump(presets, fh, indent=2, default=str)


def load_ui_settings():
    data = _read_json(SETTINGS_PATH)
    return data if isinstance(data, dict) and not data.get("_error") else {}


def save_ui_settings(cfg):
    with open(SETTINGS_PATH, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2, default=str)


def env_knobs(cfg):
    """UI config -> env overrides (same knobs `backtest.py` reads)."""
    out = {}
    for field, var in KNOB_ENV.items():
        if field in cfg and cfg[field] is not None:
            out[var] = str(cfg[field])
    return out


def engine_path(cfg=None):
    """The script this screen shells out to (harness by default)."""
    name = str((cfg or {}).get("engine") or "").strip()
    return os.path.join(HERE, ENGINES.get(name) or ENGINES[ENGINE_DEFAULT])


def build_command(cfg, out_path):
    """The exact CLI this screen would run - shown to the user verbatim."""
    cmd = [sys.executable, engine_path(cfg), "--live", "--json", out_path,
           "--quiet", "--limit", str(cfg["limit"]), "--span", cfg["span"],
           "--warmup", str(cfg["warmup"]), "--step", str(cfg["step"]),
           "--capital", str(cfg["capital"]), "--risk", str(cfg["risk_pct"]),
           "--max-hold", str(cfg["max_hold"])]
    if str(cfg.get("bench") or "").strip():
        cmd += ["--bench", str(cfg["bench"]).strip()]
    if str(cfg.get("tickers") or "").strip():
        cmd += ["--tickers", cfg["tickers"].strip()]
    if str(cfg.get("years") or "").strip():
        cmd += ["--years", cfg["years"].strip()]
    elif str(cfg.get("year") or "").strip():
        cmd += ["--year", str(cfg["year"]).strip()]
    elif str(cfg.get("date_from") or "").strip():
        cmd += ["--from", cfg["date_from"].strip(),
                "--to", str(cfg.get("date_to") or "").strip()]
    if cfg.get("universe_mode") == "all":
        cmd += ["--all"]
    elif (cfg.get("universe_mode") == "file"
          and str(cfg.get("universe_file") or "").strip()):
        cmd += ["--universe-file", cfg["universe_file"].strip()]
    cmd += ["--mcap-mode", str(cfg.get("mcap_mode") or "today"),
            "--watchlist-cap", str(int(cfg.get("watchlist_cap") or 0)),
            "--slippage", str(cfg.get("slippage_pct") or 0.0),
            # Phase 27: every policy knob is a REAL flag here, not only an env
            # var, so the printed command IS the whole run - copy, paste, get
            # the same numbers.
            "--adr-min", str(cfg.get("adr_min") if cfg.get("adr_min") is not None
                              else 2.2),
            "--trigger-sessions", str(int(cfg.get("trigger_sessions") or 1)),
            "--breakeven-at-r", str(cfg.get("breakeven_at_r") or 0.0),
            "--cost-model", str(cfg.get("cost_model") or "ibkr-tiered")]
    if str(cfg.get("cost_model") or "").strip().lower() in ("flat", "flat-pct"):
        # the flat rate only means anything when the flat model is selected
        cmd += ["--commission", str(cfg.get("commission_pct") or 0.0)]
    if float(cfg.get("trail_atr") or 0):
        cmd += ["--trail-atr", str(cfg["trail_atr"]),
                "--trail-activate-r", str(cfg.get("trail_activate_r", 1.0))]
    if not cfg.get("use_cache", True):
        cmd += ["--no-cache"]
    if cfg.get("refresh_cache"):
        cmd += ["--refresh-cache"]
    return cmd


def run_backtest(cfg, out_path):
    """Run backtest.py headless with the cfg knobs; never touches trades.db."""
    cmd = build_command(cfg, out_path)
    env = os.environ.copy()
    env.update(env_knobs(cfg))
    env["PYTHONIOENCODING"] = "utf-8"
    t0 = time.time()
    proc = subprocess.run(cmd, cwd=HERE, env=env, capture_output=True,
                          text=True, errors="replace", timeout=RUN_TIMEOUT)
    log = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode == 0, log, time.time() - t0, cmd, env_knobs(cfg)

# --------------------------------------------------------------------- UI ---
def _fmt_pct(x, digits=1):
    return "-" if x is None else f"{x * 100:.{digits}f}%"


def _fmt_r(x):
    return "-" if x is None else f"{x:+.2f}R"


def render_metrics(rep):
    n_raw = rep.get("signals_raw", rep.get("signals", 0))
    n_wl = rep.get("signals", 0)
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("signals accepted", n_raw,
              (f"{n_wl} in watchlist"
               if n_raw != n_wl else None))
    c2.metric("trades", f"{rep.get('closed', 0)} closed",
              f"{rep.get('open', 0)} open")
    c3.metric("win rate", _fmt_pct(rep.get("win_rate")))
    c4.metric("avg R", _fmt_r(rep.get("avg_r")))
    c5.metric("total R", _fmt_r(rep.get("total_r")))
    c6.metric("max drawdown",
              _fmt_pct(((rep.get("max_drawdown_pct") or 0) / 100.0)))
    capped = rep.get("displaced_by_cap") or 0
    if capped:
        st.caption(f"{capped} signal(s) never reached the watchlist: the live "
                   f"funnel keeps only the top "
                   f"{rep.get('watchlist_cap')} per day by Mansfield RS, and "
                   f"this run mirrors that.")
    eq = rep.get("final_equity")
    if eq is not None and rep.get("initial_equity") is not None \
            and rep.get("initial_equity"):
        pct = (eq / rep["initial_equity"] - 1.0) * 100.0
        st.caption(f"equity {rep['initial_equity']:,.0f} -> {eq:,.0f} "
                   f"({pct:+.2f}%) at {rep.get('risk_pct', 0) * 100:.1f}% risk "
                   f"per trade, costs included as configured.")


def equity_chart(rep):
    curve = rep.get("equity_curve") or []
    if len(curve) < 2:
        return None
    fig = go.Figure(go.Scatter(
        x=[p.get("date") for p in curve], y=[p.get("equity") for p in curve],
        mode="lines", name="equity"))
    fig.update_layout(height=300, margin=dict(l=10, r=10, t=34, b=10),
                      title="equity curve (R-multiple model, risk %/trade)")
    return fig


def bench_chart(rep, cfg, key="bench", symbols=None):
    """Bot equity vs every benchmark, ALL in % change from the window's first
    close - the "is this pipeline beating the index?" picture.

    The rebasing rule is contracts.benchmark_returns' own (first bar at/after
    the window start = 0%), so the lines, the caption and the CLI text can
    never disagree. Every symbol the run asked for gets a line; a symbol that
    failed is named in the caption instead of quietly vanishing.
    """
    curve = rep.get("equity_curve") or []
    bench = rep.get("benchmarks") or {}
    have = rep.get("benchmark_symbols") or sorted(bench)
    picks = [s for s in (have if symbols is None else symbols) if s in bench]
    if len(curve) < 2 or not picks:
        return None
    start = str((rep.get("window") or {}).get("start") or "")[:10] or None
    base = rep.get("initial_equity") or 0.0
    fig = go.Figure()
    if base:
        fig.add_trace(go.Scatter(
            x=[p.get("date") for p in curve],
            y=[(p.get("equity", 0.0) / base - 1.0) * 100.0 for p in curve],
            mode="lines", name="bot", line=dict(width=2.8, color="#00b894")))
    for sym in picks:
        rows = [r for r in (bench.get(sym) or [])
                if r.get("close") and (start is None
                                       or str(r.get("date"))[:10] >= start)]
        if len(rows) < 2:
            continue
        first = float(rows[0]["close"]) or 1.0
        fig.add_trace(go.Scatter(
            x=[r["date"] for r in rows],
            y=[(float(r["close"]) / first - 1.0) * 100.0 for r in rows],
            mode="lines", name=sym, line=dict(width=1.7)))
    if not fig.data:
        return None
    fig.update_layout(
        height=360, margin=dict(l=10, r=10, t=34, b=10),
        title="vs benchmarks (% change from the window's first close)",
        hovermode="x unified", dragmode="pan",
        legend=dict(orientation="h", y=1.02, x=0, bgcolor="rgba(0,0,0,0)"),
        plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
        yaxis_ticksuffix="%")
    fig.update_xaxes(showgrid=True, gridcolor="rgba(128,128,128,0.18)",
                     rangeslider_visible=False)
    fig.update_yaxes(showgrid=True, gridcolor="rgba(128,128,128,0.18)",
                     zeroline=True, zerolinewidth=1.2,
                     zerolinecolor="rgba(150,150,150,0.7)")
    return fig


def bench_caption(rep):
    """`bot +4.5%  |  SPY +12.3%  QQQ +18.0%` - the same rule, in words."""
    rets = benchmark_returns(rep)
    if not rets:
        return None
    bot = rep.get("total_return_pct")
    head = _fmt_pct((bot or 0) / 100.0)
    got = [v for v in rets.values() if v is not None]
    if bot is not None and got:
        head += f"  (best benchmark {_fmt_pct(max(got) / 100.0)})"
    bits = [f"{sym} {_fmt_pct(v / 100.0)}" if v is not None else f"{sym} n/a"
            for sym, v in sorted(rets.items(), key=lambda kv: -(kv[1] or 0))]
    return "bot " + head + "  |  " + "  ".join(bits)


def _bar(df, x, y, title, height=300):
    if df is None or df.empty:
        return None
    fig = go.Figure(go.Bar(x=df[x], y=df[y]))
    fig.update_layout(height=height, margin=dict(l=10, r=10, t=34, b=10),
                      title=title)
    fig.update_yaxes(rangemode="tozero")
    return fig


def render_window(rep, cfg, key="w"):
    """One window of a report: metrics, curve, taken, rejected, funnel, leak."""
    win = rep.get("window") or {}
    st.caption(
        f"window {win.get('start')} -> {win.get('end')}  |  span fetched "
        f"{rep.get('span')}  |  warmup {win.get('warmup')} bars  |  step "
        f"{win.get('step')}  |  time exit {win.get('max_hold_days')} sessions"
        f"  |  universe {rep.get('requested')} -> kept "
        f"{len(rep.get('tickers') or [])} tickers")
    skipped = win.get("skipped") or {}
    if skipped:
        st.warning("skipped tickers: " + "; ".join(
            f"{t}: {why}" for t, why in skipped.items()))
    # The most dangerous report is the one that LOOKS fine: a window whose span
    # never reached warmup shows 0 trades with empty histograms, which reads as
    # "no setups" when it is really "no data". The harness flags it in `biases`
    # ("WINDOW TOO EARLY FOR THE SPAN") - never let it pass silently here.
    for bias in (rep.get("biases") or []):
        if "TOO EARLY" in str(bias) or "no bar could be evaluated" in str(bias):
            st.error(str(bias))
    render_metrics(rep)
    fig = equity_chart(rep)
    if fig:
        st.plotly_chart(fig, key=f"eq_{key}")

    # --- is the pipeline beating the index? one % axis, one rebasing rule ---
    have = rep.get("benchmark_symbols") or sorted(rep.get("benchmarks") or {})
    picks = have
    if len(have) > 1:
        picks = st.multiselect("benchmarks on the chart", have, default=have,
                               key=f"bench_pick_{key}")
    bfig = bench_chart(rep, cfg, key, picks)
    if bfig:
        st.plotly_chart(bfig, key=f"bench_{key}")
        cap = bench_caption(rep)
        if cap:
            st.caption(cap)
    missing = rep.get("benchmark_errors") or {}
    if missing:
        st.warning("benchmark(s) unavailable: " + "; ".join(
            f"{s}: {why}" for s, why in sorted(missing.items())))
    elif not have and str(cfg.get("bench") or "").strip() not in ("", "none"):
        st.caption(f"this report carries no benchmark line - it was written "
                   f"before the comparison chart existed, or with `--bench "
                   f"none`. Re-run with `--bench {cfg.get('bench')}` to "
                   f"compare the bot against the index.")

    n_rej = len(rep.get("trades_rejected") or [])
    st.subheader(f"TRADES TAKEN ({rep.get('closed', 0)} closed + "
                 f"{rep.get('open', 0)} open)")
    tf = trades_frame(rep)
    if tf.empty:
        st.info("no fill in this window. A signal is not a trade: after the "
                "gates pass, the NEXT session still has to trade through the "
                "coil top, and that level sits a median ~3.2% above the "
                "close (measured 2026-09-15) - so a handful of signals can "
                "legitimately produce zero fills. SIGNALS REJECTED and the "
                "PER-TICKER FUNNEL below say exactly which step said no.")
    else:
        st.dataframe(tf, hide_index=True)

    st.subheader(f"SIGNALS REJECTED BEFORE ENTRY ({n_rej})")
    rf = rejected_frame(rep)
    if rf.empty:
        st.caption("none - every accepted signal filled")
    else:
        grp = (rf.groupby("reason", as_index=False).size()
                 .rename(columns={"size": "count"})
                 .sort_values("count", ascending=False))
        g1, g2 = st.columns([1, 1])
        with g1:
            st.dataframe(grp, hide_index=True)
        with g2:
            chart = _bar(grp, "reason", "count", "rejections by reason", 280)
            if chart:
                st.plotly_chart(chart, key=f"rej_{key}")
        st.dataframe(rf, hide_index=True)

    ff = funnel_frame(rep)
    if not ff.empty:
        st.subheader("PER-TICKER FUNNEL")
        st.dataframe(ff, hide_index=True)
        if int(ff["trades"].sum()) > 0:
            chart = _bar(ff.sort_values("trades", ascending=False), "ticker",
                         "trades", "trades per ticker", 260)
            if chart:
                st.plotly_chart(chart, key=f"tkr_{key}")

    hist = reject_hist_frame(rep)
    if not hist.empty:
        st.subheader("gate rejections before entry (the funnel leak)")
        top = hist.sort_values("count", ascending=False).head(12)
        chart = _bar(top, "reason", "count", "top 12 gate rejections", 340)
        if chart:
            st.plotly_chart(chart, key=f"hist_{key}")
        with st.expander(f"all {len(hist)} gate rejection shapes"):
            st.dataframe(hist.sort_values("count", ascending=False),
                         hide_index=True)

    if cfg.get("show_rationale"):
        with st.expander("rationale log (every gate decision, oldest first)"):
            st.text("\n".join(rep.get("rationale") or []))
    st.download_button(
        "download this window (JSON)",
        json.dumps(rep, indent=2, default=str),
        file_name=f"report_{win.get('label', 'window')}.json",
        key=f"dl_{key}")


def view_backtest(cfg):
    reports = list_reports()
    if not reports:
        st.info(f"no files match `{REPORT_GLOB}` in {HERE}. Run one from the "
                "Manager tab (or in a terminal) and it appears here.")
        return
    labels = [f"{os.path.basename(p)}   ("
              f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(m))})"
              for p, m, _ in reports]
    pick = st.selectbox("report file", range(len(reports)),
                        format_func=lambda i: labels[i], key="rep_pick")
    payload = reports[pick][2]
    if payload.get("_error"):
        st.error(f"could not parse {labels[pick]}: {payload['_error']}")
        return
    wins = report_windows(payload)
    if not wins:
        st.warning("this JSON has no window payload")
        st.json(payload)
        return
    if len(wins) == 1:
        render_window(wins[0], cfg, key="single")
        return
    tabs = st.tabs([str((w.get("window") or {}).get("label", f"w{i + 1}"))
                    for i, w in enumerate(wins)])
    for i, (tab, w) in enumerate(zip(tabs, wins)):
        with tab:
            render_window(w, cfg, key=f"win{i}")


def view_live(cfg):
    st.caption(f"source: `{TRADES_DB}` opened READ-ONLY (sqlite URI mode=ro) "
               "- a live Service B write can never be locked by this screen.")
    df, err = read_trades_db()
    if err:
        st.info(err)
        return
    if df is None or df.empty:
        st.info("trades.db exists but holds no trades yet.")
        return
    states = ([str(s) for s in df["state"].dropna().unique()]
              if "state" in df.columns else [])
    picked = st.multiselect("state", states, default=states, key="live_state")
    view = df[df["state"].isin(picked)] if (states and picked) else df
    c1, c2, c3 = st.columns(3)
    c1.metric("rows", len(view))
    c2.metric("executed",
              int((view["state"] == "EXECUTED").sum()) if states else 0)
    c3.metric("pending/approved",
              int(view["state"].isin(["PENDING", "APPROVED"]).sum())
              if states else 0)
    if cfg.get("max_rows"):
        st.dataframe(view.head(int(cfg["max_rows"])), hide_index=True)
    else:
        st.dataframe(view, hide_index=True)
    st.caption("the per-trade why-block lands with Task 21.2 "
               "(trade_rationale.py); until then the plan lives in the "
               "backtest rationale log / alert text.")

def view_manager(cfg):
    """The control screen: run a tuned backtest, manage presets/files/prefs."""
    st.subheader("Run a backtest with your own settings")
    st.caption("every field maps to a real flag or env knob on the selected "
               "engine; the exact command + env are shown before you run it, so "
               "anything here is reproducible in a terminal.")
    spans = ["2y", "5y", "10y", "20y", "30y"]
    with st.form("run_form"):
        engine = st.selectbox(
            "engine", list(ENGINES),
            index=list(ENGINES).index(cfg.get("engine") or ENGINE_DEFAULT),
            help="harness = the SSOT engine (strategy_core + contracts + the "
                 "live gates); legacy = the original script, kept selectable "
                 "for one release so any number can be compared directly")
        c1, c2, c3 = st.columns(3)
        with c1:
            st.markdown("**universe / window**")
            limit = st.slider("universe sample (today's top-mcap names)", 3, 400,
                              int(cfg["limit"]),
                              help="the number of names the backtest SCANS. "
                                   "LIVE scans the screener page (up to 1,500 "
                                   "names, SCREENER_UNIVERSE_CAP) and then keeps "
                                   "the top 15 by Mansfield RS "
                                   "(that cap is `watchlist cap` in the strategy "
                                   "column). A small sample is the #1 reason a "
                                   "year shows 0-2 trades: measured 2024 window, "
                                   "25 names -> 20 signals / 2 fills vs 100 "
                                   "names -> 71 signals / 8 fills. The first run "
                                   "pays the fetch; bars_cache makes re-runs fast.")
            tickers = st.text_input("explicit tickers (overrides scanner)",
                                    cfg["tickers"],
                                    help="e.g. AAPL,MSFT,NVDA")
            years = st.text_input("years (comma separated)", cfg["years"],
                                  help="e.g. 2015,2016,2019 - one fetch, "
                                       "one pass per year")
            year_sp = st.text_input("single year", cfg["year"])
            span = st.selectbox("span (history fetched once)", spans,
                                index=spans.index(cfg["span"]))
            bench = st.text_input(
                "benchmarks (any symbols, comma separated)",
                cfg.get("bench", "SPY,QQQ,IWM"),
                help="comparison lines on the % chart - SPY,QQQ,IWM or indices "
                     "^GSPC,^IXIC,^RUT, or GLD/BTC-USD ...; 'none' turns them "
                     "off. A symbol the feed cannot answer is reported, never "
                     "silently dropped.")
            date_from = st.text_input("from (YYYY-MM-DD)", cfg["date_from"])
            date_to = st.text_input("to (YYYY-MM-DD)", cfg["date_to"])
        with c2:
            st.markdown("**strategy gates (live thresholds)**")
            adx_min = st.slider("ADX min", 0.0, 50.0, float(cfg["adx_min"]), 0.5)
            adr_min = st.slider("ADR min %", 0.0, 10.0, float(cfg["adr_min"]), 0.1)
            min_price = st.slider("min price $", 1.0, 200.0,
                                  float(cfg["min_price"]), 1.0)
            min_vol = st.number_input("min avg volume",
                                      value=float(cfg["min_vol"]),
                                      step=100000.0)
            min_mcap = st.number_input("min market cap ($B)",
                                       value=float(cfg["min_mcap"]) / 1e9,
                                       step=0.5)
            mansfield_window = st.slider("Mansfield RS window", 100, 300,
                                         int(cfg["mansfield_window"]), 1)
        with c3:
            st.markdown("**trade plan (backtest-only knobs)**")
            max_coil_pct = st.slider(
                "max coil width % (0 = off)", 0.0, 20.0,
                float(cfg["max_coil_pct"]), 0.5,
                help="reject set-ups whose Bollinger coil is wider than this: "
                     "the tighter the coil, the closer the breakout level")
            trigger_sessions = st.slider(
                "trigger window (sessions armed)", 1, 5,
                int(cfg["trigger_sessions"]), 1,
                help="sessions an armed setup waits for its breakout. 1 = next "
                     "session only (the original rule, which expired runners "
                     "like NVDA in 2024); 3 = Task 27.2's default.")
            stop_atr = st.slider("stop = entry - x * ATR14", 0.5, 5.0,
                                 float(cfg["stop_atr"]), 0.1)
            target_r = st.slider("target = entry + xR", 1.0, 5.0,
                                 float(cfg["target_r"]), 0.1)
            risk_pct = st.slider("risk % of equity per trade", 0.1, 5.0,
                                 float(cfg["risk_pct"]) * 100.0, 0.1) / 100.0
            max_hold = st.slider("time exit (sessions, 0 = hold)", 0, 250,
                                 int(cfg["max_hold"]))
            warmup = st.slider("warmup bars", 60, 500, int(cfg["warmup"]))
            step = st.slider("signal stride (1 = every bar)", 1, 10,
                             int(cfg["step"]))
        st.markdown("**pipeline fidelity** (match the live funnel / real fills)")
        f1, f2, f3, f4 = st.columns(4)
        _umodes = ["top-n", "all", "file"]
        with f1:
            universe_mode = st.radio(
                "universe", _umodes,
                index=_umodes.index(cfg.get("universe_mode", "top-n")),
                help="all = every screener row (what the live funnel sees); "
                     "file = your own list, e.g. historical index members")
            universe_file = st.text_input("universe file",
                                          cfg.get("universe_file", ""),
                                          help="one ticker per line; only used with file")
        with f2:
            _mmodes = ["today", "scaled", "none"]
            mcap_mode = st.selectbox(
                "market cap history", _mmodes,
                index=_mmodes.index(cfg.get("mcap_mode", "today")),
                help="today = scanner value on every bar; scaled = re-priced "
                     "by close (constant shares); none = drop the gate")
            watchlist_cap = st.number_input(
                "daily watchlist cap (0 = off)", 0, 500,
                int(cfg.get("watchlist_cap", 15)), 1,
                help="service_a keeps the top 15 by Mansfield RS per day; "
                     "0 = trade every survivor (over-counts)")
        with f3:
            cost_model = st.selectbox(
                "commission model", ["ibkr-tiered", "flat"],
                index=(0 if str(cfg.get("cost_model") or "ibkr-tiered")
                       .strip().lower() not in ("flat", "flat-pct") else 1),
                help="ibkr-tiered (Task 27.1) = the real IBKR Pro per-share "
                     "schedule: $0.0060/share, $0.35 per-order floor, 1% of "
                     "trade value cap. flat = the historical "
                     "percentage-of-notional rate below, kept so any "
                     "pre-Phase-27 number can be reproduced.")
            commission_pct = st.number_input(
                "commission % per side (flat model only)",
                value=float(cfg.get("commission_pct", 0.0005)) * 100.0,
                step=0.01, format="%.3f",
                help="ignored while commission model = ibkr-tiered")
            slippage_pct = st.number_input(
                "slippage % per side",
                value=float(cfg.get("slippage_pct", 0.001)) * 100.0,
                step=0.01, format="%.3f")
        with f4:
            trail_atr = st.number_input("trailing stop x ATR (0 = off)",
                                        value=float(cfg.get("trail_atr", 0.0)),
                                        step=0.1)
            trail_activate_r = st.number_input(
                "trail activates at R",
                value=float(cfg.get("trail_activate_r", 1.0)), step=0.1)
            breakeven_at_r = st.number_input(
                "break-even at R (0 = off)",
                value=float(cfg.get("breakeven_at_r", 1.0)), step=0.25,
                help="Task 27.4: once the trade is this many R in profit the "
                     "stop moves to the fill price, so a winner that reverses "
                     "exits at break-even instead of -1R.")
            use_cache = st.checkbox("use bar cache",
                                    bool(cfg.get("use_cache", True)))
            refresh_cache = st.checkbox("force refetch",
                                        bool(cfg.get("refresh_cache", False)))
        out_name = st.text_input("write report to",
                                 f"backtest_report_{time.strftime('%Y%m%d_%H%M%S')}.json")
        submitted = st.form_submit_button("Run backtest", type="primary")
    newcfg = dict(cfg)
    newcfg.update({
        "engine": engine, "bench": bench,
        "limit": limit, "tickers": tickers, "years": years, "year": year_sp,
        "span": span, "date_from": date_from, "date_to": date_to,
        "adx_min": adx_min, "adr_min": adr_min, "min_price": min_price,
        "min_vol": min_vol, "min_mcap": min_mcap * 1e9,
        "mansfield_window": mansfield_window, "max_coil_pct": max_coil_pct,
        "trigger_sessions": trigger_sessions, "stop_atr": stop_atr,
        "target_r": target_r, "risk_pct": risk_pct, "max_hold": max_hold,
        "warmup": warmup, "step": step,
        "universe_mode": universe_mode, "universe_file": universe_file,
        "mcap_mode": mcap_mode, "watchlist_cap": int(watchlist_cap),
        "commission_pct": float(commission_pct) / 100.0,
        "slippage_pct": float(slippage_pct) / 100.0,
        "trail_atr": float(trail_atr),
        "trail_activate_r": float(trail_activate_r),
        "breakeven_at_r": float(breakeven_at_r), "cost_model": cost_model,
        "use_cache": bool(use_cache), "refresh_cache": bool(refresh_cache),
    })
    out_path = out_name if os.path.isabs(out_name) else os.path.join(HERE, out_name)
    st.caption("command:")
    st.code(" ".join(build_command(newcfg, out_path)), language="powershell")
    envs = env_knobs(newcfg)
    if envs:
        st.caption("env knobs (defaults are omitted):")
        st.code("\n".join(f"{k}={v}" for k, v in envs.items()), language="text")
    if submitted:
        with st.spinner("running backtest.py - a 20y fetch plus one pass per "
                        "year can take minutes ..."):
            try:
                ok, log, secs, cmd, used = run_backtest(newcfg, out_path)
            except subprocess.TimeoutExpired:
                ok, log, secs, cmd, used = (False, f"timed out after "
                                            f"{RUN_TIMEOUT}s", RUN_TIMEOUT,
                                            [], envs)
        st.session_state["run_result"] = {
            "ok": ok, "log": log, "secs": secs, "cmd": cmd, "env": used,
            "out": out_path}
        if ok:
            st.success(f"finished in {secs:.0f}s -> "
                       f"{os.path.basename(out_path)}")
            save_ui_settings(newcfg)
        else:
            st.error(f"backtest failed after {secs:.0f}s - log below")
    res = st.session_state.get("run_result")
    if res:
        with st.expander("run log", expanded=not res["ok"]):
            st.text((res["log"] or "")[-12000:])
    st.divider()

    p1, p2 = st.columns(2)
    with p1:
        st.markdown("**presets** (saved settings, one click to reload)")
        presets = load_presets()
        name = st.text_input("preset name", key="preset_name")
        bc1, bc2 = st.columns(2)
        if bc1.button("save current", key="preset_save"):
            if not name.strip():
                st.warning("give the preset a name")
            else:
                presets[name.strip()] = newcfg
                save_presets(presets)
                st.success(f"saved preset {name.strip()!r}")
        names = sorted(presets)
        if names:
            pick = st.selectbox("load preset", names, key="preset_pick")
            lc1, lc2 = st.columns(2)
            if lc1.button("load", key="preset_load"):
                merged = dict(DEFAULT_CFG)
                merged.update(presets[pick])
                save_ui_settings(merged)
                st.session_state.pop("rep_pick", None)
                st.success(f"loaded {pick!r} - switch tabs to see it applied")
                st.rerun()
            if lc2.button("delete", key="preset_del"):
                presets.pop(pick, None)
                save_presets(presets)
                st.success(f"deleted {pick!r}")
                st.rerun()
    with p2:
        st.markdown("**screen settings** (this dashboard itself)")
        show_rationale = st.checkbox("show the rationale log by default",
                                     bool(cfg["show_rationale"]))
        compact = st.checkbox("compact tables", bool(cfg["compact"]))
        max_rows = st.number_input("max rows per table (0 = all)", 0, 5000,
                                   int(cfg["max_rows"]), 50)
        views = ["Backtest", "Provenance", "Compare", "Live trades", "Manager"]
        default_view = st.selectbox("default view on open", views,
                                    index=views.index(cfg.get("default_view",
                                                              "Backtest")))
        ui = dict(newcfg)
        ui.update({"show_rationale": show_rationale, "compact": compact,
                   "max_rows": int(max_rows), "default_view": default_view,
                   "run_result": None})
        if st.button("save screen settings", key="ui_save"):
            save_ui_settings(ui)
            st.success("saved - they load again next time you open the page")
        st.caption(f"settings file: `{os.path.basename(SETTINGS_PATH)}`  |  "
                   f"presets: `{os.path.basename(PRESETS_PATH)}`")
    st.divider()

    st.markdown("**report files** (what the Backtest view can show)")
    reports = list_reports()
    if not reports:
        st.caption(f"no files match `{REPORT_GLOB}`")
    else:
        st.dataframe(pd.DataFrame([{
            "file": os.path.basename(p),
            "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(m)),
            "windows": len(report_windows(payload)),
        } for p, m, payload in reports]), hide_index=True)
        victims = st.multiselect(
            "delete report files", [os.path.basename(p) for p, _, _ in reports],
            key="del_pick")
        sure = st.checkbox("yes, delete these files from disk", key="del_sure")
        if st.button("delete selected", key="del_go") and sure and victims:
            for p, _, _ in reports:
                if os.path.basename(p) in victims:
                    try:
                        os.remove(p)
                    except OSError as exc:
                        st.warning(f"{os.path.basename(p)}: {exc}")
            st.session_state.pop("rep_pick", None)
            st.success(f"deleted {len(victims)} file(s)")
            st.rerun()


def bar_cache_stats():
    """bars_cache.db coverage (read-only) - the provenance view's proof."""
    try:
        import bar_cache

        return bar_cache.stats()
    except Exception as exc:                     # missing module/file, etc.
        return {"exists": False, "rows": 0, "tickers": 0, "size_mb": 0.0,
                "error": f"{type(exc).__name__}: {exc}", "path": "-"}


def view_provenance(cfg):
    """Where every number comes from - and every known way it can be wrong."""
    st.subheader("Where these numbers come from")
    st.markdown(
        "1. **Universe** - `scanner_query.query_stage1_universe()` runs ONE "
        "server-side TradingView screener query over the whole US market "
        "(price >= $15, market cap >= $1B, avg volume >= 1M) - the same call "
        "the live funnel makes.\n"
        "2. **Bars** - `history_service` -> the local `tradingview-mcp` server "
        "-> Yahoo chart `interval=1d`. Split-adjusted, dividends **not** "
        "adjusted. `bar_cache.py` stores those exact bars, so a re-run fetches "
        "nothing new.\n"
        "3. **Gates** - `stage1_filter.filter_row` and "
        "`stage2_precision.stage2_evaluate` are *called*, not re-implemented: "
        "the same code the live funnel runs, per historical bar.\n"
        "4. **Trades** - `replay()` applies the live rules: next-session "
        "breakout through the coil top, gap-open = skip, stop 1.5xATR, target "
        "2.5R, one position per ticker, optional trailing stop.")
    stats = bar_cache_stats()
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("cached bars", f"{stats.get('rows') or 0:,}")
    c2.metric("cached tickers", stats.get("tickers") or 0)
    c3.metric("cache size", f"{stats.get('size_mb') or 0} MB")
    c4.metric("history covered", f"{stats.get('oldest') or '-'} -> "
                                 f"{stats.get('newest') or '-'}")
    if not stats.get("exists"):
        st.info("No bars_cache.db yet - the first live run creates it. "
                "Without it every run re-fetches every ticker through the MCP.")
    else:
        st.caption(f"`{stats.get('path')}`  (per-span TTL "
                   f"{os.environ.get('BAR_CACHE_TTL_DAYS', '3')} days; "
                   f"`python bar_cache.py --stats` for the raw numbers)")
    reports = list_reports()
    if not reports:
        st.warning("no report on disk yet - run one from the Manager screen")
        return
    labels = [os.path.basename(p) for p, _, _ in reports]
    pick = st.selectbox("report", labels, key="prov_pick")
    payload = reports[labels.index(pick)][2] or {}
    for rep in report_windows(payload):
        rep = rep if isinstance(rep, dict) else {}
        st.markdown(f"**window {rep.get('window', {}).get('label') or pick}**")
        if rep.get("universe"):
            st.json(rep["universe"])
        if rep.get("costs"):
            st.json(rep["costs"])
        biases = rep.get("biases") or []
        if biases:
            st.markdown("**known limitations of this simulation**")
            for line in biases:
                st.warning(line)
        else:
            st.caption("this report predates the bias block (Task 20.8) - "
                       "re-run it to see the caveats with the numbers")
    st.caption("Informational only - not financial advice.")


def compare_frame(reports):
    """One row per report/window: the numbers worth comparing side by side."""
    rows = []
    for path, _m, payload in reports:
        for rep in report_windows(payload):
            rep = rep if isinstance(rep, dict) else {}
            w, u = rep.get("window") or {}, rep.get("universe") or {}
            rows.append({
                "file": os.path.basename(path),
                "window": w.get("label") or f"{w.get('start')}..{w.get('end')}",
                "universe": u.get("mode"),
                "signals": rep.get("signals_raw", rep.get("signals", 0)),
                "in watchlist": rep.get("signals", 0),
                "capped out": rep.get("displaced_by_cap", 0),
                "trades": rep.get("closed", 0),
                "win%": (None if rep.get("win_rate") is None
                         else round(rep["win_rate"] * 100.0, 1)),
                "avg R": (None if rep.get("avg_r") is None
                          else round(rep["avg_r"], 2)),
                "total R": round(rep.get("total_r") or 0.0, 2),
                "maxDD%": round(rep.get("max_drawdown_pct") or 0.0, 2),
                "final equity": rep.get("final_equity"),
            })
    return pd.DataFrame(rows)


def view_compare(cfg):
    """Every report on disk, side by side - the year-vs-year question."""
    st.subheader("Compare runs")
    reports = list_reports()
    if not reports:
        st.info("no reports yet - run a couple from the Manager screen")
        return
    df = compare_frame(reports)
    if df.empty:
        st.info("those reports hold no windows")
        return
    st.dataframe(df, hide_index=True)
    names = [os.path.basename(p) for p, _, _ in reports]
    pick = st.multiselect("overlay equity curves", names,
                          default=names[:3], key="cmp_pick")
    fig = go.Figure()
    for path, _m, payload in reports:
        base = os.path.basename(path)
        if base not in pick:
            continue
        for rep in report_windows(payload):
            rep = rep if isinstance(rep, dict) else {}
            curve = rep.get("equity_curve") or []
            if len(curve) < 2:
                continue
            label = f"{base}:{rep.get('window', {}).get('label') or 'all'}"
            fig.add_trace(go.Scatter(x=[p.get("date") for p in curve],
                                     y=[p.get("equity") for p in curve],
                                     mode="lines", name=label))
    if fig.data:
        fig.update_layout(height=340, margin=dict(l=10, r=10, t=34, b=10),
                          title="equity curves overlaid")
        st.plotly_chart(fig, key="cmp_eq")
    else:
        st.caption("no closed trades in the selected reports - nothing to plot")
    st.caption("A year-vs-year gap is only edge if the span, universe mode, "
               "costs and trade rules match - check the `universe` column "
               "above before reading a difference as skill.")
    st.caption("Informational only - not financial advice.")


def main():
    st.set_page_config(page_title="Scanner Dashboard", page_icon="📈",
                       layout="wide")
    cfg = dict(DEFAULT_CFG)
    cfg.update(load_ui_settings())
    reports = list_reports()
    with st.sidebar:
        st.title("📈 Scanner Dashboard")
        st.caption(f"reports: {len(reports)}  |  db: "
                   f"{'found' if os.path.exists(TRADES_DB) else 'missing'}")
        views = ["Backtest", "Provenance", "Compare", "Live trades", "Manager"]
        view = st.radio("view", views,
                        index=views.index(cfg.get("default_view", "Backtest")))
        st.divider()
        st.caption("read-only by design: this screen never writes to \n"
                   "trades.db and never places an order.")
        st.caption("CLI equivalent:\n`python backtest_harness.py --live "
                   "--years 2023,2024 --limit 100`")
    if view == "Backtest":
        view_backtest(cfg)
    elif view == "Provenance":
        view_provenance(cfg)
    elif view == "Compare":
        view_compare(cfg)
    elif view == "Live trades":
        view_live(cfg)
    else:
        view_manager(cfg)


if __name__ == "__main__":
    main()