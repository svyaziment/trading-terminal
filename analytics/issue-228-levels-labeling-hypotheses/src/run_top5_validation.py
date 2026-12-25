"""Issue #228 Step 10: top-5 cells validation on all 28 tickers.

TOP-5 cells are FIXED from the pilot benchmark (2026-12-24):
  AFKS i225_1d swing touch rr=3        edge=+0.339
  AFKS i225_1d swing touch rr=2        edge=+0.312
  AFKS i225_4h swing+impulse touch rr=2 edge=+0.188
  AFKS i225_4h swing+impulse touch rr=3 edge=+0.186
  LKOH i225_4h swing confirm_close rr=2 edge=+0.179

Benchmark is computed on the 26 OUT-OF-PILOT tickers (all except AFKS, LKOH)
to avoid selection bias. This is a VALIDATION run, not an independent test.
"""
from __future__ import annotations
import os, sys, time, csv, pickle, json
sys.dont_write_bytecode = True
from pathlib import Path
import numpy as np, pandas as pd

ROOT = Path.cwd()
RD = ROOT / "reports" / "228-issue-228-levels-labeling-hypotheses"
SRC = ROOT / "analytics" / "issue-228-levels-labeling-hypotheses" / "src"
CACHE = ROOT / "cache" / "issue-228" / "top5"
sys.path.insert(0, str(SRC))
import levels_build as lb
import levels_store as ls
import level_query as lq
import hypotheses as hyp

K = 3                      # benchmark random entries per setup (reduced for speed)
SEED = 228
COST_PCT = 0.05
MAX_BENCH_SETUPS = 200     # cap benchmark setups per cell to bound runtime
PILOT_TICKERS = ["AFKS", "LKOH"]

# Fixed from pilot benchmark (2026-12-24). DO NOT change after seeing full results.
TOP5 = [
    ("i225_1d", "swing",         "touch",         3.0),
    ("i225_1d", "swing",         "touch",         2.0),
    ("i225_4h", "swing+impulse", "touch",         2.0),
    ("i225_4h", "swing+impulse", "touch",         3.0),
    ("i225_4h", "swing",         "confirm_close", 2.0),
]

