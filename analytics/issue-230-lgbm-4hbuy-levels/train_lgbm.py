"""Issue #230 Step 6: LightGBM meta-model on arm C EPISODES (frozen prereg v3 §8).

SELECTION ONLY. Holdout rows are never read here.
4 expanding folds split BY EPISODE; purge 4 trading days by exit_ts; inner carve-out = last
20% of the purged train block (Optuna + early stopping + isotonic); EPV>=10 feature cap per
fold; threshold maximises expectancy_R on OUTER validation with a declared stability floor.
Implementation decisions fixed here BEFORE any holdout is seen (recorded in issue-context):
  * feature ranking under the cap uses TRAIN-ONLY LightGBM gain;
  * threshold stability floor = 20 selected validation episodes;
  * final threshold = median of the 4 fold thresholds; score = mean of the 4 fold models.
"""
import json
import time
from pathlib import Path

import lightgbm as lgb
import numpy as np
import optuna
import pandas as pd
from sklearn.isotonic import IsotonicRegression
from sklearn.metrics import average_precision_score, roc_auc_score

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "cache" / "issue-230" / "episodes"
OUT = ROOT / "cache" / "issue-230" / "models"
SEED = 42
TRIALS = 20
FOLDS = 4
PURGE_TD = 4
INNER_FRAC = 0.20
THR_FLOOR = 20
PREFIX = ("f_", "g_", "v_", "c_", "pat_")

optuna.logging.set_verbosity(optuna.logging.WARNING)
OUT.mkdir(parents=True, exist_ok=True)

rows = []
for p in sorted(SRC.glob("*.json")):
    d = json.loads(p.read_text(encoding="utf-8"))
    if d.get("status") != "ok":
        continue
    b = d.get("blocks", {}).get("C_selection")
    if not b:
        continue
    for r in b["rows"]:
        r = dict(r)
        r["ticker"] = d["ticker"]
        rows.append(r)
if not rows:
    raise SystemExit("ABORT: no C_selection rows in cache")

df = pd.DataFrame(rows).sort_values("entry_ts").reset_index(drop=True)
feats = [c for c in df.columns if c.startswith(PREFIX)]
for c in feats:
    df[c] = pd.to_numeric(df[c], errors="coerce")
df["entry_ts"] = pd.to_datetime(df["entry_ts"])
df["exit_ts"] = pd.to_datetime(df["exit_ts"])
y = df["label"].to_numpy(int)
R = df["R_0"].to_numpy(float)
dates = np.array(sorted(df["entry_ts"].dt.normalize().unique()))
print("ROWS=%d POS=%d FEATURES=%d span=%s..%s"
      % (len(df), int(y.sum()), len(feats), df["entry_ts"].iloc[0], df["entry_ts"].iloc[-1]),
      flush=True)

blocks = np.array_split(np.arange(len(df)), FOLDS + 1)
X = df[feats]


def fit(params, Xtr, ytr, Xva, yva, rounds=400):
    ds = lgb.Dataset(Xtr, label=ytr)
    dv = lgb.Dataset(Xva, label=yva, reference=ds)
    return lgb.train(params, ds, num_boost_round=rounds, valid_sets=[dv],
                     callbacks=[lgb.early_stopping(40, verbose=False),
                                lgb.log_evaluation(0)])


def base_params(spw):
    return {"objective": "binary", "metric": "average_precision", "verbosity": -1,
            "seed": SEED, "num_threads": 2, "scale_pos_weight": spw,
            "learning_rate": 0.05, "num_leaves": 7, "min_data_in_leaf": 20,
            "feature_fraction": 0.8, "bagging_fraction": 0.8, "bagging_freq": 1,
            "lambda_l1": 0.0, "lambda_l2": 1.0}


