#!/usr/bin/env python3
"""Issue #225 Step 13 write (figi fix): compute + write indicators for all tickers x 5 i225_* TFs.

Change vs the previous version: figi is resolved PER TICKER from authoritative DB sources
(trading.instruments -> trading.top_stocks_by_volume -> trading.candles_1min_raw) instead of
being inherited from TF bars, which were NULL for 14 tickers and violated indicators.figi NOT NULL.

Detached, resumable (per (ticker,timeframe) cache), parallel workers. Reuses committed
backend/app/ml/indicators.py (causal, no-lookahead). Conventions fixed once: ATR Wilder;
bb_position 0..1; bb_width fraction; bb_middle = sma_20; minute_from_open = minutes from
midnight. Warmup rows are kept with NULL indicators so indicator-row count == TF-bar count.
"""
import os, sys, time, json, uuid, argparse, importlib.util
import numpy as np, pandas as pd
from concurrent.futures import ProcessPoolExecutor, as_completed
from psycopg2.extras import execute_values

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
    spec.loader.exec_module(m)
    return m


bf = load_mod("bf", os.path.join(ROOT, "analytics", "issue-225-support-detection-matrix",
                                 "src", "backfill_raw.py"))
ind = load_mod("ind", os.path.join(ROOT, "backend", "app", "ml", "indicators.py"))

TF_LABELS = ["i225_15m", "i225_30m", "i225_60m", "i225_4h", "i225_1d"]
IND_COLS = ["sma_20", "sma_50", "ema_20", "rsi_14", "rsi_3", "atr_14", "atr_50",
            "bb_upper", "bb_middle", "bb_lower", "bb_width", "bb_position",
            "volume_sma_20", "volume_ratio", "dist_sma20_atr", "weekday", "minute_from_open"]
IND_DIR = os.path.join(ROOT, "cache", "issue-225", "ind")


def resolve_figi_map(conn, tickers):
    """Per-ticker figi from the most authoritative available source.

    Priority: trading.instruments -> trading.top_stocks_by_volume -> latest non-null
    figi in trading.candles_1min_raw. Deterministic pick when several rows exist.
    """
    cur = conn.cursor()
    figi_map, sources = {}, {}
    try:
        cur.execute("""SELECT ticker, min(figi) FROM trading.instruments
                       WHERE ticker = ANY(%s) AND figi IS NOT NULL AND figi <> ''
                       GROUP BY ticker""", (tickers,))
        for tk, fg in cur.fetchall():
            figi_map[tk] = fg
            sources[tk] = "instruments"
    except Exception:
        conn.rollback()
    missing = [t for t in tickers if t not in figi_map]
    if missing:
        try:
            cur.execute("""SELECT ticker, min(figi) FROM trading.top_stocks_by_volume
                           WHERE ticker = ANY(%s) AND figi IS NOT NULL AND figi <> ''
                           GROUP BY ticker""", (missing,))
            for tk, fg in cur.fetchall():
                if tk not in figi_map:
                    figi_map[tk] = fg
                    sources[tk] = "tsv"
        except Exception:
            conn.rollback()
    missing = [t for t in tickers if t not in figi_map]
    for tk in missing:
        try:
            cur.execute("""SELECT figi FROM trading.candles_1min_raw
                           WHERE ticker=%s AND figi IS NOT NULL AND figi <> ''
                           ORDER BY timestamp DESC LIMIT 1""", (tk,))
            row = cur.fetchone()
            if row:
                figi_map[tk] = row[0]
                sources[tk] = "raw"
        except Exception:
            conn.rollback()
    cur.close()
    return figi_map, sources


