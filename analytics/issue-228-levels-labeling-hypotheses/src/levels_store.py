"""Issue #228 Step 5: materialize causal levels into trading.i228_levels.

NORMALIZED storage: only base methods ('swing', 'impulse') are stored.
'swing+impulse' is assembled as their union via load_levels(); parity is proven
synthetically (test_composition_parity) and on real data (Step 4c, 4 units MATCH).
Storing the union separately would let it drift from its parts.

Causality (see levels_build): available_from_ts is the CORRECTED empirical close
of the confirming bar; available_from_ts_raw keeps the engine value so the
look-ahead stays measurable. Levels defined on a bar without ATR are dropped (L4).

Column mapping to the engine contract: level_type -> type, engine_method -> method.

Only minute TIMESTAMPS are needed for the bar-close map, so we read one column
instead of five (no numeric->float conversion of ~930k rows per ticker).

Resumable: cache/issue-228/levels_manifest.json records completed units; a restart
skips them. Idempotent: upsert on the natural key. Drift guard: per-ticker
rows_used + sha256 of the clipped minute timestamps.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import numpy as np
import pandas as pd

import levels_build as lb

TABLE = "trading.i228_levels"
BASE_METHODS = ("swing", "impulse")
MANIFEST_REL = ("cache", "issue-228", "levels_manifest.json")

DDL = """
CREATE TABLE IF NOT EXISTS trading.i228_levels (
  ticker                text             NOT NULL,
  timeframe             text             NOT NULL,
  level_method          text             NOT NULL,
  swing_window          integer          NOT NULL,
  defined_ts            timestamp        NOT NULL,
  available_from_ts     timestamp        NOT NULL,
  available_from_ts_raw timestamp        NOT NULL,
  lag_hours             double precision NOT NULL,
  level_price           double precision NOT NULL,
  level_type            text             NOT NULL,
  engine_method         text             NOT NULL,
  atr                   double precision NOT NULL,
  zone_lower            double precision NOT NULL,
  zone_upper            double precision NOT NULL,
  build_id              text             NOT NULL,
  created_at            timestamp        NOT NULL DEFAULT now(),
  CONSTRAINT i228_levels_pk PRIMARY KEY
    (ticker, timeframe, level_method, swing_window, defined_ts, level_price, level_type)
);
CREATE INDEX IF NOT EXISTS i228_levels_avail_ix
  ON trading.i228_levels (ticker, timeframe, available_from_ts);
COMMENT ON TABLE trading.i228_levels IS
  'Issue #228 research levels. available_from_ts is causality-corrected (L1 empirical bar close), available_from_ts_raw keeps the engine value. Levels defined without ATR are dropped (L4). Only base methods swing/impulse are stored, swing+impulse is their union.'
"""

UPSERT = """
INSERT INTO trading.i228_levels
 (ticker, timeframe, level_method, swing_window, defined_ts, available_from_ts,
  available_from_ts_raw, lag_hours, level_price, level_type, engine_method, atr,
  zone_lower, zone_upper, build_id)
VALUES %s
ON CONFLICT (ticker, timeframe, level_method, swing_window, defined_ts, level_price, level_type)
DO UPDATE SET
  available_from_ts     = EXCLUDED.available_from_ts,
  available_from_ts_raw = EXCLUDED.available_from_ts_raw,
  lag_hours             = EXCLUDED.lag_hours,
  engine_method         = EXCLUDED.engine_method,
  atr                   = EXCLUDED.atr,
  zone_lower            = EXCLUDED.zone_lower,
  zone_upper            = EXCLUDED.zone_upper,
  build_id              = EXCLUDED.build_id,
  created_at            = now()
