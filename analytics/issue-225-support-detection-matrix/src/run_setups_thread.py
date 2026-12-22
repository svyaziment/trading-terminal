#!/usr/bin/env python3
"""Issue #225 Step 16d (Threaded): full setup generation.

Uses ThreadPoolExecutor instead of ProcessPoolExecutor because Windows spawn mechanism
fails when the script is executed via stdin/heredoc (OSError on '<stdin>').
Threading shares memory space, avoiding serialization overhead. Since the bottleneck is
DB I/O and vectorized NumPy operations (which release GIL), threading provides near-linear
scaling without the fragility of multiprocessing on this platform.

Configuration remains identical to PO decision: C primary / A control / buffer=0.20 headline /
sensitivity {0.35, 0.50, 0.75} as separate columns. Pre-registered grid enforced.
Resumable per unit via cache/issue-225/setups/*.json.
"""
import os, sys, time, json, uuid, argparse, importlib.util, threading
import numpy as np, pandas as pd
from datetime import date
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.dont_write_bytecode = True

def find_root(start):
    p = os.path.abspath(start)
    for _ in range(10):
        if os.path.isdir(os.path.join(p, ".git")) and os.path.isdir(os.path.join(p, "backend")):
            return p
        parent = os.path.dirname(p)
        if parent == p: break
        p = parent
    raise RuntimeError("root not found")

ROOT = find_root(os.path.abspath(__file__))

def load_mod(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m

bf = load_mod("bf", os.path.join(ROOT, "analytics", "issue-225-support-detection-matrix", "src", "backfill_raw.py"))
support = load_mod("support", os.path.join(ROOT, "analytics", "issue-225-support-detection-matrix", "src", "support.py"))
support_fast = load_mod("support_fast", os.path.join(ROOT, "analytics", "issue-225-support-detection-matrix", "src", "support_fast.py"))
labeling = load_mod("labeling", os.path.join(ROOT, "analytics", "issue-225-support-detection-matrix", "src", "labeling.py"))
sg = load_mod("setup_generator", os.path.join(ROOT, "analytics", "issue-225-support-detection-matrix", "src", "setup_generator.py"))

TF_LABELS = ["i225_15m", "i225_30m", "i225_60m", "i225_4h", "i225_1d"]
CELL_GRID = [(40, 2), (60, 3), (80, 3), (120, 3), (160, 4), (200, 4), (240, 5), (320, 5),
             (400, 6), (480, 6), (600, 7), (800, 8), (1000, 9), (1200, 10), (1600, 12)]
MODELS = ["clean", "held"]
PRIMARY_BUFFER = 0.20
SENS_TFS = {"i225_4h", "i225_1d"}
SENS_BUFFERS = [0.35, 0.50, 0.75]
SETUP_DIR = os.path.join(ROOT, "cache", "issue-225", "setups")
CAL_PATH = os.path.join(ROOT, "cache", "issue-225", "trading_calendar.csv")

# Thread-safe cache for loaded frames to avoid redundant DB hits across units sharing ticker/TF
FRAME_CACHE = {}
CACHE_LOCK = threading.Lock()

def get_frames(conn, tk, tf):
    key = f"{tk}:{tf}"
    with CACHE_LOCK:
        if key in FRAME_CACHE:
            return FRAME_CACHE[key]
    
    bars = pd.read_sql(
        "SELECT timestamp, open, high, low, close FROM trading.candles_aggregated "
        "WHERE ticker=%s AND timeframe=%s ORDER BY timestamp", conn, params=(tk, tf))
    inds = pd.read_sql(
        "SELECT timestamp, atr_14 FROM trading.indicators "
        "WHERE ticker=%s AND timeframe=%s ORDER BY timestamp", conn, params=(tk, tf))
    
    for c in ("open", "high", "low", "close"):
        bars[c] = pd.to_numeric(bars[c], errors="coerce").astype(float)
    bars["timestamp"] = pd.to_datetime(bars["timestamp"])
    inds["atr_14"] = pd.to_numeric(inds["atr_14"], errors="coerce").astype(float)
    inds["timestamp"] = pd.to_datetime(inds["timestamp"])
    
    d = bars.merge(inds[["timestamp", "atr_14"]], on="timestamp", how="left")
    d = d.rename(columns={"atr_14": "atr"}) # Keep 'timestamp', rename only atr
    
    minutes = pd.read_sql(
        "SELECT timestamp, open, high, low, close FROM trading.candles_1min_raw "
        "WHERE ticker=%s ORDER BY timestamp", conn, params=(tk,))
    for c in ("open", "high", "low", "close"):
        minutes[c] = pd.to_numeric(minutes[c], errors="coerce").astype(float)
    minutes["timestamp"] = pd.to_datetime(minutes["timestamp"])
    
    res = (d, minutes)
    with CACHE_LOCK:
        FRAME_CACHE[key] = res
    return res

def unit_path(u):
    tk, tf, lb, mt, model, buf = u
    return os.path.join(SETUP_DIR, "%s__%s__lb%d_mt%d__%s__b%.2f.json" % (tk, tf, lb, mt, model, buf))

def build_units(tickers):
    units = []
    for tk in tickers:
        for tf in TF_LABELS:
            bufs = [PRIMARY_BUFFER] + (SENS_BUFFERS if tf in SENS_TFS else [])
            for lb, mt in CELL_GRID:
                for model in MODELS:
                    for buf in bufs:
                        units.append((tk, tf, lb, mt, model, buf))
    return units

def run_unit(unit):
    tk, tf, lb, mt, model, buf = unit
    t0 = time.time()
    p = unit_path(unit)
    if os.path.exists(p):
        return {"unit": unit, "status": "cached", "n": 0, "elapsed": 0.0}
    
    conn = None
    try:
        conn = bf.connect()
        cur = conn.cursor(); cur.execute("SET statement_timeout='900s'"); cur.close()
        
        cal_df = pd.read_csv(CAL_PATH)
        cal_dates = [date.fromisoformat(d) for d in cal_df["date"]]
        
        tf_df, minutes = get_frames(conn, tk, tf)
        
        if len(tf_df) <= lb + 3:
            res = {"unit": unit, "status": "too_short", "n": 0, "bars": len(tf_df),
                   "elapsed": round(time.time() - t0, 1)}
            _dump(p, res); return res
            
        setups, rejects = sg.generate_setups(
            tf_df, minutes, cal_dates, lb, mt,
            support_mod=support_fast, labeling_mod=labeling,
            fill_rule=model, buffer=buf,
                                     support_level_cls=support.SupportLevel)
            
        summary = sg.summarize(setups, rejects, "%s@%.2f" % (model, buf), buf)
        payload = {"unit": list(unit), "summary": summary, "setups": setups, "rejects": rejects}
        
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, p)
        
        return {"unit": unit, "status": "ok", "n": summary.get("n", 0),
                "net_R": summary.get("net_R"), "gross_R": summary.get("gross_R"),
                "cost_R": summary.get("cost_R"), "timeout_share": summary.get("timeout_share"),
                "rejects": summary.get("rejects", 0),
                "elapsed": round(time.time() - t0, 1)}
                
    except Exception as e:
        try:
            if conn is not None: conn.rollback()
        except Exception: pass
        return {"unit": unit, "status": "error", "error": repr(e)[:220], "n": 0,
                "elapsed": round(time.time() - t0, 1)}
    finally:
        try:
            if conn is not None: conn.close()
        except Exception: pass

