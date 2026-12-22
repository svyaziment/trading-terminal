#!/usr/bin/env python3
"""Issue #225 Step 16d (fix): full setup generation, detached and resumable.

FIX vs the failed launch: load_frames used to rename timestamp->ts while load_minutes kept the
column named timestamp. generate_setups reads minute_df["timestamp"], so every unit that reached
the generator died with KeyError('timestamp') (err=6948 of 7300). Now BOTH frames expose the column
named "timestamp"; the ONLY rename is atr_14 -> atr (the detection-TF ATR the generator expects).
A single-unit SMOKE TEST runs before the process pool so any frame-wiring regression fails in
seconds instead of after thousands of child-process exceptions.

Unit of work = (ticker, timeframe, lookback, min_touches, model, buffer).
Headline: buffer=0.20 for every cell, models A (clean) and C (held).
Sensitivity: buffers 0.35/0.50/0.75 ONLY for i225_4h and i225_1d; separate units, never replacing
the headline. Breakdown class recorded with depth in ATR and NOT traded (PO decision).
Detector: support_fast (validated VECTORIZED_EQUIVALENT, Step 16c); reference stays importable.
Each worker opens its own DB connection (lesson of #147: Windows spawn does not inherit globals).
"""
import os, sys, time, json, uuid, argparse, importlib.util
import numpy as np, pandas as pd
from datetime import date
from concurrent.futures import ProcessPoolExecutor, as_completed

sys.dont_write_bytecode = True


def find_root(start):
    p = os.path.abspath(start)
    for _ in range(10):
        if os.path.isdir(os.path.join(p, ".git")) and os.path.isdir(os.path.join(p, "backend")):
            return p
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    raise RuntimeError("repo root not found from %s" % start)


ROOT = find_root(os.path.abspath(__file__))


def load_mod(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m          # @dataclass needs registration (defect #16)
    spec.loader.exec_module(m)
    return m


bf = load_mod("bf", os.path.join(ROOT, "analytics", "issue-225-support-detection-matrix",
                                 "src", "backfill_raw.py"))
support_fast = load_mod("support_fast", os.path.join(ROOT, "analytics",
                                                     "issue-225-support-detection-matrix",
                                                     "src", "support_fast.py"))
labeling = load_mod("labeling", os.path.join(ROOT, "analytics",
                                             "issue-225-support-detection-matrix",
                                             "src", "labeling.py"))
sg = load_mod("setup_generator", os.path.join(ROOT, "analytics",
                                              "issue-225-support-detection-matrix",
                                              "src", "setup_generator.py"))

TF_LABELS = ["i225_15m", "i225_30m", "i225_60m", "i225_4h", "i225_1d"]
CELL_GRID = [(40, 2), (60, 3), (80, 3), (120, 3), (160, 4), (200, 4), (240, 5), (320, 5),
             (400, 6), (480, 6), (600, 7), (800, 8), (1000, 9), (1200, 10), (1600, 12)]
MODELS = ["clean", "held"]                       # A control, C primary
PRIMARY_BUFFER = 0.20                            # headline, task specification
SENS_TFS = {"i225_4h", "i225_1d"}                # sensitivity axis only here
SENS_BUFFERS = [0.35, 0.50, 0.75]
SETUP_DIR = os.path.join(ROOT, "cache", "issue-225", "setups")
CAL_PATH = os.path.join(ROOT, "cache", "issue-225", "trading_calendar.csv")


def unit_path(u):
    tk, tf, lb, mt, model, buf = u
    return os.path.join(SETUP_DIR, "%s__%s__lb%d_mt%d__%s__b%.2f.json"
                        % (tk, tf, lb, mt, model, buf))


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


def load_frames(conn, tk, tf):
    """TF bars + their ATR. Column contract: exposes 'timestamp' (NOT renamed) and 'atr'.

    The earlier version also renamed timestamp->ts, which broke generate_setups because the
    minute frame uses 'timestamp'. Only atr_14->atr is renamed here.
    """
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
    d = d.rename(columns={"atr_14": "atr"})      # KEEP 'timestamp'; rename ONLY atr_14
    return d


MINUTES_CACHE = {}


def load_minutes(conn, tk):
    """Minute frame. Column contract: exposes 'timestamp' (same name as the TF frame)."""
    if tk in MINUTES_CACHE:
        return MINUTES_CACHE[tk]
    m = pd.read_sql(
        "SELECT timestamp, open, high, low, close FROM trading.candles_1min_raw "
        "WHERE ticker=%s ORDER BY timestamp", conn, params=(tk,))
    for c in ("open", "high", "low", "close"):
        m[c] = pd.to_numeric(m[c], errors="coerce").astype(float)
    m["timestamp"] = pd.to_datetime(m["timestamp"])
    MINUTES_CACHE[tk] = m
    return m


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
        cal = pd.read_csv(CAL_PATH)
        cal_dates = [date.fromisoformat(d) for d in cal["date"]]
        tf_df = load_frames(conn, tk, tf)
        if len(tf_df) <= lb + 3:
            res = {"unit": unit, "status": "too_short", "n": 0, "bars": len(tf_df),
                   "elapsed": round(time.time() - t0, 1)}
            _dump(p, res); return res
        minutes = load_minutes(conn, tk)
        setups, rejects = sg.generate_setups(
            tf_df, minutes, cal_dates, lb, mt,
            support_mod=support_fast, labeling_mod=labeling,
            fill_rule=model, buffer=buf)
        summary = sg.summarize(setups, rejects, "%s@%.2f" % (model, buf), buf)
        payload = {"unit": list(unit), "summary": summary,
                   "setups": setups, "rejects": rejects}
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


def _dump(p, res):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False)
    os.replace(tmp, p)


