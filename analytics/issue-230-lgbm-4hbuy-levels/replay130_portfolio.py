"""Issue #230: replay the #130 portfolio slots on arms A and C candidates.

Reads:
  cache/issue-230/recalc130/A.json, C.json  (#129-compatible candidate shapes)
  analytics/issue-129-sr-support-universe/inputs.json  (volume_order, lab_universe)
  analytics/issue-130-sr-support-portfolio/summary.json  (published #130 baseline)

Writes (cache, gitignored):
  cache/issue-230/recalc130/replay_A.json / replay_C.json / replay_summary.json

Uses the PRODUCTION app.analytics.portfolio_simulator unchanged. Slot rules identical
to #130: 50k / 10k / max 5, static volume-rank competition. Candidate order replicates
#130's load_published_c (grouped by volume_order, per-ticker chronological). The closed
#130 package is NOT edited.
"""
import json
import os
import sys
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
BACKEND_ROOT = REPO_ROOT / "backend"
CACHE = REPO_ROOT / "cache" / "issue-230" / "recalc130"
ISSUE129 = REPO_ROOT / "analytics" / "issue-129-sr-support-universe"
ISSUE130 = REPO_ROOT / "analytics" / "issue-130-sr-support-portfolio"

EXPECTED_SHA_C = "3b7864c4de2cb2c7d271be8c21c7d99c29bfd8a7dd05980b3c5497b6b2aedb1b"
INITIAL_CAPITAL = 50_000.0
SLOT_SIZE = 10_000.0
MAX_POSITIONS = 5
ALRS_VETO_TS = pd.Timestamp("2026-08-20 11:50:24")
ALRS_VETO_PRICE = 19.80


def _init_env():
    if str(BACKEND_ROOT) not in sys.path:
        sys.path.insert(0, str(BACKEND_ROOT))
    env_path = REPO_ROOT / ".env"
    if env_path.exists():
        for enc in ("utf-8", "utf-8-sig", "cp1251"):
            try:
                text = env_path.read_bytes().decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            text = ""
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    if os.environ.get("POSTGRES_HOST") == "host.docker.internal":
        os.environ["POSTGRES_HOST"] = "localhost"


def _num(v):
    try:
        if v is None:
            return None
        f = float(v)
        return f if f == f else None
    except Exception:
        return None


def _pick(metrics, keys):
    for k in keys:
        if k in metrics and metrics[k] is not None:
            return metrics[k]
    return None


