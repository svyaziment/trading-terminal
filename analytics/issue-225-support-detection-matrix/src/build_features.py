#!/usr/bin/env python3
"""Issue #225 Step 18a: build per-unit ML datasets with CAUSAL features.

Causality (defect #30 lesson): a setup fires inside TF bar i, which has NOT closed at the entry
minute. Features therefore come from bar i-1, the last CLOSED bar. Setups with entry_tf_idx == 0
have no prior bar and are DROPPED with a counter, never silently kept.

Leakage allow-list: FEATURE_COLS below is explicit. Outcome fields (r_ret, exit_reason, exit_ts,
exit_price, bars_held_min, mae_R, mfe_R) are NEVER features; label is the target and r_ret is kept
only as a regression/audit target.

Costs: the raw matrix used ATR of the entry bar. We store BOTH that ATR (for reconciliation) and
the causal feature-bar ATR, so Step 18b can report net under the causal cost as well.

Features are price-scale-free where possible (ratios / ATR units) because the model pools 28
tickers; raw prices are kept for audit only and are NOT in FEATURE_COLS.
"""
import os, sys, time, json, uuid, argparse, importlib.util, threading
import numpy as np, pandas as pd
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


bf = load_mod("bf", os.path.join(ROOT, "analytics", "issue-225-support-detection-matrix",
                                 "src", "backfill_raw.py"))

SETUP_DIR = os.path.join(ROOT, "cache", "issue-225", "setups")
FEAT_DIR = os.path.join(ROOT, "cache", "issue-225", "features")
PRIMARY_BUFFER = 0.20
EXPECTED_HEADLINE_UNITS = 840   # 28 tickers x 15 cells x 2 models x headline buffer

IND_COLS = ["sma_20", "sma_50", "ema_20", "rsi_14", "rsi_3", "atr_14", "atr_50",
            "bb_upper", "bb_middle", "bb_lower", "bb_width", "bb_position",
            "volume_sma_20", "volume_ratio", "dist_sma20_atr", "weekday", "minute_from_open"]

# Explicit allow-list of MODEL INPUTS. No outcome field may appear here.
FEATURE_COLS = ["rsi_14", "rsi_3", "bb_position", "bb_width", "volume_ratio", "dist_sma20_atr",
                "atr14_rel", "atr50_rel", "close_sma20_rel", "close_sma50_rel", "close_ema20_rel",
                "level_dist_atr", "risk_rel", "n_touches", "weekday", "minute_from_open"]
FORBIDDEN = {"r_ret", "exit_reason", "exit_ts", "exit_price", "bars_held_min", "mae_R", "mfe_R",
             "label"}
assert not (set(FEATURE_COLS) & FORBIDDEN), "outcome leakage in FEATURE_COLS"

_LOCK = threading.Lock()
_IND_CACHE = {}          # (ticker, tf) -> bars+indicators frame; bounded to avoid the #27 blowup
CACHE_MAX = 8


def unit_key(u):
    return "%s__%s__lb%d_mt%d__%s__b%.2f" % tuple(u)


def get_inds(conn, tk, tf):
    key = (tk, tf)
    with _LOCK:
        if key in _IND_CACHE:
            return _IND_CACHE[key]
    b = pd.read_sql("SELECT timestamp, close FROM trading.candles_aggregated "
                    "WHERE ticker=%s AND timeframe=%s ORDER BY timestamp", conn, params=(tk, tf))
    i = pd.read_sql("SELECT timestamp, " + ", ".join(IND_COLS) + " FROM trading.indicators "
                    "WHERE ticker=%s AND timeframe=%s ORDER BY timestamp", conn, params=(tk, tf))
    b["timestamp"] = pd.to_datetime(b["timestamp"])
    b["close"] = pd.to_numeric(b["close"], errors="coerce").astype(float)
    i["timestamp"] = pd.to_datetime(i["timestamp"])
    for c in IND_COLS:
        i[c] = pd.to_numeric(i[c], errors="coerce").astype(float)
    d = b.merge(i, on="timestamp", how="left").reset_index(drop=True)
    with _LOCK:
        _IND_CACHE[key] = d
        while len(_IND_CACHE) > CACHE_MAX:
            _IND_CACHE.pop(next(iter(_IND_CACHE)))
    return d