def smoke_test():
    """Run ONE known-good unit in the PARENT process before spawning the pool.

    Purpose: catch frame-wiring regressions (like the KeyError('timestamp') that killed 6948
    units) in seconds instead of after thousands of child-process exceptions. Uses SBER x
    i225_4h lookback=80 touches=3 held@0.20, whose expected shape we already know from the
    Step 16-buffer pilot (non-empty setups, finite net_R).
    """
    conn = bf.connect()
    try:
        cal = pd.read_csv(CAL_PATH)
        cal_dates = [date.fromisoformat(d) for d in cal["date"]]
        tf_df = load_frames(conn, "SBER", "i225_4h")
        assert "timestamp" in tf_df.columns, "SMOKE FAIL: TF frame lost 'timestamp'"
        assert "atr" in tf_df.columns, "SMOKE FAIL: TF frame missing 'atr'"
        minutes = load_minutes(conn, "SBER")
        assert "timestamp" in minutes.columns, "SMOKE FAIL: minute frame lost 'timestamp'"
        setups, rejects = sg.generate_setups(
            tf_df, minutes, cal_dates, 80, 3,
            support_mod=support_fast, labeling_mod=labeling,
            fill_rule="held", buffer=0.20)
        summ = sg.summarize(setups, rejects, "SMOKE_SBER_4h_held@0.20", 0.20)
        ok = (summ.get("n", 0) > 0 and summ.get("net_R") is not None
              and summ["net_R"] == summ["net_R"])
        print("SMOKE_RESULT n=%d net_R=%s rejects=%d verdict=%s"
              % (summ.get("n", 0), summ.get("net_R"), summ.get("rejects", 0),
                 "PASS" if ok else "FAIL"))
        return bool(ok)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit-tickers", type=int, default=0)
    ap.add_argument("--skip-smoke", action="store_true")
    a = ap.parse_args()

    if not a.skip_smoke:
        print("== SMOKE TEST (single unit, parent process) ==", flush=True)
        if not smoke_test():
            print("SMOKE_FAIL - aborting before pool launch; fix the frame wiring", flush=True)
            return 2
        print("SMOKE_PASS - proceeding to full run", flush=True)

    conn = bf.connect(); cur = conn.cursor()
    cur.execute("SELECT DISTINCT ticker FROM trading.candles_aggregated "
                "WHERE timeframe LIKE 'i225_%' ORDER BY ticker")
    tickers = [r[0] for r in cur.fetchall()]
    if a.limit_tickers:
        tickers = tickers[:a.limit_tickers]
    cur.close(); conn.close()

    units = build_units(tickers)
    sens = sum(1 for u in units if u[5] != PRIMARY_BUFFER)
    print("START tickers=%d cells=%d models=%d units=%d (headline=%d sensitivity=%d) workers=%d"
          % (len(tickers), len(CELL_GRID), len(MODELS), len(units),
             len(units) - sens, sens, a.workers), flush=True)
    print("GRID_FIXED lookback/touches=%s" % CELL_GRID, flush=True)
    print("BUFFERS primary=%.2f sensitivity=%s on %s" % (PRIMARY_BUFFER, SENS_BUFFERS, sorted(SENS_TFS)),
          flush=True)
    print("DETECTOR=support_fast (validated VECTORIZED_EQUIVALENT, Step 16c)", flush=True)
    print("COLUMN_CONTRACT both frames expose 'timestamp'; TF frame also exposes 'atr'", flush=True)

    t0 = time.time()
    ok = cached = err = short = 0
    total_setups = 0
    errors = []
    done = 0
    with ProcessPoolExecutor(max_workers=a.workers) as ex:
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
            if done % 50 == 0 or done == len(units):
                el = time.time() - t0
                rate = done / el if el > 0 else 0
                eta = (len(units) - done) / rate if rate > 0 else float("inf")
                print("[%d/%d] ok=%d cached=%d short=%d err=%d setups=%d %.1fu/s ETA=%.0fmin"
                      % (done, len(units), ok, cached, short, err, total_setups, rate, eta / 60),
                      flush=True)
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
                 "Issue #225 step 16d (fix): full setup generation complete",
                 json.dumps({"tickers": len(tickers), "units_total": len(units),
                             "ok": ok, "cached": cached, "too_short": short, "err": err,
                             "total_setups": total_setups, "wall_s": round(wall, 1),
                             "detector": "support_fast", "primary_buffer": PRIMARY_BUFFER,
                             "smoke_passed": not a.skip_smoke},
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