def compute_indicators(bars):
    close = bars["close"]; high = bars["high"]; low = bars["low"]; vol = bars["volume"]
    out = pd.DataFrame(index=bars.index)
    out["sma_20"] = ind.sma(close, 20)
    out["sma_50"] = ind.sma(close, 50)
    out["ema_20"] = ind.ema(close, 20)
    out["rsi_14"] = ind.rsi(close, 14)
    out["rsi_3"] = ind.rsi(close, 3)
    out["atr_14"] = ind.atr(high, low, close, 14)
    out["atr_50"] = ind.atr(high, low, close, 50)
    bb = ind.bollinger(close, 20, 2.0)

    def pick(*names):
        for nm in names:
            if isinstance(bb, pd.DataFrame) and nm in bb.columns:
                return bb[nm]
        return pd.Series(np.nan, index=bars.index)

    out["bb_upper"] = pick("upper", "bb_upper")
    out["bb_lower"] = pick("lower", "bb_lower")
    out["bb_width"] = pick("width", "bb_width")
    out["bb_position"] = pick("position", "bb_position")
    out["bb_middle"] = out["sma_20"]
    out["volume_sma_20"] = ind.sma(vol, 20)
    out["volume_ratio"] = vol / out["volume_sma_20"]
    out["dist_sma20_atr"] = (close - out["sma_20"]) / out["atr_14"]
    ts = bars["timestamp"]
    out["weekday"] = ts.dt.weekday.astype(float)
    out["minute_from_open"] = (ts.dt.hour * 60 + ts.dt.minute).astype(float)
    return out


def _write_cache(path, result):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False)
    os.replace(tmp, path)