def build_rows(setups, d):
    ts_arr = d["timestamp"].to_numpy()
    close = d["close"].to_numpy(float)
    ind = {c: d[c].to_numpy(float) for c in IND_COLS}
    rows, dropped = [], 0
    for s in setups:
        i = int(s["entry_tf_idx"]); j = i - 1
        if j < 0:
            dropped += 1; continue
        c = close[j]; a14 = ind["atr_14"][j]
        if not np.isfinite(c) or c <= 0 or not np.isfinite(a14) or a14 <= 0:
            dropped += 1; continue
        lvl = float(s["level_price"]); risk = float(s["risk"])
        a50 = ind["atr_50"][j]
        s20 = ind["sma_20"][j]; s50 = ind["sma_50"][j]; e20 = ind["ema_20"][j]
        rows.append({
            "feat_ts": str(pd.Timestamp(ts_arr[j])),
            "entry_ts": s["entry_ts"], "entry_tf_idx": i,
            "label": int(s["label"]), "r_ret": float(s["r_ret"]),
            "exit_reason": s["exit_reason"],
            "level_price": lvl, "risk": risk,
            "atr_entry_bar": float(s["atr_tf_at_entry"]),   # audit / reconciliation only
            "atr_causal": float(a14),                       # use this for causal cost_R
            "rsi_14": ind["rsi_14"][j], "rsi_3": ind["rsi_3"][j],
            "bb_position": ind["bb_position"][j], "bb_width": ind["bb_width"][j],
            "volume_ratio": ind["volume_ratio"][j], "dist_sma20_atr": ind["dist_sma20_atr"][j],
            "weekday": ind["weekday"][j], "minute_from_open": ind["minute_from_open"][j],
            "n_touches": float(s["n_touches"]),
            "atr14_rel": a14 / c,
            "atr50_rel": (a50 / c) if np.isfinite(a50) else np.nan,
            "close_sma20_rel": (c / s20 - 1.0) if np.isfinite(s20) and s20 > 0 else np.nan,
            "close_sma50_rel": (c / s50 - 1.0) if np.isfinite(s50) and s50 > 0 else np.nan,
            "close_ema20_rel": (c / e20 - 1.0) if np.isfinite(e20) and e20 > 0 else np.nan,
            "level_dist_atr": (lvl - c) / a14,
            "risk_rel": risk / c,
        })
    return rows, dropped


def run_unit(u):
    tk, tf, lb, mt, model, buf = u
    t0 = time.time()
    out = os.path.join(FEAT_DIR, unit_key(u) + ".pkl.gz")
    if os.path.exists(out):
        return {"u": u, "status": "cached", "n": 0, "dropped": 0, "el": 0.0}
    src = os.path.join(SETUP_DIR, unit_key(u) + ".json")
    if not os.path.exists(src):
        return {"u": u, "status": "missing_source", "n": 0, "dropped": 0, "el": 0.0}
    conn = None
    try:
        with open(src, "r", encoding="utf-8") as f:
            payload = json.load(f)
        setups = payload.get("setups") or []
        if not setups:
            df = pd.DataFrame(columns=["feat_ts", "entry_ts", "label", "r_ret"] + FEATURE_COLS)
            dropped = 0
        else:
            conn = bf.connect()
            cur = conn.cursor(); cur.execute("SET statement_timeout='600s'"); cur.close()
            d = get_inds(conn, tk, tf)
            rows, dropped = build_rows(setups, d)
            df = pd.DataFrame(rows)
        df.attrs["unit"] = list(u)
        tmp = out + ".tmp"
        df.to_pickle(tmp, compression="gzip")
        os.replace(tmp, out)
        return {"u": u, "status": "ok", "n": len(df), "dropped": dropped,
                "el": round(time.time() - t0, 1)}
    except Exception as e:
        try:
            if conn is not None:
                conn.rollback()
        except Exception:
            pass
        return {"u": u, "status": "error", "error": repr(e)[:200], "n": 0, "dropped": 0,
                "el": round(time.time() - t0, 1)}
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass


