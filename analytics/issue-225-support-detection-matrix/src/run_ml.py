#!/usr/bin/env python3
"""Issue #225 Step 18b: purged walk-forward with Optuna+LightGBM, one unit per headline cell.

Design fixed BEFORE training:
* Selection 2023-01-01..2025-12-31; holdout entry_ts >= 2026-01-01 is NEVER loaded here.
* 4 expanding-window folds: initial train 2023, then four 6-month validation blocks
  (2024H1, 2024H2, 2025H1, 2025H2). PURGE = 4 trading days on the FROZEN calendar
  (2 td max holding horizon + 2 td embargo), so no training label overlaps its validation.
* HYPERPARAMETERS: Optuna (20 trials, seed 42) on an INNER time carve-out of the TRAIN window
  only (last 20% by time, itself purged). The outer validation fold is never used for tuning.
* THRESHOLD: chosen on the outer validation fold (fixed methodology). Net at that threshold is
  therefore THRESHOLD-OPTIMISTIC and is labelled as such; the unbiased test is Step 20 holdout
  with the fold-4 threshold frozen.
* COST: causal, cost_R = 0.002*level/(buffer*atr_causal) - the ML path does not inherit #30.
* FEATURES: explicit 16-input allow-list; outcome fields are asserted absent.
* Per-cell fold gate on POOLED rows: n_train>=200, n_val>=50, both classes present in each.
"""
import os, sys, json, time, glob, uuid, argparse, importlib.util
import numpy as np, pandas as pd
from datetime import date
from concurrent.futures import ProcessPoolExecutor, as_completed

import lightgbm as lgb
import optuna
from sklearn.metrics import roc_auc_score

optuna.logging.set_verbosity(optuna.logging.WARNING)
sys.dont_write_bytecode = True

SEED = 42
BUFFER = 0.20
TRIALS = 20
PURGE_TD = 4
HOLDOUT_START = pd.Timestamp("2026-01-01")
SEL_START = pd.Timestamp("2023-01-01")
BOUNDS = [("2024-01-01", "2024-07-01"), ("2024-07-01", "2025-01-01"),
          ("2025-01-01", "2025-07-01"), ("2025-07-01", "2026-01-01")]

FEATURE_COLS = ["rsi_14", "rsi_3", "bb_position", "bb_width", "volume_ratio", "dist_sma20_atr",
                "atr14_rel", "atr50_rel", "close_sma20_rel", "close_sma50_rel", "close_ema20_rel",
                "level_dist_atr", "risk_rel", "n_touches", "weekday", "minute_from_open"]
FORBIDDEN = {"r_ret", "exit_reason", "exit_ts", "exit_price", "bars_held_min", "mae_R", "mfe_R",
             "label"}
assert not (set(FEATURE_COLS) & FORBIDDEN)


def find_root(start):
    p = os.path.abspath(start)
    for _ in range(10):
        if os.path.isdir(os.path.join(p, ".git")) and os.path.isdir(os.path.join(p, "backend")):
            return p
        q = os.path.dirname(p)
        if q == p:
            break
        p = q
    raise RuntimeError("root not found")


ROOT = find_root(os.path.abspath(__file__))
FEAT_DIR = os.path.join(ROOT, "cache", "issue-225", "features")
ML_DIR = os.path.join(ROOT, "cache", "issue-225", "ml")
CAL_PATH = os.path.join(ROOT, "cache", "issue-225", "trading_calendar.csv")

TF_GRID = {"i225_1d": [(60, 3), (100, 3), (150, 3)],
           "i225_4h": [(80, 3), (140, 3), (200, 3)],
           "i225_60m": [(100, 3), (175, 3), (250, 3)],
           "i225_30m": [(150, 2), (225, 2), (300, 2)],
           "i225_15m": [(200, 2), (300, 2), (400, 2)]}
MODELS = ["held", "clean"]


def cell_key(c):
    return "%s__lb%d_mt%d__%s__b0.20" % c


def load_calendar():
    return [date.fromisoformat(d) for d in pd.read_csv(CAL_PATH)["date"]]


def minus_td(ts, n, cal):
    d = ts.date()
    idx = next((k for k, c in enumerate(cal) if c >= d), len(cal))
    return pd.Timestamp(cal[max(0, idx - n)])


def pool_cell(tf, lb, mt, model):
    pat = os.path.join(FEAT_DIR, "*__%s__lb%d_mt%d__%s__b0.20.pkl.gz" % (tf, lb, mt, model))
    files = sorted(glob.glob(pat))
    if not files:
        return None, 0
    parts = []
    for p in files:
        d = pd.read_pickle(p, compression="gzip")
        if len(d):
            d = d.copy()
            d["ticker"] = os.path.basename(p).split("__")[0]
            parts.append(d)
    if not parts:
        return None, len(files)
    df = pd.concat(parts, ignore_index=True)
    df["entry_ts"] = pd.to_datetime(df["entry_ts"])
    df["cost_R"] = 0.002 * df["level_price"] / (BUFFER * df["atr_causal"])
    return df, len(files)