oof = np.full(len(df), np.nan)
folds = []
for k in range(FOLDS):
    tr = np.concatenate(blocks[:k + 1])
    va = blocks[k + 1]
    vstart = df["entry_ts"].iloc[va[0]]
    di = int(np.searchsorted(dates, np.datetime64(vstart.normalize())))
    cut = pd.Timestamp(dates[max(0, di - PURGE_TD)])
    keep = df["exit_ts"].iloc[tr].to_numpy() < np.datetime64(cut)
    purged = tr[keep]
    n_inner = max(20, int(len(purged) * INNER_FRAC))
    fit_idx, inn_idx = purged[:-n_inner], purged[-n_inner:]
    pos_fit = int(y[fit_idx].sum())
    cap = max(1, pos_fit // 10)
    spw = float((len(fit_idx) - pos_fit) / max(pos_fit, 1))

    pre = fit(base_params(spw), X.iloc[fit_idx], y[fit_idx], X.iloc[inn_idx], y[inn_idx], 200)
    gain = pd.Series(pre.feature_importance("gain"), index=feats).sort_values(ascending=False)
    kept = list(gain.index[:cap])

    Xi, yi = X.iloc[fit_idx][kept], y[fit_idx]
    Xn, yn = X.iloc[inn_idx][kept], y[inn_idx]

    def obj(t):
        p = base_params(spw)
        p.update({"learning_rate": t.suggest_float("lr", 0.01, 0.15, log=True),
                  "num_leaves": t.suggest_int("leaves", 3, 15),
                  "min_data_in_leaf": t.suggest_int("minleaf", 10, 60),
                  "feature_fraction": t.suggest_float("ff", 0.5, 1.0),
                  "bagging_fraction": t.suggest_float("bf", 0.5, 1.0),
                  "lambda_l1": t.suggest_float("l1", 1e-3, 5.0, log=True),
                  "lambda_l2": t.suggest_float("l2", 1e-3, 10.0, log=True)})
        m = fit(p, Xi, yi, Xn, yn)
        pr = m.predict(Xn, num_iteration=m.best_iteration)
        return average_precision_score(yn, pr)

    st = optuna.create_study(direction="maximize",
                             sampler=optuna.samplers.TPESampler(seed=SEED))
    st.optimize(obj, n_trials=TRIALS, show_progress_bar=False)
    bp = base_params(spw)
    bp.update({"learning_rate": st.best_params["lr"], "num_leaves": st.best_params["leaves"],
               "min_data_in_leaf": st.best_params["minleaf"],
               "feature_fraction": st.best_params["ff"],
               "bagging_fraction": st.best_params["bf"],
               "lambda_l1": st.best_params["l1"], "lambda_l2": st.best_params["l2"]})
    m = fit(bp, Xi, yi, Xn, yn)
    raw_in = m.predict(Xn, num_iteration=m.best_iteration)
    iso = IsotonicRegression(out_of_bounds="clip").fit(raw_in, yn)
    pv = iso.predict(m.predict(X.iloc[va][kept], num_iteration=m.best_iteration))
    oof[va] = pv

    best, thr = None, None
    for q in np.unique(np.quantile(pv, np.linspace(0.30, 0.995, 60))):
        sel = pv >= q
        if int(sel.sum()) < THR_FLOOR:
            continue
        e = float(R[va][sel].mean())
        if best is None or e > best:
            best, thr = e, float(q)
    auc = roc_auc_score(y[va], pv) if len(np.unique(y[va])) > 1 else float("nan")
    ap = average_precision_score(y[va], pv)
    folds.append({"fold": k, "n_train": int(len(fit_idx)), "n_inner": int(len(inn_idx)),
                  "n_val": int(len(va)), "pos_fit": pos_fit, "cap": cap, "kept": kept,
                  "purged": int(len(tr) - len(purged)), "params": bp,
                  "inner_ap": float(st.best_value), "val_auc": float(auc), "val_ap": float(ap),
                  "threshold": thr, "val_expectancy_R": best,
                  "val_selected": int((pv >= thr).sum()) if thr is not None else 0})
    print("[fold %d] train=%d inner=%d val=%d purged=%d pos_fit=%d cap=%d kept=%d "
          "innerAP=%.4f valAUC=%.4f valAP=%.4f thr=%s sel=%d valE=%s"
          % (k, len(fit_idx), len(inn_idx), len(va), len(tr) - len(purged), pos_fit, cap,
             len(kept), st.best_value, auc, ap,
             ("%.4f" % thr) if thr is not None else "None",
             folds[-1]["val_selected"],
             ("%.4f" % best) if best is not None else "None"), flush=True)
    m.save_model(str(OUT / ("fold%d.txt" % k)))

ths = [f["threshold"] for f in folds if f["threshold"] is not None]
final_thr = float(np.median(ths)) if ths else None
ok = oof[np.isfinite(oof)]
print("\n===== TRAINING SUMMARY (selection only; no holdout touched) =====", flush=True)
print("OOF rows=%d AUC=%.4f AP=%.4f base_rate=%.4f"
      % (len(ok), roc_auc_score(y[np.isfinite(oof)], ok),
         average_precision_score(y[np.isfinite(oof)], ok), float(y.mean())), flush=True)
print("FINAL_THRESHOLD=%s (median of %d fold thresholds)"
      % (("%.6f" % final_thr) if final_thr is not None else "None", len(ths)), flush=True)
for f in folds:
    print("fold%d kept=%s" % (f["fold"], ",".join(f["kept"])), flush=True)

pd.DataFrame({"entry_ts": df["entry_ts"].astype(str), "ticker": df["ticker"],
              "label": y, "oof": oof, "R_0": R}).to_csv(OUT / "oof.csv", index=False)
pd.DataFrame([{"fold": f["fold"], "feature": ft, "cap": f["cap"]}
              for f in folds for ft in f["kept"]]).to_csv(OUT / "importances.csv", index=False)
(OUT / "thresholds.json").write_text(json.dumps(
    {"final_threshold": final_thr, "thr_floor": THR_FLOOR, "folds": folds}, indent=1),
    encoding="utf-8")
print("ARTIFACTS=%s" % OUT, flush=True)
print("TRAIN_STATUS=OK", flush=True)