def run_unit(unit):
    ticker, tf, figi = unit
    t0 = time.time()
    cache_path = os.path.join(IND_DIR, "%s__%s.json" % (ticker, tf))
    if os.path.exists(cache_path):
        return {"ticker": ticker, "tf": tf, "status": "cached", "rows": 0, "elapsed": 0.0}
    if not figi:
        return {"ticker": ticker, "tf": tf, "status": "no_figi", "rows": 0, "elapsed": 0.0}
    conn = bf.connect()
    try:
        cur = conn.cursor()
        cur.execute("SET statement_timeout='600s'")
        bars = pd.read_sql(
            "SELECT ticker, figi, timestamp, open, high, low, close, volume "
            "FROM trading.candles_aggregated WHERE ticker=%s AND timeframe=%s ORDER BY timestamp",
            conn, params=(ticker, tf))
        if bars.empty:
            res = {"ticker": ticker, "tf": tf, "status": "empty", "rows": 0,
                   "elapsed": round(time.time() - t0, 1)}
            _write_cache(cache_path, res)
            return res
        for c in ("open", "high", "low", "close"):
            bars[c] = pd.to_numeric(bars[c], errors="coerce").astype(float)
        bars["volume"] = pd.to_numeric(bars["volume"], errors="coerce").fillna(0).astype(float)
        bars["timestamp"] = pd.to_datetime(bars["timestamp"])
        bars = bars.sort_values("timestamp").reset_index(drop=True)
        out = compute_indicators(bars)
        n = len(bars)
        data = {
            "ticker": [ticker] * n,
            "figi": [figi] * n,
            "timestamp": list(bars["timestamp"].dt.to_pydatetime()),
            "timeframe": [tf] * n,
        }
        for c in IND_COLS:
            data[c] = [None if pd.isna(v) else float(v) for v in out[c]]
        col_order = ["ticker", "figi", "timestamp", "timeframe"] + IND_COLS
        rows = [tuple(data[c][i] for c in col_order) for i in range(n)]
        if any(r[0] is None or r[1] is None or r[2] is None or r[3] is None for r in rows):
            raise RuntimeError("NULL in a NOT NULL column (ticker/figi/timestamp/timeframe)")
        update_cols = ", ".join("%s=EXCLUDED.%s" % (c, c) for c in (["figi"] + IND_COLS))
        sql = ("INSERT INTO trading.indicators (%s) VALUES %%s "
               "ON CONFLICT (ticker, timeframe, timestamp) DO UPDATE SET %s"
               % (", ".join(col_order), update_cols))
        execute_values(cur, sql, rows, page_size=5000)
        conn.commit()
        res = {"ticker": ticker, "tf": tf, "status": "ok", "rows": n,
               "elapsed": round(time.time() - t0, 1)}
        _write_cache(cache_path, res)
        return res
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return {"ticker": ticker, "tf": tf, "status": "error", "error": str(e)[:200],
                "rows": 0, "elapsed": round(time.time() - t0, 1)}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit-tickers", type=int, default=0)
    a = ap.parse_args()

    conn = bf.connect()
    cur = conn.cursor()
    cur.execute("SELECT DISTINCT ticker FROM trading.candles_aggregated "
                "WHERE timeframe LIKE 'i225_%' ORDER BY ticker")
    tickers = [r[0] for r in cur.fetchall()]
    if a.limit_tickers:
        tickers = tickers[:a.limit_tickers]
    cur.execute("SELECT count(*) FROM trading.indicators WHERE timeframe LIKE 'i225_%'")
    pre = cur.fetchone()[0]
    print("START tickers=%d workers=%d PREEXISTING_i225_indicator_rows=%d"
          % (len(tickers), a.workers, pre), flush=True)

    figi_map, sources = resolve_figi_map(conn, tickers)
    conn.close()
    for tk in tickers:
        print("FIGI %-6s source=%-11s value=%s"
              % (tk, sources.get(tk) or "UNRESOLVED", figi_map.get(tk)), flush=True)
    unresolved = [t for t in tickers if not figi_map.get(t)]
    print("FIGI_UNRESOLVED=%s" % (unresolved or "<none>"), flush=True)

    units = [(t, tf, figi_map.get(t)) for t in tickers for tf in TF_LABELS]
    print("UNITS=%d" % len(units), flush=True)

    t0 = time.time()
    ok = cached = empty = err = no_figi = 0
    total_rows = 0
    errors = []
    with ProcessPoolExecutor(max_workers=a.workers) as ex:
        futs = {ex.submit(run_unit, u): u for u in units}
        for i, fu in enumerate(as_completed(futs), 1):
            r = fu.result()
            if r["status"] == "ok":
                ok += 1; total_rows += r["rows"]
            elif r["status"] == "cached":
                cached += 1
            elif r["status"] == "empty":
                empty += 1
            elif r["status"] == "no_figi":
                no_figi += 1
            else:
                err += 1; errors.append(r)
            print("[%d/%d] %s %s %s rows=%d %.1fs"
                  % (i, len(units), r["ticker"], r["tf"], r["status"], r["rows"], r["elapsed"]),
                  flush=True)
    wall = time.time() - t0
    print("DONE ok=%d cached=%d empty=%d err=%d no_figi=%d rows=%d wall=%.1fs"
          % (ok, cached, empty, err, no_figi, total_rows, wall), flush=True)
    for e in errors[:10]:
        print("ERROR_UNIT %s %s %s" % (e["ticker"], e["tf"], e.get("error")), flush=True)

    conn = bf.connect(); cur = conn.cursor()
    cur.execute("SELECT timeframe, count(*), count(distinct ticker) FROM trading.indicators "
                "WHERE timeframe LIKE 'i225_%' GROUP BY timeframe ORDER BY timeframe")
    for row in cur.fetchall():
        print("FINAL %s rows=%d tickers=%d" % (row[0], row[1], row[2]), flush=True)
    cur.execute("""SELECT a.timeframe, a.n_bars, i.n_ind FROM
        (SELECT timeframe, count(*) n_bars FROM trading.candles_aggregated
         WHERE timeframe LIKE 'i225_%' GROUP BY timeframe) a
        LEFT JOIN (SELECT timeframe, count(*) n_ind FROM trading.indicators
         WHERE timeframe LIKE 'i225_%' GROUP BY timeframe) i ON a.timeframe = i.timeframe
        ORDER BY a.timeframe""")
    all_match = True
    for row in cur.fetchall():
        match = (row[1] == row[2])
        all_match = all_match and match
        print("COUNT_MATCH %s bars=%s indicators=%s match=%s" % (row[0], row[1], row[2], match),
              flush=True)
    eid = str(uuid.uuid4())
    cur.execute("""INSERT INTO trading.live_executor_events
                   (id, timestamp, level, source, message, details)
                   VALUES (%s, now(), %s, %s, %s, %s)""",
                (eid, "INFO", "analytics.issue-225",
                 "Issue #225 step 13 figi fix: indicators rerun for all tickers x i225_* TFs",
                 json.dumps({"ok": ok, "cached": cached, "empty": empty, "err": err,
                             "no_figi": no_figi, "rows": total_rows,
                             "figi_unresolved": unresolved, "all_count_match": bool(all_match)},
                            ensure_ascii=False)))
    conn.commit(); conn.close()
    print("AUDIT_EVENT_INSERTED id=%s" % eid, flush=True)
    if err == 0 and no_figi == 0 and all_match:
        print("IND_WRITE_OK", flush=True)
        return 0
    print("IND_WRITE_INCOMPLETE err=%d no_figi=%d all_count_match=%s"
          % (err, no_figi, all_match), flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
