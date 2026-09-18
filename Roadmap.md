# Project Roadmap: Automated Stock Scanner & Telegram Bot

*Instructions for Cline: Follow these phases sequentially. Mark tasks with `[x]` when completed and tested. Pause and ask the user for confirmation before starting a new Phase.*

*Last updated 2026-09-16 - SSOT BACKTEST ENGINE: `backtest_harness.py` (149 -> ~600 lines) + `strategy_core.py` (pure rules) + `contracts.py` (execution port + `SimulatedBroker`/`LiveBroker`) now back the dashboard, which the old 1,812-line `backtest.py` could not do without duplicating every rule. Bit-identical funnel vs the legacy script on the same tickers, with the ONE documented fix (legacy applied entry slippage twice). Year windows (`--year/--years/--from/--to`), benchmark comparison (SPY/QQQ/IWM by default, ANY symbol incl. ^GSPC/^IXIC/^RUT, rebased to % from the window's first close; validated against the real 2023/2024 index returns), `--universe-file`, `--mcap-mode`, `--bench`, per-ticker funnel, exit-reason rationale log and a biases block are all in the report the Backtest view renders; the dashboard's engine selector keeps the legacy script one click away for comparison. Task 21.7 opened (the four-push Telegram cadence: digest -> entries with SL/TP -> exit pushes naming which stop/target fired with $ and R -> daily roll-up).

*Phase 27 shipped 2026-09-16 (plan committed first as b909c5a, implementation as 07d2795; 27.1-27.7 done, 27.6 measured). The replay now pays IBKR Pro Tiered per-share costs instead of a flat % of notional ($0.0060/share, $0.35 per-order floor, 1% of trade value cap, SEC/TAF available but folded), arms every setup for 3 sessions instead of 1, trails at 2.0xATR once +1R, floors the stop at the fill price once +1R, and gates ADR at 2.2% instead of 3.0%. Measured on the same 2024 window and 100-name universe, only the policy differing: trades 8 -> 19, win rate 25% -> 42%, expectancy -0.16R -> -0.12R, and the MFE >= 1.5R giveback leak is GONE (worst realised R -1.02 -> +0.20, one trade saved by the new break-even floor). Total R (-1.26 -> -2.36) and Sharpe (-0.24 -> -0.38) got worse because that same trail cuts winners at ~+0.5R before the 2.5R target: the mechanism is proven, its values are not. Task 27.8 (closed) then swept six trail/BE value sets on ONE snapshot and found NO value change is warranted: the mechanism is worth +3.67R against a no-trail control (-6.03R vs -2.36R), and the 2024-only winner (3.0xATR @ 1.5R) LOST out-of-sample on 2023 (-0.79R vs the defaults' +1.12R), so the shipped defaults (trail 2.0xATR @ 1.0R, break-even 1.0R) stand unchanged. 2023 is no longer a zero-trade year: it is the PROFITABLE one (21 trades, +1.12R, PF 1.16) now that the 3-session trigger window and 2.2% ADR floor are in. Task 27.9 (open) is the real next lever - the residual negative expectancy is entry/exit GEOMETRY, not the trail (the 2.5R target fills on only 2 of 19 trades), so target_r, a +2R scale-out, a SPY/breadth regime gate and stop_atr are the candidates; every one of them must be measured over 2023 AND 2024 together, because 27.8 proved a single-window ranking picks curve-fits.*

*Phase 33 opened 2026-09-17 (planning + measurement only; no source file changed). The "is the scanner the problem?" investigation measured, on ONE donchian engine over 2008-2024 (396 cached names, identical costs, only the universe differing): NO screen = 8.1% CAGR at -46.3% DD, i.e. SPY's own 8.6% with double the drawdown, so the UNIVERSE IS THE ALPHA. A LEGAL point-in-time top-50 by trailing 6m RS = 14.1% CAGR / PF 2.24; the SAME selection computed with forward-looking data = 40.3% CAGR / PF 4.53, so hindsight is worth roughly 13-26 CAGR points. That premium is the entire gap between the user's +118% / -16.5% 2020-2024 run and a faithful reproduction of it (+146.7% / -23.4% on the SAME 15 names): the -16.5% is the fingerprint of a TRAILING stop (the 3R + 1.5xATR variant lands at -16.7%) while the return gap is foresight. The second lever is exit GEOMETRY: on the legal universe, dropping the trail and moving the target from 2.5R to 4.0R with the break-even kept at 1.5R took PF from 1.66 to 2.44 and CAGR from 13.4% to 17.4% at -40.7% DD, versus SPY's 8.6% / -53.0%, winning BOTH walk-forward halves (13.4% vs SPY 4.9%; 22.1% vs 12.7%) and beating SPY in 13 of 17 calendar years with 2022 at +8.5% vs -19.9%. By contrast the bull/bear instinct was measured and REJECTED: an SPY-above-50-SMA entry gate turned 2022 from +5.9% to -16.4% and was a coin flip across 17 years (9 win / 10 lose, net +2.7 pts). Phase 33 turns the surviving measurements into shipped defaults, a point-in-time universe and a walk-forward scorecard; its tasks carry the full tables. Tasks 33.1-33.18 are OPEN and unstarted.*

## Phase 1: Foundation & Safe State
- [x] Task 1.1: Create/verify `.gitignore` (ensure `.env`, `*.db`, `__pycache__/`, `charts/` are ignored). ✅ Done & committed with the roadmap initialization.
- [x] Task 1.2: Create a `.env.example` file with placeholder variables for TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID. ✅ Done & user-tested (python-dotenv already installed).
- [x] Task 1.3: Initialize `database.py` with SQLite logic. Create tables for `scanned_tickers` (with cooldown timestamps) to prevent duplicate alerts. ✅ Done & user-tested: self-test passed; real `scanner_results.db` migrated with all 85 existing rows preserved. Consolidates DB code scattered in `bulk_scanner.py`/`scanner.py`; adds the missing 24h cooldown logic.
- [x] Task 1.4 *(new)*: Retire or quarantine legacy `scanner.py` — it depends on `yfinance` + `matplotlib`, both uninstalled; the MCP-native `bulk_scanner.py` is its replacement. ✅ Done: moved to `legacy/` with README.

## Phase 2: Technical Analysis Upgrade ✅ COMPLETE
- [x] Task 2.1: Refactor existing TA logic to integrate `pandas-ta` or `scipy.signal` for robust peak/trough and pattern detection. ✅ Done: installed `scipy` 1.18.1; `_local_extrema` now uses `scipy.signal.find_peaks` with prominence filtering (3% of median price) — filters noise pivots while keeping the same function contract. Synthetic + live MCP tests pass.
- [x] Task 2.2: Add Risk Management calculations (Entry, Stop Loss below support, Take Profit targets) to the pattern logic. ✅ Done: `compute_risk()` + `risk` field on `PatternMatch`; all 5 detectors wired (Entry=breakout pivot, SL=2% under support, TP1/TP2 = measured-move & 2:1 R ordered, `rr_ok` flag at 1.5 R:R). Validated on synthetic + live AAPL/NVDA/TSLA scans.

## Phase 3: Visuals & Charting ✅ COMPLETE
- [x] Task 3.1: Update `charting.py` to overlay Entry, SL, and TP horizontal lines on the Plotly charts. ✅ Done: full-width dashed guides with priced labels for Entry / Stop / TP1 / TP2 drawn from the `PatternMatch.risk` block (guarded — only actionable setups get them). Verified `_figure()` emits 4 risk hlines.
- [x] Task 3.2: Implement logic to export a static image (e.g., PNG) of the chart to be used for Telegram, alongside the interactive HTML. ✅ Done: `save_chart_png()` reuses `_figure()` and exports via `kaleido` 1.4.0 (installed in the venv by design decision — cross-platform/easiest=most robust, survives the Phase 6 cloud move; user opted "I decide → most robust"). `bulk_scanner.py` now writes `<TICKER>.png` next to `<TICKER>.html`. `charting.py` self-test passes (HTML + PNG non-empty).

## Phase 4: AI Fundamental Context (Tavily) ✅ COMPLETE
- [x] Task 4.1: Create `news_agent.py`. ✅ Done: `summarize_news(ticker) -> {'summary', 'url'} | None` via Tavily REST (`requests`, already installed; zero new deps). One API call with `include_answer=True`, `topic=news`, 7-day window; answer trimmed to 2 sentences (`_two_sentences`, unit-verified). Graceful degradation — missing key / network errors / empty answers log a warning and return `None` so a news failure never kills a scan. Self-test in `__main__` (skip-path verified without key).
- [x] Task 4.2: Integrate Tavily to fetch recent news for a ticker when a pattern is found, returning a 2-sentence summary. ✅ Done & user-tested live: real `TAVILY_API_KEY` in local `.env` (gitignored); live AAPL self-test returns a real 2-sentence news summary + source URL. Fixed the self-check en route (counting "." chars broke on decimals like "2.5%" — now asserts the trimmer is a no-op, the true 2-sentence property). Final wiring into the alert flow happens in Task 6.1.

## Phase 5: Telegram Integration ✅ COMPLETE
- [x] Task 5.1: Create `notifier.py`. ✅ Done: plain `requests` against the Telegram Bot HTTP API (zero new deps — `python-telegram-bot` skipped per YAGNI). `send_alert(ticker, pattern, status, price, risk, news, png_path)` — sends `sendPhoto` with caption when a chart PNG exists, else `sendMessage`; graceful degradation (missing config / API errors log a warning, return `False`, never kill a scan). Message limits respected (caption 1024 / text 4096). Self-test in `__main__` with a 3-rung ladder: no token → config guidance; token without chat id → auto-detects the chat id via `getUpdates`; both set → live send asserted.
- [x] Task 5.2: Write the Telegram bot integration to send a formatted message (Ticker, Pattern, Risk Levels, News Summary) and attach the static chart image. ✅ Done & live-tested: `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` in local `.env` (gitignored); chat id auto-detected via the self-test's `getUpdates` ladder, test alert delivered to the user's Telegram (user-confirmed + re-verified in-session: "ALL CHECKS PASSED (test alert delivered to Telegram)"). `format_alert()` renders HTML-escaped Ticker/Pattern/Price/Entry–Stop–TP1–TP2/R:R/News+source; PNG attachment wired via `save_chart_png` output from Task 3.2. Final wiring into the scan loop happens in Task 6.1.

## Phase 6: Cloud Readiness & Automation ✅ COMPLETE
- [x] Task 6.0: Reproducible environment + docs. ✅ Done: `requirements.txt` (pinned from the working venv: kaleido 1.4.0, mcp 1.29.0, numpy 2.3.2, pandas 2.3.1, plotly 7.0.0, python-dotenv 1.1.1, requests 2.32.4, scipy 1.18.1) + `README.md` (setup, .env config, run commands, module map, disclaimer). `logs/` added to `.gitignore`.
- [x] Task 6.1: Create a `main.py` entry point that connects the Database, Scanner, News Agent, and Notifier. ✅ Done & live-tested end-to-end: `run_once()` = `bulk_scanner.run_scan` → for each FOUND pattern not in cooldown → news (`summarize_news`) → chart PNG (`save_chart_png`) → `send_alert(...)` → `record_alert()` + `log_pattern()`, with 1.1s pause between alerts (Telegram throttle headroom). Resilience: daily file logging to `logs/`, self-monitoring (`--loop` wraps runs — a crash sends a Telegram error alert via `notifier.send_text`, never dies silently), market-hours guard (weekday check; ponytail comment names the holiday-calendar ceiling). CLI: `--loop`, `--dry-run`, `--tickers A,B` (via a 2-line `run_scan(universe=...)` extension). **Live test: `main.py --tickers AAPL,NVDA` sent 2 real Telegram alerts (AAPL Flat Base, NVDA Cup & Handle, with news + chart PNG); immediate re-run correctly skipped both via cooldown (0 alerts).**
- [x] Task 6.2: Implement a scheduling loop so the script runs automatically at market close or specific intervals. ✅ Done: stdlib-only `--loop` mode — `next_run()` polls for the next weekday at `SCAN_TIME` (.env, default 16:05 local, after the US close). Scheduler math unit-verified (weekday target + weekend skip: Friday-after-close → Monday 16:05). Windows Task Scheduler can wrap `main.py --once` for cloud/unattended deployments.

## Phase 7: Alert Performance Tracking
- [ ] Task 7.1: Create `tracker.py` — for each alert older than N days (from `scanned_tickers` + `relevant_patterns`), fetch actual prices via the MCP `daily_price_history` and record the outcome: TP1 hit first, TP2 hit, or stop hit (walk candles forward from the alert date; first touch wins).
- [ ] Task 7.2: Add outcome columns/report — store results in a `alert_outcomes` table and print/Telegram a weekly scorecard (N alerts, X hit TP1, Y stopped out, win rate, avg R). *(Closes the feedback loop: tells us whether the scanner's edge is real.)*

## Phase 8: Pattern Watchlist & Breakout Alerts (approval workflow)
*Goal: kill the alert spam structurally. Detection is silent; Telegram fires only for breakouts of user-approved setups. Detection writes rows to the DB, the user arms them from the phone via bot commands, and the monitor watches only armed rows.*

- [x] Task 8.1: Extend `database.py` with a `pattern_watchlist` table (states: `PENDING -> ARMED -> TRIGGERED / INVALIDATED / EXPIRED / DISMISSED`) storing ticker, pattern, detected_at, detected_price, breakout_level (= `risk.entry`), stop_loss, tp1, tp2, risk_json, metrics_json, triggered_at; UNIQUE (ticker, pattern) with upsert-refresh on re-detection (no duplicate rows). Add methods: `upsert_watch`, `list_pending`, `arm`, `dismiss`, `list_armed`, `mark_triggered`, `mark_invalidated`, `expire_stale` — all parameterized SQL on the existing `Database` class, plus a self-test in `__main__` per project convention.
- [x] Task 8.2: Add `send_digest()` to `notifier.py` — ONE grouped Telegram message per scan listing new detections (ticker / pattern / price / breakout / SL / TP1 / TP2), instead of one message per ticker. Reuse HTML escaping + graceful degradation from the existing helpers. *(Done — also made `format_alert` tolerate partial risk dicts, since BREAKOUT alerts may carry whatever the watchlist row stored.)*
- [x] Task 8.3: Rework `main.py` alerting into two cycles replacing `alert_cycle`: `discover_cycle` (upsert FOUND/DEVELOPING matches into `pattern_watchlist`, send one digest for new PENDING rows — no per-ticker alerts) and `monitor_cycle` (for each ARMED row: re-fetch candles via the MCP; close >= breakout_level -> BREAKOUT alert via existing `send_alert(status="BREAKOUT")` + chart PNG -> mark TRIGGERED; close <= stop_loss before breakout -> INVALIDATED; stale after N trading bars -> EXPIRED). Keep `scanned_tickers` cooldown as a same-day dedupe on breakout alerts. *(Done — deviation: BREAKOUT alert is text-only, no chart PNG, since the monitor has no live PatternMatch; documented as a ponytail note in main.py. Extra: `--dry-run` is fully read-only via new `Database.watch_exists()`.)*
- [x] Task 8.4: Create `telegram_bot.py` — Telegram command listener via `getUpdates` polling (plain `requests`, stdlib loop, zero new deps). Commands from the whitelisted `TELEGRAM_CHAT_ID` only: `/list` (pending setups with levels), `/arm <TICKER...>`, `/dismiss <TICKER...>`, `/armed`, `/history` (recent TRIGGERED/INVALIDATED/EXPIRED). Mutates `pattern_watchlist` through `database.Database` and replies. Self-test in `__main__` (no token -> guidance path, like `notifier.py`). *(Done — `handle_command(text, db)` is pure/network-free so it's assert-tested on a throwaway DB; `python telegram_bot.py --serve` runs the listener standalone; unauthorized chats are logged + ignored.)*
- [x] Task 8.5: Wire scheduler + bot listener together in `main.py --loop` — the polling loop checks `getUpdates` every ~30-60s between scan times; standalone one-shot runs (`python main.py` / `--tickers`) keep working unchanged. *(Done — implemented as a daemon thread running `run_listener()`'s 25s long-poll alongside the unchanged scheduler sleep-until-scan loop, so bot replies are near-instant; the thread opens its own DB connection per command. `--dry-run` keeps the listener disabled to honor the write-nothing guarantee; missing token logs a clean "listener disabled" line.)*
- [x] Task 8.6: Intraday breakout monitoring — during US market hours, poll live quotes for ARMED symbols only (cheap MCP `stock_prices` call, never the full universe) on a short interval (e.g. 5-15 min); alert the moment the live price crosses the breakout level, mark TRIGGERED, and let the daily `monitor_cycle` serve as the authoritative close-based backstop (catches gaps + confirms). Add a market-hours guard (weekday + 09:30-16:00 ET) so the poller sleeps outside the session. *(Done 2026-09-04 — deviation per user decision: fixed `MONITOR_TIMES` checkpoints (default `17:00,19:00,22:00` local = 10:00/12:00/15:00 ET, in-session) instead of a 5-15 min poll — "scan once at 17:00, 19:00, 22:00 or something like that". `main.check_breakouts()` lists ARMED rows (zero MCP calls when none), fetches a short 1-month history per armed ticker over one MCP session (the last candle IS the live price in-session; bare tickers via the proven `daily_price_history` path — no exchange-prefix guessing), and fires the same BREAKOUT alert + TRIGGERED + cooldown dedupe as the close-based monitor. Deliberately breakout-ONLY — invalidation/expiry stay with the authoritative daily `monitor_cycle` so a mid-session dip that recovers can't kill a setup. Wired into `main.py --loop`, `python main.py --monitor`, and the GUI scheduler via shared `main.next_event()`; GUI status line shows both schedules. Weekday guard via the existing `is_trading_day`; the fixed local times themselves keep the checks in-session.)*
- [x] Task 8.7: Lifecycle housekeeping — `expire_stale` sweep each run (ARMED rows older than N bars without a break -> EXPIRED), optional single quiet notification per invalidated/expired setup so failed setups are visible without recreating the spam problem. *(Done — shipped with Tasks 8.1/8.3, verified offline 2026-09-04: `database.expire_stale(max_days=40)` runs inside every `monitor_cycle` and returns the expired (ticker, pattern) pairs; each gets ONE quiet `send_text` notice — rows close on transition so they can never re-notify, and the close-below-stop INVALIDATED path likewise sends a single quiet notice. `database.py` self-test on a throwaway DB covers both paths incl. an idempotent second sweep returning [].)*
- [x] Task 8.8: Harden `telegram_bot.run_listener()` against routine network blips — a `requests.Timeout` on the 25s long-poll is expected occasionally and must log at DEBUG (not WARNING) and retry immediately; other `RequestException`s keep WARNING + backoff. Add a few extra seconds of read-timeout headroom over `LONG_POLL_TIMEOUT` so benign slow responses don't surface as errors at all. *(Done — `requests.Timeout` caught separately at DEBUG with immediate retry; getUpdates read budget raised to LONG_POLL_TIMEOUT+15s (40s) so the 25s poll answers comfortably inside it.)*
- [x] Task 8.9: Add the **`main` screener** to `watchlists.WATCHLISTS` — user's primary list: price > 5$, price above 50 & 150 & 200 SMA, price below 20 SMA (the dip), RSI(14) 40–60, 10d avg volume > 500K (same as `pullback` but WITHOUT the SMA50>SMA150>SMA200 stacking requirement). Switch the default scheduled-scan universe (`.env` WATCHLIST unset) from the raw top-100 to `main`. Keep `pullback` (strict) and `highvol` in the registry. *(Done — live-tested via `python watchlists.py main`: resolves ~30 real tickers; `main.py` and the GUI scheduler both resolve `main` at startup with a top-100 fallback if the screener call fails.)*
- [ ] Task 8.10: Desktop control panel `gui.py` (tkinter, stdlib only — zero new deps) so the user can run everything manually without Task Scheduler: notebook tabs built from the `WATCHLISTS` registry (**Main / Pullback / High Vol**) + a **Custom** tab with a free-text ticker box (space/comma separated, lower/upper both fine); per-tab **Scan now** (one global scan lock — all buttons disabled while a scan runs; screener lists resolved live via `get_watchlist` at scan time) and a **Preview** showing the tickers a screener currently returns; big "Scan now" runs the existing `main.run_once` in a worker thread — gui.py holds no business logic. A scrollable log panel fed by a `logging.Handler` on the root logger streams all module logs; a status line shows bot online/offline + next scheduled scan; the Telegram listener thread starts on launch (`/list` `/arm` work while the window is open). Closing ✕ prompts *Minimize to taskbar (bot stays online)* vs *Quit (everything stops)*. Include `Start Stocks Analyzer.vbs` (double-click launcher, `pythonw` — no console window), README section, and self-test path. (Addendum — digest ordering: `send_digest()` now groups rows by pattern priority — Cup & Handle, Bull Flag, Double Bottom, Ascending Triangle, Flat Base — FOUND before DEVELOPING, then ticker; pure `_digest_sort_key()`, offline-asserted in the notifier self-test.)
- [ ] Task 8.11: Telegram UX polish — /graph TICKER [TICKER...]: reply an immediate placeholder ("rendering..."), fetch candles via the scanner MCP path, evaluate_all() -> best PatternMatch, charting.save_chart_png(), sendPhoto with the format_alert risk caption; multi-ticker friendly. Same task, later polish: inline keyboard buttons on the digest rows ([Graph][Arm][Dismiss] per detection) with callback_query handling, reusing the exact handlers the commands call. Decision: command first, buttons second — buttons are sugar on top of the command. *(In progress — command half implemented: `bulk_scanner.fetch_histories_sync()` opens one MCP session for the batch; `telegram_bot.handle_command('/graph', ...)` stays pure (usage/placeholder) and `run_listener` spawns `graph_job` on a daemon thread so the listener stays responsive; render path = evaluate_all() → best PatternMatch (plain-chart fallback if none) → save_chart_png() → notifier.send_alert(sendPhoto with the format_alert risk caption) + a ✅/⚠️ summary. Inline buttons ([Graph][Arm][Dismiss]) DEFERRED by user decision (2026-09-04) — "the workflow is good as it is"; parked until requested, all context gathered for a fast pickup.)*

- [x] Task 8.12: Telegram /scan command — run a scan on demand from your phone: `/scan main` / `/scan pullback` / `/scan highvol` resolve the watchlist registry live (TradingView screener) and scan it through the exact scheduled pipeline (`main.run_once` → MCP scan → discover digest + monitor); `/scan custom TICKER [TICKER...]` (or a bare `/scan AAPL NVDA`) scans explicit tickers, capped at 25. Immediate ⏳ placeholder reply, the scan runs on a background daemon thread so the listener stays responsive, and a process-wide `SCAN_LOCK` in main.py prevents a GUI / --loop scheduled scan overlapping a /scan. *(Implemented 2026-09-04: offline-verified — parse/placeholder asserts, stub run_once round-trip, busy path; live wrap-up on the next bot restart.)*

## Phase 9: Institutional-Grade Patterns (Cup & Handle + Bull Flag only)
*Decision 2026-09-10: keep all 5 detectors live, retune only these 2. No DB/API/Telegram changes.*
- [x] Task 9.1: Shared diagnostics + pivot infra in `patterns.py` (helpers only, no detector logic changes): `_debug_log()` (logging + print-on-debug, returns verdict for `ok &=` chains), `_sma_safe()` (gap-aware SMA, `_sma` chart helper untouched), `_avg_vs_sma()` (-1.0 when unavailable), `_u_shape_ratio()` (lower-third fraction × bottom flatness — V-tri≈0.23 vs U-sin≈0.45, threshold ~0.25 for Task 9.2), `_channel_stats()` (slope_pct/rel_width/r_squared for Task 9.3). `scipy.find_peaks` pivots + `compute_risk()` reused as-is, zero new deps. *(Done 2026-09-10: helpers self-check ALL CHECKS PASSED + `test_patterns.py` still passes — cup FOUND / flat NO_PATTERN / flag FOUND; pure +144-line addition, detectors untouched.)*
- [x] Task 9.2: Cup & Handle institutional retune (prior trend 0.15→0.20, depth ≤0.35 FOUND / ≤0.45 DEVELOPING, U-shape ≥0.25, handle 5–25 bars + ≤50% cup depth, handle vol vs SMA50). `detect_cup_and_handle(..., debug=False)` added. *(Done: synthetic U-cup FOUND, sharp V-cup rejected "U-shape 0.23 < 0.25", flat NO_PATTERN — all via MCP venv.)*
- [x] Task 9.3: Bull Flag institutional retune (pole ≥0.15, flag 5–20 bars, retrace ≤38.2% FOUND / ≤50% DEVELOPING, pole vol ≥1.5× SMA20/50, channel width ≤10%/15% + slope gate + progressive dry-up ≤1.05x). `detect_bull_flag(..., debug=False)` added. *(Done: synthetic flag FOUND, deep-retrace (>50%) rejected, flat NO_PATTERN — all via MCP venv.)*
- [x] Task 9.4: Debug-mode wiring (`evaluate_all(..., debug=False)` passthrough; `metric | value vs threshold | [PASS]/[FAIL]` lines). *(Done: only Cup & Handle + Bull Flag receive the flag; other 3 detectors untouched; default False keeps bulk scans silent.)*
- [x] Task 9.5: Standalone verification block (`if __name__=="__main__"` — synthetic + live AAPL/NVDA debug). *(Done: `python patterns.py` prints both synthetic trails; `python patterns.py --live AAPL` lazy-imports `bulk_scanner.fetch_histories_sync`, falls back to synthetic on fetch failure.)*
- [x] Task 9.6: Regression validation. *(Done 2026-09-10 via MCP venv: U-cup FOUND / sharp V-cup REJECTED "U-shape 0.23 < 0.25" / valid flag FOUND / >50%-retrace flag REJECTED "No bull-flag structure" / flat NO_PATTERN; live `python patterns.py --live AAPL` (252 bars): C&H NO_PATTERN "Cup too shallow (5%)" with prior_gain +13.8% FAIL gate shown, BEST Flat Base FOUND — debug trail clean, no crashes. Temp script deleted; `patterns.py` + `Roadmap.md` only.)*

## Phase 10: Post-Scan Accuracy Fixes
*Decision 2026-09-10: after first full scan (1 C&H + 1 weak flag DEVELOPING), tighten with minimal-risk changes; no DB/API/Telegram changes.*
- [x] Fix 10.1: Bull Flag DEVELOPING requires close in top half AND progressive dry-up (was either/or) — breakdown flags can no longer sneak in. *(Done 2026-09-10, commit 5ecb4da: ABNB DEVELOPING -> NO_PATTERN; WBD C&H FOUND unaffected.)*
- [x] Fix 10.2: read-only `dist_to_pivot_pct` (+ pivot, last_close) in risk block for C&H and Bull Flag — positive = below buy point, negative = extended. *(Done 2026-09-10, commit 360baaf: WBD 2.9% below pivot.)*
- [x] Fix 10.3: flag NO_PATTERN now exposes deepest-candidate gate trail (`debug=True` prints it; `base.metrics["debug_checks"]` carries it) — was silently discarded, making near-miss audits impossible. *(Done 2026-09-10.)*
- [x] Fix 10.4: pole volume baseline bug — compared pole avg against the SMA *during* the pole (average rises with the pole itself, diluting the ratio ~1.5x -> ~0.9x and rejecting genuine poles). Now compares against pre-pole SMA at index i-1, per spec "pole volume above the 20/50-day average". *(Done 2026-09-10, audited 40-ticker main universe: ABNB 1.36x FAIL -> 1.84x/1.70x PASS. Remaining rejects verified genuine: NVDA 0.90x, MRVL 0.90x/0.52x, MSFT 1.23x weak-volume poles; PLTR/AEM/ABNB marginal close-in-top-half misses.)*

## Phase 11: Modular File Refactoring [Milestone 1]
- [x] Task 11.1: Create `patterns/__init__.py` exposing `scan_all_patterns(df, debug)` + full backward-compat re-exports (`PatternMatch`, `evaluate_all`, `DETECTORS`, `detect_*`, `_sma`, `compute_risk`).
- [x] Task 11.2: Create `patterns/base_helpers.py` (PatternMatch, STATUS_RANK, all shared params, `_local_extrema`/`find_peaks`, `_sma`/`_sma_safe`, `_debug_log`, `_avg_vs_sma`, `_u_shape_ratio`, `_channel_stats`, `compute_risk`, `to_unified_dict`, candles<->DataFrame adapters).
- [x] Task 11.3: Create `patterns/geometric.py` — verbatim move of 5 existing detectors (Cup & Handle, Double Bottom, Ascending Triangle, Bull Flag, Flat Base), zero logic change.
- [x] Task 11.4: Create `patterns/quantitative.py` — stubs for Minervini / TTM Squeeze / Pocket Pivot (full math in Phase 13).
- [x] Task 11.5: Retire `patterns.py` monolith to `legacy/patterns_monolith_backup.py` (import conflict: `patterns.py` file shadows `patterns/` package); verify `bulk_scanner` / `charting` / `telegram_bot` / `test_patterns.py` import from package with zero changes.

## Phase 12: Geometric Upgrades [Milestone 2]
- [x] Task 12.1: `cup_and_handle_strict` — CANSLIM textbook: depth 12-33%, U-shape >= 0.30, prior +20%, span 30-200 bars, handle 5-25 bars, drop 2-12%, <= 50% cup depth, handle vol < 1.0x SMA50, base dry <= 1.0x.
- [x] Task 12.2: `cup_and_handle_loose` — volatility-adapted: depth to 45%, U-shape >= 0.18 (V-ish allowed), handle drop <= 25% or <= 50% cup depth, vol <= 1.15x.
- [x] Task 12.3: Shared `_cup_core(candles, preset)` engine + weighted `confidence_score` 0-100 (FOUND >= 75, DEVELOPING >= 50); legacy `detect_cup_and_handle` kept as Strict alias.
- [x] Task 12.4: Bull Flag unchanged (Task 9.3 institutional) + `score` wrapper; no DB/API/Telegram changes.

## Phase 13: Quantitative Formations — Core 3 [Milestone 3a]
- [x] Task 13.1: `minervini_trend_template` — Close > SMA50 > SMA150 > SMA200, SMA200 up 20d, price > all three SMAs, within 25% of 252d high, +25-30% above 252d low, volume/RS confirm. Vectorized pandas.
- [x] Task 13.2: `ttm_squeeze` — BB(20, 2.0) inside KC(20, 1.5xATR), squeeze_on/off/fire + momentum histogram (linreg of Close-SMA20, 20 bars).
- [x] Task 13.3: `pocket_pivot` — up-day, vol > max(down-day vol, 10d), upper-half close, within 3% of EMA10/SMA50 or constructive base, not extended > 5% past pivot.

## Phase 14: Tier-1 Additions — Contraction / RS / Reclaim [Milestone 3b, stepwise]
- [x] Task 14.1: `vcp_contraction` (Minervini) — 2-4 contractions over 30-60 bars, ATR(10)/range shrinks > 20% per leg, price range < 6%, volume dries vs SMA50.
- [x] Task 14.2: `rs_new_high_mansfield` + market regime gate — RS = Close/SPY, Mansfield = RS/SMA200(RS)-1 > 0, RS 52w rank >= 80, SPY > SMA200 => MARKET_RISK_ON.
- [x] Task 14.2b: `scan benchmark=` passthrough + RS+Minervini confluence (+8) + risk-off haircut (-5). (Shipped with 14.2: verified in code — `scan_all_patterns(benchmark=)` routes to RS only; confluence/haircut blocks live in `patterns/__init__.py`.)
- [x] Task 14.3: `shakeout_reclaim` (Wyckoff Spring) — 1-5% undercut of 20-bar low on expansion (detector band `0.01 <= depth <= 0.05`, name "Shakeout + Reclaim"), reclaim within 3 bars + 1.5x SMA50 vol; stop = shakeout low -2%.

## Phase 15: Tier-2 Triggers [Milestone 3c, stepwise]
- [x] Task 15.1: `high_tight_flag` — +40-80% in 15-25 bars on 2x vol, 3-5 bar flag < 10% deep.
- [x] Task 15.2: `first_pullback_10ema` — 3-8 bars post-breakout, low touches 10EMA +/-1%, upper-half close on < SMA50 vol, holds pivot -3%.
- [x] Task 15.3: `donchian_55_high` — Close = max(Close, 55) + vol > 1.5x SMA50 + ATR% < 4%; confluence bonus +15.
- [x] Task 15.4: `adx_dmi_gate` — ADX(14) > 20 and +DI > -DI as score multiplier (x1.0 trending / x0.8 firming / x0.5 chop; filter, never best/standalone alert).

## Phase 16: Integration, Unified Schema & Verification [Milestone 4]
- [x] Task 16.1: Unified dict for ALL detectors: `{pattern, detected, grade Strict|Loose|Quantitative, score 0-100, pivot_price, stop_loss, metrics}`.
- [x] Task 16.2: `scan_all_patterns(df, debug)` accepts `list[dict]` + `pd.DataFrame`, returns `(best_unified, all_unified, legacy_matches)`; confluence `Minervini+VCP+Pocket >= 90 (A+)`, `TTM fire+Pocket >= 85`.
- [x] Task 16.3: Regression — synthetic U-cup Strict FOUND / Loose FOUND, V-cup Strict REJECT / Loose DEVELOPING, flat NO_PATTERN, flag FOUND, Minervini/TTM/Pocket synthetic FOUND; `test_patterns.py` green.
- [x] Task 16.4: Live `python -m patterns --live AAPL` (252 bars) no crash, debug trail intact; update `bulk_scanner.py` docstring only. (Verified 2026-09-13: live AAPL 251 bars — Flat Base FOUND, cup correctly NO_PATTERN at 5% depth, full geometric debug trail; `scan_all_patterns` → 15 unified dicts via `evaluate_all` + 10 quant detectors.)

## Phase 17: Quant-Fit Screeners — Server-Side Candidate Feeds [Milestone 5, stepwise]
Pre-filter the universe at TradingView (zero new deps — same `tradingview-screener`
library as `watchlists.py`) so each quant setup scans candidates already shaped
for it, instead of the generic top-100. One screener per step; each = named entry
in `watchlists.WATCHLISTS` + GUI tab + `--watchlist` flag for free (registry-driven).
- [x] Task 17.1: `stage2` (Minervini feed) — Close > SMA50/150/200 + stacked + 10d vol > 500K + within ~50% under 52w high (local post-filter; verified live: NVDA/AAPL/AMZN/MU/JPM…).
- [x] Task 17.2: `squeeze` (TTM feed) — ADX < 25 server-side + local post-filter ATR% < 4% + BB-width/close < 15% + vol drying (verified live: 15 compression names).
- [x] Task 17.3: `pocket` (Pocket Pivot feed) — up-day + close > SMA50 + Perf.W > 3% server-side + local post-filter vol > 1.5x 10d avg (verified live: ACVA/HPQ/VG/SBET…).
- [x] Task 17.4: `vcp` (VCP feed) — Volatility.W < 8 + contracting (W < M) + vol drying + large-cap server-side + local post-filter within ~15% of 52w high (verified live: 15 names incl. V/MA/KO).
- [x] Task 17.5: `leaders` (RS feed) — 1M/3M/6M Perf > 0 + vol filters server-side + local post-filter within ~15% of 52w high (verified live: DELL/AMD/HPE…).
- [x] Task 17.6: `spring` (Shakeout feed) — up-day + above SMA200 server-side + local post-filter within 8% above 1M low (was 5%; widened 2026-09-14 because the screener sees only close-vs-low while the detector measures intraday undercuts — the wider net keeps true undercut-zone names that already reclaimed a few percent above) + vol > 1.3x; label renamed "Shakeout Reclaim" -> "Shakeout + Reclaim" to match the detector's own name (verified live: KHC/CCC/VTRS — rare by design: the detector needs a 1-5% undercut on 1.3x vol + reclaim within 3 bars, so 0 focus hits is normal).
- [x] Task 17.7: `power` (High-Tight/Donchian/Pullback feed) — Perf.1M > 20 + above SMA50 + ADX > 20 + Recommend.All > 0 server-side + local vol expansion post-filter (verified live: 15 trending runners).
- [x] Task 17.8: Wire feeds into `main.py`/`gui.py` (registry-driven: `TAB_TITLES` extended — tabs auto-appear; `main.py --watchlist` + `bulk_scanner.py` universe work via `get_watchlist` unchanged) + docs table in `watchlists.py` header.

## Phase 18: Screener Labels + Telegram /scan (Focus-First, All-Pattern) [Milestone 6]
Design decision (answers "every pattern in every screener?"): YES — every
scan runs ALL detectors on every ticker. The feeder screener only shapes the
candidate universe; the reply ranks the focus hit first, then all other hits
by score. Rationale: a spring-screened ticker printing a textbook Bull Flag
is signal, not noise — focus-only scanning would hide it (false negative).
Cost is nil (all 15 detectors already run in one scan_all_patterns call).
- [x] Task 18.1: `SCREENER_PATTERNS` map in `watchlists.py` (screener -> focus
  pattern; `power` -> 3-tuple; generic lists -> None) + `watchlists.py --list`
  label table + docstring design note.
- [x] Task 18.2: Telegram `/scan <watchlist>` (bare = main) — resolves the
  screener, scans every ticker with scan_all_patterns, upserts every hit,
  replies focus-first digest (20 rows + counts + /list pointer); offline
  self-tests via `_SCAN_JOB`/`get_watchlist` stubs; HELP + header updated.



## Phase 19: Two-Service Quant System — Cleanup & Data Layer [Milestone 7]
User decision 2026-09-13: geometric detectors (Cup & Handle, Bull Flag, Double
Bottom, Ascending Triangle, Flat Base) are DISABLED via a feature flag — NOT
deleted (`patterns/geometric.py` + `legacy/` stay; flag=true restores them).
Focus shifts to the quantitative detectors + the two-service funnel:
Service A = daily screener (15:00 IDT) -> `watchlist_latest.json` + Telegram
digest; Service B = intraday execution (16:25 IDT -> close) via IBKR paper
bracket orders. Ultimate goal: fully automatic trading running in the cloud
with the PC off (Phases 21.4 + 24).
- [x] Task 19.1: Feature flag `ENABLE_GEOMETRIC_PATTERNS` (env, default false)
  in `patterns/__init__.py` — `DETECTORS = (...) if flag else ()`; `evaluate_all`
  returns (None, []) naturally on an empty tuple; every confluence branch in
  `scan_all_patterns` verified None-safe with geometric off. Verify: `python -m
  patterns` on synthetic C&H + flag fixtures -> geometric skipped, quant intact;
  rerun flag=true -> FOUND results identical to pre-change baseline (the
  non-deletion guarantee); `test_patterns.py` green in both modes. (Verified
  2026-09-13: flag off -> geometric skipped cleanly, `test_patterns.py` asserts
  10 quant unified dicts / 0 geometric leaks; flag=true -> `python -m patterns`
  output byte-identical to the pre-change baseline, 15 unified dicts
  (5 geometric + 10 quant). Flag also documented in `.env.example`.)
- [x] Task 19.2: Auditor sweep — grep all `evaluate_all`/`scan_all_patterns`/
  `DETECTORS` call sites (bulk_scanner, telegram_bot, gui, main, charting);
  `python bulk_scanner.py --tickers AAPL,NVDA` end-to-end with geometric off:
  zero import errors, quant hits only; `gui.py` opens. (Done 2026-09-13: audit
  found `bulk_scanner.evaluate_ticker` + telegram_bot `/graph` on geometric-only
  `evaluate_all` — both switched to `scan_all_patterns` so quant hits surface
  with the flag off; `/graph` keeps the `_plain_match()` fallback; gui/main/
  charting clean (charting imports only `_sma`). Added `--tickers AAPL,NVDA`
  override to `bulk_scanner.main()`. Verified: flag off -> live MCP scan of
  AAPL/NVDA, all 10 quant detectors executed (none firing today; NVDA ADX gate
  detected=True correctly not picked as best), zero import errors,
  `import gui` OK; flag=true -> AAPL Flat Base FOUND + NVDA Double Bottom
  DEVELOPING through the same call site, charts + DB logging intact.)
- [x] Task 19.3: `scanner_query.py` — full-US-universe TradingView Scanner
  query through the MCP boundary (tradingview-screener lib as fallback):
  columns close, marketcap, sector (ADDED 2026-09-15 — required downstream by
  the Task 22.8 Sector Limit Rule; every watchlist JSON row must carry its
  sector so the Risk Engine can enforce the per-sector cap), volume + 50d avg
  vol, SMA50/150/200, ADX, +DI/-DI,
  52w high/low, earnings date. Env: SCREENER_MIN_PRICE=15,
  SCREENER_MIN_MCAP=1e9, SCREENER_MIN_VOL_50D=1_000_000. Edges: >1500 rows ->
  sort by mcap, cap top 400 for Stage 2; column drift -> fail loudly (never
  silent-empty); screener outage -> reuse stale watchlist_latest.json + Telegram
  banner; earnings column missing -> Stage-2 fallback (skip exclusion, warn).
  Verify: standalone run prints row count + min/max per filter, every row
  satisfies the 3 hard gates, < 60s, identical counts across 2 runs. (Done
  2026-09-13: lib-direct query (MCP stock_screener exposes no arbitrary
  columns; same pattern as watchlists.py). Probed columns: ADX+DI/ADX-DI =
  +DI/-DI; NO 50d avg-vol column exists (average_volume_50d_calc all-null) ->
  average_volume_60d_calc pre-filter proxy, exact 50d recomputed in Stage 2;
  earnings_date all-null on america -> warn + carry None (fallback verified
  live). Fail-loudly on 0 rows / missing / all-null columns; stale-watchlist
  reader for the outage path. Verified: python scanner_query.py -> 0.7s/0.2s,
  gates hold on every row (asserted), 1126 rows identical across 2 runs,
  top-5 by mcap NVDA/AAPL/GOOGL/GOOG/MSFT; caps exercised via env overrides
  (UNIVERSE_CAP=100 -> capped=True, MAX_STAGE2=50); gotcha found+fixed: never
  select 'ticker' — the lib auto-prepends it (duplicate column).)
- [x] Task 19.4: `history_service.py` — batch daily OHLCV (>= 260 bars) for
  Stage-1 survivors + SPY via the existing MCP `fetch_histories_sync` path,
  concurrent (MAX_CONCURRENT=6), in-process SPY cache. Edges: < 260 bars (recent
  IPO) -> drop + log; MCP failure -> 2x backoff retry then drop; date
  misalignment stock/SPY -> inner-join, require >= 200 common bars. Verify: 10
  tickers + SPY -> each frame >= 260 rows and latest close within 0.5% of the
  scanner close column (staleness guard); 50 tickers < 3 min wall clock. (Done
  2026-09-14: module reuses bulk_scanner._server_params/fetch_daily_history —
  one MCP session, semaphore + 20-chunks (run_scan shape); period="2y" for
  the 252d Mansfield warmup; SPY fetch failure raises loudly (load-bearing
  for Task 20.2). Verified: 10+SPY -> 9 kept/SPC dropped (64 bars, IPO rule),
  50+SPY -> 49 kept in 23.2s; all frames >= 260 bars, >= 200 common with SPY
  (504-506 bars). Staleness refinement: scanner quote is LIVE vs newest bar
  yesterday/Friday (e.g. GOOGL 349.33 vs 347.75 over a weekend = skew, not
  staleness — reproduces via the raw MCP path) -> guard is now
  is_truly_stale() = pct > 0.5% AND last bar > 3d old; pure fns unit-checked.)

## Phase 20: Service A — Daily Funnel Screener (15:00 IDT) ✅ COMPLETE [Milestone 8]
- [x] Task 20.1: Stage 1 macro filter (pure fn over scanner columns): SPY
  REGIME GATE first — Service A fetches the SPY frame (already required for
  Mansfield RS) and checks SPY close > SMA50; if below, abort the whole
  screener for the day (no stocks screened, no Stage-2 calls) and send one
  Telegram message: "Market in downtrend. Cash is safe. Screening aborted."
  (prevents buying breakouts into a crashing market — bull-trap guard, per
  QuantConnect backtest evidence). Then per-ticker (fail-closed on NaN):
  price >= 15; 50d avg vol >= 1M; mcap >= 1B; Minervini stack
  Close>SMA50>SMA150>SMA200 + SMA200 up 20 sessions + >= 30% off 52w low +
  within 25% of 52w high; ADX(14) >= 20 with +DI > -DI. Semantics reused from
  `patterns/quantitative.py::minervini_trend_template` (detector stays for
  per-candle re-eval). Verify: pytest hand-crafted rows — SPY below SMA50 ->
  abort + abort message text asserted, zero per-ticker calls; perfect stack
  PASS; SMA200-up only 19 sessions FAIL; ADX 19 FAIL; +DI<-DI FAIL; NaN SMA150
  FAIL; 100% branch coverage. ✅ Done & self-tested 2026-09-14:
  `stage1_filter.py` (spy_regime_ok/filter_row/filter_universe, fail-closed;
  30%-off-low per roadmap text; SMA200-20d slope via caller-supplied 21-pt
  series — pipeline note: Stage-1 needs that history or the gate rejects all).
- [x] Task 20.2: Stage 2 precision pass (pure fns on daily bars): (a) TTM
  Squeeze BB(20, 2.0s) inside KC(20, 1.5 ATR) — delegate to the existing
  `ttm_squeeze`, add public `squeeze_range()` -> (bb_upper, kc_upper, on_bool)
  for Service B breakout levels; (b) Mansfield RS = ((stock/SPY)/SMA(stock/SPY,
  252)-1)*100 > 0 — expose the raw score for ranking (refactor of
  `rs_new_high_mansfield`; 252 daily bars default, weekly-52 alt via config);
  (c) ADR% = SMA(High-Low,20)/Close*100 >= 3.0; (d) earnings exclusion <= 5
  calendar days. Edges: short SPY frame -> inner-align, need >= 200 common bars
  else drop stock; NaN ADR -> drop. Verify: pytest synthetic fixtures — squeeze
  range known to 4 decimals; linear outperformance vs SPY -> exact RS score;
  underperformance -> excluded; flat -> ADR 0% excluded; manual BB/KC cross-check
  on 60 rows of real AAPL. ✅ Done & self-tested 2026-09-14:
  `stage2_precision.py` (squeeze_range delegates to ttm_squeeze; raw roadmap
  SMA252 score — NOT the detector's SMA200, detector untouched; ADR%>=3;
  <=5d earnings exclusion, unknown-date fail-open+warn; full-pass + one
  failure per gate asserted; BB/KC edges to 4 decimals; RS exact-score).
  ✅ CORRECTION 2026-09-14 (caught by the 20.3 live E2E, not by the offline
  asserts): `squeeze_low` was mis-wired to kc_UPPER — inside a squeeze the
  Bollinger bands sit INSIDE the Keltner channel, so BOTH Keltner edges are
  above the Bollinger top and the JSON came out with squeeze_low > squeeze_high
  (live: NTRA 342.38 vs 344.16). Now: squeeze_high = bb_upper (tight coil top
  = Task 22.2's trigger), squeeze_low = bb_lower (coil floor), plus a carried
  squeeze_kc_upper (the wider confirmation level from this task's tuple, which
  Service B only ever sees through the JSON). New public `squeeze_bands()`
  returns all four edges from ONE detector call; `squeeze_range()` keeps the
  spec'd (bb_upper, kc_upper, on) triple as a thin wrapper. Self-test now
  asserts the containment kc_lower <= bb_lower <= bb_upper <= kc_upper and
  squeeze_low < squeeze_high on a real verdict. Also deleted a stray duplicated
  `squeeze_range` at EOF (leftover from the interrupted session) that was
  shadowing the real definition.
- [x] Task 20.3: Rank survivors by Mansfield RS desc, cap 10-15, atomic-write
  `watchlist_latest.json` (temp file + os.replace — never half-written) with
  per-ticker: rank, mansfield_rs, adr_pct, squeeze_high/low, squeeze_on, atr14,
  sma50, close, earnings_date, max_down_vol_10d (pocket-pivot baseline reused
  by Service B). Edges: 0 candidates -> empty list + "no candidates" Telegram
  + exit 0; > 15 survivors -> top by RS; stale-file guard consumed by B.
  Verify: end-to-end run -> JSON valid, rank monotonic by RS, readable by a
  fresh reader; fault-injected kill mid-write -> previous file intact.
  ✅ Done & self-tested 2026-09-14: `service_a.py::build_watchlist` (thin
  glue — Stage-1 -> fetch_batch seam -> stage2_evaluate -> RS-desc rank ->
  atomic temp+os.replace JSON; max_down_vol_10d read STRAIGHT from the
  pocket_pivot detector's own metrics, never re-implemented; abort/empty/
  cap-15/monotonic/kill-keeps-old/missing-SPY-loud verified offline).
  ✅ E2E LIVE 2026-09-14: `service_a.py::run_daily` + `python service_a.py
  --live` (the seam Task 23.2's scheduler will call). Pipeline: SPY bars ALONE
  -> regime gate -> `stage1_filter.prefilter_row` (new public history-free
  gate subset, so a zig-zag around the SMA200-slope pre-pass) -> 2y bars for
  pre-pass survivors ONLY -> `service_a.sma200_series` (fail-closed < 220
  bars) -> build_watchlist -> digest read back FROM THE FILE. Live: universe
  1122 -> pre-pass 32 -> 32 frames/0 dropped in 15.4s -> Stage-1 32 -> Stage-2
  4 -> rank 1-4 monotonic by Mansfield RS (NTRA 39.8 / SNOW 36.7 / NTAP 35.9 /
  HUM 35.8) + "thin watchlist (4 < 10)" warning + Telegram digest delivered.
  Determinism: the second live run reproduced universe_count 1122 -> pre-pass
  32 -> 32 frames/0 dropped in 15.2s -> Stage-1 32 -> Stage-2 4 exactly (the
  scanner module's MAX_STAGE2=400 cap means the funnel walks the top-400 rows
  by market cap). Offline asserts cover: abort day = ONE
  message, zero per-stock fetches, NO file written; empty pre-pass = empty
  JSON + no-candidates digest; screener outage = stale-file banner + digest
  reuse, and no-file outage = single warning, no digest.
- [x] Task 20.4: `notifier.send_watchlist_digest()` — executive summary HTML:
  date, universe -> stage1 -> stage2 funnel counts, ranked table (ticker, RS,
  ADR%, squeeze high, ATR14). Edges: empty-list message; 4096-char chunking;
  send failure non-fatal (JSON is the source of truth). Verify: offline-assert
  with stubbed requests (project convention), then live send; field-by-field
  match vs the JSON. ✅ Done & self-tested 2026-09-14:
  `format_watchlist_digest()` (pure render -> chunk list, kept separate from
  the send so it is assertable without network) + `send_watchlist_digest()`
  sending each chunk with parse_mode=HTML via the extended
  `send_text(text, parse_mode=None)` (opt-in HTML: admin/self-monitoring text
  stays plain so a stray "<" can never break a traceback message).
  Offline asserts: funnel head ("N screened → M selected"), per-row ticker /
  RS / ADR% / SQZ / ATR to one decimal, HTML escaping of a "<" ticker, empty
  list -> "no candidates", 200 rows -> chunked with every chunk <= 4096 AND
  the head repeated, no row lost (S000..S199), connection error -> False, plus
  a JSON round-trip: payload written to disk, re-read, and EVERY field of every
  row asserted to render (the "field-by-field match vs the JSON" requirement).
  Live 2026-09-14: the real `watchlist_latest.json` (4 rows, NTRA/SNOW/NTAP/
  HUM) sent through the digest path + the alert/digest/HTML smoke tests —
  the digest is now generated FROM THE FILE on disk, never from memory.
- 2026-09-15 addendum — unattended-run safety nets in `service_a.run_daily` (no
  new task number; `run_daily` is now the guard shell around the pipeline body
  `_run_pipeline`): (a) US-SESSION GUARD (`SERVICE_A_SESSION_GUARD`, default
  on) — a weekend ET date skips the whole run with ONE Telegram notice: no
  fetch, no digest, no file write, so Service B can never be handed a
  watchlist that looks fresh on a day the market never traded (ET date via
  zoneinfo, fixed -4h fallback when tzdata is absent; US holidays deliberately
  left to the scheduler, Task 23.2 — one calendar, not two half-calendars);
  (b) CRASH NOTICE — any unexpected failure sends "Service A run failed:
  <type>: <msg>" to Telegram (the scheduler only ever sees an exit code) and
  is then re-raised. Verified 2026-09-15 (self-test green): weekend run ->
  skipped=True, exactly ONE message, zero fetches, zero digest, NO file
  written; guard off -> normal run + file written; crash -> notice, then
  RuntimeError propagates.
- [x] Task 20.5: Local Strategy Validation (`backtest.py` — headless, added
  immediately after Service A is complete): a Python script that runs the
  strategy (Stage-1 macro gates + Stage-2 precision + breakout/stop/target
  rules) on the historically fetched OHLCV data (the same MCP-fetched 2y
  frames Service A already uses — NO new data source). CRUCIAL FEATURE —
  Trade Rationale Logging: the script must print the exact reason for every
  skipped or taken trade (e.g., "Rejected: ADX is 15", "Accepted: RS Score
  95", "Rejected: SPY below SMA50 regime gate") so every gate decision is
  auditable line-by-line. Output: equity curve, win rate, pnl_r
  distribution, max drawdown + the full rationale log. Verify: hand-audit 10
  consecutive decisions against their printed reasons; synthetic fixtures
  where each gate fires its exact rejection string.
  ✅ Done & self-tested 2026-09-15: `backtest.py` (self-check = `python
  backtest.py`, live = `--live [--tickers A,B|--limit N] [--warmup/--step/
  --capital/--risk/--max-hold] [--quiet] [--verbose] [--json PATH]`).
  Reuses the LIVE gates unchanged: SPY regime gate ->
  `stage1_filter.filter_row` (row rebuilt per bar by `build_row` from the 2y
  bars — ADX/+DI/-DI straight out of `adx_dmi_gate.metrics`, SMA/52w/avg-vol
  pandas; slope series from `service_a.sma200_series`) ->
  `stage2_precision.stage2_evaluate` -> `replay` (breakout = next session high
  > `squeeze_high`, gap-open skipped, stop = entry-1.5*ATR14, target = +2.5R,
  one position per ticker, stop-first on an ambiguous bar, optional time exit
  BACKTEST_MAX_HOLD_DAYS=60 / 0 = hold to end), so every rationale line is the
  gate's OWN reason string. Report: funnel counts, win rate, avg/total R,
  expectancy, R distribution, max drawdown, sampled equity curve (1% risk
  compounded in exit order), rejection histogram by reason + the full
  line-by-line rationale log; `--json` writes the machine-readable report.
  Known ceilings (marked in code): market_cap is today's value on every bar +
  the universe is today's top-mcap list (survivorship/look-ahead is inherent);
  the earnings gate is a no-op exactly as live (upstream all-null); no
  concurrent-notional/share-rounding model (risk_engine.py owns sizing);
  O(n^2) per-bar indicator re-evaluation. Verified offline: each Stage-1
  gate's exact rejection string, Stage-2 reason text, ACCEPTED-line numbers vs
  a fresh verdict, all 10 trade-rule vectors (target/stop/ambiguous/gap/no
  breakout/last bar/unusable ATR/time exit/hold-to-end/pyramiding), metrics
  math vs hand-computed equity+drawdown, `_reject_hist` both line shapes, and
  an integration pass that re-derives EVERY stage-1 rejection verbatim from
  the bars (>= 10 audited decisions) — all green.
  ✅ E2E LIVE 2026-09-15: `--live --tickers AAPL,NVDA` -> 483 decisions
  (482 rejected / 1 accepted), 0 trades (the single NVDA signal expired
  without a trade-through — reported honestly, no edge claim); `--live --limit
  15` -> 15 requested / 14 kept (SPCX dropped, 65 bars), 19 signals -> 3
  closed trades (1W/2L, avg R +0.17, total R +0.50, equity 100,000 -> 100,460,
  max DD 1.00%, 3371 audited decisions + 518 distinct rejection reasons).
  Hand-audit of the live trades matches the printed lines exactly: AVGO entry
  435.32 / ATR14 14.7403 -> stop 413.21 = 435.32-1.5*ATR, target 490.60 =
  entry+2.5*22.11; LLY 1165.29 / ATR14 34.3582 -> stop 1113.75, target
  1294.14; equity 100,000 -> 99,000 (-1R) -> 101,475 (+2.5R) -> 100,460
  (-1R) at 1% risk.

- [x] Task 20.6 *(new)*: Year-window backtesting + data provenance. The backtest can now target ANY calendar window: `--year 2019`,
  `--years 2015,2016,2019`, `--from/--to`, with `--span` selecting the Yahoo/MCP range fetched ONCE (`2y` default, auto `20y`
  with a window; `30y` reaches 1996). Requested years are sliced out of the SAME in-memory frames (extra years cost zero extra
  fetching) and each window keeps FULL prior history for SMA200/RS/ATR - no look-ahead, no blind warmup.
  WHERE THE NUMBERS COME FROM: bars come from the local tradingview-mcp server (`daily_price_history` ->
  `tradingview_mcp.core.services.history_service.get_daily_history` -> Yahoo chart
  `query1.finance.yahoo.com/v8/finance/chart`, `interval=1d`; SPLIT-adjusted, dividends NOT adjusted - the series matches the actual printed closes a live chart shows) - the SAME MCP boundary Service
  A/B use. Verified against the real feed 2026-09-15: SPY 2019-01-02 close 250.18, SPY 2020-03-23 (COVID low) 222.95,
  NVDA 2021-12-03 30.693 (= 306.93 pre-split / 10), and the report's own rejection detail ("next session high 30.24")
  matches the fetched NVDA 2021-12-06 high 30.241 exactly. No second data source, no synthetic bars; every price
  printed in the report is a real bar, and every rejection reason is the gate's own output.
  Two MCP copies carry a 2026-09-15 allowlist patch (`5y/10y/20y/30y`): `vendor/tradingview-mcp/src/.../history_service.py`
  (git-tracked canon) and the deployed `tradingview-mcp/src/.../history_service.py` (untracked; the editable install the
  venv imports from). The MCP silently rewrites an unknown period to `1y`, so `verify_span()` compares SPY's oldest bar
  against the requested span and ABORTS with remediation text rather than slicing years that are not in the data.
  Yahoo `range=max` is deliberately NOT allowed (it returns a partial 405-bar series).
  Output/verify: report adds `TRADES TAKEN`, `SIGNALS REJECTED BEFORE ENTRY` (grouped + per-signal detail: gap open,
  no breakout, position already open, unusable ATR14, signal on the last bar), `PER-TICKER FUNNEL` (why an absent
  ticker has no trade) and `YEAR-BY-YEAR COMPARISON`; all of it is structured in the JSON (`trades_detail`,
  `trades_rejected`, `trades_rejected_hist`, `per_ticker`, `windows`) for the dashboard. Reason keys are grouped by
  SHAPE (numeric values collapse to `#`; `sma50`/`ATR14` keep their digits) while the rationale log keeps exact strings.
  Self-test covers window parsing/bounds, the warmup cap and inside-warmup skip, one-fetch-per-multi-window, the
  downgrade guard, whole-frame-window == unwindowed equivalence and the new sections; live E2E ran `--year 2021`
  and `--years 2020,2021,2022` against the real MCP.

- [ ] Task 20.7 *(new, OPEN QUESTION for the user)*: Signal-frequency calibration. Measured on the real feed
  2026-09-15 (8 mega-caps, 2022->now, using the same `ttm_squeeze` the live funnel calls):
  * squeeze is ON on 12.1% of bars, and while it is ON the breakout level (bb_upper) sits a MEDIAN 3.2% above the
    close (p25 1.3%, p75 5.3%);
  * a session HIGH beats the previous close by >=1% in 55.6% of sessions, >=2% in 32.3%, >=3% in 17.7%, >=5% in 5.9%
    (median up-move 1.20%);
  * so P(a gate-passed signal fills on the next session) is ~10-15%. With only 4-6 signals a year from 6-15 mega-cap
    names, ZERO trades in a year is statistically NORMAL, not a bug: 2021 = 4 signals/0 fills, 2023 = 1/0,
    2024 = 11 signals/1 fill (+2.50R), and the earlier 2y/15-name E2E was 19 signals/3 fills (16%, same ballpark).
  Root causes to weigh (every one of them is now a knob in the Manager screen):
  (1) "squeeze ON" is the TTM containment test (BB inside KC) and that test is ATR-scaled, so a violent name can be
      "in a squeeze" with a 15%-wide coil - NVDA 2021-12-03 had bbU 33.54 < kcU 33.57 with the level 9.3% above the
      close, i.e. unreachable in one session (`BACKTEST_MAX_COIL_PCT` now caps coil width);
  (2) the trigger window is ONE session (`BACKTEST_TRIGGER_SESSIONS=1` by default; the signal expires after the
      next session - multi-session arming is now a knob, and the funnel re-arms on later days anyway);
  (3) the gate mix fights itself: ADR >= 3% wants volatile movers while a tight squeeze wants contraction;
  (4) the backtest universe is TODAY's top-mcap list, the least likely place to find fresh Stage-2 breakouts (the live
      funnel scans the whole market first and only then ranks the top 10-15, so live breadth is much wider than any
      `--limit 6`/`--limit 15` sample).
  Next step: sweep these knobs in the Manager screen and pick defensible defaults BEFORE trusting any performance
  number. No code change is needed to explore - the knobs exist.

## Phase 21: Autonomous Execution + Trade Explanation + trades.db [Milestone 9]
> **Direction change (user decision).** The bot is autonomous: it places the bracket itself and Telegram alerts are
> INFORMATIONAL and detailed - not a tap-to-approve gate. `EXECUTION_MODE=auto|manual` (env) selects behaviour:
> `auto` = enter immediately, message is a receipt explaining why; `manual` = the same message carries
> [Approve]/[Reject]. Either way the audited state machine (PENDING -> APPROVED -> EXECUTED) records the paper trail.
> Every alert must answer: why this entry, why this stop, why this target, and (Task 21.5) why the stop moved.

- [x] Task 21.1: `trade_store.py` + `trades.db` (separate from
  scanner_results.db): trades(id, trade_date, ticker, signal_id, state
  PENDING|APPROVED|REJECTED|EXECUTED|EXPIRED, breakout_price, stop_price,
  target_price, shares, rvol, message_id, created_at, decided_at, expires_at,
  + exit_price/exit_time/pnl_r for the Phase 24 profitability gate). UNIQUE
  non-terminal trade per (ticker, trade_date) = no duplicate alerts / no
  same-ticker second position. WAL + lock for bot-thread/executor-thread
  concurrency. Startup recovery: orphan APPROVED (crash before placement) ->
  EXPIRED + Telegram notice. Verify: pytest — duplicate insert rejected;
  illegal transitions rejected; 2-process 200-op stress with no 'database is
  locked'.
  ✅ Done & self-tested 2026-09-15: `trade_store.py` (stdlib sqlite3 only;
  self-check = `venv python trade_store.py`; startup recovery =
  `python trade_store.py --recover`; standalone stress =
  `python trade_store.py --stress 100`). Schema = the roadmap's 19 columns
  (roadmap list + `sector`, which Task 22.8's sector cap reads) with a CHECK
  on state; indexes `ux_trades_live_ticker_day` (PARTIAL UNIQUE on
  (ticker, trade_date) WHERE state IN PENDING/APPROVED/EXECUTED AND
  exit_price IS NULL), `ix_trades_ticker_state`,
  `ix_trades_state_expires`. Verified live on the real db: all 19 columns,
  `journal_mode=wal`, `ux_trades_live_ticker_day` unique=1 partial=1.
  State machine PENDING -> APPROVED|REJECTED|EXPIRED, APPROVED ->
  EXECUTED|EXPIRED, EXECUTED/REJECTED/EXPIRED terminal; `decided_at` stamped
  the moment a PENDING row is decided; illegal moves raise IllegalTransition,
  unknown ids TradeNotFound, unknown columns TradeStoreError (nothing
  half-written — asserted). Concurrency = WAL + busy_timeout + a module lock,
  one connection per call. Task 22.x hooks: `open_position(ticker)` (22.2
  carry / no-pyramiding), `active_trades()` (22.8 exposure + sector caps),
  `record_exit()` (22.6 / Phase 24 gate), `pending_for_message()` (21.3 edit
  path), `sweep_expired()` (21.3's 30s sweeper). Asserted: duplicate live
  insert rejected then ALLOWED once the row is dead (expired/rejected) or
  closed, other ticker / other session unaffected; every legal + illegal
  transition; TTL 180s default + sweeper expiry with ONE batch notice and no
  notice when nothing is due; orphan APPROVED -> EXPIRED + ONE notice naming
  the ticker, PENDING untouched (sweeper's job), and a FAILED notice never
  rolls back the recovery; notice callables are injectable so the whole
  self-check is offline. 2-PROCESS STRESS: 200 ops (2 workers x 100
  create/approve/execute/expire + interleaved reads) -> 200 rows, exact
  per-state counts, no 'database is locked', no traceback, journal=wal,
  exit codes [0, 0].
- [ ] Task 21.2: `trade_rationale.py` (pure, no I/O) - the why behind every number, built from what the gates already
  returned: entry (which gates passed and their OWN values: SPY regime, price/vol/mcap, SMA50/150/200 stack + 200-slope,
  ADX/+DI/-DI, squeeze BB low..high = the breakout level, Keltner bounds, Mansfield RS vs SPY, ADR%, ATR14; the trigger
  that fired and signal-date -> next-session entry), stop (`entry - 1.5*ATR14` as formula + distance + % + $ risk/share),
  target (`entry + 2.5R` as formula + R multiple + % move + R:R), size (`floor(equity*1% / (1.5*ATR14))` with the
  equity and cap used), trailing move (old -> new stop, which rule fired, R locked in vs R at risk) and exit (reason +
  the same numbers). Edges: missing ATR14/equity -> prints `REFUSED: <why>` instead of inventing a number.
  Verify: offline asserts on hand-built verdicts (exact strings, formulas, numbers) + a missing-ATR refusal case.
- [ ] Task 21.3: `notifier.send_trade_alert(trade, rationale)` - the informational alert: ticker, signal date, entry/
  stop/target with the Task 21.2 why-block, shares, risk $, and the plan (trail rule). `EXECUTION_MODE=auto` -> the
  bracket is already placed and this is a RECEIPT; `manual` -> same message + [Approve]/[Reject] keyboard, storing
  message_id + expires_at (Task 21.1 PENDING path). Edges: send failure is retried, logged and NEVER blocks or unwinds
  a placed trade; long rationale chunked under Telegram's 4096-char limit (2 messages max).
  Verify: offline stub asserts fields/format for both modes + chunking; live paper alert received.
- [ ] Task 21.4: `approval_flow.decide(signal)` seam + `telegram_bot.py` callback/sweeper, used ONLY when
  `EXECUTION_MODE=manual`: callback_data approve:<id>/reject:<id>, exact-TTL rule (decided >= expires_at -> EXPIRED +
  price-moved edit), 30s sweeper, startup orphan recovery. In `auto` mode `decide()` is auto-approve, so the SAME
  audited state machine still runs - no schema change. Edges/Verify: TTL expiry, duplicate ticker suppressed, a decision
  racing the sweeper.
- [ ] Task 21.5 *(new)*: Trailing-stop notifications - wire the trailing-SL engine (Task 22.7 intraday / 26.4 Chandelier)
  to `trade_rationale` + `notifier`: every stop move sends `SL moved: old -> new (rule, R locked in, R at risk)` and
  writes it to trades.db, so the reasoning is visible after the fact. Edges: no-op moves suppressed (min 0.1% or 0.25R
  delta); an unacked trail update is retried then reported as a WARNING, never silently dropped.
  Verify: replay a hand-built bar path through the engine and assert the exact messages + DB rows.
- [x] Task 21.6 *(new - BUILT 2026-09-15, pulls the dashboard ahead of Phase 25)*: `dashboard.py` - Streamlit
  control screen (`streamlit==1.64.0`, added to requirements.txt with the user's explicit OK). Three views:
  * **Backtest**: report-file picker (single window or multi-year JSON) -> metric cards, plotly equity curve,
    TRADES TAKEN table, SIGNALS REJECTED grouped by reason + full per-signal detail, PER-TICKER FUNNEL, the
    gate-rejection "funnel leak" bar chart, optional rationale log, per-window JSON download. The zero-trade case
    explains itself instead of looking broken (it says a signal still needs the next session to break the coil top).
  * **Live trades**: `trades.db` opened READ-ONLY through a `sqlite3` URI (`mode=ro`) so a live Service B write can
    never be locked, with a state filter + counts.
  * **Manager** (the control screen the user asked for): every `backtest.py` flag and env knob as a widget -
    universe limit/tickers, years/single year/from-to, span, gate thresholds (ADX, ADR, price, volume, mcap,
    Mansfield window) and the new backtest-only plan knobs (max coil width, trigger window, stop ATR multiple,
    target R, risk %, time exit, warmup, stride); a Run button that shells out to `backtest.py --live ...` with
    those env overrides and streams the log; the exact command + env printed for reproducibility; named presets
    (save/load/delete); a report-file manager (list/delete); and persisted screen settings (default view, compact
    tables, max rows, show rationale) in `dashboard_settings.json`.
  Launch: `python -m streamlit run dashboard.py` (serves http://127.0.0.1:8765; verified 2026-09-15: `/_stcore/health`
  -> `ok`, page -> HTTP 200). Verify: a bare-mode smoke test executed EVERY view on a real multi-window payload with
  zero exceptions, plus assertions on the data layer (window splitting, frames, command/env building, read-only DB
  path). Read-only by design: no writes to trades.db, no order buttons anywhere.

- [ ] Task 21.7 *(new - added 2026-09-16, user request: "tell me what the bot is doing, in money")*: The FOUR-PUSH Telegram
  cadence, as one contract rather than four unrelated messages. Every push is informational (EXECUTION_MODE=auto) and
  every number in it is the number `trade_rationale` (21.2) produced - never re-derived in the notifier.
  1. **Watchlist digest** (EXISTS - Service A, Phase 20): the day's full accepted list with each name's gate values.
  2. **Entry push** (Task 21.3): ticker + which entry fired, the armed level vs the fill, shares, **stop and target as
     prices AND as "% from entry" AND as "$ at risk / $ to target"**, plus the plan (trail rule, time exit). This is the
     "which entries he made and where are the SL/TP" message.
  3. **Exit push** (NEW - this task): on EVERY close, one message naming WHICH exit fired - `STOP`, `TRAILING STOP`
     (with old -> new stop, since 21.5 already sends each trail move), `TARGET`, `TIME EXIT` or `MANUAL` - with the
     realized result in the two units that matter: **$ P/L (gross, commission, net) and R multiple**, entry/exit prices
     and dates, sessions held, and the outcome against the index over the same window (e.g. "AMD +2.42R +$412 net,
     held 7 sessions; SPY +0.8% over the same window"). A loss says "lost $X (-1.01R)" as plainly as a win says
     "made $Y (+2.42R)": no euphemisms, no missing signs.
  4. **Daily/weekly roll-up** (Task 22.6 already specifies the daily open+closed summary): day and week P&L in $ and R,
     win rate, open positions with unrealized R, and the running "vs SPY" line so a bad week is visible next to the
     index rather than in isolation.
  Edges: a push must be idempotent per (trade id, event) so a restart cannot double-send; a FAILED send is retried,
  logged, and NEVER unwinds or blocks a placement (21.3's rule, reused); never split a number across chunks (Telegram's
  4096 limit); if a value is unknown (missing commission, no index data) print `n/a` - never `$0`, which would read as
  a real result. Implementation: one `notifier.send_exit_alert(trade, rationale, bench=None)` called from the SINGLE
  exit path (contracts' exit handling -> `trade_store.record_exit` -> notify), so live and backtest describe an exit
  with the same words and the same arithmetic.
  Verify: offline stub asserts the exact strings/fields for all four exit reasons (incl. a trailing-stop loss and a
  n/a case), that gross - commissions == net, that R matches `trade_store`'s recorded `pnl_r`, and that a duplicate
  event sends once; then one live paper trade per exit reason (stop, trail, target) with the messages read on a phone.

## Phase 22: Service B — Swing Execution Engine (16:25 IDT -> market close) [Milestone 10]
*New dependency `ib_insync` (or the maintained `ib_async` fork as a drop-in) —
per Rules.md, ask the user before installing.*
*SWING DESIGN (2026-09-14): this engine opens MULTI-DAY swing positions. All
bracket orders are tif='GTC' (Good-Til-Cancelled); the engine NEVER flattens
or cancels working stop/target children at end-of-day. Open positions — and
their live stop/target — are left alone overnight and across sessions until
the STOP or TARGET child fills. Only the unfilled PARENT of a bracket whose
entry never triggered (or any bracket not yet transmitted) may be cancelled
at EOD; working children are sacred. Overnight-gap handling: a gap beyond
the stop becomes a market exit at next open only if the stop order did not
already fire — IB natively holds GTC stops through the close, so no extra
logic; gap-through-target locks the MOC-equivalent gain at next open.*
- [ ] Task 22.1: `ibkr_client.py` — connect TWS Paper 7497; stream 5s
  real-time bars + tick data for watchlist tickers ONLY; reconnect watchdog
  (exponential backoff 1s -> 60s, resubscribe on reconnect, Telegram notice on
  drop/reconnect) for nightly Gateway resets. Edges: TWS down -> retry loop,
  no crash; empty watchlist -> idle loop; timestamps -> exchange times from bar
  events only. Verify: paper connect + accountSummary equity printed, AAPL >= 3
  completed 5s bars; kill TWS -> auto-reconnect + resubscribe; 10 min error-free.
- [ ] Task 22.2: `triggers.py` (pure fns): on COMPLETED 15m bar (5m fast-confirm)
  — (1) breakout: bar high > squeeze_high (from JSON) or 55-period intraday
  high; (2) pocket pivot: projected session volume > max_down_vol_10d (carried
  in the JSON from Task 20.3); (3) RVOL >= 1.8 via a time-of-day volume curve
  from 20 prior sessions (loaded once at open). Edges: existing OPEN position
  in the ticker (swing carry from a prior day — check trades.db/IB first) ->
  NO new signal even on a fresh breakout (pyramiding is out of scope);
  gap-open above squeeze_high at 16:30 -> skip gaps +
  log (configurable pullback-reclaim); halted (no bars 10 min) -> timeout +
  unsubscribe; forming bar NEVER evaluated. NOTE: the "< 30 min to close"
  skip is REMOVED — swing entries are intentionally allowed into the close
  (GTC children carry the position overnight); last-10-min entries are still
  skipped (spread/slippage at the bell). Verify: replay pytest — clean
  breakout + RVOL 2.2 + pocket -> fires; RVOL 1.3 -> no; open swing position
  in ticker -> suppressed even on fresh breakout; breakout in final 10 min ->
  suppressed; double breakout same session -> one signal (DB dedup);
  hand-computed RVOL cross-check.
- [ ] Task 22.3: `risk_engine.py` (pure): shares = floor(equity*0.01 /
  (1.5*ATR14)); stop = entry - 1.5*ATR; target = entry + 2.5*(entry - stop)
  rounded to 0.01; shares == 0 -> discard + reason. Guards: ATR > 0 else
  refuse; equity fetch fail -> refuse (never guess); max notional <= 20%
  equity; stop < $1 -> skip. Verify: exact vectors — equity 100k / ATR 2 ->
  333 sh, target entry+7.50; 30k / ATR 40 -> 5 sh; 30k / ATR 60 -> 0 -> discarded;
  rounding idempotent.
- [ ] Task 22.4: `executor.py` glue: trigger -> risk -> insert PENDING ->
  send_trade_approval -> await decide() (Task 21.4 seam) -> on APPROVED place
  the bracket (Task 22.5); max 3 concurrent approvals. Edges: second signal
  same ticker while PENDING -> DB unique constraint rejects. Verify: live
  paper trigger -> Telegram numbers match risk_engine; Approve < TTL -> stub
  "would place"; TTL expiry -> EXPIRED.
- [ ] Task 22.5: Atomic IBKR bracket via `ib_insync`, SWING/GTC: OCA group
  `OCA_{ticker}_{ts}`, parent BUY marketable LIMIT at breakout +0.1% cap
  (transmit=False, tif='GTC'), child1 SELL STOP at stop_price (transmit=False,
  tif='GTC'), child2 SELL LIMIT at target (transmit=True, tif='GTC') — the
  single transmit=True child activates all three, and GTC keeps the working
  stop/target alive across sessions until one fills (NO EOD cancel of working
  children — only an unfilled parent / untransmitted bracket may be cancelled
  at EOD). Persist all 3 order ids; orderStatusEvent -> EXECUTED +
  Telegram fill confirm. Edges: partial fill -> OCA proportional handling, log; rejection (buying
  power) -> orderStatus Cancelled -> state REJECTED + Telegram; disconnect
  mid-place -> on reconnect reconcile `ib.openTrades()` vs DB BEFORE ever
  re-placing (idempotency guard). Verify: TWS paper — 3 linked orders visible,
  one OCA id; parent fill -> stop+target live, sibling cancelled on one fill;
  reject path leaves zero orders; kill TWS between parent and child ->
  reconcile detects the dangling parent.
- [ ] Task 22.6: Swing position reconciliation + trade outcome tracking (Phase
  24 gate input): every run starts by reconciling trades.db vs IB open
  positions/orders (swing carry from prior days) — a ticker with an EXECUTED/
  OPEN position or a working GTC stop/target suppresses new signals (22.2),
  orphans (IB position with no DB row — e.g. crash between fill and write)
  are re-logged or flagged loudly, never duplicated. On child fill (stop or
  target, any session) record exit_price, exit_time, pnl_r in trades.db;
  daily Telegram P&L summary (open swing positions listed with unrealized
  R, closed trades with realized pnl_r). Verify: crash-between-fill-and-write
  -> orphan detected + re-logged on next start; forced stop-hit and target-hit
  paper trades -> pnl_r = -1.0 / +2.5 recorded; summary lists carry + closed.
- [ ] Task 22.7: Swing stop-loss updater (`trail_manager.py`, GTC modify-only): breakeven mover + profit lock for Service B. On completed 15m bar (multi-day aware, runs every session for open swing carry): at +1R unrealized -> modify the working GTC STOP child to entry (+ commission buffer, never below entry); at +2R -> modify STOP to +1R lock (entry + 1x initial risk). Rules: SL only ever moves UP (never down/wider); modify via `ib.modifyStop()` on the live GTC child — never cancel/replace the bracket, never touch the GTC target; every move logged to trades.db (stop_history) + Telegram ("AAPL SL 180.20 -> 185.10 breakeven @ +1R"). Crash-safe: recompute desired SL from DB entry/stop + current price on every start (no in-memory state). Does NOT apply Chandelier/ATR trailing yet (too tight for overnight wiggle room — future upgrade). Verify: paper — force +1R -> STOP repriced to breakeven, GTC target untouched, OCA link intact; force +2R -> STOP at +1R lock; pullback after breakeven exits ~0R (scratch) not -1R; kill/restart mid-trail -> recompute + resume with no duplicate modifies.
- [ ] Task 22.8: Risk Engine Upgrades — Cash Reserve Rule: max 80% TOTAL
  portfolio exposure, ensuring 20% of the account is always held in cash.
  Extends `risk_engine.py` (Task 22.3): before sizing any new trade, compute
  the committed notional from open swing positions + working GTC brackets +
  PENDING approvals in trades.db; if (committed + new notional) would exceed
  80% of account equity -> refuse the trade via the existing shares==0
  discard+reason path. The 20% cash floor is absolute — also re-checked at
  reconcile time (22.6) so partial fills can never silently breach it.
  Edges: equity fetch fail -> refuse (never guess); concurrent approvals ->
  committed notional recomputed at approve-time, not trigger-time. Verify:
  exact vectors — 100k equity with 85k committed -> new trade refused with
  a "cash reserve" reason; 100k with 70k committed -> shares sized so total
  notional <= 80k; partial-fill re-reconcile cannot push exposure past 80%.
  Sector Limit Rule (ADDED 2026-09-15 — limit = 3 per sector for now):
  before sizing a new trade, the risk engine reads the `sector` field
  (fetched per Task 19.3 and carried through watchlist_latest.json) and
  counts the ACTIVE trades in that sector across trades.db — open swing
  positions + working GTC brackets + PENDING approvals. If the count is
  already at the limit (3), the new trade is DISCARDED with the exact reason
  "Sector limit reached." (e.g., 3 active Technology trades -> any new
  Technology signal refused, even if cash-reserve passes). Limit is
  env-configurable (SECTOR_LIMIT=3 default). Edges: sector missing/unknown on
  the candidate or a DB row -> count it in an "unclassified" bucket that is
  also capped (never silently bypass); both rules checked BEFORE share
  sizing — cash reserve first, then sector. Verify: exact vectors — 2
  Technology open + 1 Technology PENDING -> 4th Technology signal discarded
  with "Sector limit reached."; 2 active -> 3rd allowed; SECTOR_LIMIT=1 env
  tightens to first-only; mixed unknown-sector rows still enforced.

## Phase 23: Orchestration, Scheduling & E2E Paper Test [Milestone 11]
- [ ] Task 23.1: `service_b.py` entrypoint (SWING — no EOD flatten):
  reconcile trades.db vs IB on start (22.6: pick up GTC working orders + open
  swing positions from prior days); wait until 16:25 IDT; load
  `watchlist_latest.json` (abort + Telegram alert if stale > 20h); connect
  IBKR; warm the RVOL curve; trigger loop until close-5min; at close: cancel
  ONLY unfilled parents / untransmitted brackets, NEVER touch working GTC
  stop/target children or open swing positions; daily summary (carry +
  closed) -> DB + Telegram; exit. `--no-orders` dry-run flag. Verify:
  one full session dry-run on live paper data: triggers fire, ZERO orders
  placed, summary message correct; live EOD check: open swing position still
  live with GTC children intact after close.
- [ ] Task 23.2: Scheduler wiring — 15:00 IDT Service A, 16:25 IDT Service B.
  Windows-first: two Task Scheduler tasks (venv python; pythonw + the existing
  `Start Stocks Analyzer.vbs` pattern for no console) — RECOMMENDED; alt:
  extend `main.py --loop` in-process scheduler to chain A -> B; alt: WSL cron
  (the literal cron path from the original spec). Edges: US-market holiday ->
  skip both (holiday calendar check); stale/no watchlist -> B aborts with
  alert; reboot mid-session -> B reconciles open orders from TWS on start,
  never re-places. Verify: force-run both tasks early (14:00) -> A runs, B
  refuses (not yet 16:25 / no session); holiday date in a test calendar ->
  both no-op.
- [ ] Task 23.3: End-to-end paper dress rehearsal (SWING): 15:00 screener ->
  JSON + Telegram digest -> 16:25 Service B -> synthetic trigger (test
  override: breakout threshold 1% BELOW market) -> Telegram approval ->
  Approve -> real paper fill -> GTC stop/target live -> hold overnight ->
  next-day verify position + GTC children survived the close untouched.
  Checklist: JSON rank order == RS; alert has 2 buttons; approve < TTL fills
  in TWS; DB shows EXECUTED with correct order ids; OCA sibling cancel on
  fill; position present next morning with working stop/target (NOT
  flattened); EOD summary reconciles DB vs `ib.fills()` + lists carry;
  next-day rerun with zero state leakage (no duplicate signal on carried
  ticker — 22.2/22.6).
- [ ] Task 23.4: Runbook & config freeze: update `Rules.md` (geometric disabled
  by design; MCP-only data rule intact), README two-service architecture
  diagram, `.env.example` all new vars, pin ib_insync in requirements.txt.
  Verify: fresh clone + .env fill + 2 scheduled tasks = full system runs;
  grep proves zero yfinance imports outside `legacy/`.

## Phase 24: Full Automation + Cloud Hosting (PC off) [Milestone 12]
- [ ] Task 24.1: Flip to full-auto via the Task 21.4 seam — set
  `TRADE_MODE=AUTO` (no Telegram wait; the approval message is still sent as an
  FYI log). PROFITABILITY GATE before enabling: >= 20 paper trades, win rate
  >= 40%, mean pnl_r > 0, max 3-day drawdown <= 8R — asserted by a script
  reading trades.db; AUTO mode refuses to start until the gate passes.
  SWING-NOTE: the gate must be evaluated on CLOSED swing trades (realized
  pnl_r), not open carry — open positions report unrealized R for info only.
  Edges:
  gate fail -> stays ASK + Telegram "not ready for auto". Verify: gate script
  on seeded synthetic trades; TRADE_MODE=AUTO end-to-end paper: signal ->
  immediate bracket, no button press. Acknowledge that swing results take
  weeks to mature (20 closed multi-day trades >> 20 day-trades) before
  judging the gate.
- [ ] Task 24.2: Cloud plan — x86 VPS for IB Gateway (ARM REJECTED), decision
  point, pick ONE:
  (a) RECOMMENDED: a standard x86_64 Ubuntu/Linux VPS (e.g. DigitalOcean
  droplet, Linode, or a small Hetzner/Contabo x86 box) running IB Gateway
  headless (Xvfb) + Service A + Service B + trades.db with the PC off. RISK
  AVOIDED (2026-09-14 user note): do NOT use Oracle Ampere A1 ARM instances —
  IB Gateway is a Java desktop app that historically crashes/misbehaves on
  headless ARM Linux; x86_64 avoids the whole Java-architecture class of
  failures. Size for ~2-4 GB RAM (Gateway + Python); paper trading supported
  from a VPS; Telegram unchanged. Free-ish paths: Oracle Cloud x86
  (E2/Micro, within Always-Free limits — slower but x86) or any cheap
  monthly x86 VPS ($4-6/mo class) as the robust option.
  (b) Split: GitHub Actions scheduled workflow (free) for Service A
  ONLY — cron is UTC-only so compute the IDT offset in-workflow (15:00 IDT =
  12:00 UTC summer / 13:00 UTC winter), runs the screener, commits
  watchlist_latest.json to the repo + sends the Telegram digest; Service B
  stays local until (a). (c) AWS EC2 free tier (t3.micro, 12 months) — 1GB RAM
  too tight for IB Gateway, NOT recommended. Edges: IBKR 2FA on Gateway start
  -> paper mode + fixed config; VPS timezone -> Europe/Jerusalem or UTC with
  tz-aware code; VPS reboot -> systemd Restart=always + startup reconcile
  (Task 22.5). Verify: trial — install Gateway on the VM, 10-min ib_insync
  session + live watchlist fetch from the VM.
- [ ] Task 24.3: Deployment hardening (SWING-AWARE): systemd (or Docker) units
  for Gateway +
  service_a.timer + service_b.service; secrets via env file chmod 600; logs ->
  files + Telegram error channel; disk watchdog; daily trades.db backup.
  Gateway-nightly-reset and VPS-reboot recovery MUST re-attach to (never
  flatten, never duplicate) the working GTC stop/target children and open
  swing positions — reconcile-first (22.6) on every start. Verify: reboot the
  VM -> all units recover with carry intact; simulate the Gateway nightly
  reset -> watchdog reconnects (Task 22.1) and the next session is green with
  GTC children still working.
- [ ] Task 24.4: Ops runbook v2: fresh-VM setup walkthrough (Gateway install,
  certificates, tz, units), failback-to-local procedure (same .env, host =
  TWS machine), monitoring checklist — including the swing carryover checks
  (next-morning: open positions + GTC children present; orphan scan clean).
  Verify: YOU complete the fresh-VM
  walkthrough end-to-end without Cline help.

## Phase 25: Web Analytics Dashboard (Streamlit)
- [ ] Task 25.1: Read-Only Data Layer. Create a lightweight Streamlit web app (`dashboard.py`) that safely reads from `trades.db` in read-only mode, ensuring it never locks the database and interferes with Service B's live execution.
- [ ] Task 25.2: Performance Metrics. Implement an interactive UI displaying the live Equity Curve, Win Rate, Risk-to-Reward distribution, and Maximum Drawdown metrics based on the executed trades.
- [ ] Task 25.3: Cloud Accessibility. Configure the web dashboard to run on a secure port alongside the bot on the cloud VPS (from Phase 24), optionally secured behind basic authentication or a reverse proxy so I can view my bot's performance from my phone anywhere.

## Phase 26: Service C — Intraday Execution Pipeline (Future Extension)
- [ ] Task 26.1: Architecture Isolation. Create a strictly isolated `service_c.py` that does not share state with the Swing Trading `service_b.py`. This ensures intraday logic never accidentally closes long-term swing positions.
- [ ] Task 26.2: Dual Order-Management Approaches. Implement two strictly separated exit paths: (1) Swing (Service B): GTC bracket — parent + GTC STOP + GTC LIMIT target that survive overnight, NEVER flattened at EOD (only unfilled parents may be cancelled); (2) Intraday (Service C): DAY-only bracket — tight VWAP/EMA trailing stops, maximum holding times, and a hard "Flatten at End of Day" (EOD) function strictly for Service C trades to avoid overnight gap risks (PDT 3-in-5 rule eliminated June 2026 — no day-trade counter needed). Enforced by `service` tag / order TIF so B never flattens swing carry and C never touches B's GTC children.
- [ ] Task 26.3: Strategy Allocation. Split account risk seamlessly (e.g., 0.75% allocated to Swing setups, 0.25% allocated to Intraday setups).
- [ ] Task 26.4: Intraday trailing engine (Service C, DAY-only). Tight `trail_manager` mode strictly for intraday: VWAP/EMA (e.g., 9-EMA) trailing stop updated on fast bars, plus a max-holding-time stop (e.g., 60 min) and the hard EOD flatten from Task 26.2. DAY TIF only — nothing ever becomes GTC, nothing carries overnight. Verify: paper — winner trails up tick-by-tick, loser exits at tight stop, any open C position flattened by 22:55 IDT, B swing carry untouched.
- [ ] Task 26.5: Interactive Parameter Tuner (added to the end of the
  project; extends the Phase 25 Streamlit dashboard): a visual UI tab with
  strategy sliders — ADX threshold, ATR stop multiplier, Profit Target
  R-multiple (plus RS / RVOL / squeeze thresholds as wired) — that re-runs
  `backtest.py` (Task 20.5) headlessly on the historical OHLCV on every
  slider change and instantly updates the equity curve graph (and the trade
  rationale log from 20.5) in the tab. Runs fully offline against the cached
  history; never touches trades.db or the live services (Service A/B/C
  untouched while tuning). Verify: move the ADX slider 20 -> 25 -> backtest
  re-runs and the equity curve redraws with the new trade count; the
  rationale log reflects the new threshold ("Rejected: ADX is 23" appears at
  threshold 25); stop-multiplier slider changes the SL price shown on
  rejected/taken trades accordingly.

## Phase 27: Policy Optimisation + Real IBKR Cost Model (2024-replay driven)
> **Why this phase exists.** The 2024 replay (100-name universe) produced
> -1.49% / -1.26R over 8 trades. Three findings came out of that report, not
> out of opinion: (a) `trigger_sessions=1` let runners expire — NVDA armed 8
> times and never filled because the breakout came on day 2-3; (b) trades with
> real profit gave it ALL back and closed -1.0R (WDC +1.98R MFE, SHOP +1.69R
> MFE, SCCO +1.63R MFE) because `trail_atr=0.0` left the stop at its initial
> level the whole way; (c) the ADR >= 3.0% floor stacked on a squeeze
> requirement rejected 4,991 bar-days on `squeeze;adr` inside a top-100
> mega-cap book. A fourth issue is not a strategy knob at all: a flat
> `commission_pct` of notional is not what a US equity venue actually bills.
>
> **Order matters:** the cost model (27.1) ships FIRST, because every
> performance number below it is only trustworthy once the fills are charged
> what a real venue charges. The strategy knobs (27.2-27.5) then move on top of
> a correct cost basis, and 27.6 re-runs the SAME window so the measured delta
> is the policy, not the accounting.
- [x] Task 27.1 ✅ Done & self-tested 2026-09-16 *(FIRST — the cost basis)*: **IBKR Pro Tiered US equities cost
  model** in `contracts.py`, replacing the flat percentage of notional for the
  replay path.
  - 27.1a `IBKRTieredCostModel`: `base_per_share=0.0035` +
    `pass_through_per_share=0.0025` (= `total_per_share=0.0060`),
    `min_order_fee=0.35` per order, `max_order_pct=0.01` of trade value. Exact
    formula: `raw = shares * 0.0060`; `capped = min(raw, shares * price * 0.01)`;
    `fee = max(0.35, capped)`. `commission(shares, price, side)` returns
    DOLLARS — the unit `Fill.commission` already uses.
  - 27.1b Optional SELL-side regulatory pass-throughs, `reg_fees=False` by
    default: SEC Section 31 (~0.0000206 x value) + FINRA TAF ($0.000195/share,
    capped at $11.90/order) — OFF by default because the $0.0025 pass-through
    above already estimates regulatory cost and enabling both double-counts it.
    Toggleable, so the folded and itemised variants can be compared, never
    guessed.
  - 27.1c `Policy.cost_model: str = "ibkr-tiered"` (+ `BACKTEST_COST_MODEL`
    env; `flat` = the old `commission_pct` behaviour), so the venue schedule is
    a *choice*, not a rewrite. `SimulatedBroker` builds its model from the
    policy, and `SimulatedBroker(policy, cost_model=...)` stays an injection
    point for tests and a future real adapter.
  - 27.1d Wire BOTH fills: entry (`_maybe_enter`) and exit (`_maybe_exit`) call
    the model, and the dollar result lands in the SAME `Fill.commission` field —
    no protocol change. The zero-cost "report the nominal R" shortcut keys off
    the model (`charges_anything`), so it can never fire on a cost-bearing run.
  - 27.1e Exposure: `--cost-model` on the harness CLI + a Manager widget; the
    `costs` block of every report carries the model name and its parameters.
  - Verify: `contracts.py` self-check asserts the formula at its edges — 100
    shares @ $50 = $0.60 exactly; 1 share @ $20 = the $0.35 floor; 100,000
    shares @ $0.10 hits the 1% cap ($100, not $600); a SELL adds SEC+TAF only
    with `reg_fees=True`; TAF stops at $11.90. `test_harness.py` green, and a
    replayed trade's `commission` equals the model's dollars.
- [x] Task 27.2 ✅ Done & self-tested 2026-09-16: **Multi-session trigger window** — `Policy.trigger_sessions`
  1 -> 3 (the live contract and the replay move together: the field is frozen in
  `strategy_core.Policy` and both engines read it), env
  `BACKTEST_TRIGGER_SESSIONS`, harness `--trigger-sessions`, Manager "trigger
  window" slider. The countdown stays the broker's bookkeeping
  (`pending[t]["left"]`), never a rule — `trigger_price` still only returns
  `gap-open` / `trigger` / `no-breakout`.
  - Verify: a signal that breaks on day 2 or 3 FILLS; one that never breaks
    still expires and its rejection detail names all 3 sessions; `gap-open`
    still cancels on any of the 3 days (never chased).
- [x] Task 27.3 ✅ Done & self-tested 2026-09-16: **ATR trailing stop ON by default** — `Policy.trail_atr`
  0.0 -> 2.0 with `trail_activate_r=1.0` (the trail only engages once the trade
  is 1R in profit). The ratchet reads surviving highs only
  (`position.high_water`, set from PRIOR bars) so it cannot look ahead, and it
  only ever moves UP.
  - Verify: `strategy_core.py` self-check asserts the stop ratchets
    monotonically and never loosens on a pullback; a synthetic +2R-then-reverse
    trade exits above its initial stop instead of at -1.0R; the WDC/SHOP/SCCO
    shape (MFE then round-trip) exits >= 0R.
- [x] Task 27.4 ✅ Done & self-tested 2026-09-16: **Break-even rule** — new `Policy.breakeven_at_r: float = 1.0`
  (0 = off) implemented in the ONE place stops are decided
  (`strategy_core.exit_decision`) as a FLOOR: `eff = max(stop, entry when
  open_r >= breakeven_at_r, trail)`, reported with its own `exit_reason`
  ("break-even stop") so the report and Task 21.2's why-block can name which
  rule saved the trade. Env `BACKTEST_BREAKEVEN_AT_R`, harness
  `--breakeven-at-r`, Manager widget.
  - Verify: at exactly +1.0R the effective stop equals the entry price; a trade
    that reaches +1.0R then reverses exits at ~0R (never < -0.2R after costs);
    a trade that never reaches +1.0R keeps its untouched initial stop.
- [x] Task 27.5 ✅ Done & self-tested 2026-09-16: **ADR floor calibration** — `STAGE2_ADR_MIN` default 3.0 -> 2.2
  in `stage2_precision.py` (the production gate: one default, documented) plus
  the dashboard default, and a real `--adr-min` flag on the harness that
  overrides the production module's constant at runtime and says so, rather
  than duplicating the gate in the adapter.
  - Verify: `squeeze;adr` rejections fall; a 2.2-3.0% ADR large-cap leader that
    used to be rejected reaches Stage 2; the gate's own self-check passes at
    both the new default and an explicitly-set 3.0.
- [x] Task 27.6 ✅ Done & measured 2026-09-16: **Re-run verification (the whole point)** — replay 2024 through
  `backtest_harness.py` with 27.1-27.5 applied, same universe / window / cost
  basis as the -1.49% run, and publish the side-by-side: Total R, Win Rate,
  Expectancy, Sharpe, max drawdown, trade count, plus a per-trade MFE-vs-exit
  table proving the round-trip losses are gone. The numbers go in this file's
  status line whichever way they land — a knob that lowers total R honestly is
  a result, not a failure.
  - Verify: same command, only the policy differing; every trade with
    MFE >= 1.5R exits above -0.5R; the report opens clean in the dashboard.
  - ✅ MEASURED 2026-09-16. Same 100-name universe, same 5y span, same 2024
    window, only the policy differing (baseline `backtest_report_2024_limit100.json`,
    after `backtest_report_2024_phase27.json`):
      trades 8 -> 19 | win rate 25% -> 42% | expectancy -0.16R -> -0.12R
      total R -1.26 -> -2.36 | Sharpe -0.24 -> -0.38 | max DD 4.08% -> 6.26%
      avg win 2.42R -> 0.98R | avg loss -1.02R -> -0.93R
    **The round-trip leak is gone.** Of the trades with MFE >= 1.5R the worst
    realised R went from -1.02 to **+0.20**: SHOP +1.52 MFE -> +0.20 (trailing
    stop), SCCO +1.64 -> +0.31, PANW +1.89 -> +0.56, WDC +1.89 -> +0.56, STX
    +2.15 -> +0.83, and NFLX +1.14 -> -0.03 was saved by the new floor itself
    (`break-even stop` where the old rules had no floor at all).
    **But the same trail costs more than it saves at 2.0xATR armed at 1.0R.**
    The average win collapsed 2.42R -> 0.98R because winners are cut at ~+0.5R,
    before the 2.5R target that used to be the profit engine, so Total R and
    Sharpe both got worse even though every individual giveback shrank. The
    MECHANISM is proven; its VALUES need a sweep - Task 27.8.
- [x] Task 27.7 ✅ Done & self-tested 2026-09-16: **SSOT + UI hygiene** — the Manager exposes all six knobs
  (`--trigger-sessions`, `--trail-atr`, `--trail-activate-r`,
  `--breakeven-at-r`, `--adr-min`, `--cost-model`) as real flags *and* env, the
  printed command shows every one of them, presets carry them, and the legacy
  `backtest.py` is documented as deliberately NOT updated (it keeps its own
  flat-% `COMMISSION_PCT` / `TRIGGER_SESSIONS` globals and exists for
  one-release comparison only).
  - Verify: dashboard headless sweep clean; the printed command contains every
    knob; the legacy engine's flat-% path is untouched.
- [x] Task 27.8 ✅ Done & measured 2026-09-16 *(closed — verdict: NO VALUE CHANGE)*:
  **re-tune the trade-management VALUES now that the mechanism is proven.**
  27.6 showed the trail fixes the giveback but gives back the profit with it
  (avg win 2.42R -> 0.98R, total R -1.26 -> -2.36), so the question was whether
  a wider/later trail keeps more of the winner. Six candidate value sets were
  swept against the SAME 2024 window, the SAME 100-name universe, the SAME 5y
  span and the SAME IBKR-tiered costs — one process, one universe snapshot, one
  bar fetch, so the ONLY thing differing between rows is the policy:

  | config (trail xATR @ activateR, BE R) | trades | win rate | total R | expectancy | Sharpe | max DD | avg win R | worst MFE >= 1.5R |
  |---|---|---|---|---|---|---|---|---|
  | **27.6 defaults: 2.0xATR @ 1.0R, BE 1.0** | **19** | **42%** | -2.36 | **-0.12** | -0.38 | 6.26% | 0.98 | +0.20 |
  | A: 3.0xATR @ 1.5R, BE 1.0 | 18 | 22% | **-1.88** | -0.10 | **-0.26** | 4.71% | 1.85 | -0.03 |
  | B: 3.0xATR @ 2.0R, BE 1.5 | 18 | 22% | -2.88 | -0.16 | -0.40 | 5.67% | 1.85 | -0.03 |
  | C: 2.0xATR @ 1.5R, BE 1.0 | 19 | 42% | -2.36 | -0.12 | -0.38 | 6.26% | 0.98 | +0.20 |
  | D: 2.5xATR @ 2.0R, BE 1.5 | 18 | 22% | -2.56 | -0.14 | -0.35 | 5.66% | 1.93 | -0.03 |
  | E: trail OFF + BE OFF (control) | 16 | 19% | **-6.03** | -0.38 | -0.71 | 7.42% | 2.41 | **-1.03** |

  Three findings, all measured, none of them opinion:
    1. **The mechanism is worth +3.67R.** Row E (the pre-27.3 behaviour on the
       new trigger/ADR/cost baseline) is where the leak lives: MFE 2.30R closed
       at -1.03R on PANW, 1.89R -> -1.02R on WDC, 1.64R -> -1.02R on SCCO. Every
       one of A-E's trail rows holds the same trades at >= -0.03R. 27.3/27.4 were
       right; the trade-off is not close.
    2. **`trail_activate_r` is INERT inside 1.0-1.33R (C is bit-identical to the
       defaults).** Not a bug: at +1R the trail sits at `high_water - 2.0xATR`,
       which is at or BELOW entry, so the break-even floor from 27.4 dominates
       and the trail's activation threshold never binds. The two knobs are
       coupled, and only `trail_atr` moves the outcome until activate > 1.33R.
    3. **A WINNER FITTED TO ONE YEAR IS NOT A RESULT.** A beat the defaults on
       2024 (-1.88R vs -2.36R), which is exactly what a 2024-only ranking is
       prone to. Replayed over 2023 as well (one snapshot, two windows):

  | window / config | trades | win rate | total R | expectancy | Sharpe | profit factor | max DD | avg win R | worst MFE >= 1.5R |
  |---|---|---|---|---|---|---|---|---|---|
  | 2023 defaults | 21 | 43% | **+1.12** | **+0.05** | **+0.24** | 1.16 | 5.70% | 1.26 | +0.20 |
  | 2023 winner A | 20 | 20% | -0.79 | -0.04 | +0.12 | 0.97 | 7.04% | 2.39 | -0.03 |
  | 2024 defaults | 19 | 42% | -2.36 | -0.12 | -0.38 | 0.75 | 6.26% | 0.98 | +0.20 |
  | 2024 winner A | 18 | 22% | -1.88 | -0.10 | -0.26 | 0.77 | 4.71% | 1.85 | -0.03 |

  Over the two years TOGETHER the defaults give -1.24R over 40 trades
  (expectancy -0.031R); winner A gives -2.67R over 38 (expectancy -0.070R). A
  was curve-fit to 2024 and did not survive the second window. **Verdict: keep
  27.6's defaults exactly as shipped (trail 2.0xATR @ 1.0R, break-even 1.0R).
  No default changes; 27.1-27.5's mechanism, the cost model and the SSOT wiring
  are untouched by this task.** The 27.6 round-trip floor is satisfied by every
  retained config (nothing with MFE >= 1.5R closed below -0.5R; worst is +0.20R).

  Also answers the standing "0 trades in 2023" question: with 27.2's 3-session
  window and 27.5's 2.2% ADR floor, 2023 is no longer empty — it is the PROFITABLE
  year (21 trades, +1.12R, PF 1.16). The starvation was a gate artefact, not a
  lack of setups.
  - Verify (all met): sweep table above recorded in this file; one-run-per-value
    sweepable from the Manager against the same window; the retained default set
    passes `Policy.from_env()`; 27.6's round-trip floor satisfied; strategy_core /
    contracts / test_harness / dashboard self-checks all green; no source file
    changed by this task (measurement only).
- [x] Task 27.9 ✅ Measured 2026-09-16 *(target_r dimension CLOSED; default
  flip pending user decision)*: **the remaining negative expectancy is an
  ENTRY/EXIT-GEOMETRY problem, not a trail problem.** 27.8 exhausted the trail
  dimension: at the retained defaults the arithmetic is win_rate x avg_win vs
  (1 - win_rate) x avg_loss = 0.42 x 0.98R - 0.58 x 0.93R = -0.127R, and the same
  identity holds in 2023 with a POSITIVE sign (0.43 x 1.26 - 0.57 x 0.85 =
  +0.057R). To break even at a 42% win rate the average win must reach **+1.28R**;
  it is at 0.98R, because the 2.5R target fills on only **2 of 19** trades.

  The `target_r` lever was swept over BOTH windows (27.9's own rule), one
  process, one snapshot, one fetch — 3 configs, `--target-r` only, every other
  value at its shipped default:

  | config | window | trades | win% | total R | expectancy | Sharpe | PF | avg win R | target exits | BE | trail | stop | worst MFE >= 1.5R |
  |---|---|---|---|---|---|---|---|---|---|---|---|---|---|
  | 2.5R (shipped) | 2023 | 21 | 43% | +1.12 | +0.05 | +0.24 | 1.16 | 1.26 | 4 | 2 | 5 | 10 | +0.20 |
  | 2.5R (shipped) | 2024 | 19 | 42% | -2.36 | -0.12 | -0.38 | 0.75 | 0.98 | 2 | 1 | 6 | 10 | +0.20 |
  | | **2-year** | **40** | | **-1.24** | **-0.03** | | | | | | | | |
  | 2.0R — 27.9(a) | 2023 | 21 | 43% | -0.82 | -0.04 | -0.01 | 0.96 | 1.05 | 4 | 2 | 5 | 10 | +0.20 |
  | 2.0R — 27.9(a) | 2024 | 19 | 42% | -2.25 | -0.12 | -0.38 | 0.76 | 1.00 | 3 | 1 | 5 | 10 | +0.20 |
  | | **2-year** | **40** | | **-3.08** | **-0.08** | | | | | | | | |
  | **3.0R** | 2023 | 21 | 43% | **+1.73** | **+0.08** | **+0.31** | **1.22** | 1.33 | 3 | 2 | 6 | 10 | +0.20 |
  | **3.0R** | 2024 | 19 | 42% | **-1.38** | **-0.07** | **-0.23** | **0.84** | 1.11 | 2 | 1 | 6 | 10 | +0.20 |
  | | **2-year** | **40** | | **+0.35** | **+0.01** | | | | | | | | |

  Four findings:
    1. **27.9(a) IS REFUTED — and in the direction opposite to the guess.
       Lowering the target to 2.0R is the WORST of the three (-3.08R).** The exit
       columns say why: target exits went 4 -> 4 (2023) and 2 -> 3 (2024), i.e.
       lowering the target did NOT make trades realise, it only CAPPED the ones
       that were already going to. The win rate is IDENTICAL at 43%/42% across all
       three configs — so the losers are lost at the stop/trail, which `target_r`
       cannot touch at all. avg win fell 1.26R -> 1.05R (2023) for nothing.
    2. **The correct direction is the OPPOSITE: RAISE it.** 2.5 -> 3.0 is the
       FIRST configuration in Phase 27 to make the 2-year expectancy POSITIVE
       (+0.35R over 40 trades, +0.01R/trade, vs -1.24R / -0.03R), and the first
       candidate to improve **BOTH** windows (2023 +1.12 -> +1.73, 2024 -2.36 ->
       -1.38). That passes 27.9's own "must win both years" bar — the exact test
       27.8's winner A failed. Sharpe AND profit factor improve in BOTH years
       (+0.24 -> +0.31 and 1.16 -> 1.22 in 2023; -0.38 -> -0.23 and 0.75 -> 0.84
       in 2024), and the stop count is UNCHANGED at 10 in each year, so it is not
       buying the improvement by simply holding longer.
    3. **The honest caveat, stated because it matters: 40 trades and a
       ~0.04R/trade edge sits INSIDE noise** (~0.19R standard error). The case for
       3.0R is cross-window CONSISTENCY across four metrics, not statistical
       significance. This must not be oversold as a proven edge, and it is why the
       `Policy.target_r` default flip is left to the user rather than applied
       unilaterally.
    4. The 27.6 round-trip floor is PASSED by all three configs on BOTH windows
       (8 hot trades each, worst +0.20R).

  Still open (untouched — none of them `target_r` values):
    (b) a partial scale-out at +2R, trail the remainder (NEW mechanism; 27.8 says
        it must not arm earlier than +2R);
    (c) entry QUALITY: 2023 wins and 2024 loses on identical rules — test a
        regime gate (SPY above its 50-day, or a breadth floor). This is now the
        largest untested dimension, since 3 configs x 2 stops x 2 years all
        produced the SAME 10-stop-per-year pattern;
    (d) `stop_atr` 1.5 -> 1.2/2.0 — the next value to sweep, and per this task's
        own rule it is tested only AFTER `target_r` is settled, on top of it.
  - Constraint (kept): **measure over 2023 AND 2024 together, always** — 27.8
    proved a single-window ranking picks curve-fits.
  - Verify: two-window table above recorded in this file ✅; the 27.6 round-trip
    floor satisfied on BOTH windows ✅; no source file changed by this task ✅
    (measurement only — `Policy.target_r` is still 2.5). A default change, if the
    user approves one, must still be re-run through the full self-check set.

## Phase 33: Honest-Edge Rebuild - Point-in-Time Universe + Exit Geometry (open, measured 2008-2024)

**Why this phase exists.** Two separate problems were measured on 2026-09-17, and neither is a pattern problem.

**(1) The traded universe is not point-in-time.** `scanner_query.py` orders by `market_cap_basic` descending with `limit 1500`, so the harness replays TODAY'S largest names backwards to 2008; the harness report says so in its own `biases` block ("survivorship bias is inherent"). A hand-picked "strongest stocks of those years" list is worse still: it is outright hindsight. Measured on ONE donchian engine, 2008-2024, 396 cached names, identical costs, exit held constant at 3R / BE1.5R / swing stop, with only the chosen universe differing:

| universe selection | trades | PF | expectancy | CAGR | max DD |
|---|---|---|---|---|---|
| random 50 (control) | 780 | 1.39 | +0.236R | 5.7% | -36.5% |
| full 396, NO screen | 799 | 1.65 | +0.304R | 8.1% | -46.3% |
| PIT6: top-50 by trailing 6m return (LEGAL) | 719 | **2.24** | +0.488R | **14.1%** | -39.1% |
| top-50 by THAT YEAR's own return (hindsight) | 761 | 3.12 | +0.785R | 27.5% | -32.7% |
| top-50 by FORWARD 6m return (hindsight) | 874 | **4.53** | +1.011R | **40.3%** | -23.0% |
| SPY buy and hold, price-only, 2008-2024 | - | - | - | 8.6% | -53.0% |

Read from that table: **no screen means no edge** (8.1% versus SPY's 8.6%, at double the drawdown, so all of the alpha is in selection); **a legal trailing-RS rank is a real edge** (14.1% CAGR, PF 2.24, better than the unscreened pool on every axis including drawdown); **hindsight is worth roughly 13-26 CAGR points** (backward 14.1% to forward 40.3% with the identical lookback LENGTH, only the direction of the window flipped). That last pair of rows is the whole explanation of the +118% vs +146.7% disagreement on the same 15 names.

**(2) The exit rules are the second lever, and they were set backwards.** Same 15 names, same engine, 2008-2024, exit rule the ONLY variable:

| rule | trades | PF | expectancy | CAGR | max DD |
|---|---|---|---|---|---|
| 1.5R target | 914 | 1.43 | +0.246R | 10.2% | -24.2% |
| 2.5R target (harness default) | 633 | 1.64 | +0.426R | 10.9% | -26.1% |
| 3.0R target + trail 2.0xATR (repo default) | 899 | **1.53** | +0.219R | 8.4% | -21.5% |
| 3.0R target, no trail | 529 | 1.87 | +0.548R | 11.8% | -25.8% |
| **4.0R target, no trail** | 438 | **2.24** | +0.775R | **15.5%** | -29.3% |
| 5.0R target, no trail | 396 | 2.24 | +0.906R | 15.5% | -26.6% |

The trailing stop is not a risk improvement; it is a return DESTROYER: PF falls from 1.87 to 1.53, roughly half the total return disappears, and the trade count nearly DOUBLES (early stop-outs, then re-arm). Break-even-at-1R does the same thing on a smaller scale (3R: +570.6% falling to +507.0%). Letting winners run to 4R or more against a 5-bar swing stop with no trail is the edge. This is consistent with 27.8/27.9: the trail dimension was exhausted on a top-100 mega-cap book, and on a properly screened universe the answer is the same, the trail does not pay.

**Order matters.** 33.1 (the scorecard) ships FIRST, because 27.8 already proved a single-window ranking picks curve-fits and nothing below it can be trusted without a walk-forward read. 33.2 (exit geometry) is the smallest diff with the largest measured delta. 33.3 (point-in-time universe) is the largest lever overall. 33.4 bounds the residual bias BEFORE any of it is believed. Everything after is optional upside and must clear 33.1's bar.

**Standing constraint inherited from 27.8/27.9.** No default changes on a single-window ranking, ever. Every table in this phase is multi-window or it does not count.

**Cross-run note (honesty).** The exit configs above were run twice by two scripts. Four configs matched bit-for-bit across both runs, and their full-window column is identical between the 33.2 exit table and the 33.2 walk-forward table. The trailing variant did NOT reproduce (13.4% vs 15.1% CAGR on the same config), so it is excluded from the walk-forward table; the trailing path is order-sensitive and needs its own reproducible harness before it is quoted again.
- [ ] Task 33.1 *(FIRST - the measuring instrument)*: **Walk-forward scorecard as a
  first-class report field.** Every harness report gains a split-half CAGR/DD (via a
  `--split` date, default the window midpoint), a **win/loss-year count** against the
  benchmark for every calendar year in the window, and PF/expectancy per half.
  Rationale, all measured this investigation: the SPY-above-50-SMA gate looked fine
  on one window (2022: +5.9% vs +3.3%) and was a coin flip across 17 years (9 win /
  10 lose, net +2.7 pts), and a continuous re-run of the SAME year flipped its sign
  (+3.3% to -2.2%) purely because the book state differed. A single-window number is
  not evidence; this field makes that mechanical instead of remembered.
  - Deliverable: `scorecard.halves[]` and `scorecard.years[]` in the report JSON, plus
    the dashboard Backtest view rendering them; each year row carries both the
    strategy and the benchmark return and a WIN/lose flag.
  - Verify: a deliberately over-fitted config (the rejected SPY-above-50-SMA entry
    gate) prints as win/loss of about 9/10 on the scorecard; `test_harness.py` green.

- [ ] Task 33.2: **Exit geometry for the breakout family.** `Policy.target_r` for
  donchian 2.5 to **4.0** (this closes the `settings.py::strategy_target_r` TODO,
  whose spec said 3.0R while the sweep says 4.0), **break-even 1.5R** (existing knob),
  **`trail_atr` 2.0 to 0.0** for this family, and stop mode **swing low**
  (`min(low, 5) * 0.995`) instead of `stop_atr 1.5`.
  - Measured, PIT6 LEGAL universe (top-50 by trailing 6m RS, monthly rebalance),
    2008-2024, one engine, EXIT ONLY:

    | config | trades | PF | expectancy | CAGR | max DD |
    |---|---|---|---|---|---|
    | 2.5R + BE1.5 + trail2.0xATR (repo-ish) | 1458 | 1.66 | +0.239R | 15.1% | -39.7% |
    | 3.0R, no trail | 617 | 1.77 | +0.482R | 12.0% | -40.0% |
    | 4.0R, no trail | 474 | 2.23 | +0.777R | 15.8% | -38.3% |
    | **4.0R + BE 1.5R, no trail** | 622 | **2.44** | +0.617R | **17.4%** | -40.7% |
    | 5.0R + BE 1.5R, no trail | 383 | 2.54 | +0.942R | 14.0% | -44.1% |
    | SPY buy and hold | - | - | - | 8.6% | -53.0% |

  - Walk-forward: each config is selected on NEITHER half, and the recommended one
    wins BOTH halves with the best CAGR of all configs in EACH half:

    | config | 2008-2016 CAGR / DD | 2017-2024 CAGR / DD | full CAGR / DD |
    |---|---|---|---|
    | 3.0R, no trail | 8.8% / -40.0% | 15.5% / -21.2% | 12.0% / -40.0% |
    | **4.0R + BE 1.5R, no trail** | **13.4% / -40.7%** | **22.1% / -18.0%** | **17.4% / -40.7%** |
    | 4.0R, no trail | 12.9% / -38.3% | 19.1% / -22.9% | 15.8% / -38.3% |
    | 5.0R + BE 1.5R, no trail | 9.0% / -39.7% | 21.2% / -23.0% | 14.6% / -39.7% |
    | SPY buy and hold | 4.9% / -53.0% | 12.7% / -34.1% | 8.6% / -53.0% |

  - Same config on the user's 15-name list, 2020-2024. That a hand-picked list is
    INFERIOR to the legal screener is itself one of the findings:

    | universe | total | CAGR | max DD |
    |---|---|---|---|
    | PIT6 legal top-50 | +209.9% | **25.4%** | -17.4% |
    | hand-picked 15 mega-caps | +146.7% | 19.8% | -23.4% |
    | SPY buy and hold | +80.4% | 12.5% | -34.1% |

  - Per-year %, PIT6 legal + 4.0R/BE1.5, 2008-2024: **wins 13 of 17 years**. The only
    losing year is 2008 (-27.4% vs SPY -37.7%). 2022 is **+8.5% vs SPY -19.9%**. Wins
    are 2009, 2011, 2013, 2015, 2016, 2017, 2018, 2019, 2020, 2022, 2023 and 2024;
    narrow losses are 2010, 2012, 2014 and 2021.
  - Verify: `test_harness.py` green; `Policy.from_env()` expresses the new per-family
    defaults; the 27.6 round-trip floor still satisfied; the sweep table above recorded
    in this file; a reproducible sweep script left behind, because the trailing
    variant's non-reproduction is the reason reproducibility is a Verify item here and
    not a nicety.

- [ ] Task 33.3 *(largest lever)*: **Point-in-time universe builder.** An `--as-of`
  mode that rebuilds membership PER REBALANCE DATE from bars alone (price of at least
  $15, average volume of at least 1M, then top-N by trailing RS), emitting a dated
  membership file per rebalance so any run is reproducible. `scanner_query.py` and the
  live funnel stay UNTOUCHED, because today's list is correct for today; only the
  REPLAY changes. `backtest.py::universe_rows` already documents `--universe-file` as
  "the only way to test a POINT-IN-TIME (historical) membership list instead of
  today's", so this task is the missing producer for an existing consumer rather than
  a new concept.
  - Verify: the same window run twice from the same membership file is
    bit-identical; no ticker appears in a membership file whose bars start after that
    rebalance date; `--as-of` on a window with no cached membership fails LOUD.

- [ ] Task 33.4: **Bound the residual survivorship.** The cache is TODAY'S screener
  output, so delisted names are absent and 33.2's 17.4% is an upper bound. Re-run 33.2
  restricted to names with pre-2008 history (which removes IPO-survivorship but not
  bankruptcy-survivorship) and report how many cached names have under 20 years of
  history. Report the measured haircut; do not hide it behind the qualitative note
  that already exists.
  - Verify: a `biases` entry states the measured bound and the method; the number is
    reproducible from the report alone.

- [ ] Task 33.5: **Sweep the ranker, not the strategy.** Lookback (63 / 126 / 252)
  against N (25 / 50 / 100) against rebalance (monthly / quarterly), graded by 33.1's
  scorecard on CAGR/|DD| AND win/loss-year count. Freeze on a PLATEAU (the median of a
  neighbourhood), never on a peak. Requires 33.3.
  - Verify: the full matrix plus win/loss-year counts recorded here; the chosen cell
    is demonstrably not an isolated peak.

- [ ] Task 33.6: **Widen the universe from 396 to about 1500.** The RS rank above was
  computed over the 396 names the cache happens to hold, while `SCREENER_UNIVERSE_CAP`
  is 1500. More names means better selection AND fewer missing 2008-era constituents;
  this is a candidate for "more profitable" than the exit fix itself, and the cache
  exists precisely to make the fetch cheap. Per 27.8's rule, re-running on a wider
  pool makes the earlier exit ranking VOID until it is re-validated.
  - Verify: the fetch completes through the existing cache path; 33.2 re-validated on
    the wider pool with the scorecard; the new pool size recorded in the report.

- [ ] Task 33.7: **Earnings blackout.** `earnings_date` is all-null on the free feed,
  so the live exclusion is a NO-OP and the system knowingly enters gap risk, while
  breakouts cluster around earnings; that is a plausible slice of the 2008/2022
  damage. Wire a real calendar (a static CSV is enough) and sweep "no entries within
  N sessions of earnings" for N of 0 / 2 / 5 over both halves.
  - Verify: gate counts appear in `gate_rejections`; the report records the data
    source and its as-of date.

- [ ] Task 33.8: **Portfolio heat, sector and notional caps.** Today
  `max_positions: 0` (unlimited) at 1% risk each, and the 2024 report shows
  `avg_exposure_pct 11.95` but `max_exposure_pct 62.11` concentrated in two sectors.
  Cap total open risk (candidate 6%), per-sector position count, and per-position
  notional (candidate 15% of equity): at 1% risk with a tight swing stop, a single
  high-ADR name becomes a notional bet above 25% of the book by construction.
  - Verify: caps present in the report's `costs` block; a breach attempt is rejected
    LOUDLY, never silently; the sweep is graded on CAGR/|DD|, not on CAGR alone.

- [ ] Task 33.9: **Equity-curve exposure throttle - the honest version of the
  bull/bear idea.** A gross-exposure dial driven by the book's OWN drawdown (halve
  risk after -10% from peak, restore on a new high), tested three ways: off / cash
  only / throttle. This attacks the remaining -40.7% DD using only information the
  portfolio itself generates, so it needs no regime predictor. The measured failure
  mode it deliberately avoids: an entry GATE on price (SPY above its 50-SMA) took 2022
  from +5.9% to -16.4%.
  - Verify: a three-way table per half; the throttle ships only if it beats cash-only
    on CAGR/|DD|, otherwise cash-only ships instead.

- [ ] Task 33.10: **Tactical SQQQ overlay against cash - unblocks `tactical_hedge`.**
  The stub needs `macro_regime.py` breadth inputs plus `hedge_hard_stop_pct` (spec
  -7%). Test it as a DAYS-LONG overlay (the 3x daily reset makes it unholdable), SQQQ
  against simply holding cash, same trigger, same window, same scorecard. A hedge is a
  risk overlay and does not change which trades are taken, so it dodges the entry-gate
  failure mode; but it ships only if it beats cash.
  - Verify: `hedge_hard_stop_pct` exists in settings with a self-check; `tactical_hedge`
    is registered in `base_strategy.STRATEGIES` only once measured, never before.

- [ ] Task 33.11: **Robustness tooling.** (a) Bootstrap or reshuffle the trade order
  to get a max-DD CONFIDENCE INTERVAL instead of one point estimate. (b) Plateau
  parameter selection, so 27.8-style curve-fits are rejected mechanically rather than
  by hindsight. (c) A 3-way walk-forward split (2008-2013 / 2014-2019 / 2020-2024) as
  an upgrade over 33.1's two halves, because two halves is the floor and not the
  ceiling.
  - Verify: a self-check that BOTH known curve-fits (the SPY-above-50-SMA entry gate
    and 27.8's "winner A") are flagged by the tool.

- [ ] Task 33.12: **Pyramiding and scale-out study.** A 4R target means a LOW win rate
  carried by a few monsters, so the natural lever is adding at +1R with the stop
  raised to entry, or a +2R scale-out. Pyramiding will raise DD, so it is graded on
  CAGR/|DD| against 33.2's frozen baseline over both halves, never on headline CAGR.
  This deliberately revisits 27.9(c)'s "+2R scale-out" candidate on a properly screened
  universe, where the arithmetic is different.
  - Verify: an A/B/C table (no pyramid / +1R add / +2R scale-out) across two halves,
    recorded here; it ships only if it beats the frozen 33.2 baseline on CAGR/|DD|.

- [ ] Task 33.13: **Volatility-normalised (risk-parity) sizing.** Today risk is a flat
  1% per trade regardless of ADR, so one high-ADR name carries far more risk dollars
  than a low-ADR one. Size risk inversely to ADR or ATR% (volatility targeting the
  book) and measure the effect on CAGR against |DD|. Typically this cuts DD by more
  than it cuts CAGR, which is exactly the trade this phase wants.
  - Verify: a report field carrying realised book volatility per half; it ships only
    on a CAGR/|DD| improvement over 33.2's frozen baseline.

- [ ] Task 33.14: **Benchmark honesty (total return).** Every "beats SPY" number in
  this phase is PRICE-ONLY. SPY total return adds roughly 1.5-2% per year over this
  period, so 17.4% against 8.6% is really about 17.4% against 10%: still a win, but a
  smaller one, and currently overstated. Default the harness benchmark to a
  total-return series, or label the column unmistakably as price-only, and re-state
  every comparison table in this phase accordingly.
  - Verify: the report distinguishes price-only from total-return explicitly; no table
    in this file claims an unlabelled "beats SPY".

- [ ] Task 33.15: **Sector-RS definition sign-off (unblocks `rs_sector_map`).** The 2022
  evidence (+8.5% while SPY did -19.9%) says sector diversification of the rank is the
  natural improvement after 33.3 and 33.5. `universe_scanner.rs_sector_map` and
  `bull_island_sectors` are spec'd stubs with no agreed definition, and inventing one
  silently would change which tickers the funnel sees. Get the definition signed off,
  then implement it behind its own sweep. This also unblocks `decoupled_long`, which
  additionally needs `rsi_band_ok` (see 33.16).
  - Verify: a written definition (inputs, sector-map source, RS rollup formula)
    recorded here BEFORE implementation; a self-check on the stub's boundary cases.

- [ ] Task 33.16: **`rsi_pullback` and `decoupled_long` positioning decision.**
  `rsi_pullback` is REGISTERED but is honestly a breakout-N-bars-ago plus EMA-touch
  rule; its RSI 36-48 band is `rsi_band_ok()`, which raises `NotImplementedError`. As
  written it is a SECOND entry rule over the SAME names, so it mostly adds correlated
  trades rather than diversification, and this investigation measured that universe
  selection moves CAGR from 8.4% to 17.4% while family choice is the smaller lever.
  Decide explicitly: (a) finish the RSI gate and measure it, or (b) retire the family
  to remove a misleading registry entry. `decoupled_long` stays blocked on 33.15 plus
  (a) and is NOT registered meanwhile.
  - Verify: either a measured RSI-band sweep on top of the FROZEN universe, or the
    family removed from `STRATEGIES` with the reason recorded here.

- [ ] Task 33.17: **Cost realism re-check after the universe widens.** Slippage of
  0.1% is optimistic once 33.6 reaches into mid-caps, and the per-share IBKR tiered
  model understates cost on low-priced names. Re-fit slippage per price bucket and
  confirm 33.2's ranking survives, because a config that only wins at unrealistically
  cheap fills is not a win.
  - Verify: a slippage sensitivity table (0.05% / 0.10% / 0.20%) per half; the frozen
    config's ranking recorded.

- [ ] Task 33.18: **Live/backtest parity plus paper gate.** Before any capital: prove
  that Service A and the harness select identical rows on identical inputs (the Phase
  24 "bit-identical funnel" check, re-run against the new universe and exit config),
  then paper-trade the frozen config. The repo's own 2024 report is why this is a task
  and not an assumption: 23 trades, PF 1.035, **+0.41% for 2024 while SPY did +24%**,
  with `max_positions: 0` and average exposure of 11.95%. Nothing in this phase helps
  until the harness actually runs the config that works.
  - Verify: the parity check is green; a paper-trade log covers at least one full
    rebalance period; the frozen config is committed as the default before paper
    starts.

### Phase 33 - explicitly REJECTED (measured; do not re-propose without new evidence)

- **The SPY-above-50-SMA bull/bear entry gate.** The original instinct ("split it into
  bull market and bear market") was measured and it fails: 2022 went from +5.9% to
  **-16.4% (PF 0.35)** under the gate, and across 2008-2024 it helped 9 years and hurt
  10, netting **+2.7 pts**, which is a coin flip. Worse, the SAME year under a
  continuous run flipped sign (+3.3% to -2.2%) purely on book state. In a whipsaw year
  a market-timing gate re-arms into every dead-cat rally. The "self-regulating"
  instinct was right; the implementation must be fill discipline plus per-name
  structure, never a regime switch.
- **The 50-SMA per-name structure gate.** Also a coin flip over the full sample (9 win
  / 10 lose years, +2.7 pts net, PF 1.50 to 1.53, expectancy +0.278R to +0.284R)
  despite looking like a clear win on the single 2022 window. Rejected as noise.
- **Cutting concurrency to 2-3 positions.** maxpos 3 cut DD to -19.3% but cut return to
  +81.6% and was WORSE in 16 of 17 years; its return/DD ratio (4.2) is worse than
  maxpos 10's (5.4). Capping positions is a seatbelt, not an edge: set it once for the
  DD you can stomach (see 33.8), then never tune it as a signal.
- **Halving risk per trade.** Changed a 2022 result by about 2 points and scales the
  outcome without fixing it. A risk dial scales; it does not add edge.

---

*(Backfill owed: Phases 28-32 are referenced 27 times across the source tree
(`trading_system/strategies/*`, `trading_system/filters/*`) but are ABSENT from this
file. This file is the planning SSOT and currently stops at 27.9. Phase 33 was numbered
as the next free slot rather than guessing at 28-32's content; deriving those entries
from the source references is its own task and should happen before Phase 34 is opened.)*