def smoke():
    u = ("SBER", "i225_1d", 60, 3, "held", 0.20)
    src = os.path.join(SETUP_DIR, unit_key(u) + ".json")
    with open(src, "r", encoding="utf-8") as f:
        setups = json.load(f)["setups"]
    conn = bf.connect()
    d = get_inds(conn, "SBER", "i225_1d")
    conn.close()
    rows, dropped = build_rows(setups, d)
    df = pd.DataFrame(rows)
    # causality: feature bar must be strictly BEFORE the entry bar
    ts = d["timestamp"].to_numpy()
    bad = sum(1 for r in rows if pd.Timestamp(r["feat_ts"]) >= ts[r["entry_tf_idx"]])
    leak = set(FEATURE_COLS) & FORBIDDEN
    nan_share = float(df[FEATURE_COLS].isna().mean().mean()) if len(df) else 1.0
    print("SMOKE unit=%s rows=%d dropped=%d causality_violations=%d leakage=%s nan_share=%.3f"
          % (unit_key(u), len(df), dropped, bad, sorted(leak) or "none", nan_share), flush=True)
    ok = (len(df) > 0 and bad == 0 and not leak)
    print("SMOKE_VERDICT=%s" % ("PASS" if ok else "FAIL"), flush=True)
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--skip-smoke", action="store_true")
    a = ap.parse_args()

    if not a.skip_smoke:
        if not smoke():
            print("SMOKE_FAIL - aborting before pool", flush=True)
            return 2
    units = []
    unparsed = []
    all_json = [f for f in sorted(os.listdir(SETUP_DIR)) if f.endswith(".json")]
    for fn in all_json:
        # layout: TICKER__TF__lb<L>_mt<M>__MODEL__b<B>.json  -> FIVE '__' segments
        parts = fn[:-5].split("__")
        if len(parts) != 5:
            unparsed.append(fn)
            continue
        tk, tf, lbmt, model, bpart = parts
        try:
            lb_s, mt_s = lbmt.split("_mt")
            lb = int(lb_s[2:]); mt = int(mt_s)
            buf = float(bpart[1:])
        except Exception:
            unparsed.append(fn)
            continue
        if abs(buf - PRIMARY_BUFFER) > 1e-9:
            continue                      # headline only; sensitivity is a separate axis
        units.append((tk, tf, lb, mt, model, buf))
    print("DISCOVERY json_files=%d headline_units=%d unparsed=%d"
          % (len(all_json), len(units), len(unparsed)), flush=True)
    if unparsed:
        print("   unparsed_sample=%s" % unparsed[:3], flush=True)
    if len(units) != EXPECTED_HEADLINE_UNITS:
        print("DISCOVERY_FAIL expected=%d got=%d - aborting BEFORE the pool"
              % (EXPECTED_HEADLINE_UNITS, len(units)), flush=True)
        return 2
    # group by (tf, ticker) so the bounded indicator cache is not thrashed
    unit_order = {"i225_1d": 0, "i225_4h": 1, "i225_60m": 2, "i225_30m": 3, "i225_15m": 4}
    units.sort(key=lambda u: (unit_order.get(u[1], 9), u[0], u[2], u[4]))
    print("START headline_units=%d workers=%d FEATURE_COLS=%d"
          % (len(units), a.workers, len(FEATURE_COLS)), flush=True)
    print("CAUSALITY=features from entry_tf_idx-1 (last closed bar)", flush=True)
    print("LEAKAGE_GUARD=allow-list; outcomes excluded", flush=True)

    t0 = time.time()
    ok = cached = err = miss = 0
    n_rows = n_drop = 0
    errors = []
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        futs = {ex.submit(run_unit, u): u for u in units}
        for k, fu in enumerate(as_completed(futs), 1):
            r = fu.result()
            st = r["status"]
            if st == "ok":
                ok += 1; n_rows += r["n"]; n_drop += r["dropped"]
            elif st == "cached":
                cached += 1
            elif st == "missing_source":
                miss += 1
            else:
                err += 1; errors.append(r)
                if len(errors) <= 10:
                    print("   ERROR_UNIT %s %s" % (r["u"], r.get("error")), flush=True)
            if k <= 3 or k % 25 == 0 or k == len(units):
                el = time.time() - t0
                rate = k / el if el > 0 else 0
                eta = (len(units) - k) / rate / 60 if rate > 0 else float("inf")
                print("[%d/%d] ok=%d cached=%d miss=%d err=%d rows=%d dropped=%d %.2fu/s ETA=%.0fmin"
                      % (k, len(units), ok, cached, miss, err, n_rows, n_drop, rate, eta), flush=True)
    wall = time.time() - t0
    print("DONE ok=%d cached=%d missing=%d err=%d rows=%d dropped=%d wall=%.1fs"
          % (ok, cached, miss, err, n_rows, n_drop, wall), flush=True)
    conn = bf.connect(); cur = conn.cursor()
    cur.execute("""INSERT INTO trading.live_executor_events
                   (id, timestamp, level, source, message, details)
                   VALUES (%s, now(), %s, %s, %s, %s)""",
                (str(uuid.uuid4()), "INFO", "analytics.issue-225",
                 "Issue #225 step 18a: causal feature datasets built",
                 json.dumps({"units": len(units), "ok": ok, "err": err, "rows": n_rows,
                             "dropped": n_drop, "wall_s": round(wall, 1),
                             "feature_cols": FEATURE_COLS}, ensure_ascii=False)))
    conn.commit(); cur.close(); conn.close()
    print("AUDIT_EVENT_INSERTED", flush=True)
    if (err == 0 and miss == 0 and len(units) == EXPECTED_HEADLINE_UNITS
            and (ok + cached) == len(units)):
        print("FEATURES_OK", flush=True)
        return 0
    print("FEATURES_INCOMPLETE err=%d missing=%d" % (err, miss), flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