def load_candidates(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    sha = data.get("config_sha256")
    if sha != EXPECTED_SHA_C:
        raise RuntimeError("config SHA mismatch in %s: %s" % (path, sha))
    cands = []
    for _tk, row in (data.get("by_ticker") or {}).items():
        if row.get("status") != "ok":
            raise RuntimeError("ticker %s not ok: %s" % (_tk, row.get("status")))
        for t in row.get("trades") or []:
            cands.append(dict(t))
    return cands, data


def alrs_hits(cands):
    minute = ALRS_VETO_TS.floor("min")
    hits = []
    for t in cands:
        if t.get("ticker") != "ALRS":
            continue
        ts = pd.Timestamp(t["entry_ts"])
        price = float(t.get("entry_price") or 0.0)
        if (ts == ALRS_VETO_TS or ts.floor("min") == minute) and abs(price - ALRS_VETO_PRICE) <= 0.015:
            hits.append(t)
    return hits


def main():
    _init_env()
    from app.analytics.portfolio_simulator import _portfolio_metrics, _replay_portfolio_trades

    inputs = json.loads((ISSUE129 / "inputs.json").read_text(encoding="utf-8"))
    universe = list(inputs.get("lab_universe") or [])
    volume_order_raw = list(inputs.get("volume_order") or [])
    allowed = set(universe)
    ordered = [t for t in volume_order_raw if t in allowed]
    for t in universe:
        if t not in ordered:
            ordered.append(t)
    print("UNIVERSE=%d VOLUME_ORDER=%d first=%s" % (len(universe), len(ordered), ordered[:6]), flush=True)

    pub = json.loads((ISSUE130 / "summary.json").read_text(encoding="utf-8"))
    pubm = (pub.get("metrics") or [{}])[0]
    print("\nPUBLISHED_130 metrics=%s" % json.dumps(pubm, default=str), flush=True)

    volume_rank = {t: i for i, t in enumerate(ordered)}
    results = {"volume_order": ordered, "published_130": pubm}

    for arm in ("A", "C"):
        cands, data = load_candidates(CACHE / (arm + ".json"))
        ah = alrs_hits(cands)
        trades, equity_curve, game_over, go_ts, skipped = _replay_portfolio_trades(
            cands, volume_rank,
            initial_capital=INITIAL_CAPITAL, slot_size=SLOT_SIZE, max_positions=MAX_POSITIONS)
        metrics = _portfolio_metrics(trades, equity_curve, INITIAL_CAPITAL)
        if isinstance(metrics.get("profit_factor"), float) and metrics["profit_factor"] != metrics["profit_factor"]:
            metrics["profit_factor"] = None
        results["arm_%s" % arm] = {
            "candidates": len(cands),
            "alrs_veto_hits": len(ah),
            "skipped_entries_no_slot": skipped,
            "game_over": game_over,
            "game_over_ts": go_ts,
            "metrics": metrics,
        }
        (CACHE / ("replay_%s.json" % arm)).write_text(
            json.dumps({"arm": arm, "candidates": len(cands), "trades": trades,
                        "equity_curve": equity_curve, "metrics": metrics,
                        "skipped_entries_no_slot": skipped, "game_over": game_over},
                       ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print("\n[arm %s] candidates=%d alrs_hits=%d skipped=%d game_over=%s"
              % (arm, len(cands), len(ah), skipped, game_over), flush=True)
        print("[arm %s] metrics=%s" % (arm, json.dumps(metrics, default=str)), flush=True)

    (CACHE / "replay_summary.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    def row(name, m, n_cand=None):
        eq = _num(_pick(m, ("final_equity_rub", "final_equity", "equity_rub", "equity")))
        nt = _pick(m, ("n_trades", "trades", "n"))
        pf = _num(_pick(m, ("profit_factor", "pf")))
        wr = _num(_pick(m, ("win_rate_pct", "win_rate", "wr_pct")))
        dd = _num(_pick(m, ("max_drawdown_pct", "max_dd_pct", "maxdd_pct")))
        print("%-22s cand=%s n=%s equity=%s pf=%s wr=%s maxdd=%s"
              % (name, n_cand, nt, eq, pf, wr, dd), flush=True)
        return eq, nt, pf, wr, dd

    print("\n===== COMPARISON (published vs arm A vs arm C) =====", flush=True)
    _ = row("published #130", pubm, pubm.get("candidate_trades"))
    eqA, nA, pfA, wrA, ddA = row("arm A (prod replica)", results["arm_A"]["metrics"],
                                 results["arm_A"]["candidates"])
    eqC, nC, pfC, wrC, ddC = row("arm C (causal)", results["arm_C"]["metrics"],
                                 results["arm_C"]["candidates"])

    print("\nDELTA arm C vs arm A (the leak effect on the portfolio):", flush=True)
    if eqA is not None and eqC is not None:
        print("  equity: %.2f -> %.2f (%+.2f RUB, %+.1f%%)"
              % (eqA, eqC, eqC - eqA, 100.0 * (eqC - eqA) / max(eqA, 1.0)), flush=True)
    print("  trades: %s -> %s" % (nA, nC), flush=True)
    print("  win_rate: %s -> %s | profit_factor: %s -> %s" % (wrA, wrC, pfA, pfC), flush=True)
    print("REPLAY130_STATUS=OK", flush=True)


if __name__ == "__main__":
    main()
