"""Walk-forward LightGBM training for the ML signal source (Issue #224).

Reads the labeled dataset from the per-ticker parquet cache, applies the
cost-viability gate, drops low-information columns, and trains one LightGBM
huber regressor per walk-forward fold. No lookahead: training rows whose
label window can overlap the test fold (horizon + embargo) are purged, and
folds are strictly chronological.
"""
import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

FOLDS = [
    ("2024-H2", "2024-07-01", "2025-01-01"),
    ("2025-H1", "2025-01-01", "2025-07-01"),
    ("2025-H2", "2025-07-01", "2026-01-01"),
    ("2026-H1", "2026-01-01", "2026-07-01"),
    ("2026-H2", "2026-07-01", "2027-01-01"),
]

META_COLS = {
    "timestamp", "ticker", "rr_ratio", "k_sl", "atr", "sl_distance",
    "tp_distance", "entry_price", "entry_ts", "exit_price", "exit_ts",
    "exit_reason", "bars_held", "gross_R", "commission_R", "net_R",
    # "fold" is walk-forward bookkeeping added by train.py, not a dataset
    # feature; LightGBM rejects object-dtype columns, so it stays out.
    "fold",
}
TARGET = "net_R"
CATEGORICAL = ["ticker"]


def log(msg):
    print(msg, flush=True)


def feature_columns(df):
    return [c for c in df.columns if c not in META_COLS]


def assign_fold(ts):
    out = pd.Series("none", index=ts.index, dtype=object)
    for name, a, b in FOLDS:
        m = (ts >= pd.Timestamp(a)) & (ts < pd.Timestamp(b))
        out[m] = name
    return out


def embargo_cutoff(test_start, horizon_minutes, embargo_days):
    return (pd.Timestamp(test_start)
            - pd.Timedelta(minutes=horizon_minutes)
            - pd.Timedelta(days=embargo_days))


def apply_cost_gate(df, max_commission_R):
    return df[df["commission_R"] <= max_commission_R]


def drop_low_information(df, feats, min_nunique=2):
    keep = []
    for c in feats:
        if df[c].nunique(dropna=True) >= min_nunique:
            keep.append(c)
    return keep


def load_geometry(cache_dir, k_sl, rr):
    man = json.loads((Path(cache_dir) / "manifest.json").read_text(encoding="utf-8"))
    phash = man["params_hash"]
    files = sorted(Path(cache_dir).glob("*__" + phash + ".parquet"))
    if not files:
        raise RuntimeError("no parquet units for params_hash=%s" % phash)
    parts = []
    for f in files:
        df = pd.read_parquet(f)
        sel = (np.isclose(df["k_sl"].to_numpy(dtype="float64"), k_sl)
               & np.isclose(df["rr_ratio"].to_numpy(dtype="float64"), rr))
        parts.append(df[sel])
    out = pd.concat(parts, ignore_index=True)
    return out, phash, len(files)


def selection_report(pred, real):
    tmp = pd.DataFrame({"pred": pred, "real": real})
    out = {}
    try:
        tmp["decile"] = pd.qcut(tmp["pred"], 10, labels=False, duplicates="drop")
        g = tmp.groupby("decile")["real"].agg(["count", "mean"])
        out["deciles"] = [
            {"decile": int(i), "n": int(r["count"]), "mean_real": float(r["mean"])}
            for i, r in g.iterrows()
        ]
    except Exception as exc:
        out["deciles_error"] = str(exc)[:200]
    sel = tmp[tmp["pred"] > 0.0]
    out["n_pred_positive"] = int(len(sel))
    out["mean_real_pred_positive"] = float(sel["real"].mean()) if len(sel) else None
    top = tmp.nlargest(max(1, int(len(tmp) * 0.10)), "pred")
    out["mean_real_top10pct"] = float(top["real"].mean())
    out["mean_real_all"] = float(tmp["real"].mean())
    return out


