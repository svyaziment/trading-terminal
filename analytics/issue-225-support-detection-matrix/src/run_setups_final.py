#!/usr/bin/env python3
"""Issue #225 Step 16d: full setup generation (final runner).

Grid = TASK SPEC: per-TF (lookback, min_touches), 3 combos per TF, 15 cells total.
Models: C (held) primary, A (clean) control. Headline buffer 0.20; sensitivity {0.35,0.50,0.75}
only on i225_4h / i225_1d, as separate units that never replace the headline.
Breakdowns are counted with depth and NOT traded (PO decision).

Executor: ThreadPoolExecutor. ProcessPool is unusable here (Windows spawn cannot reopen
'<stdin>' when a script is fed via heredoc). After the detector cost fix the hot path is
numpy-heavy, so threads overlap usefully; workers are bounded to limit contention.

Memory: minute frames cached PER TICKER, TF frames per (ticker, timeframe). The previous
runner cached minutes under the (ticker,TF) key, duplicating each ~40MB frame five times.
Units are ordered cheap-first so the first completions (and a measured ETA) appear immediately.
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
        q = os.path.dirname(p)
        if q == p:
            break
        p = q
    raise RuntimeError("repo root not found from %s" % start)


ROOT = find_root(os.path.abspath(__file__))


def load_mod(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


SRC = os.path.join(ROOT, "analytics", "issue-225-support-detection-matrix", "src")
bf = load_mod("bf", os.path.join(SRC, "backfill_raw.py"))
support = load_mod("support", os.path.join(SRC, "support.py"))
support_fast = load_mod("support_fast", os.path.join(SRC, "support_fast.py"))
labeling = load_mod("labeling", os.path.join(SRC, "labeling.py"))
sg = load_mod("setup_generator", os.path.join(SRC, "setup_generator.py"))

# --- TASK-SPEC GRID (15 cells): per-TF lookback / min_touches ---
TF_GRID = {
    "i225_15m": [(200, 2), (300, 2), (400, 2)],
    "i225_30m": [(150, 2), (225, 2), (300, 2)],
    "i225_60m": [(100, 3), (175, 3), (250, 3)],
    "i225_4h":  [(80, 3), (140, 3), (200, 3)],
    "i225_1d":  [(60, 3), (100, 3), (150, 3)],
}
TF_COST_RANK = {"i225_1d": 0, "i225_4h": 1, "i225_60m": 2, "i225_30m": 3, "i225_15m": 4}
MODELS = ["held", "clean"]            # C primary first, A control
PRIMARY_BUFFER = 0.20
SENS_TFS = {"i225_4h", "i225_1d"}
SENS_BUFFERS = [0.35, 0.50, 0.75]
SETUP_DIR = os.path.join(ROOT, "cache", "issue-225", "setups")
CAL_PATH = os.path.join(ROOT, "cache", "issue-225", "trading_calendar.csv")

_MIN_LOCK = threading.Lock()
_TF_LOCK = threading.Lock()
MINUTES_CACHE = {}      # ticker -> minute frame        (ONE copy per ticker)
TF_CACHE = {}           # (ticker, timeframe) -> TF frame


def unit_path(u):
    tk, tf, lb, mt, model, buf = u
    return os.path.join(SETUP_DIR, "%s__%s__lb%d_mt%d__%s__b%.2f.json"
                        % (tk, tf, lb, mt, model, buf))


def build_units(tickers):
    units = []
    for tk in tickers:
        for tf, combos in TF_GRID.items():
            bufs = [PRIMARY_BUFFER] + (SENS_BUFFERS if tf in SENS_TFS else [])
            for lb, mt in combos:
                for model in MODELS:
                    for buf in bufs:
                        units.append((tk, tf, lb, mt, model, buf))
    units.sort(key=lambda u: (TF_COST_RANK[u[1]], u[2], u[5]))   # cheap first
    return units


def get_tf_frame(conn, tk, tf):
    key = (tk, tf)
    with _TF_LOCK:
        if key in TF_CACHE:
            return TF_CACHE[key]
    b = pd.read_sql("SELECT timestamp, open, high, low, close FROM trading.candles_aggregated "
                    "WHERE ticker=%s AND timeframe=%s ORDER BY timestamp", conn, params=(tk, tf))
    i = pd.read_sql("SELECT timestamp, atr_14 FROM trading.indicators "
                    "WHERE ticker=%s AND timeframe=%s ORDER BY timestamp", conn, params=(tk, tf))
    for c in ("open", "high", "low", "close"):
        b[c] = pd.to_numeric(b[c], errors="coerce").astype(float)
    b["timestamp"] = pd.to_datetime(b["timestamp"])
    i["atr_14"] = pd.to_numeric(i["atr_14"], errors="coerce").astype(float)
    i["timestamp"] = pd.to_datetime(i["timestamp"])
    d = b.merge(i[["timestamp", "atr_14"]], on="timestamp", how="left").rename(
        columns={"atr_14": "atr"})
    with _TF_LOCK:
        TF_CACHE[key] = d
    return d


def get_minutes(conn, tk):
    with _MIN_LOCK:
        if tk in MINUTES_CACHE:
            return MINUTES_CACHE[tk]
    m = pd.read_sql("SELECT timestamp, open, high, low, close FROM trading.candles_1min_raw "
                    "WHERE ticker=%s ORDER BY timestamp", conn, params=(tk,))
    for c in ("open", "high", "low", "close"):
        m[c] = pd.to_numeric(m[c], errors="coerce").astype(float)
    m["timestamp"] = pd.to_datetime(m["timestamp"])
    with _MIN_LOCK:
        MINUTES_CACHE[tk] = m
    return m


def _dump(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, p)


def _reject_stats(rj):
    """Aggregate rejects instead of storing every record.

    A measured 15m unit emitted 301,533 rejects; at ~180B each that is ~54MB of JSON per unit
    and ~9GB across the 15m cells alone. The matrix needs only the count and the depth
    distribution, so we keep those and drop the individual records.
    """
    n = len(rj)
    if n == 0:
        return {"n": 0}
    d = [r["depth_atr"] for r in rj if r.get("depth_atr") is not None]
    if not d:
        return {"n": n}
    a = np.asarray(d, dtype=float)
    return {"n": n,
            "depth_p10": float(np.percentile(a, 10)),
            "depth_p50": float(np.percentile(a, 50)),
            "depth_p90": float(np.percentile(a, 90)),
            "depth_max": float(a.max()),
            "frac_below_1atr": float((a < 1.0).mean())}


def run_unit(unit, cal_dates):
    tk, tf, lb, mt, model, buf = unit
    t0 = time.time()
    p = unit_path(unit)
    if os.path.exists(p):
        return {"unit": unit, "status": "cached", "n": 0, "elapsed": 0.0}
    conn = None
    try:
        conn = bf.connect()
        cur = conn.cursor(); cur.execute("SET statement_timeout='900s'"); cur.close()
        tf_df = get_tf_frame(conn, tk, tf)
        if len(tf_df) <= lb + 3:
            res = {"unit": list(unit), "status": "too_short", "n": 0, "bars": len(tf_df)}
            _dump(p, res)
            return {"unit": unit, "status": "too_short", "n": 0,
                    "elapsed": round(time.time() - t0, 1)}
        minutes = get_minutes(conn, tk)
        ss, rj = sg.generate_setups(tf_df, minutes, cal_dates, lb, mt,
                                    support_mod=support_fast, labeling_mod=labeling,
                                    fill_rule=model, buffer=buf,
                                    support_level_cls=support.SupportLevel)
        summ = sg.summarize(ss, rj, "%s_%s_lb%d" % (tf, model, lb), buf)
        _dump(p, {"unit": list(unit), "summary": summ, "setups": ss, "reject_stats": _reject_stats(rj)})
        return {"unit": unit, "status": "ok", "n": summ.get("n", 0),
                "net_R": summ.get("net_R"), "elapsed": round(time.time() - t0, 1)}
    except Exception as e:
        try:
            if conn is not None:
                conn.rollback()
        except Exception:
            pass
        return {"unit": unit, "status": "error", "error": repr(e)[:220], "n": 0,
                "elapsed": round(time.time() - t0, 1)}
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()

    cal_dates = [date.fromisoformat(d) for d in pd.read_csv(CAL_PATH)["date"]]
    conn = bf.connect(); cur = conn.cursor()
    cur.execute("SELECT DISTINCT ticker FROM trading.candles_aggregated "
                "WHERE timeframe LIKE 'i225_%' ORDER BY ticker")
    tickers = [r[0] for r in cur.fetchall()]
    cur.close(); conn.close()

    units = build_units(tickers)
    sens = sum(1 for u in units if u[5] != PRIMARY_BUFFER)
    print("START tickers=%d cells=15 models=%d units=%d (headline=%d sensitivity=%d) workers=%d"
          % (len(tickers), len(MODELS), len(units), len(units) - sens, sens, a.workers), flush=True)
    print("GRID_TASK_SPEC %s" % json.dumps(TF_GRID), flush=True)
    print("BUFFERS primary=%.2f sensitivity=%s on %s"
          % (PRIMARY_BUFFER, SENS_BUFFERS, sorted(SENS_TFS)), flush=True)
    print("ORDER=cheap-first EXECUTOR=ThreadPool DETECTOR=support_fast(cost-fixed)", flush=True)

    t0 = time.time()
    ok = cached = short = err = 0
    total_setups = 0
    errors = []
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        futs = {ex.submit(run_unit, u, cal_dates): u for u in units}
        for k, fu in enumerate(as_completed(futs), 1):
            r = fu.result()
            st = r["status"]
            if st == "ok":
                ok += 1; total_setups += r["n"]
            elif st == "cached":
                cached += 1
            elif st == "too_short":
                short += 1
            else:
                err += 1; errors.append(r)
                if len(errors) <= 10:
                    print("   ERROR_UNIT %s %s" % (r["unit"], r.get("error")), flush=True)
            if k <= 5 or k % 25 == 0 or k == len(units):
                el = time.time() - t0
                rate = k / el if el > 0 else 0
                eta = (len(units) - k) / rate / 60 if rate > 0 else float("inf")
                print("[%d/%d] ok=%d cached=%d short=%d err=%d setups=%d %.2fu/s ETA=%.0fmin"
                      % (k, len(units), ok, cached, short, err, total_setups, rate, eta), flush=True)

    wall = time.time() - t0
    print("DONE ok=%d cached=%d too_short=%d err=%d setups=%d wall=%.1fs"
          % (ok, cached, short, err, total_setups, wall), flush=True)
    conn = bf.connect(); cur = conn.cursor()
    cur.execute("""INSERT INTO trading.live_executor_events
                   (id, timestamp, level, source, message, details)
                   VALUES (%s, now(), %s, %s, %s, %s)""",
                (str(uuid.uuid4()), "INFO", "analytics.issue-225",
                 "Issue #225 step 16d: full setup generation (task-spec grid)",
                 json.dumps({"units": len(units), "ok": ok, "cached": cached,
                             "too_short": short, "err": err, "setups": total_setups,
                             "wall_s": round(wall, 1), "workers": a.workers},
                            ensure_ascii=False)))
    conn.commit(); cur.close(); conn.close()
    print("AUDIT_EVENT_INSERTED", flush=True)
    if err == 0:
        print("SETUPS_FULL_OK", flush=True)
        return 0
    print("SETUPS_FULL_INCOMPLETE err=%d" % err, flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
