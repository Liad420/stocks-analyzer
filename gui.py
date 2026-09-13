"""
gui.py — desktop control panel (Phase 8, Task 8.10)
===================================================
A small tkinter window that drives the existing pipeline without a console:

  * one tab per screener in watchlists.WATCHLISTS (Main / Pullback / Highvol)
    plus a Custom tab — type any tickers, press Scan;
  * "Scan now" runs the REAL pipeline (main.run_once) in a worker thread —
    this file holds no business logic, it only wires buttons to it;
  * "Preview" resolves a screener live so you can see its tickers first;
  * the Telegram command listener runs alongside (thread), so /list /arm
    /dismiss work from the phone while the window is open;
  * the scheduler (SCAN_TIMES scans + MONITOR_TIMES intraday breakout
    checks, Task 8.6) keeps running while the window is open;
  * the log panel streams every module log line (discover:, monitor:, bot:…).

Run:
    python gui.py                                   # with console
    Start Stocks Analyzer.vbs                       # double-click, no console

Closing X asks: Minimize (bot + scheduler stay online) or Quit (everything
stops). There is deliberately no invisible background mode — the window IS
the process.
"""
from __future__ import annotations

import logging
import os
import queue
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import messagebox, ttk

import main
import telegram_bot
from watchlists import WATCHLISTS, get_watchlist

log = logging.getLogger("gui")

TAB_TITLES = {"main": "Main", "pullback": "Pullback (strict)",
              "highvol": "High Vol",
              "stage2": "Stage 2", "squeeze": "Squeeze", "pocket": "Pocket",
              "vcp": "VCP", "leaders": "Leaders", "spring": "Spring",
              "power": "Power"}

_LOG_Q: "queue.Queue[str]" = queue.Queue()


class QueueLogHandler(logging.Handler):
    """Push formatted log records onto a queue; the UI drains it via after().

    Thread-safe by design: worker threads only touch the queue, never the
    Tk widget tree.
    """

    def __init__(self, q: "queue.Queue[str]") -> None:
        super().__init__()
        self.q = q
        self.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s",
            datefmt="%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.q.put_nowait(self.format(record))
        except Exception:                     # never let logging kill the UI
            pass


