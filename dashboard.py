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

Every run is a plain `backtest.py --live ...` subprocess carrying the same env
knobs the module already reads, so anything shown here is reproducible in a
terminal (the Manager prints the exact command + env).

Run:  venv python -m streamlit run dashboard.py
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

HERE = os.path.dirname(os.path.abspath(__file__))
REPORT_GLOB = os.environ.get("DASH_REPORT_GLOB", "backtest_report*.json")
TRADES_DB = os.environ.get("DASH_TRADES_DB", os.path.join(HERE, "trades.db"))
PRESETS_PATH = os.path.join(HERE, "dashboard_presets.json")
SETTINGS_PATH = os.path.join(HERE, "dashboard_settings.json")
RUN_TIMEOUT = int(os.environ.get("DASH_RUN_TIMEOUT", "2400"))
BACKTEST_PY = os.path.join(HERE, "backtest.py")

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
}

DEFAULT_CFG = {
    "limit": 15, "span": "20y", "warmup": 260, "step": 1,
    "capital": 100000.0, "risk_pct": 0.01, "max_hold": 60,
    "tickers": "", "years": "2023,2024", "year": "",
    "date_from": "", "date_to": "",
    "min_price": 15.0, "min_vol": 1000000.0, "min_mcap": 1e9,
    "adx_min": 20.0, "adr_min": 3.0, "mansfield_window": 252,
    "max_coil_pct": 0.0, "trigger_sessions": 1,
    "stop_atr": 1.5, "target_r": 2.5,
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


def build_command(cfg, out_path):
    """The exact CLI this screen would run - shown to the user verbatim."""
    cmd = [sys.executable, BACKTEST_PY, "--live", "--json", out_path,
           "--quiet", "--limit", str(cfg["limit"]), "--span", cfg["span"],
           "--warmup", str(cfg["warmup"]), "--step", str(cfg["step"]),
           "--capital", str(cfg["capital"]), "--risk", str(cfg["risk_pct"]),
           "--max-hold", str(cfg["max_hold"])]
    if str(cfg.get("tickers") or "").strip():
        cmd += ["--tickers", cfg["tickers"].strip()]
    if str(cfg.get("years") or "").strip():
        cmd += ["--years", cfg["years"].strip()]
    elif str(cfg.get("year") or "").strip():
        cmd += ["--year", str(cfg["year"]).strip()]
    elif str(cfg.get("date_from") or "").strip():
        cmd += ["--from", cfg["date_from"].strip(),
                "--to", str(cfg.get("date_to") or "").strip()]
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
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("signals", rep.get("signals", 0))
    c2.metric("trades", f"{rep.get('closed', 0)} closed",
              f"{rep.get('open', 0)} open")
    c3.metric("win rate", _fmt_pct(rep.get("win_rate")))
    c4.metric("avg R", _fmt_r(rep.get("avg_r")))
    c5.metric("total R", _fmt_r(rep.get("total_r")))
    c6.metric("max drawdown",
              _fmt_pct(((rep.get("max_drawdown_pct") or 0) / 100.0)))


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
    render_metrics(rep)
    fig = equity_chart(rep)
    if fig:
        st.plotly_chart(fig, key=f"eq_{key}")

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
    st.caption("every field maps to a real `backtest.py` flag or env knob; "
               "the exact command + env are shown before you run it, so "
               "anything here is reproducible in a terminal.")
    spans = ["2y", "5y", "10y", "20y", "30y"]
    with st.form("run_form"):
        c1, c2, c3 = st.columns(3)
        with c1:
            st.markdown("**universe / window**")
            limit = st.slider("universe limit (today's top-mcap names)", 3, 100,
                              int(cfg["limit"]))
            tickers = st.text_input("explicit tickers (overrides scanner)",
                                    cfg["tickers"],
                                    help="e.g. AAPL,MSFT,NVDA")
            years = st.text_input("years (comma separated)", cfg["years"],
                                  help="e.g. 2015,2016,2019 - one fetch, "
                                       "one pass per year")
            year_sp = st.text_input("single year", cfg["year"])
            span = st.selectbox("span (history fetched once)", spans,
                                index=spans.index(cfg["span"]))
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
                help="1 = next session only (the original rule)")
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
        out_name = st.text_input("write report to",
                                 f"backtest_report_{time.strftime('%Y%m%d_%H%M%S')}.json")
        submitted = st.form_submit_button("Run backtest", type="primary")
    newcfg = dict(cfg)
    newcfg.update({
        "limit": limit, "tickers": tickers, "years": years, "year": year_sp,
        "span": span, "date_from": date_from, "date_to": date_to,
        "adx_min": adx_min, "adr_min": adr_min, "min_price": min_price,
        "min_vol": min_vol, "min_mcap": min_mcap * 1e9,
        "mansfield_window": mansfield_window, "max_coil_pct": max_coil_pct,
        "trigger_sessions": trigger_sessions, "stop_atr": stop_atr,
        "target_r": target_r, "risk_pct": risk_pct, "max_hold": max_hold,
        "warmup": warmup, "step": step,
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
        views = ["Backtest", "Live trades", "Manager"]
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
        views = ["Backtest", "Live trades", "Manager"]
        view = st.radio("view", views,
                        index=views.index(cfg.get("default_view", "Backtest")))
        st.divider()
        st.caption("read-only by design: this screen never writes to \n"
                   "trades.db and never places an order.")
        st.caption("CLI equivalent:\n`python backtest.py --live --years 2023,2024 "
                   "--limit 15`")
    if view == "Backtest":
        view_backtest(cfg)
    elif view == "Live trades":
        view_live(cfg)
    else:
        view_manager(cfg)


if __name__ == "__main__":
    main()