def _dump(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    with open(tmp, "wb") as f:
        pickle.dump(obj, f, protocol=4)
    os.replace(tmp, p)

def _load(p):
    with open(p, "rb") as f:
        return pickle.load(f)

def main():
    t_start = time.perf_counter()
    CACHE.mkdir(parents=True, exist_ok=True)
    conn = lb.connect(ROOT)
    dates_list, crep = lb.load_calendar(ROOT)
    cal_dates = np.array([np.datetime64(d) for d in dates_list], dtype="datetime64[D]")
    lo, hi = lb.frozen_bounds(dates_list)
    uni = lb.resolve_research_universe(conn)
    bench_tickers = [t for t in uni if t not in PILOT_TICKERS]
    print("universe=%d bench_tickers=%d (excluding %s)" % (len(uni), len(bench_tickers), PILOT_TICKERS), flush=True)
    print("TOP5 cells (fixed from pilot):", flush=True)
    for c in TOP5:
        print("  %s %s %s rr=%.0f" % c, flush=True)

    # --- PHASE 1: full run of TOP5 on all 28 tickers ---
    all_rows = []
    all_setups = {}  # (ticker, cell_idx) -> list of setups
    for tk in uni:
        t0 = time.perf_counter()
        m, ms = lb.load_minutes(conn, tk, (lo, hi))
        m_ts = m["timestamp"].to_numpy()
        m_open = m["open"].to_numpy(float)
        m_high = m["high"].to_numpy(float)
        m_low = m["low"].to_numpy(float)
        m_close = m["close"].to_numpy(float)
        m_hour = pd.DatetimeIndex(m_ts).hour.to_numpy()
        m_date = m_ts.astype("datetime64[D]")
        n_min = len(m_ts)
        print("[minutes] %s rows=%d load=%.1fs" % (tk, n_min, time.perf_counter()-t0), flush=True)

        for ci, (tf, method, entry_rule, rr) in enumerate(TOP5):
            cell_key = "%s__%s__%s__%s__rr%g" % (tk, tf, method, entry_rule, rr)
            cell_cache = CACHE / ("cell_%s.pkl" % cell_key)
            if cell_cache.exists():
                cd = _load(cell_cache)
                all_rows.append(cd["row"])
                all_setups[(tk, ci)] = cd["setups"]
                print("[cell] %s cached n=%d" % (cell_key, cd["row"]["n_setups"]), flush=True)
                continue
            t1 = time.perf_counter()
            tfd = lb.load_tf_frame(conn, tk, tf)
            cm, cmrep = lb.bar_close_map(tfd, m)
            axis, atrs, closes = lb.last_closed_axis(tfd, cm)
            atr_closed = lb.last_closed_at(m_ts, axis, atrs)
            ct, cc = hyp.build_confirm_series(m_ts, m_close, confirm_minutes=10)
            confirm_close = hyp.last_closed_confirm(m_ts, ct, cc)
            levels = ls.load_levels(conn, tk, tf, method)
            ix = lq.LevelIndex(levels)
            sup_idx = ix.nearest_support_scan(m_ts, m_close)
            veto_idx = ix.veto_scan(m_ts, m_close)
            veto = veto_idx >= 0
            n = n_min
            lvl = np.full(n, np.nan); zl = np.full(n, np.nan); zu = np.full(n, np.nan)
            if len(levels) > 0:
                lv = levels["level_price"].to_numpy()
                lz = levels["zone_lower"].to_numpy()
                uz = levels["zone_upper"].to_numpy()
                valid = sup_idx >= 0
                lvl[valid] = lv[sup_idx[valid]]
                zl[valid] = lz[sup_idx[valid]]
                zu[valid] = uz[sup_idx[valid]]
            flag = np.zeros(n, dtype=bool)
            ctx = hyp.UnitContext(m_ts=m_ts, m_open=m_open, m_high=m_high, m_low=m_low, m_close=m_close,
                                  m_hour=m_hour, m_date=m_date, sup_idx=sup_idx, veto=veto,
                                  zl=zl, zu=zu, lvl=lvl, atr_closed=atr_closed,
                                  confirm_close=confirm_close, flag=flag)
            use_confirm = entry_rule == "confirm_close"
            geom = hyp.geometry_mask(ctx.m_close, ctx.zl, ctx.zu, ctx.atr_closed,
                                     ctx.veto, ctx.sup_idx >= 0, ctx.confirm_close, use_confirm)
            n_signals = int(geom.sum())
            setups, rejects = hyp.run_cell(ctx, cal_dates, rr, horizon_days=2, use_confirm=use_confirm)
            for s in setups:
                assert s["entry_price"] > s["stop"], "executability: entry<=stop"
                assert s["take"] > s["entry_price"], "executability: take<=entry"
            ssum = hyp.summarize_setups(setups, rejects, cost_pct=COST_PCT)
            allb = ssum.get("all") or {}
            row = {"ticker": tk, "timeframe": tf, "method": method,
                   "entry_rule": entry_rule, "rr": rr,
                   "n_signals": n_signals, "n_setups": ssum["n_setups"],
                   "winrate": allb.get("winrate"),
                   "expectancy_R": allb.get("expectancy_R"),
                   "gross_R": allb.get("gross_R"),
                   "timeout_share": allb.get("timeout_share"),
                   "avg_mae_R": allb.get("avg_mae_R"),
                   "avg_mfe_R": allb.get("avg_mfe_R")}
            _dump(cell_cache, {"row": row, "setups": setups})
            all_rows.append(row)
            all_setups[(tk, ci)] = setups
            wrs = ("%.1f%%" % (allb["winrate"]*100)) if allb.get("winrate") is not None else "n/a"
            exs = ("%+.3f" % allb["expectancy_R"]) if allb.get("expectancy_R") is not None else "n/a"
            print("[cell] %s n=%-5d wr=%-6s exp=%s (%.1fs)"
                  % (cell_key, ssum["n_setups"], wrs, exs, time.perf_counter()-t1), flush=True)
        print("[ticker] %s done %.1fs" % (tk, time.perf_counter()-t0), flush=True)

    # Write full-run results
    fieldnames = ["ticker","timeframe","method","entry_rule","rr","n_signals","n_setups",
                  "winrate","expectancy_R","gross_R","timeout_share","avg_mae_R","avg_mfe_R"]
    with open(RD / "top5_full.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in all_rows:
            w.writerow(r)
    print("PHASE1_DONE cells=%d elapsed=%.1fs" % (len(all_rows), time.perf_counter()-t_start), flush=True)

    # --- PHASE 2: benchmark on out-of-pilot tickers ---
    rng = np.random.default_rng(SEED)
    bench_rows = []
    t_bench = time.perf_counter()
    for tk in bench_tickers:
        m, ms = lb.load_minutes(conn, tk, (lo, hi))
        m_ts = m["timestamp"].to_numpy()
        m_open = m["open"].to_numpy(float)
        m_high = m["high"].to_numpy(float)
        m_low = m["low"].to_numpy(float)
        m_close = m["close"].to_numpy(float)
        m_date = m_ts.astype("datetime64[D]")
        month_of_minute = pd.DatetimeIndex(m_ts).to_period("M").to_numpy()
        n = len(m_ts)

        for ci, (tf, method, entry_rule, rr) in enumerate(TOP5):
            cell_key = "%s__%s__%s__%s__rr%g" % (tk, tf, method, entry_rule, rr)
            bench_cache = CACHE / ("bench_%s.pkl" % cell_key)
            if bench_cache.exists():
                bd = _load(bench_cache)
                bench_rows.append(bd)
                print("[bench] %s cached bench_n=%d" % (cell_key, bd["bench_n"]), flush=True)
                continue
            setups = all_setups.get((tk, ci), [])
            if not setups:
                continue
            t0 = time.perf_counter()
            bench_returns = []; bench_labels = []; bench_timeout = []
            skipped = 0
            sampled_setups = setups[:MAX_BENCH_SETUPS] if len(setups) > MAX_BENCH_SETUPS else setups
            for s in sampled_setups:
                risk = s["risk"]
                entry_month = pd.Timestamp(s["entry_ts"]).to_period("M")
                pool = np.flatnonzero(month_of_minute == entry_month)
                if len(pool) < 2:
                    skipped += 1; continue
                k_take = min(K, len(pool))
                picks = rng.choice(pool, size=k_take, replace=False)
                for t in picks:
                    f = int(t) + 1
                    if f >= n:
                        skipped += 1; continue
                    entry_price = float(m_open[f])
                    stop = entry_price - risk
                    take = entry_price + rr * risk
                    if stop <= 0:
                        skipped += 1; continue
                    entry_pos = int(np.searchsorted(cal_dates, m_date[f], "left"))
                    if entry_pos + 2 >= len(cal_dates):
                        skipped += 1; continue
                    timeout_date = cal_dates[entry_pos + 2]
                    if timeout_date > m_date[-1]:
                        skipped += 1; continue
                    timeout_idx = int(np.searchsorted(m_date, timeout_date, "right")) - 1
                    res = hyp.scan_exit(m_open, m_high, m_low, m_close, f, entry_price,
                                        stop, take, timeout_idx)
                    if res is None:
                        skipped += 1; continue
                    cost_r = 2 * COST_PCT / 100 * entry_price / risk
                    bench_returns.append(res["realized_R"] - cost_r)
                    bench_labels.append(res["label"])
                    bench_timeout.append(res["exit_reason"] == "timeout")
            cell_row = next((r for r in all_rows if r["ticker"] == tk and r["timeframe"] == tf
                             and r["method"] == method and r["entry_rule"] == entry_rule
                             and abs(r["rr"] - rr) < 0.01), None)
            cell_exp = float(cell_row["expectancy_R"]) if cell_row else float("nan")
            bench_exp = float(np.mean(bench_returns)) if bench_returns else float("nan")
            bench_wr = float(np.mean(bench_labels)) if bench_labels else float("nan")
            edge = (cell_exp - bench_exp) if np.isfinite(bench_exp) else float("nan")
            bd = {"ticker": tk, "timeframe": tf, "method": method, "entry_rule": entry_rule,
                  "rr": rr, "cell_n": cell_row["n_setups"] if cell_row else 0,
                  "cell_expectancy_R": cell_exp,
                  "bench_n": len(bench_returns), "bench_winrate": bench_wr,
                  "bench_expectancy_R": bench_exp, "edge_R": edge, "skipped": skipped}
            _dump(bench_cache, bd)
            bench_rows.append(bd)
            es = ("%+.3f" % edge) if np.isfinite(edge) else "n/a"
            print("[bench] %s cell_n=%-5d bench_n=%-6d bench_exp=%+.3f edge=%s skipped=%d (%.1fs)"
                  % (cell_key, bd["cell_n"], len(bench_returns), bench_exp, es, skipped,
                     time.perf_counter()-t0), flush=True)

    # Write benchmark results
    bench_fields = ["ticker","timeframe","method","entry_rule","rr","cell_n",
                    "cell_expectancy_R","bench_n","bench_winrate","bench_expectancy_R","edge_R","skipped"]
    with open(RD / "top5_benchmark.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=bench_fields)
        w.writeheader()
        for r in bench_rows:
            w.writerow(r)

    # --- PHASE 3: summary ---
    print("", flush=True)
    print("=== TOP-5 VALIDATION SUMMARY ===", flush=True)
    df = pd.DataFrame(bench_rows)
    if df.empty:
        print("no benchmark rows", flush=True)
    else:
        pos = int((df["edge_R"] > 0).sum())
        print("bench_cells=%d edge>0: %d mean_edge=%+.3f" % (len(df), pos, float(df["edge_R"].mean())), flush=True)
        for ci, (tf, method, entry_rule, rr) in enumerate(TOP5):
            sub = df[(df["timeframe"] == tf) & (df["method"] == method) &
                     (df["entry_rule"] == entry_rule) & (abs(df["rr"] - rr) < 0.01)]
            if not sub.empty:
                sp = int((sub["edge_R"] > 0).sum())
                print("  %-13s %-13s %-13s rr=%.0f: cells=%d edge>0=%d mean_edge=%+.3f"
                      % (tf, method, entry_rule, rr, len(sub), sp, float(sub["edge_R"].mean())), flush=True)
        best = df.sort_values("edge_R", ascending=False).head(5)
        print("top 5 by edge_R:", flush=True)
        for _, r in best.iterrows():
            print("  %s %s %-13s %-13s rr=%.0f cell_exp=%+.3f bench_exp=%+.3f edge=%+.3f"
                  % (r.ticker, r.timeframe, r.method, r.entry_rule, r.rr,
                     r.cell_expectancy_R, r.bench_expectancy_R, r.edge_R), flush=True)
    print("VALIDATION_DONE elapsed_total=%.1fs bench_elapsed=%.1fs"
          % (time.perf_counter()-t_start, time.perf_counter()-t_bench), flush=True)
    conn.close()

if __name__ == "__main__":
    main()