class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title("Stocks Analyzer")
        root.geometry("880x600")
        root.minsize(720, 480)

        self.preview_lbl: dict[str, tk.StringVar] = {}
        self.last_scan: dict[str, tk.StringVar] = {}
        self.scan_buttons: list[ttk.Button] = []
        self.scanning = False
        self.scan_lock = threading.Lock()
        self.bot_online = False
        self.log_q = _LOG_Q          # fed by QueueLogHandler (run())

        self._build_status()
        self._build_tabs()
        self._build_log_panel()
        self._start_background_threads()
        root.after(400, self._drain_logs)

    # ------------------------------------------------------------------ UI
    def _build_status(self) -> None:
        bar = ttk.Frame(self.root, padding=(8, 6))
        bar.pack(fill="x")
        self.status = ttk.Label(bar, text="starting…")
        self.status.pack(side="left")

    def _build_tabs(self) -> None:
        nb = ttk.Notebook(self.root)
        nb.pack(fill="x", padx=8, pady=(0, 6))
        for name in WATCHLISTS:               # registry order: main first
            nb.add(self._screener_tab(nb, name),
                   text=TAB_TITLES.get(name, name.title()))
        nb.add(self._custom_tab(nb), text="Custom")

    def _screener_tab(self, nb: ttk.Notebook, name: str) -> ttk.Frame:
        f = ttk.Frame(nb, padding=12)
        title = TAB_TITLES.get(name, name.title())
        ttk.Label(f, text=f"{title} screener",
                  font=("", 12, "bold")).pack(anchor="w")
        btns = ttk.Frame(f)
        btns.pack(anchor="w", pady=6)
        scan_btn = ttk.Button(
            btns, text=f"▶  Scan {title} now",
            command=lambda: self._start_screener_scan(name, title))
        scan_btn.pack(side="left")
        self.scan_buttons.append(scan_btn)
        ttk.Button(btns, text="Preview tickers",
                   command=lambda: self._preview(name)).pack(
            side="left", padx=8)
        self.preview_lbl[name] = tk.StringVar(
            value="Press Preview to resolve this screener live at TradingView.")
        ttk.Label(f, textvariable=self.preview_lbl[name], wraplength=780,
                  justify="left", foreground="#555").pack(anchor="w", pady=(2, 4))
        self.last_scan[name] = tk.StringVar(value="")
        ttk.Label(f, textvariable=self.last_scan[name],
                  foreground="#0a7").pack(anchor="w")
        return f

    def _custom_tab(self, nb: ttk.Notebook) -> ttk.Frame:
        f = ttk.Frame(nb, padding=12)
        ttk.Label(f, text="Custom tickers",
                  font=("", 12, "bold")).pack(anchor="w")
        ttk.Label(f, text="Type tickers separated by spaces or commas, then "
                          "scan. Example:  AAPL NVDA MSFT TSLA").pack(
            anchor="w", pady=(2, 6))
        self.custom_var = tk.StringVar()
        row = ttk.Frame(f)
        row.pack(fill="x")
        ttk.Entry(row, textvariable=self.custom_var).pack(
            side="left", fill="x", expand=True)
        scan_btn = ttk.Button(row, text="▶  Scan these",
                              command=self._scan_custom)
        scan_btn.pack(side="left", padx=(8, 0))
        self.scan_buttons.append(scan_btn)
        ttk.Button(f, text="Fill with test pair (AAPL, NVDA)",
                   command=lambda: self.custom_var.set("AAPL, NVDA")).pack(
            anchor="w", pady=6)
        self.last_scan["custom"] = tk.StringVar(value="")
        ttk.Label(f, textvariable=self.last_scan["custom"],
                  foreground="#0a7").pack(anchor="w")
        return f

    def _build_log_panel(self) -> None:
        ttk.Label(self.root, text="Log").pack(anchor="w", padx=8)
        frame = ttk.Frame(self.root)
        frame.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.log_text = tk.Text(frame, height=10, state="disabled",
                                wrap="none", font=("Consolas", 9))
        sb = ttk.Scrollbar(frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)

    # ------------------------------------------------- background threads
    def _start_background_threads(self) -> None:
        if os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"):
            threading.Thread(target=telegram_bot.run_listener,
                             name="telegram-bot", daemon=True).start()
            self.bot_online = True
        else:
            log.warning("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not set — "
                        "bot listener disabled")
        threading.Thread(target=self._scheduler_worker, daemon=True,
                         name="scheduler").start()

    def _scheduler_worker(self) -> None:
        """main.py --loop behavior in the GUI: scans at SCAN_TIMES plus the
        Task 8.6 intraday breakout checkpoints at MONITOR_TIMES, forever."""
        universe = self._resolve_default_universe()
        while True:
            target, kind = main.next_event(datetime.now())
            log.info("scheduler: next %s %s",
                     kind, target.strftime("%a %H:%M"))
            time.sleep(max(1.0, (target - datetime.now()).total_seconds()))
            if self.scanning:
                log.warning("scheduler: scan already running — skipped")
            elif kind == "scan":
                log.info("scheduler: running scheduled scan")
                self._launch_scan("Scheduled", universe,
                                  self.last_scan.get("custom"))
            else:
                log.info("scheduler: running intraday breakout checkpoint")

                def worker():
                    with self.scan_lock:
                        try:
                            main.monitor_only(dry_run=False)
                        except Exception:
                            log.exception("breakout checkpoint failed")

                threading.Thread(target=worker, daemon=True,
                                 name="breakout-check").start()
            time.sleep(main.POLL_SEC)

    def _resolve_default_universe(self) -> list[str] | None:
        """Mirror main.py: .env WATCHLIST, else 'main' screener, else top-100."""
        env = [t.strip().upper() for t in
               os.getenv("WATCHLIST", "").split(",") if t.strip()]
        if env:
            return env
        try:
            tickers = get_watchlist("main")
            log.info("main screener resolved: %d tickers", len(tickers))
            return tickers
        except Exception as exc:
            log.warning("main screener failed (%s) — top-100 fallback", exc)
            return None

    # ------------------------------------------------------------ scanning
    def _start_screener_scan(self, name: str, title: str) -> None:
        if self.scanning:
            messagebox.showinfo(
                "Stocks Analyzer", "A scan is already running — wait for it.")
            return
        try:
            tickers = get_watchlist(name)   # resolve the screener live
        except Exception as exc:
            messagebox.showerror(
                "Stocks Analyzer",
                f"Could not resolve the {title} universe:\n{exc}")
            return
        self._launch_scan(title, tickers, self.last_scan[name])

    def _scan_custom(self) -> None:
        if self.scanning:
            messagebox.showinfo(
                "Stocks Analyzer", "A scan is already running — wait for it.")
            return
        seen, tickers = set(), []
        for tok in self.custom_var.get().replace(",", " ").split():
            t = tok.strip().upper()
            if t and t not in seen:
                seen.add(t)
                tickers.append(t)
        if not tickers:
            messagebox.showinfo("Stocks Analyzer",
                                "Type at least one ticker first.")
            return
        self._launch_scan("Custom", tickers, self.last_scan["custom"])

    def _launch_scan(self, label: str, tickers: list[str] | None,
                     last_var: tk.StringVar) -> None:
        self.scanning = True
        for b in self.scan_buttons:
            b.state(["disabled"])
        log.info("scan requested: %s (%s tickers)", label,
                 len(tickers) if tickers else "full top-100 universe")
        self._scan_in_thread(label, tickers, last_var)

    def _scan_in_thread(self, label: str, tickers: list[str] | None,
                        last_var: tk.StringVar | None) -> None:
        def worker():
            with self.scan_lock:
                try:
                    main.run_once(dry_run=False, tickers=tickers)
                    stamp = datetime.now().strftime("%H:%M:%S")
                    if last_var is not None:
                        self.root.after(0, lambda: last_var.set(
                            f"Last scan: {stamp} — results in the log below"))
                except Exception as exc:
                    log.exception("scan failed")
                    self.root.after(0, lambda: messagebox.showerror(
                        "Stocks Analyzer", f"{label} scan failed:\n{exc}"))
                finally:
                    self.root.after(0, self._scan_finished)
        threading.Thread(target=worker, daemon=True).start()

    def _scan_finished(self) -> None:
        self.scanning = False
        for b in self.scan_buttons:
            b.state(["!disabled"])

    def _preview(self, name: str) -> None:
        var = self.preview_lbl[name]
        var.set("resolving…")

        def worker():
            try:
                tickers = get_watchlist(name)
                shown = ", ".join(tickers[:15])
                more = (f" … +{len(tickers) - 15} more"
                        if len(tickers) > 15 else "")
                text = f"{len(tickers)} tickers: {shown}{more}"
            except Exception as exc:
                text = f"preview failed: {exc}"
            self.root.after(0, lambda: var.set(text))

        threading.Thread(target=worker, daemon=True).start()

    # -------------------------------------------------------------- upkeep
    def _drain_logs(self) -> None:
        lines = []
        try:
            while True:
                lines.append(self.log_q.get_nowait())
        except queue.Empty:
            pass
        if lines:
            self.log_text.config(state="normal")
            self.log_text.insert("end", "\n".join(lines) + "\n")
            self.log_text.see("end")
            self.log_text.config(state="disabled")
        nxt, kind = main.next_event(datetime.now())
        label = "scan" if kind == "scan" else "breakout check"
        self.status.config(text=(
            f"Bot: {'🟢 online' if self.bot_online else '🔴 offline'}   •   "
            f"Next {label}: {nxt.strftime('%a %H:%M')}   •   "
            f"Scans: {', '.join(main.SCAN_TIMES)}   •   Breakout checks: "
            f"{', '.join(main.MONITOR_TIMES) or 'off'}"))
        self.root.after(500, self._drain_logs)

    def on_close(self) -> None:
        keep = messagebox.askyesno(
            "Stocks Analyzer",
            "Minimize to the taskbar and keep running?\n\n"
            "Yes — the Telegram bot stays online and scheduled scans continue\n"
            "No — quit everything (bot goes offline until you reopen)")
        if keep:
            self.root.iconify()
            log.info("minimized to taskbar — bot still online")
        else:
            log.info("quit requested — bot goes offline")
            self.root.destroy()


def run() -> None:
    main.setup_logging()
    if sys.stderr is None:            # pythonw: no console attached
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    logging.getLogger().addHandler(QueueLogHandler(_LOG_Q))
    root = tk.Tk()
    app = App(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    log.info("control panel opened")
    root.mainloop()


if __name__ == "__main__":
    run()