"""

_TLS = threading.local()
_MAN_LOCK = threading.Lock()


def thread_conn(root):
    c = getattr(_TLS, "conn", None)
    if c is None:
        c = lb.connect(root)
        _TLS.conn = c
    return c


def ensure_table(conn):
    cur = conn.cursor()
    for stmt in [s.strip() for s in DDL.split(";") if s.strip()]:
        cur.execute(stmt)
    try:
        conn.commit()
    except Exception:
        pass
    cur.close()


def manifest_path(root):
    return Path(root).joinpath(*MANIFEST_REL)


def load_manifest(root):
    p = manifest_path(root)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"build_id": None, "frozen_window": None, "units": {}}


def save_manifest(root, man):
    p = manifest_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def load_minute_ts(conn, ticker, bounds):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        df = pd.read_sql(
            "SELECT timestamp FROM trading.candles_1min_raw "
            "WHERE ticker=%s AND timestamp >= %s AND timestamp < %s ORDER BY timestamp",
            conn, params=(ticker, bounds[0].to_pydatetime(), bounds[1].to_pydatetime()))
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    arr = df["timestamp"].to_numpy().astype("datetime64[ns]")
    return df, {"rows_used": int(len(df)),
                "ts_sha256": hashlib.sha256(arr.tobytes()).hexdigest()}


def build_unit(conn, le, ticker, tf, bounds, minute_df=None):
    tfd = lb.load_tf_frame(conn, ticker, tf)
    if minute_df is None:
        minute_df, _ = load_minute_ts(conn, ticker, bounds)
    cm, cr = lb.bar_close_map(tfd, minute_df)
    rep = {"ticker": ticker, "timeframe": tf, "tf_bars": int(len(tfd)),
           "atr_nan": int((~np.isfinite(tfd["atr"].to_numpy(float))).sum()),
           "close_map": cr, "methods": {}}
    rows = []
    for meth in BASE_METHODS:
        raw = lb.build_levels_raw(le, tfd, meth)
        out, rp = lb.apply_causality(raw, tfd, cm, meth)
        rep["methods"][meth] = rp
        for r in out.to_dict("records"):
            rows.append((
                ticker, tf, meth, int(r["swing_window"]),
                pd.Timestamp(r["defined_ts"]).to_pydatetime(),
                pd.Timestamp(r["available_from_ts"]).to_pydatetime(),
                pd.Timestamp(r["available_from_ts_raw"]).to_pydatetime(),
                float(r["lag_hours"]), float(r["level_price"]),
                str(r["type"]), str(r["method"]), float(r["atr"]),
                float(r["zone_lower"]), float(r["zone_upper"]),
            ))
    return rows, rep


def upsert_levels(conn, rows, build_id):
    if not rows:
        return 0
    from psycopg2.extras import execute_values
    payload = [tuple(r) + (build_id,) for r in rows]
    cur = conn.cursor()
    execute_values(cur, UPSERT, payload, page_size=1000)
    n = int(cur.rowcount or 0)
    try:
        conn.commit()
    except Exception:
        pass
    cur.close()
    return n


def load_levels(conn, ticker, tf, method, swing_window=lb.SWING_WINDOW):
    """Engine-compatible frame. swing+impulse = union of the stored base methods."""
    methods = list(BASE_METHODS) if method == "swing+impulse" else [method]
    sql = ("SELECT available_from_ts, defined_ts, level_price, level_type, engine_method, "
           "atr, zone_lower, zone_upper, available_from_ts_raw, lag_hours, swing_window "
           "FROM trading.i228_levels WHERE ticker=%s AND timeframe=%s "
           "AND level_method = ANY(%s) AND (level_method='impulse' OR swing_window=%s) "
           "ORDER BY available_from_ts, defined_ts, level_price, level_type, engine_method")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        df = pd.read_sql(sql, conn, params=(ticker, tf, methods, int(swing_window)))
    return df.rename(columns={"level_type": "type", "engine_method": "method"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="first N tickers of the resolved universe")
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--reset-manifest", action="store_true")
    args = ap.parse_args()

    root = lb.find_root()
    le = lb.levels_engine(root)
    conn = lb.connect(root)
    ensure_table(conn)
    print("[ddl] table %s ensured" % TABLE, flush=True)

    uni = lb.resolve_research_universe(conn)
    if args.limit > 0:
        uni = uni[:args.limit]
    dates, crep = lb.load_calendar(root)
    bounds = lb.frozen_bounds(dates)
    print("[base] tickers=%d window=[%s .. %s) calendar_rows=%d"
          % (len(uni), bounds[0], bounds[1], crep["rows"]), flush=True)

    man = load_manifest(root)
    if args.reset_manifest:
        man = {"build_id": None, "frozen_window": None, "units": {}}
    if not man.get("build_id"):
        man["build_id"] = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    man["frozen_window"] = [str(bounds[0]), str(bounds[1])]
    build_id = man["build_id"]

    units = [(tk, tf) for tk in uni for tf in lb.TF_LABELS]
    todo = [u for u in units if "%s__%s" % u not in man["units"]]
    print("[plan] units_total=%d already_cached=%d todo=%d workers=%d dry_run=%s"
          % (len(units), len(units) - len(todo), len(todo), args.workers, args.dry_run), flush=True)

    minute_cache = {}
    min_lock = threading.Lock()

    def minutes_for(tk):
        with min_lock:
            if tk not in minute_cache:
                minute_cache[tk] = load_minute_ts(thread_conn(root), tk, bounds)
            return minute_cache[tk]

    def work(u):
        tk, tf = u
        t0 = time.perf_counter()
        c = thread_conn(root)
        m, ms = minutes_for(tk)
        rows, rep = build_unit(c, le, tk, tf, bounds, minute_df=m)
        n = 0 if args.dry_run else upsert_levels(c, rows, build_id)
        rep["minute_stats"] = ms
        rep["rows_built"] = len(rows)
        rep["rows_upserted"] = n
        rep["seconds"] = round(time.perf_counter() - t0, 2)
        return u, rep

    done, failed, times = 0, [], []
    def record(u, rep):
        man["units"]["%s__%s" % u] = rep
        with _MAN_LOCK:
            save_manifest(root, man)

    if args.workers > 1 and len(todo) > 1:
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futs = {ex.submit(work, u): u for u in todo}
            for f in as_completed(futs):
                u = futs[f]
                try:
                    u, rep = f.result()
                except Exception as e:
                    failed.append((u, "%s: %s" % (type(e).__name__, str(e)[:200])))
                    print("[levels] %s %s FAILED %s" % (u[0], u[1], failed[-1][1]), flush=True)
                    continue
                done += 1
                times.append(rep["seconds"])
                if not args.dry_run:
                    record(u, rep)
                mm = rep["methods"]
                print("[levels] [%d/%d] %s %s ok swing=%d impulse=%d drop=%d upsert=%d %.2fs"
                      % (done, len(todo), u[0], u[1], mm["swing"]["out"], mm["impulse"]["out"],
                         mm["swing"]["dropped_no_atr"] + mm["impulse"]["dropped_no_atr"],
                         rep["rows_upserted"], rep["seconds"]), flush=True)
    else:
        for u in todo:
            try:
                u, rep = work(u)
            except Exception as e:
                failed.append((u, "%s: %s" % (type(e).__name__, str(e)[:200])))
                print("[levels] %s %s FAILED %s" % (u[0], u[1], failed[-1][1]), flush=True)
                continue
            done += 1
            times.append(rep["seconds"])
            if not args.dry_run:
                record(u, rep)
            mm = rep["methods"]
            print("[levels] [%d/%d] %s %s ok swing=%d impulse=%d drop=%d upsert=%d %.2fs"
                  % (done, len(todo), u[0], u[1], mm["swing"]["out"], mm["impulse"]["out"],
                     mm["swing"]["dropped_no_atr"] + mm["impulse"]["dropped_no_atr"],
                     rep["rows_upserted"], rep["seconds"]), flush=True)

    cur = conn.cursor()
    cur.execute("SELECT count(*) FROM %s" % TABLE)
    total_rows = int(cur.fetchone()[0])
    cur.execute("SELECT timeframe, level_method, count(*), min(lag_hours), max(lag_hours) "
                "FROM %s GROUP BY 1,2 ORDER BY 1,2" % TABLE)
    breakdown = cur.fetchall()
    cur.close()
    mean_s = float(np.mean(times)) if times else 0.0
    remaining = len(units) - len(man["units"])
    print("[summary] units_done=%d failed=%d table_rows=%d mean_unit_s=%.2f"
          % (done, len(failed), total_rows, mean_s), flush=True)
    for b in breakdown:
        print("  %s / %-8s rows=%-6d lag_h=%.2f..%.2f" % (b[0], b[1], b[2], b[3], b[4]), flush=True)
    print("[eta] remaining_units=%d eta_minutes=%.1f (workers=%d)"
          % (remaining, remaining * mean_s / 60.0 / max(args.workers, 1), args.workers), flush=True)
    for u, msg in failed:
        print("  FAILED %s %s: %s" % (u[0], u[1], msg), flush=True)
    print("MATERIALIZED_UNITS=%d/%d BUILD_ID=%s" % (len(man["units"]), len(units), build_id), flush=True)
    try:
        conn.close()
    except Exception:
        pass
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
