"""Issue #230 Step 5p: parity gate - mirror vs production StrategyEvaluator (arm A).

prereg v3 §12:
  * 300 stratified candidate minutes: identical accept/reject and stop/take within 1e-9;
  * sequential trades over the SELECTION window on SMOKE_TICKERS: identical trade lists
    (entry_ts, exit_ts, prices, net_return_pct within 1e-5);
  * no trailing ladder may be armed for the canonical config.
Any mismatch -> FAIL. Training is forbidden until this gate passes.

Also emits a read-only diagnostic of the mirror's on-grid filter (suspected datetime64
membership bug affecting arms B/C only, never arm A).
"""
import argparse
import importlib.util
import json
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CACHE = ROOT / "cache" / "issue-230" / "parity"

_spec = importlib.util.spec_from_file_location("i230_mirror", HERE / "mirror.py")
M = importlib.util.module_from_spec(_spec)
sys.modules["i230_mirror"] = M
_spec.loader.exec_module(M)

from app.analytics.strategy_engine import StrategyEvaluator  # noqa: E402

TOL_DEC = 1e-9
TOL_PNL = 1e-5
SEED = 228
N_ENTRY = 300


def _unit(tk):
    cf = CACHE / (tk + ".json")
    if cf.exists():
        d = json.loads(cf.read_text(encoding="utf-8"))
        d["cached"] = True
        return d
    t0 = time.time()
    conn = M.connect()
    out = {"ticker": tk, "status": "ok", "cached": False}
    try:
        raw, cfg = M.canonical_config()
        pr = M.protocol()
        win = pr["selection"]
        minutes, mstats = M.load_minutes(conn, tk, win)
        ctx = M.build_context(conn, tk, "A", win, raw, cfg, minutes_full=minutes)
        if ctx["LI"].n == 0:
            raise RuntimeError("empty levels frame")
        df = ctx["minutes"]
        n = len(df)
        ts = df["timestamp"].to_numpy()
        evd = M.evaluate(ctx)

        octx = M.build_strategy_context(M.DBShim(conn), tk, raw, df_1m=df)
        if octx.get("status") != "ok":
            raise RuntimeError("oracle context failed: %s" % octx.get("error"))
        ev = StrategyEvaluator(octx["config"])
        ev.load_context(levels=octx["levels"], ts_4h=octx["ts_htf"], atr_by_ts=octx["atr_by_ts"],
                        buy_ts=octx["buy_ts"], confirm_series=octx["confirm_series"],
                        signal_filter_series=octx.get("signal_filter_series"),
                        htf_bars=octx.get("htf_bars"))
        flags = {"signal_specs": len(ev.signal_filter_specs), "use_rsi": bool(ev.use_rsi),
                 "use_macd": bool(ev.use_macd), "use_bb": bool(ev.use_bb),
                 "use_tracker": bool(ev.use_tracker),
                 "use_breakout_retest": bool(ev.use_breakout_retest),
                 "use_sr_support": bool(ev.use_sr_support),
                 "use_sr_breakout": bool(ev.use_sr_breakout)}
        out["flags"] = flags
        bad_flags = [k for k, v in flags.items() if (v != 0 if k == "signal_specs" else v)]
        if bad_flags:
            raise RuntimeError("canonical assumptions violated: %s" % bad_flags)

        # --- diagnostic: mirror on-grid filter (arms B/C only) ---
        grid = set(pd.to_datetime(octx["ts_htf"]))
        on_grid = sum(1 for t in octx["buy_ts"] if pd.Timestamp(t) in grid)
        exp_off = len(octx["buy_ts"]) - on_grid
        got_off = int(ctx["report"].get("offgrid", -1))
        sample_type = type(M._np_ts(octx["ts_htf"]).tolist()[0]).__name__
        out["offgrid"] = {"mirror": got_off, "expected": exp_off,
                          "grid_elem_type": sample_type,
                          "verdict": "OK" if got_off == exp_off else "MIRROR_BUG"}
        print("[diag] %s offgrid mirror=%d expected=%d grid_type=%s -> %s"
              % (tk, got_off, exp_off, sample_type, out["offgrid"]["verdict"]), flush=True)

        # --- leg 1: 300 stratified candidate minutes ---
        rng = np.random.default_rng(SEED)
        pos = np.flatnonzero(evd["accept"])
        n_pos = min(150, len(pos))
        pick_pos = rng.choice(pos, size=n_pos, replace=False) if n_pos else np.empty(0, int)
        rest = N_ENTRY - len(pick_pos)
        pick_uni = rng.choice(n, size=min(rest, n), replace=False)
        idxs = sorted(set(int(i) for i in np.concatenate([pick_pos, pick_uni])))
        mism = []
        n_acc = 0
        for i in idxs:
            d = ev.check_entry(df.iloc[i])
            o_acc = d is not None
            m_acc = bool(evd["accept"][i])
            if o_acc:
                n_acc += 1
            if o_acc != m_acc:
                mism.append({"i": i, "ts": str(pd.Timestamp(ts[i])), "kind": "accept",
                             "oracle": o_acc, "mirror": m_acc})
                continue
            if o_acc:
                for k, mv in (("stop", evd["stop"][i]), ("take", evd["take"][i])):
                    if abs(float(d[k]) - float(mv)) > TOL_DEC:
                        mism.append({"i": i, "ts": str(pd.Timestamp(ts[i])), "kind": k,
                                     "oracle": float(d[k]), "mirror": float(mv)})
        out["entry_leg"] = {"sampled": len(idxs), "oracle_accepts": n_acc,
                            "mirror_accepts_total": int(evd["accept"].sum()),
                            "mismatches": len(mism), "detail": mism[:20]}
        print("[parity] %s entry300 sampled=%d oracle_acc=%d mismatches=%d"
              % (tk, len(idxs), n_acc, len(mism)), flush=True)

        # --- leg 2: sequential trades over the whole selection window ---
        ev.reset()
        o_trades = []
        trailing_seen = 0
        t1 = time.time()
        for i in range(n):
            d = ev.on_bar(df.iloc[i], idx=i)
            if d["action"] == "exit":
                o_trades.append(d["trade"])
            if ev.position is not None and ev.position.get("trailing_state") is not None:
                trailing_seen += 1
            if (i + 1) % 100000 == 0:
                print("[seq] %s %d/%d trades=%d %.1fs"
                      % (tk, i + 1, n, len(o_trades), time.time() - t1), flush=True)
        m_trades, censored = M.sequential(ctx, evd)
        seq_mism = []
        if len(o_trades) != len(m_trades):
            seq_mism.append({"kind": "length", "oracle": len(o_trades), "mirror": len(m_trades)})
        else:
            for j, (a, b) in enumerate(zip(o_trades, m_trades)):
                for k in ("entry_ts", "exit_ts", "exit_reason", "bars_held"):
                    if a.get(k) != b.get(k):
                        seq_mism.append({"j": j, "kind": k, "oracle": a.get(k), "mirror": b.get(k)})
                for k in ("entry_price", "exit_price", "net_return_pct"):
                    if abs(float(a[k]) - float(b[k])) > TOL_PNL:
                        seq_mism.append({"j": j, "kind": k, "oracle": a[k], "mirror": b[k]})
        out["seq_leg"] = {"minutes": n, "oracle_trades": len(o_trades),
                          "mirror_trades": len(m_trades), "censored": censored,
                          "trailing_seen": trailing_seen,
                          "open_at_end": ev.position is not None,
                          "mismatches": len(seq_mism), "detail": seq_mism[:20],
                          "oracle_list": o_trades, "mirror_list": m_trades}
        out["pass"] = (len(mism) == 0 and len(seq_mism) == 0 and trailing_seen == 0)
        print("[parity] %s seq minutes=%d oracle=%d mirror=%d mismatches=%d trailing=%d -> %s (%.1fs)"
              % (tk, n, len(o_trades), len(m_trades), len(seq_mism), trailing_seen,
                 "PASS" if out["pass"] else "FAIL", time.time() - t0), flush=True)
    except Exception as e:
        out.update(status="error", error="%s %s" % (type(e).__name__, str(e)[:300]),
                   trace=traceback.format_exc()[-1500:])
        print("[parity] %s ERROR %s" % (tk, out["error"]), flush=True)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    out["elapsed"] = round(time.time() - t0, 1)
    CACHE.mkdir(parents=True, exist_ok=True)
    cf.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=2)
    args = ap.parse_args()
    CACHE.mkdir(parents=True, exist_ok=True)
    conn = M.connect()
    pr = M.protocol()
    uni = M.universe(conn)
    smoke = [t for t in pr["SMOKE_TICKERS"] if t in uni or True]
    conn.close()
    print("START parity units=%d workers=%d smoke=%s window=%s..%s"
          % (len(smoke), args.workers, ",".join(smoke), pr["selection"][0], pr["selection"][1]),
          flush=True)
    t0, done = time.time(), 0
    with ProcessPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(_unit, t): t for t in smoke}
        for f in as_completed(futs):
            r = f.result()
            done += 1
            print("[unit] [%d/%d] %s status=%s pass=%s %.1fs%s"
                  % (done, len(smoke), r["ticker"], r.get("status"), r.get("pass"),
                     r.get("elapsed", 0), " CACHED" if r.get("cached") else ""), flush=True)
    rows = []
    for p in sorted(CACHE.glob("*.json")):
        rows.append(json.loads(p.read_text(encoding="utf-8")))
    pm = sum(r.get("entry_leg", {}).get("mismatches", 0) for r in rows)
    sm = sum(r.get("seq_leg", {}).get("mismatches", 0) for r in rows)
    tr = sum(r.get("seq_leg", {}).get("trailing_seen", 0) for r in rows)
    errs = sum(1 for r in rows if r.get("status") != "ok")
    ok = (pm == 0 and sm == 0 and tr == 0 and errs == 0)
    print("\n===== PARITY AGGREGATE =====", flush=True)
    for r in rows:
        print("%s status=%s entry_mism=%s seq_mism=%s trailing=%s offgrid=%s"
              % (r["ticker"], r.get("status"),
                 r.get("entry_leg", {}).get("mismatches"),
                 r.get("seq_leg", {}).get("mismatches"),
                 r.get("seq_leg", {}).get("trailing_seen"),
                 r.get("offgrid", {}).get("verdict")), flush=True)
    print("PARITY_MISMATCHES=%d" % (pm + sm), flush=True)
    print("REGRESSION_MATCH=%s" % ("true" if ok else "false"), flush=True)
    print("ERRORS=%d ELAPSED=%.1fmin" % (errs, (time.time() - t0) / 60.0), flush=True)
    print("PARITY_STATUS=" + ("OK" if ok else "FAIL"), flush=True)


if __name__ == "__main__":
    main()
