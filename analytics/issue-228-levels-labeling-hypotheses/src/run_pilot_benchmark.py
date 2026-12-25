"""Issue #228: pilot with per-setup records + matched random-entry benchmark.
Detached, resumable, cached. Defect #42 fix.
"""
from __future__ import annotations
import os, sys, time, csv, pickle, json
sys.dont_write_bytecode = True
from pathlib import Path
import numpy as np, pandas as pd

ROOT = Path.cwd()
RD = ROOT / "reports" / "228-issue-228-levels-labeling-hypotheses"
SRC = ROOT / "analytics" / "issue-228-levels-labeling-hypotheses" / "src"
CACHE = ROOT / "cache" / "issue-228" / "pilot_bench"
sys.path.insert(0, str(SRC))
import levels_build as lb
import levels_store as ls
import level_query as lq
import hypotheses as hyp

K = 5
SEED = 228
COST_PCT = 0.05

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
    tickers = [uni[0], uni[9]]
    tfs = ["i225_1d", "i225_4h"]
    methods = ["swing", "impulse", "swing+impulse"]
    print("universe=%d pilot_tickers=%s tfs=%s K=%d seed=%d" % (len(uni), tickers, tfs, K, SEED), flush=True)

    # --- PILOT (cached per ticker-tf unit) ---
    all_rows = []
    all_setups_by_cell = {}
    for tk in tickers:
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
        month_of_minute = pd.DatetimeIndex(m_ts).to_period("M").to_numpy()
        print("[minutes] %s rows=%d load=%.1fs" % (tk, n_min, time.perf_counter()-t0), flush=True)

        for tf in tfs:
            unit_key = "%s__%s" % (tk, tf)
            unit_cache = CACHE / ("pilot_%s.pkl" % unit_key)
            if unit_cache.exists():
                ud = _load(unit_cache)
                print("[pilot] %s cached" % unit_key, flush=True)
            else:
                t1 = time.perf_counter()
                tfd = lb.load_tf_frame(conn, tk, tf)
                cm, cmrep = lb.bar_close_map(tfd, m)
                axis, atrs, closes = lb.last_closed_axis(tfd, cm)
                atr_closed = lb.last_closed_at(m_ts, axis, atrs)
                ct, cc = hyp.build_confirm_series(m_ts, m_close, confirm_minutes=10)
                confirm_close = hyp.last_closed_confirm(m_ts, ct, cc)
                ud = {"atr_closed": atr_closed, "confirm_close": confirm_close, "methods": {}}
                for method in methods:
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
                    ud["methods"][method] = {"sup_idx": sup_idx, "veto": veto,
                                             "lvl": lvl, "zl": zl, "zu": zu}
                ud["elapsed"] = time.perf_counter() - t1
                _dump(unit_cache, ud)
                print("[pilot] %s built %.1fs" % (unit_key, ud["elapsed"]), flush=True)

            flag = np.zeros(n_min, dtype=bool)
            for method in methods:
                md = ud["methods"][method]
                ctx = hyp.UnitContext(
                    m_ts=m_ts, m_open=m_open, m_high=m_high, m_low=m_low, m_close=m_close,
                    m_hour=m_hour, m_date=m_date, sup_idx=md["sup_idx"], veto=md["veto"],
                    zl=md["zl"], zu=md["zu"], lvl=md["lvl"], atr_closed=ud["atr_closed"],
                    confirm_close=ud["confirm_close"], flag=flag)
                for use_confirm in [False, True]:
                    if method == "swing+impulse" and use_confirm:
                        continue
                    entry_rule = "confirm_close" if use_confirm else "touch"
                    geom = hyp.geometry_mask(ctx.m_close, ctx.zl, ctx.zu, ctx.atr_closed,
                                             ctx.veto, ctx.sup_idx >= 0, ctx.confirm_close, use_confirm)
                    n_signals = int(geom.sum())
                    for rr in [2.0, 3.0]:
                        cell_key = (tk, tf, method, entry_rule, rr)
                        setups, rejects = hyp.run_cell(ctx, cal_dates, rr,
                                                       horizon_days=2, use_confirm=use_confirm)
                        for s in setups:
                            assert s["entry_price"] > s["stop"], "executability: entry<=stop"
                            assert s["take"] > s["entry_price"], "executability: take<=entry"
                        ssum = hyp.summarize_setups(setups, rejects, cost_pct=COST_PCT)
                        allb = ssum.get("all") or {}
                        insb = ssum.get("in_session") or {}
                        outb = ssum.get("out_session") or {}
                        row = {"ticker": tk, "timeframe": tf, "method": method,
                               "entry_rule": entry_rule, "rr": rr,
                               "n_signals": n_signals, "n_setups": ssum["n_setups"],
                               "winrate": allb.get("winrate"),
                               "expectancy_R": allb.get("expectancy_R"),
                               "gross_R": allb.get("gross_R"),
                               "timeout_share": allb.get("timeout_share"),
                               "avg_mae_R": allb.get("avg_mae_R"),
                               "avg_mfe_R": allb.get("avg_mfe_R"),
                               "in_session_n": insb.get("n"),
                               "out_session_n": outb.get("n")}
                        for k, v in ssum["rejects"].items():
                            row["rej_" + k] = v
                        all_rows.append(row)
                        all_setups_by_cell[cell_key] = setups
                        wrs = ("%.1f%%" % (allb["winrate"]*100)) if allb.get("winrate") is not None else "n/a"
                        exs = ("%+.3f" % allb["expectancy_R"]) if allb.get("expectancy_R") is not None else "n/a"
                        print("[cell] %s %s %-13s %-13s rr=%.0f n=%-5d wr=%-6s exp=%s"
                              % (tk, tf, method, entry_rule, rr, ssum["n_setups"], wrs, exs), flush=True)

    # Write pilot.csv (same format as before)
    fieldnames = ["ticker","timeframe","method","entry_rule","rr","n_signals","n_setups",
                  "winrate","expectancy_R","gross_R","timeout_share","avg_mae_R","avg_mfe_R",
                  "in_session_n","out_session_n"]
    rej_cols = sorted(set(k for r in all_rows for k in r if k.startswith("rej_")))
    fieldnames += rej_cols
    for r in all_rows:
        for c in rej_cols:
            r.setdefault(c, 0)
    with open(RD / "pilot.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in all_rows:
            w.writerow(r)
    print("PILOT_DONE cells=%d elapsed=%.1fs" % (len(all_rows), time.perf_counter()-t_start), flush=True)

    # --- BENCHMARK (cached per cell) ---
    rng = np.random.default_rng(SEED)
    bench_rows = []
    total_setups = sum(len(v) for v in all_setups_by_cell.values())
    print("BENCHMARK start: total_setups=%d K=%d -> ~%d random entries"
          % (total_setups, K, total_setups * K), flush=True)
    t_bench = time.perf_counter()

    # Rebuild minute lookup per ticker (already loaded above, but re-derive for clarity)
    minute_data = {}
    for tk in tickers:
        m, _ = lb.load_minutes(conn, tk, (lo, hi))
        m_ts = m["timestamp"].to_numpy()
        minute_data[tk] = {
            "m_ts": m_ts,
            "m_open": m["open"].to_numpy(float),
            "m_high": m["high"].to_numpy(float),
            "m_low": m["low"].to_numpy(float),
            "m_close": m["close"].to_numpy(float),
            "m_date": m_ts.astype("datetime64[D]"),
            "month_of_minute": pd.DatetimeIndex(m_ts).to_period("M").to_numpy(),
            "n": len(m_ts),
        }

    for cell_key, setups in all_setups_by_cell.items():
        tk, tf, method, entry_rule, rr = cell_key
        cell_tag = "%s__%s__%s__%s__rr%g" % (tk, tf, method, entry_rule, rr)
        cell_cache = CACHE / ("bench_%s.pkl" % cell_tag)
        if cell_cache.exists():
            cd = _load(cell_cache)
            bench_rows.append(cd)
            print("[bench] %s cached n=%d" % (cell_tag, cd["bench_n"]), flush=True)
            continue
        t0 = time.perf_counter()
        md = minute_data[tk]
        m_ts, m_open, m_high, m_low, m_close = md["m_ts"], md["m_open"], md["m_high"], md["m_low"], md["m_close"]
        m_date, month_of_minute, n = md["m_date"], md["month_of_minute"], md["n"]
        bench_returns = []
        bench_labels = []
        bench_timeout = []
        skipped = 0
        for s in setups:
            risk = s["risk"]
            entry_month = pd.Timestamp(s["entry_ts"]).to_period("M")
            pool = np.flatnonzero(month_of_minute == entry_month)
            if len(pool) < 2:
                skipped += 1
                continue
            k_take = min(K, len(pool))
            picks = rng.choice(pool, size=k_take, replace=False)
            for t in picks:
                f = int(t) + 1
                if f >= n:
                    skipped += 1
                    continue
                entry_price = float(m_open[f])
                stop = entry_price - risk
                take = entry_price + rr * risk
                if stop <= 0:
                    skipped += 1
                    continue
                entry_pos = int(np.searchsorted(cal_dates, m_date[f], "left"))
                if entry_pos + 2 >= len(cal_dates):
                    skipped += 1
                    continue
                timeout_date = cal_dates[entry_pos + 2]
                if timeout_date > m_date[-1]:
                    skipped += 1
                    continue
                timeout_idx = int(np.searchsorted(m_date, timeout_date, "right")) - 1
                res = hyp.scan_exit(m_open, m_high, m_low, m_close, f, entry_price,
                                    stop, take, timeout_idx)
                if res is None:
                    skipped += 1
                    continue
                cost_r = 2 * COST_PCT / 100 * entry_price / risk
                bench_returns.append(res["realized_R"] - cost_r)
                bench_labels.append(res["label"])
                bench_timeout.append(res["exit_reason"] == "timeout")
        n_setups_cell = len(setups)
        ssum = hyp.summarize_setups(setups, {}, cost_pct=COST_PCT)
        allb = ssum.get("all") or {}
        cell_exp = float(allb.get("expectancy_R") or float("nan"))
        bench_exp = float(np.mean(bench_returns)) if bench_returns else float("nan")
        bench_wr = float(np.mean(bench_labels)) if bench_labels else float("nan")
        bench_to = float(np.mean(bench_timeout)) if bench_timeout else float("nan")
        edge = (cell_exp - bench_exp) if np.isfinite(bench_exp) else float("nan")
        cd = {"ticker": tk, "timeframe": tf, "method": method, "entry_rule": entry_rule,
              "rr": rr, "cell_n": n_setups_cell,
              "cell_winrate": allb.get("winrate"), "cell_expectancy_R": cell_exp,
              "bench_n": len(bench_returns), "bench_winrate": bench_wr,
              "bench_expectancy_R": bench_exp, "bench_timeout_share": bench_to,
              "edge_R": edge, "skipped": skipped}
        _dump(cell_cache, cd)
        bench_rows.append(cd)
        es = ("%+.3f" % edge) if np.isfinite(edge) else "n/a"
        print("[bench] %s cell_n=%-5d cell_exp=%+.3f bench_n=%-6d bench_exp=%+.3f edge=%s skipped=%d (%.1fs)"
              % (cell_tag, n_setups_cell, cell_exp, len(bench_returns), bench_exp, es, skipped,
                 time.perf_counter()-t0), flush=True)

    # Write benchmark.csv
    bench_fields = ["ticker","timeframe","method","entry_rule","rr","cell_n",
                    "cell_winrate","cell_expectancy_R","bench_n","bench_winrate",
                    "bench_expectancy_R","bench_timeout_share","edge_R","skipped"]
    with open(RD / "benchmark.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=bench_fields)
        w.writeheader()
        for r in bench_rows:
            w.writerow(r)

    # Summary
    print("", flush=True)
    print("=== BENCHMARK SUMMARY ===", flush=True)
    df = pd.DataFrame(bench_rows)
    print("cells=%d" % len(df), flush=True)
    for rule in ("touch", "confirm_close"):
        sub = df[df["entry_rule"] == rule]
        if sub.empty:
            continue
        pos = int((sub["edge_R"] > 0).sum())
        print("%-13s cells=%d edge>0: %d  mean_edge=%+.3f"
              % (rule, len(sub), pos, float(sub["edge_R"].mean())), flush=True)
    best = df.sort_values("edge_R", ascending=False).head(5)
    print("top 5 by edge_R:", flush=True)
    for _, r in best.iterrows():
        print("  %s %s %-13s %-13s rr=%.0f cell_exp=%+.3f bench_exp=%+.3f edge=%+.3f"
              % (r.ticker, r.timeframe, r.method, r.entry_rule, r.rr,
                 r.cell_expectancy_R, r.bench_expectancy_R, r.edge_R), flush=True)
    print("BENCH_DONE elapsed_total=%.1fs bench_elapsed=%.1fs"
          % (time.perf_counter()-t_start, time.perf_counter()-t_bench), flush=True)
    conn.close()

if __name__ == "__main__":
    main()