def net_at(y_prob, thr, r_ret, cost):
    m = y_prob >= thr
    n = int(m.sum())
    if n < 30:
        return None
    return {"thr": float(thr), "n": n,
            "net_R": float(r_ret[m].mean() - cost[m].mean()),
            "gross_R": float(r_ret[m].mean()), "cost_R": float(cost[m].mean()),
            "winrate": float((r_ret[m] > 0).mean())}


def tune(Xtr, ytr, Xiv, yiv, n_train):
    mcs_hi = max(20, int(n_train // 20))

    def obj(trial):
        p = dict(objective="binary", metric="auc", verbosity=-1, num_threads=2,
                 seed=SEED, feature_fraction_seed=SEED, bagging_seed=SEED,
                 n_estimators=trial.suggest_int("n_estimators", 100, 500, step=50),
                 num_leaves=trial.suggest_int("num_leaves", 15, 63),
                 max_depth=trial.suggest_int("max_depth", 3, 8),
                 learning_rate=trial.suggest_float("learning_rate", 0.01, 0.15, log=True),
                 min_child_samples=trial.suggest_int("min_child_samples", 10, mcs_hi),
                 subsample=trial.suggest_float("subsample", 0.6, 1.0),
                 subsample_freq=1,
                 colsample_bytree=trial.suggest_float("colsample_bytree", 0.6, 1.0),
                 reg_lambda=trial.suggest_float("reg_lambda", 1e-3, 10.0, log=True))
        m = lgb.LGBMClassifier(**p)
        m.fit(Xtr, ytr)
        return roc_auc_score(yiv, m.predict_proba(Xiv)[:, 1])

    st = optuna.create_study(direction="maximize",
                             sampler=optuna.samplers.TPESampler(seed=SEED))
    st.optimize(obj, n_trials=TRIALS, show_progress_bar=False)
    best = st.best_params
    best.update(objective="binary", verbosity=-1, num_threads=2, seed=SEED,
                feature_fraction_seed=SEED, bagging_seed=SEED, subsample_freq=1)
    return best, float(st.best_value)


def run_cell(cell):
    tf, lb, mt, model = cell
    t0 = time.time()
    out = os.path.join(ML_DIR, cell_key(cell) + ".json")
    if os.path.exists(out):
        return {"cell": cell, "status": "cached", "el": 0.0}
    try:
        cal = load_calendar()
        df, nfiles = pool_cell(tf, lb, mt, model)
        if df is None or nfiles != 28:
            return {"cell": cell, "status": "incomplete_pool", "files": nfiles, "el": 0.0}
        sel = df[df["entry_ts"] < HOLDOUT_START].reset_index(drop=True)
        if len(sel) < 400:
            return {"cell": cell, "status": "too_few_rows", "n": len(sel), "el": 0.0}
        folds, skipped = [], []
        oof = []
        for k, (v0, v1) in enumerate(BOUNDS, 1):
            v0 = pd.Timestamp(v0); v1 = pd.Timestamp(v1)
            cut = minus_td(v0, PURGE_TD, cal)
            tr = sel[sel["entry_ts"] < cut]
            va = sel[(sel["entry_ts"] >= v0) & (sel["entry_ts"] < v1)]
            if len(tr) < 200 or len(va) < 50 or tr["label"].nunique() < 2 or va["label"].nunique() < 2:
                skipped.append({"fold": k, "n_train": len(tr), "n_val": len(va)})
                continue
            # inner time carve-out of TRAIN for Optuna (purged as well)
            it_cut = tr["entry_ts"].quantile(0.8)
            it_cut = minus_td(pd.Timestamp(it_cut), PURGE_TD, cal)
            itr = tr[tr["entry_ts"] < it_cut]
            iva = tr[tr["entry_ts"] >= pd.Timestamp(tr["entry_ts"].quantile(0.8))]
            if len(itr) < 150 or len(iva) < 40 or itr["label"].nunique() < 2 or iva["label"].nunique() < 2:
                itr, iva = tr, va   # fall back: tune on train, still never on outer val labels
                iva = tr.tail(max(40, len(tr) // 5))
                itr = tr.head(len(tr) - len(iva))
            params, inner_auc = tune(itr[FEATURE_COLS].to_numpy(float), itr["label"].to_numpy(int),
                                     iva[FEATURE_COLS].to_numpy(float), iva["label"].to_numpy(int),
                                     len(itr))
            m = lgb.LGBMClassifier(**params)
            m.fit(tr[FEATURE_COLS].to_numpy(float), tr["label"].to_numpy(int))
            p = m.predict_proba(va[FEATURE_COLS].to_numpy(float))[:, 1]
            auc = float(roc_auc_score(va["label"], p))
            rr = va["r_ret"].to_numpy(float); cc = va["cost_R"].to_numpy(float)
            cands = [net_at(p, t, rr, cc) for t in np.arange(0.05, 0.96, 0.01)]
            cands = [c for c in cands if c is not None]
            best = max(cands, key=lambda c: c["net_R"]) if cands else None
            folds.append({"fold": k, "n_train": len(tr), "n_val": len(va),
                          "val_auc": auc, "inner_auc": inner_auc,
                          "baseline_net_R": float(rr.mean() - cc.mean()),
                          "selected": best})
            v = va[["entry_ts", "label", "r_ret", "cost_R"]].copy()
            v["prob"] = p; v["fold"] = k
            v["thr"] = best["thr"] if best else np.nan
            oof.append(v)
        if not folds:
            return {"cell": cell, "status": "folds_unusable", "skipped": skipped, "el": round(time.time()-t0,1)}
        aucs = [f["val_auc"] for f in folds]
        nets = [f["selected"]["net_R"] for f in folds if f["selected"]]
        base = [f["baseline_net_R"] for f in folds]
        years = {}
        if oof:
            oo = pd.concat(oof, ignore_index=True)
            picked = oo[oo["prob"] >= oo["thr"]]
            for y, g in picked.groupby(picked["entry_ts"].dt.year):
                years[int(y)] = {"n": len(g),
                                 "net_R": float(g["r_ret"].mean() - g["cost_R"].mean())}
        res = {"cell": list(cell), "n_selection": len(sel), "folds_used": len(folds),
               "folds_skipped": skipped,
               "val_auc_mean": float(np.mean(aucs)), "val_auc_folds": aucs,
               "net_R_mean": float(np.mean(nets)) if nets else None,
               "baseline_net_R_mean": float(np.mean(base)),
               "lift_R": (float(np.mean(nets)) - float(np.mean(base))) if nets else None,
               "thresholds": [f["selected"]["thr"] if f["selected"] else None for f in folds],
               "fold4_threshold": folds[-1]["selected"]["thr"] if folds[-1]["selected"] else None,
               "n_selected_per_fold": [f["selected"]["n"] if f["selected"] else 0 for f in folds],
               "per_year": years,
               "stability_years": sum(1 for v in years.values() if v["net_R"] > 0),
               "folds": folds, "trials": TRIALS, "seed": SEED, "purge_td": PURGE_TD}
        os.makedirs(ML_DIR, exist_ok=True)
        tmp = out + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False)
        os.replace(tmp, out)
        return {"cell": cell, "status": "ok", "auc": res["val_auc_mean"],
                "net": res["net_R_mean"], "base": res["baseline_net_R_mean"],
                "el": round(time.time() - t0, 1)}
    except Exception as e:
        return {"cell": cell, "status": "error", "error": repr(e)[:220],
                "el": round(time.time() - t0, 1)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=2)
    a = ap.parse_args()
    cells = [(tf, lb, mt, m) for tf, combos in TF_GRID.items() for lb, mt in combos for m in MODELS]
    order = {"i225_1d": 0, "i225_4h": 1, "i225_60m": 2, "i225_30m": 3, "i225_15m": 4}
    cells.sort(key=lambda c: (order[c[0]], c[1], c[3]))
    print("START cells=%d workers=%d trials=%d seed=%d purge_td=%d interpreter=%s"
          % (len(cells), a.workers, TRIALS, SEED, PURGE_TD, sys.executable), flush=True)
    print("FOLDS=4 expanding; inner carve-out for Optuna; threshold on outer val (optimistic)", flush=True)
    print("HOLDOUT_2026=EXCLUDED features=%d" % len(FEATURE_COLS), flush=True)
    t0 = time.time()
    ok = cached = bad = 0
    errs = []
    with ProcessPoolExecutor(max_workers=a.workers) as ex:
        futs = {ex.submit(run_cell, c): c for c in cells}
        for k, fu in enumerate(as_completed(futs), 1):
            r = fu.result()
            st = r["status"]
            if st == "ok":
                ok += 1
                print("  OK %-9s lb=%-4d %-5s auc=%.4f net=%s base=%+.3f %.0fs"
                      % (r["cell"][0], r["cell"][1], r["cell"][3], r["auc"],
                         ("%+.3f" % r["net"]) if r["net"] is not None else "n/a",
                         r["base"], r["el"]), flush=True)
            elif st == "cached":
                cached += 1
            else:
                bad += 1; errs.append(r)
                print("  BAD %s %s %s" % (r["cell"], st, r.get("error", "")), flush=True)
            el = time.time() - t0
            rate = k / el if el > 0 else 0
            print("[%d/%d] ok=%d cached=%d bad=%d %.3fc/s ETA=%.0fmin"
                  % (k, len(cells), ok, cached, bad, rate,
                     (len(cells) - k) / rate / 60 if rate > 0 else float("inf")), flush=True)
    print("DONE ok=%d cached=%d bad=%d wall=%.1fs" % (ok, cached, bad, time.time() - t0), flush=True)
    if bad == 0 and (ok + cached) == len(cells):
        print("ML_WALKFORWARD_OK", flush=True)
        return 0
    print("ML_WALKFORWARD_INCOMPLETE bad=%d" % bad, flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
