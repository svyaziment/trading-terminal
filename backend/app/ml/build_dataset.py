"""Resumable dataset builder for the ML signal source (Issue #224, Path A).

Reads raw 1m candles per ticker, builds features+labels via app.ml.dataset,
and caches one parquet per (ticker, params_hash). No database writes: the
connection is opened read-only.

Nothing about the trading geometry is hardcoded here. Every ML parameter is a
required CLI argument, so the module cannot silently become a second source of
truth. The production defaults will live in trading_config.py at the
integration step; this module is the offline operational surface.

Long runs must be detached per SOP:
    nohup python backend/app/ml/build_dataset.py ... >> <reports>/log.txt 2>&1 &
with --pid-file <reports>/run.pid, --workers N and the per-ticker cache.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

_HERE = Path(__file__).resolve().parent
_BACKEND = _HERE.parents[1]
_ROOT = _HERE.parents[2]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.ml.dataset import build_dataset  # noqa: E402

PIPELINE_VERSION = "ml-dataset-v1"
CALENDAR_COLS = ("tod_sin", "tod_cos", "minutes_since_open", "dow")
META_COLS = (
    "timestamp", "ticker", "rr_ratio", "k_sl", "atr", "sl_distance",
    "tp_distance", "entry_price", "entry_ts", "exit_price", "exit_ts",
)
LABEL_COLS = ("exit_reason", "bars_held", "gross_R", "commission_R", "net_R")
DOCKER_HOSTS = {"postgres", "host.docker.internal", "gateway.docker.internal"}
STILL_ACTIVE = 259


def log(msg: str) -> None:
    print(msg, flush=True)


def pid_alive(pid: int) -> bool:
    """Liveness check that is safe on Windows.

    os.kill(pid, 0) on Windows TERMINATES the process instead of probing it,
    so the POSIX idiom must never be used here.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
        k32.CloseHandle(handle)
        return bool(ok) and code.value == STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def load_env() -> None:
    envp = _ROOT / ".env"
    if not envp.exists():
        return
    raw = envp.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("cp1251", errors="replace")
    if text.startswith("\ufeff"):
        text = text[1:]
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[7:]
        if "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k and k not in os.environ:
            os.environ[k] = v


def db_kwargs() -> dict:
    load_env()
    user = os.getenv("POSTGRES_USER")
    if not user:
        raise RuntimeError("POSTGRES_USER is not set (checked process env and .env)")
    host = os.getenv("POSTGRES_HOST") or "127.0.0.1"
    if host in DOCKER_HOSTS:
        host = "127.0.0.1"
    return {
        "user": user,
        "password": os.getenv("POSTGRES_PASSWORD") or os.getenv("PSTGRS_PWD") or "",
        "host": host,
        "port": int(os.getenv("POSTGRES_PORT") or 5432),
        "dbname": os.getenv("POSTGRES_DB") or "postgres",
        "connect_timeout": 10,
        "options": "-c client_encoding=UTF8 -c lc_messages=C",
    }


def connect_ro():
    import psycopg2
    conn = psycopg2.connect(**db_kwargs())
    try:
        conn.set_session(readonly=True, autocommit=True)
        cur = conn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
        cur.close()
    except Exception:
        conn.close()
        raise
    return conn


def source_fingerprint() -> str:
    h = hashlib.sha256()
    for name in ("indicators.py", "features.py", "labels.py", "dataset.py"):
        p = _HERE / name
        h.update(name.encode("utf-8"))
        h.update(p.read_bytes())
    return h.hexdigest()[:16]


def compute_params_hash(params: dict) -> str:
    payload = {"pipeline": PIPELINE_VERSION, "src": source_fingerprint(), "params": params}
    blob = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def discover_tickers() -> list:
    conn = connect_ro()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT ticker, COUNT(*) AS n, MIN(timestamp), MAX(timestamp) "
            "FROM trading.candles_1min_raw GROUP BY ticker ORDER BY ticker"
        )
        rows = cur.fetchall()
        cur.close()
    finally:
        conn.close()
    for tk, n, lo, hi in rows:
        log(f"[discover] {tk:<8} bars={n:<8} {lo} .. {hi}")
    return [str(r[0]) for r in rows]


def load_candles(conn, ticker: str, date_from, date_to) -> pd.DataFrame:
    sql = (
        "SELECT ticker, timestamp, open, high, low, close, volume "
        "FROM trading.candles_1min_raw WHERE ticker = %s"
    )
    args = [ticker]
    if date_from:
        sql += " AND timestamp >= %s"
        args.append(date_from)
    if date_to:
        sql += " AND timestamp < %s"
        args.append(date_to)
    sql += " ORDER BY timestamp"
    cur = conn.cursor()
    cur.execute(sql, tuple(args))
    rows = cur.fetchall()
    cols = [d[0] for d in cur.description]
    cur.close()
    df = pd.DataFrame(rows, columns=cols)
    if df.empty:
        return df
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce").astype(float)
    return df