def train_fold(df, fold_index, feats, lgb_params, horizon_minutes, embargo_days, seed=42):
    import lightgbm as lgb

    test_name = FOLDS[fold_index][0]
    test_start = pd.Timestamp(FOLDS[fold_index][1])
    cutoff = embargo_cutoff(test_start, horizon_minutes, embargo_days)

    test_mask = df["fold"] == test_name
    train_mask = (df["fold"].isin([f[0] for f in FOLDS[:fold_index]])
                  & (df["timestamp"] < cutoff))

    train_df = df[train_mask].sort_values("timestamp")
    test_df = df[test_mask].sort_values("timestamp")
    if train_df.empty or test_df.empty:
        return {"fold": test_name, "status": "empty",
                "train_n": int(len(train_df)), "test_n": int(len(test_df))}

    fold_feats = drop_low_information(train_df, feats)
    used = fold_feats + CATEGORICAL

    n_valid = max(500, int(len(train_df) * 0.15))
    fit_df = train_df.iloc[:-n_valid]
    val_df = train_df.iloc[-n_valid:]

    t0 = time.perf_counter()
    dtrain = lgb.Dataset(fit_df[used], label=fit_df[TARGET].to_numpy(dtype="float64"),
                         categorical_feature=CATEGORICAL, free_raw_data=False)
    dval = lgb.Dataset(val_df[used], label=val_df[TARGET].to_numpy(dtype="float64"),
                       reference=dtrain, categorical_feature=CATEGORICAL, free_raw_data=False)
    params = dict(lgb_params)
    params["seed"] = seed
    booster = lgb.train(params, dtrain, num_boost_round=1200, valid_sets=[dval],
                        callbacks=[lgb.early_stopping(60), lgb.log_evaluation(0)])
    elapsed = time.perf_counter() - t0

    pred = booster.predict(test_df[used], num_iteration=booster.best_iteration)
    real = test_df[TARGET].to_numpy(dtype="float64")
    rmse = float(np.sqrt(np.mean((pred - real) ** 2)))
    mae = float(np.mean(np.abs(pred - real)))
    corr = float(np.corrcoef(pred, real)[0, 1]) if np.std(pred) > 0 else 0.0

    return {
        "fold": test_name, "status": "ok",
        "train_n": int(len(train_df)), "valid_n": int(n_valid), "test_n": int(len(test_df)),
        "n_features": len(fold_feats), "best_iteration": int(booster.best_iteration),
        "seconds": round(elapsed, 2), "rmse": rmse, "mae": mae, "corr": corr,
        "selection": selection_report(pred, real),
        "booster": booster, "features": used,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache-dir", required=True)
    ap.add_argument("--k-sl", type=float, required=True)
    ap.add_argument("--rr", type=float, required=True)
    ap.add_argument("--fold-index", type=int, default=None, help="1-based fold; omit for all")
    ap.add_argument("--max-commission-r", type=float, default=1.0)
    ap.add_argument("--horizon-minutes", type=int, default=120)
    ap.add_argument("--embargo-days", type=int, default=1)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--output", required=True)
    args = ap.parse_args()

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)

    log("[train] loading geometry k_sl=%.1f rr=%.1f from %s" % (args.k_sl, args.rr, args.cache_dir))
    t0 = time.perf_counter()
    df, phash, n_files = load_geometry(args.cache_dir, args.k_sl, args.rr)
    log("[train] loaded rows=%d from %d files in %.1fs params_hash=%s"
        % (len(df), n_files, time.perf_counter() - t0, phash))

    n_before = len(df)
    df = apply_cost_gate(df, args.max_commission_r)
    log("[train] cost gate commission_R<=%.2f: %d -> %d rows (%d removed)"
        % (args.max_commission_r, n_before, len(df), n_before - len(df)))

    df = df.sort_values("timestamp").reset_index(drop=True)
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    df["fold"] = assign_fold(df["timestamp"])
    df["ticker"] = df["ticker"].astype("category")
    log("[train] fold sizes: %s"
        % json.dumps({k: int(v) for k, v in df["fold"].value_counts().items()}))

    feats = feature_columns(df)
    log("[train] candidate features=%d" % len(feats))

    lgb_params = {
        "objective": "huber",
        "learning_rate": 0.05,
        "num_leaves": 63,
        "min_data_in_leaf": 500,
        "feature_fraction": 0.8,
        "bagging_fraction": 0.8,
        "bagging_freq": 1,
        "lambda_l2": 1.0,
        "verbosity": -1,
        "num_threads": 4,
    }

    fold_indices = list(range(1, len(FOLDS))) if args.fold_index is None else [args.fold_index]

    results = []
    for fi in fold_indices:
        r = train_fold(df, fi, feats, lgb_params, args.horizon_minutes, args.embargo_days, args.seed)
        results.append(r)
        if r["status"] == "ok":
            log("[train] fold=%s train_n=%d test_n=%d n_feat=%d iter=%d rmse=%.4f mae=%.4f corr=%.4f %.1fs"
                % (r["fold"], r["train_n"], r["test_n"], r["n_features"], r["best_iteration"],
                   r["rmse"], r["mae"], r["corr"], r["seconds"]))
            log("[train] fold=%s selection mean_real_all=%.4f mean_real_top10pct=%.4f n_pred_positive=%d"
                % (r["fold"], r["selection"]["mean_real_all"],
                   r["selection"]["mean_real_top10pct"], r["selection"]["n_pred_positive"]))
            log("[train] fold=%s deciles:" % r["fold"])
            for d in r["selection"]["deciles"]:
                log("    d%d n=%d mean_real=%.4f" % (d["decile"], d["n"], d["mean_real"]))
            model_path = out_dir / ("model_%s.txt" % r["fold"])
            r["booster"].save_model(str(model_path))
            log("[train] saved %s (%d bytes)" % (model_path, model_path.stat().st_size))
        else:
            log("[train] fold=%s status=%s train_n=%s test_n=%s"
                % (r["fold"], r["status"], r.get("train_n"), r.get("test_n")))

    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "params_hash": phash,
        "geometry": {"k_sl": args.k_sl, "rr": args.rr},
        "cost_gate": {"max_commission_R": args.max_commission_r,
                      "rows_before": n_before, "rows_after": int(len(df))},
        "horizon_minutes": args.horizon_minutes,
        "embargo_days": args.embargo_days,
        "seed": args.seed,
        "lgb_params": lgb_params,
        "folds": [{k: v for k, v in r.items() if k not in ("booster", "features")} for r in results],
    }
    (out_dir / "train_summary.json").write_text(
        json.dumps(summary, indent=1, default=str), encoding="utf-8")
    log("[train] summary written to %s" % (out_dir / "train_summary.json"))

    ok = all(r["status"] == "ok" for r in results)
    log("TRAIN_OK" if ok else "TRAIN_FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