def _dump(p, res):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False)
    os.replace(tmp, p)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()

    conn = bf.connect(); cur = conn.cursor()
    cur.execute("SELECT DISTINCT ticker FROM trading.candles_aggregated WHERE timeframe LIKE 'i225_%' ORDER BY ticker")
    tickers = [r[0] for r in cur.fetchall()]
    cur.close(); conn.close()

    units = build_units(tickers)
    sens = sum(1 for u in units if u[5] != PRIMARY_BUFFER)
    print("START tickers=%d cells=%d models=%d units=%d (headline=%d sensitivity=%d) workers=%d THREADING"
          % (len(tickers), len(CELL_GRID), len(MODELS), len(units), len(units)-sens, sens, a.workers), flush=True)
    print("GRID_FIXED lookback/touches=%s" % CELL_GRID, flush=True)
    print("BUFFERS primary=%.2f sensitivity=%s on %s" % (PRIMARY_BUFFER, SENS_BUFFERS, sorted(SENS_TFS)), flush=True)
    print("DETECTOR=support_fast (validated VECTORIZED_EQUIVALENT)", flush=True)
    print("EXECUTOR=ThreadPoolExecutor (Windows spawn workaround)", flush=True)

    t0 = time.time()
    ok = cached = err = short = 0
    total_setups = 0
    errors = []
    done = 0
    
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        futs = {ex.submit(run_unit, u): u for u in units}
        for fu in as_completed(futs):
            r = fu.result()
            done += 1
            if r["status"] == "ok":
                ok += 1; total_setups += r["n"]
            elif r["status"] == "cached":
                cached += 1
            elif r["status"] == "too_short":
                short += 1
            else:
                err += 1; errors.append(r)
            
            if done % 100 == 0 or done == len(units):
                el = time.time() - t0
                rate = done / el if el > 0 else 0
                eta = (len(units) - done) / rate if rate > 0 else float("inf")
                print("[%d/%d] ok=%d cached=%d short=%d err=%d setups=%d %.1fu/s ETA=%.0fmin"
                      % (done, len(units), ok, cached, short, err, total_setups, rate, eta/60), flush=True)
            if r["status"] == "error" and len(errors) <= 10:
                print("   ERROR_UNIT %s %s" % (r["unit"], r.get("error")), flush=True)

    wall = time.time() - t0
    print("DONE ok=%d cached=%d too_short=%d err=%d setups=%d wall=%.1fs"
          % (ok, cached, short, err, total_setups, wall), flush=True)

    conn = bf.connect(); cur = conn.cursor()
    cur.execute("""INSERT INTO trading.live_executor_events
                   (id, timestamp, level, source, message, details)
                   VALUES (%s, now(), %s, %s, %s, %s)""",
                (str(uuid.uuid4()), "INFO", "analytics.issue-225",
                 "Issue #225 step 16d (threaded fix): full setup generation complete",
                 json.dumps({"tickers": len(tickers), "units_total": len(units),
                             "ok": ok, "cached": cached, "too_short": short, "err": err,
                             "total_setups": total_setups, "wall_s": round(wall, 1),
                             "executor": "threadpool"}, ensure_ascii=False)))
    conn.commit(); cur.close(); conn.close()
    print("AUDIT_EVENT_INSERTED", flush=True)
    
    if err == 0:
        print("SETUPS_FULL_OK", flush=True)
        return 0
    print("SETUPS_FULL_INCOMPLETE err=%d" % err, flush=True)
    return 1

if __name__ == "__main__":
    sys.exit(main())