def feature_columns(df: pd.DataFrame) -> list:
    reserved = set(META_COLS) | set(LABEL_COLS)
    cols = [c for c in df.columns if c not in reserved]
    bad = [c for c in cols if not c.startswith(("1m_", "30min_", "1h_", "4h_")) and c not in CALENDAR_COLS]
    if bad:
        raise RuntimeError(f"unexpected feature columns (dataset.py contract drift): {bad}")
    return cols


def worker(task: dict) -> dict:
    ticker = task["ticker"]
    params = task["params"]
    phash = task["phash"]
    cache = Path(task["cache_dir"])
    cache.mkdir(parents=True, exist_ok=True)
    pq = cache / f"{ticker}__{phash}.parquet"
    meta_path = cache / f"{ticker}__{phash}.json"

    if pq.exists() and meta_path.exists() and not task["force"]:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["cached"] = True
        return meta

    t0 = time.perf_counter()
    conn = connect_ro()
    try:
        df = load_candles(conn, ticker, params["date_from"], params["date_to"])
    finally:
        conn.close()
    t_load = time.perf_counter() - t0
    bars = int(len(df))

    meta = {
        "ticker": ticker, "params_hash": phash, "pipeline": PIPELINE_VERSION,
        "bars": bars, "rows": 0, "decisions": 0, "cached": False,
        "seconds_load": round(t_load, 3), "seconds_build": 0.0,
        "seconds_total": round(t_load, 3), "status": "empty",
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if bars == 0:
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        return meta

    t1 = time.perf_counter()
    parts = []
    for k_sl_value in params["k_sl_grid"]:
        part = build_dataset(
            df,
            decision_interval_minutes=params["decision_interval_minutes"],
            session_start_hour=params["session_start_hour"],
            session_end_hour=params["session_end_hour"],
            timeframes=params["timeframes"],
            rr_ratios=params["rr_ratios"],
            k_sl=float(k_sl_value),
            horizon_bars=params["horizon_bars"],
            commission_pct=params["commission_pct"],
        )
        if not part.empty:
            parts.append(part)
    out = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    t_build = time.perf_counter() - t1

    rows = int(len(out))
    meta["rows"] = rows
    meta["decisions"] = int(rows / max(1, len(params["rr_ratios"]) * len(params["k_sl_grid"])))
    meta["k_sl_grid"] = list(params["k_sl_grid"])
    meta["seconds_build"] = round(t_build, 3)
    meta["seconds_total"] = round(t_load + t_build, 3)
    meta["status"] = "ok" if rows else "no_rows"

    if rows:
        fcols = feature_columns(out)
        meta["n_features"] = len(fcols)
        meta["features_hash"] = hashlib.sha256(
            json.dumps(fcols).encode("utf-8")
        ).hexdigest()[:16]
        meta["exit_reasons"] = {str(k): int(v) for k, v in out["exit_reason"].value_counts().items()}
        meta["net_R_mean"] = float(out["net_R"].mean())
        meta["net_R_wins"] = int((out["net_R"] > 0).sum())
        meta["net_R_losses"] = int((out["net_R"] <= 0).sum())
        meta["entry_min"] = str(out["timestamp"].min())
        meta["entry_max"] = str(out["timestamp"].max())
        out.to_parquet(pq, index=False)
        meta["parquet_bytes"] = int(pq.stat().st_size)

    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return meta


def main() -> int:
    ap = argparse.ArgumentParser(description="Build the ML dataset from raw 1m candles (read-only).")
    ap.add_argument("--workers", type=int, required=True)
    ap.add_argument("--cache-dir", required=True)
    ap.add_argument("--reports-dir", required=True)
    ap.add_argument("--decision-interval", type=int, required=True)
    ap.add_argument("--session-start", type=int, required=True)
    ap.add_argument("--session-end", type=int, required=True)
    ap.add_argument("--timeframes", required=True, help="comma list, e.g. 30min,1h,4h")
    ap.add_argument("--rr", required=True, help="comma list, e.g. 1.5,2.0,3.0")
    ap.add_argument("--k-sl", required=True,
                    help="comma list of stop widths in ATR units, e.g. 3.0,4.0")
    ap.add_argument("--horizon", type=int, required=True)
    ap.add_argument("--commission", type=float, required=True)
    ap.add_argument("--date-from", default=None)
    ap.add_argument("--date-to", default=None)
    ap.add_argument("--tickers", default=None, help="comma list; default = discover from DB")
    ap.add_argument("--max-tickers", type=int, default=0)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--discover-only", action="store_true")
    ap.add_argument("--pid-file", default=None)
    args = ap.parse_args()

    if args.workers < 1:
        log("ABORT: --workers must be >= 1")
        return 2

    pid_path = Path(args.pid_file) if args.pid_file else None
    if pid_path is not None:
        if pid_path.exists():
            try:
                old = int(pid_path.read_text(encoding="utf-8").strip())
            except Exception:
                old = -1
            if pid_alive(old):
                log(f"ABORT: previous run alive pid={old} ({pid_path})")
                return 3
            log(f"[pid] stale pid={old} not alive - taking over")
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        pid_path.write_text(str(os.getpid()), encoding="utf-8")
        log(f"[pid] wrote {pid_path} pid={os.getpid()}")

    try:
        if args.tickers:
            tickers = [t.strip() for t in args.tickers.split(",") if t.strip()]
            log(f"[tickers] explicit list n={len(tickers)}")
        else:
            tickers = discover_tickers()
            log(f"[tickers] discovered n={len(tickers)}")
        if args.max_tickers > 0:
            tickers = tickers[: args.max_tickers]
            log(f"[tickers] limited to n={len(tickers)}: {tickers}")
        if args.discover_only:
            log("DISCOVER_ONLY_DONE")
            return 0
        if not tickers:
            log("ABORT: no tickers")
            return 2

        params = {
            "decision_interval_minutes": args.decision_interval,
            "session_start_hour": args.session_start,
            "session_end_hour": args.session_end,
            "timeframes": [t.strip() for t in args.timeframes.split(",") if t.strip()],
            "rr_ratios": [float(x) for x in args.rr.split(",") if x.strip()],
            "k_sl_grid": [float(x) for x in args.k_sl.split(",") if x.strip()],
            "horizon_bars": args.horizon,
            "commission_pct": args.commission,
            "date_from": args.date_from,
            "date_to": args.date_to,
        }
        phash = compute_params_hash(params)
        log(f"[params] {json.dumps(params, sort_keys=True)}")
        log(f"[params] params_hash={phash} src={source_fingerprint()} pipeline={PIPELINE_VERSION}")

        cache = Path(args.cache_dir)
        cache.mkdir(parents=True, exist_ok=True)
        tasks = [
            {"ticker": tk, "params": params, "phash": phash,
             "cache_dir": str(cache), "force": args.force}
            for tk in tickers
        ]

        t0 = time.perf_counter()
        results = []
        total = len(tasks)
        if args.workers == 1:
            for k, task in enumerate(tasks, 1):
                try:
                    m = worker(task)
                except Exception as exc:
                    m = {"ticker": task["ticker"], "status": "error",
                         "error": f"{type(exc).__name__}: {exc}"[:300]}
                    log(f"[dataset] [{k}/{total}] {task['ticker']} ERROR {m['error']}")
                else:
                    log(f"[dataset] [{k}/{total}] {m['ticker']} {m['status']} "
                        f"bars={m.get('bars',0)} rows={m.get('rows',0)} "
                        f"load={m.get('seconds_load',0)}s build={m.get('seconds_build',0)}s "
                        f"cached={m.get('cached')}")
                results.append(m)
        else:
            with ProcessPoolExecutor(max_workers=args.workers) as pool:
                futs = {pool.submit(worker, t): t["ticker"] for t in tasks}
                done = 0
                for fut in as_completed(futs):
                    done += 1
                    tk = futs[fut]
                    try:
                        m = fut.result()
                    except Exception as exc:
                        m = {"ticker": tk, "status": "error",
                             "error": f"{type(exc).__name__}: {exc}"[:300]}
                        log(f"[dataset] [{done}/{total}] {tk} ERROR {m['error']}")
                    else:
                        log(f"[dataset] [{done}/{total}] {m['ticker']} {m['status']} "
                            f"bars={m.get('bars',0)} rows={m.get('rows',0)} "
                            f"load={m.get('seconds_load',0)}s build={m.get('seconds_build',0)}s "
                            f"cached={m.get('cached')}")
                    results.append(m)

        elapsed = time.perf_counter() - t0
        ok = [m for m in results if m.get("status") == "ok"]
        manifest = {
            "pipeline": PIPELINE_VERSION,
            "params": params,
            "params_hash": phash,
            "source_fingerprint": source_fingerprint(),
            "workers": args.workers,
            "tickers_total": total,
            "tickers_ok": len(ok),
            "rows_total": sum(int(m.get("rows", 0)) for m in results),
            "bars_total": sum(int(m.get("bars", 0)) for m in results),
            "seconds_wall": round(elapsed, 3),
            "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "results": sorted(results, key=lambda m: str(m.get("ticker"))),
        }
        mpath = cache / "manifest.json"
        mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        log(f"[manifest] {mpath} rows_total={manifest['rows_total']} "
            f"tickers_ok={manifest['tickers_ok']}/{total} wall={manifest['seconds_wall']}s")
        for m in ok:
            d = max(1, int(m.get("decisions", 0)))
            log(f"[rate] {m['ticker']} decisions={d} build={m['seconds_build']}s "
                f"-> {m['seconds_build']/d*1000:.2f} ms/decision "
                f"({m['seconds_build']/max(1,m['bars'])*1e6:.2f} us/bar)")
        bad = [m for m in results if m.get("status") not in ("ok", "empty", "no_rows")]
        if bad:
            log(f"BUILD_DONE_WITH_ERRORS n={len(bad)}")
            return 1
        log("BUILD_OK")
        return 0
    finally:
        if pid_path is not None and pid_path.exists():
            try:
                if int(pid_path.read_text(encoding="utf-8").strip()) == os.getpid():
                    pid_path.unlink()
                    log(f"[pid] removed {pid_path}")
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
