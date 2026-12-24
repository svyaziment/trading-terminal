"""Issue #225 Step 17: aggregate per-unit setup summaries into the raw efficiency matrix.

Reads cache/issue-225/setups/*.json written by the generation runner. Each file is one unit
(ticker, timeframe, lookback, min_touches, model, buffer). Two payload shapes are supported:
  * current: {"unit", "summary", "setups", "reject_stats"}
  * legacy:  {"unit", "summary", "setups", "rejects"}  (full reject list)
so a mixed cache after a relaunch still aggregates (defect #29 lesson).

Pooling across tickers is SETUP-WEIGHTED, not a mean of means:
  winrate = total_wins / total_setups
  gross_R = sum(gross_R_i * n_i) / sum(n_i)   (equivalently the mean per-setup R return)
  cost_R  = sum(cost_R_i  * n_i) / sum(n_i)
  net_R   = gross_R - cost_R
The reject depth percentile is reported as the MEDIAN OF PER-TICKER MEDIANS (an approximation of
the pooled median, labelled as such) because individual reject records are no longer stored.
"""
from __future__ import annotations

import os, json, glob
import numpy as np
import pandas as pd

PRIMARY_BUFFER = 0.20
EXPECTED_TICKERS = 28
CELL_KEYS = ["tf", "lookback", "min_touches", "model", "buffer"]


def _reject_stats(payload):
    if "reject_stats" in payload:
        return payload.get("reject_stats") or {"n": 0}
    rj = payload.get("rejects") or []
    n = len(rj)
    if n == 0:
        return {"n": 0}
    d = [r["depth_atr"] for r in rj if r.get("depth_atr") is not None]
    if not d:
        return {"n": n}
    a = np.asarray(d, dtype=float)
    return {"n": n, "depth_p10": float(np.percentile(a, 10)),
            "depth_p50": float(np.percentile(a, 50)),
            "depth_p90": float(np.percentile(a, 90)),
            "depth_max": float(a.max()),
            "frac_below_1atr": float((a < 1.0).mean())}


def load_units(cache_dir):
    rows = []
    for p in sorted(glob.glob(os.path.join(cache_dir, "*.json"))):
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            continue                      # a file being replaced atomically; skip safely
        u = d.get("unit")
        if not u or len(u) != 6:
            continue
        tk, tf, lb, mt, model, buf = u
        s = d.get("summary") or {}
        rs = _reject_stats(d)
        status = d.get("status") or ("ok" if s else "unknown")
        rows.append({
            "ticker": tk, "tf": tf, "lookback": int(lb), "min_touches": int(mt),
            "model": model, "buffer": float(buf), "status": status,
            "n_setups": int(s.get("n", 0) or 0), "wins": int(s.get("wins", 0) or 0),
            "gross_R": s.get("gross_R"), "cost_R": s.get("cost_R"), "net_R": s.get("net_R"),
            "timeout_share": s.get("timeout_share"),
            "reject_n": int(rs.get("n", 0) or 0),
            "reject_depth_p50": rs.get("depth_p50"),
            "reject_frac_below_1atr": rs.get("frac_below_1atr"),
        })
    return pd.DataFrame(rows)


def _wavg(values, weights):
    v = np.asarray(values, dtype=float)
    w = np.asarray(weights, dtype=float)
    m = np.isfinite(v) & np.isfinite(w) & (w > 0)
    return float((v[m] * w[m]).sum() / w[m].sum()) if m.any() else float("nan")


def aggregate_cells(units):
    ok = units[units["status"] == "ok"]
    out = []
    for keys, g in ok.groupby(CELL_KEYS, sort=True):
        n = int(g["n_setups"].sum())
        wins = int(g["wins"].sum())
        gross = _wavg(g["gross_R"], g["n_setups"])
        cost = _wavg(g["cost_R"], g["n_setups"])
        rec = dict(zip(CELL_KEYS, keys))
        rec.update({
            "tickers_present": int(g["ticker"].nunique()),
            "units_ok": int(len(g)),
            "n_setups": n, "wins": wins,
            "winrate": (wins / n) if n else float("nan"),
            "gross_R": gross, "cost_R": cost, "net_R": gross - cost,
            "timeout_share": _wavg(g["timeout_share"], g["n_setups"]),
            "reject_n": int(g["reject_n"].sum()),
            "reject_depth_p50_median": float(g["reject_depth_p50"].median())
                if g["reject_depth_p50"].notna().any() else float("nan"),
            "reject_frac_below_1atr_median": float(g["reject_frac_below_1atr"].median())
                if g["reject_frac_below_1atr"].notna().any() else float("nan"),
            "is_headline": bool(abs(float(keys[-1]) - PRIMARY_BUFFER) < 1e-9),
            "complete": bool(int(g["ticker"].nunique()) >= EXPECTED_TICKERS),
            "passes_n30": bool(n >= 30),
        })
        out.append(rec)
    return pd.DataFrame(out)


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", default="cache/issue-225/setups")
    ap.add_argument("--out", required=True)
    ap.add_argument("--expected-units", type=int, default=1848)
    a = ap.parse_args()

    units = load_units(a.cache)
    if units.empty:
        print("NO_UNITS_FOUND cache=%s" % a.cache)
        return 1
    print("UNITS_LOADED=%d of expected=%d" % (len(units), a.expected_units))
    print("STATUS_COUNTS %s" % units["status"].value_counts().to_dict())
    print("TICKERS_PRESENT=%d" % units["ticker"].nunique())
    print("PAYLOAD_SHAPES ok=%d too_short=%d other=%d"
          % (int((units["status"] == "ok").sum()),
             int((units["status"] == "too_short").sum()),
             int((~units["status"].isin(["ok", "too_short"])).sum())))

    cells = aggregate_cells(units)
    cells = cells.sort_values(["is_headline", "net_R"], ascending=[False, False])
    cells.to_csv(a.out, index=False)
    print("CELLS_AGGREGATED=%d (headline=%d sensitivity=%d)"
          % (len(cells), int(cells["is_headline"].sum()), int((~cells["is_headline"]).sum())))
    print("CELLS_COMPLETE=%d (tickers_present>=%d)"
          % (int(cells["complete"].sum()), EXPECTED_TICKERS))

    print("\n=== PREVIEW - PARTIAL CACHE, NOT A RESULT ===")
    head = cells[cells["is_headline"]].head(12)
    for _, r in head.iterrows():
        print("  %-9s lb=%-4d mt=%-2d %-5s n=%-7d wr=%5.1f%% gross=%+.3f cost=%.3f net=%+.3f "
              "t/o=%4.1f%% tickers=%2d %s"
              % (r["tf"], r["lookback"], r["min_touches"], r["model"], r["n_setups"],
                 100 * r["winrate"] if np.isfinite(r["winrate"]) else float("nan"),
                 r["gross_R"], r["cost_R"], r["net_R"],
                 100 * r["timeout_share"] if np.isfinite(r["timeout_share"]) else float("nan"),
                 r["tickers_present"], "COMPLETE" if r["complete"] else "PARTIAL"))
    print("PREVIEW_WRITTEN %s" % a.out)
    print("BUILD_MATRIX_PREP_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
