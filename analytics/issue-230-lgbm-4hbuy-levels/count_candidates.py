"""Issue #230 Step 5a: candidate counting gate on PRODUCTION code (no mirror).

Arm A = production replica: buy_ts exactly as load_4h_buy_ts returns it.
Arm B = causal signal availability, realised as a CONTEXT TRANSFORMATION ONLY:
        buy_ts_shifted = [t + 4h for t in buy_ts if t is on the 4h grid].
Proof of equivalence: _4h_buy_active picks the last sig <= ts and requires sig >= a4,
where a4 is the current bucket open. For ts in [a4, a4+4h) the last shifted sig <= ts
is a4 iff a BUY existed at a4-4h; a BUY in the current bucket shifts to a4+4h > ts and
is never picked. Hence arm B reads "the PREVIOUS closed 4h bucket had a BUY" - the only
causal reading - with zero changes to StrategyEvaluator.

Speed-up that cannot change the accept set: with use_4h_buy=True any minute that fails
_4h_buy_active returns None regardless of the other gates, so check_entry is called only
on minutes inside the entry window AND with an active signal.

Counts only. No expectancy, no thresholds, no model: nothing here can tune anything.
"""
import argparse
import importlib.util
import json
import time
import warnings
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore", message=".*pandas only supports SQLAlchemy.*")

ROOT = Path(__file__).resolve().parents[2]
LB_PATH = ROOT / "analytics" / "issue-228-levels-labeling-hypotheses" / "src" / "levels_build.py"
CACHE = ROOT / "cache" / "issue-230" / "counts"
WINDOWS = {"selection": ("2024-08-02", "2026-01-01"),
           "holdout": ("2026-01-01", "2026-12-19")}
ARMS = ("A", "B")
H4 = pd.Timedelta(hours=4)
_G = {}


class _Res:
    def __init__(self, df):
        self._df = df

    def to_dataframe(self):
        return self._df


class DBShim:
    """Read-only stand-in for DBManager: only select(...).to_dataframe() is used."""

    def __init__(self, c):
        self.c = c

    def select(self, sql, params=None):
        return _Res(pd.read_sql(sql, self.c, params=params))


def _init():
    if _G:
        return
    spec = importlib.util.spec_from_file_location("lb228", str(LB_PATH))
    lb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lb)
    lb.levels_engine(str(ROOT))
    from app.analytics.strategy_context import build_strategy_context
    from app.analytics.strategy_engine import StrategyEvaluator, _4h_buy_active
    from app.analytics.trading_config import get_strategy
    conn = lb.connect(str(ROOT))
    conn.set_session(readonly=True, autocommit=True)
    _G.update(lb=lb, bsc=build_strategy_context, EV=StrategyEvaluator, act=_4h_buy_active,
              cfg=get_strategy("levels_reversal_4hbuy"), conn=conn)


def _sequential(df, accepts):
    """Production on_bar semantics for the fixed stop/take branch, derived exactly:
    entry at the accept bar close, exit scanned from the NEXT bar, stop first."""
    lows = df["low"].to_numpy(float)
    highs = df["high"].to_numpy(float)
    ts = pd.to_datetime(df["timestamp"]).tolist()
    n = len(df)
    trades, censored, cursor = [], 0, 0
    for a in accepts:
        i = a["i"]
        if i < cursor:
            continue
        sl, sh = lows[i + 1:], highs[i + 1:]
        hs = np.flatnonzero(sl <= a["stop"])
        ht = np.flatnonzero(sh >= a["take"])
        fs = int(hs[0]) if hs.size else None
        ft = int(ht[0]) if ht.size else None
        if fs is None and ft is None:
            censored += 1
            cursor = n
            break
        if fs is not None and (ft is None or fs <= ft):
            j, reason, px = i + 1 + fs, "stop", a["stop"]
        else:
            j, reason, px = i + 1 + ft, "take", a["take"]
        gross = (px / a["entry"] - 1.0) * 100.0
        trades.append({"entry_ts": str(ts[i]), "exit_ts": str(ts[j]), "reason": reason,
                       "bars_held": j - i, "net_return_pct": round(gross - 0.06, 5)})
        cursor = j + 1
    return trades, censored


def _unit(ticker, arm, window):
    _init()
    key = "%s_%s_%s" % (ticker, arm, window)
    cf = CACHE / (key + ".json")
    if cf.exists():
        d = json.loads(cf.read_text(encoding="utf-8"))
        d["cached"] = True
        return d
    t0 = time.time()
    conn, lb = _G["conn"], _G["lb"]
    d_from, d_to = WINDOWS[window]
    q = ("SELECT timestamp, open, high, low, close FROM trading.candles_1min_raw "
         "WHERE ticker=%s AND timestamp >= %s AND timestamp < %s ORDER BY timestamp")
    df = pd.read_sql(q, conn, params=(ticker, d_from, d_to))
    out = {"ticker": ticker, "arm": arm, "window": window, "status": "ok", "cached": False}
    if df.empty:
        out.update(status="error", error="empty minute window")
    else:
        for c in ("open", "high", "low", "close"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
        ctx = _G["bsc"](DBShim(conn), ticker, _G["cfg"], df_1m=df)
        if ctx.get("status") != "ok":
            out.update(status="error", error=str(ctx.get("error"))[:200])
        else:
            times, _closes = ctx["confirm_series"][0]
            per = times[1] - times[0]
            if per != pd.Timedelta(minutes=10):
                out.update(status="error", error="WINDOW_RULE confirm period=%s" % per)
            else:
                ts_htf = ctx["ts_htf"]
                grid = set(ts_htf)
                buy_raw = ctx["buy_ts"]
                offgrid = sum(1 for t in buy_raw if t not in grid)
                buy_used = list(buy_raw) if arm == "A" else [t + H4 for t in buy_raw if t in grid]
                ev = _G["EV"](ctx["config"])
                ev.load_context(levels=ctx["levels"], ts_4h=ts_htf, atr_by_ts=ctx["atr_by_ts"],
                                buy_ts=buy_used, confirm_series=ctx["confirm_series"],
                                signal_filter_series=ctx.get("signal_filter_series"),
                                htf_bars=ctx.get("htf_bars"))
                ts_all = pd.to_datetime(df["timestamp"]).tolist()
                hours = pd.DatetimeIndex(df["timestamp"]).hour.to_numpy()
                act = _G["act"]
                mask = [i for i, t in enumerate(ts_all)
                        if ev.entry_start <= hours[i] < ev.entry_end and act(buy_used, ts_htf, t)]
                accepts = []
                for i in mask:
                    d = ev.check_entry(df.iloc[i])
                    if d is not None:
                        accepts.append({"i": int(i), "ts": str(ts_all[i]),
                                        "entry": float(d["entry_price"]),
                                        "stop": float(d["stop"]), "take": float(d["take"])})
                trades, censored = _sequential(df, accepts)
                out.update(minutes=len(df), evaluated=len(mask), accepts_n=len(accepts),
                           trades_n=len(trades), censored_n=censored, offgrid_n=offgrid,
                           levels_rows=int(len(ctx["levels"])), buy_ts_n=len(buy_raw),
                           accepts=accepts, trades=trades)
    out["elapsed"] = round(time.time() - t0, 2)
    cf.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def _safe(u):
    try:
        return _unit(*u)
    except Exception as e:
        return {"ticker": u[0], "arm": u[1], "window": u[2], "status": "error",
                "error": "%s %s" % (type(e).__name__, str(e)[:200]), "cached": False}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    CACHE.mkdir(parents=True, exist_ok=True)
    _init()
    uni = _G["lb"].resolve_research_universe(_G["conn"])
    units = [(t, a, w) for t in uni for a in ARMS for w in WINDOWS]
    if args.limit:
        units = units[:args.limit]
    n = len(units)
    print("START units=%d workers=%d universe=%d cache=%s" % (n, args.workers, len(uni), CACHE), flush=True)
    t0, done, bad = time.time(), 0, 0
    with ProcessPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(_safe, u): u for u in units}
        for f in as_completed(futs):
            r = f.result()
            done += 1
            if r.get("status") != "ok":
                bad += 1
                print("[count] [%d/%d] %s %s %s ERROR %s"
                      % (done, n, r["ticker"], r["arm"], r["window"], r.get("error")), flush=True)
            else:
                el = time.time() - t0
                eta = (n - done) * el / max(done, 1) / 60.0
                print("[count] [%d/%d] %s %s %s min=%d eval=%d accepts=%d trades=%d cens=%d "
                      "offgrid=%d %.1fs%s ETA=%.1fmin"
                      % (done, n, r["ticker"], r["arm"], r["window"], r["minutes"], r["evaluated"],
                         r["accepts_n"], r["trades_n"], r["censored_n"], r["offgrid_n"],
                         r["elapsed"], " CACHED" if r.get("cached") else "", eta), flush=True)
    rows = []
    for p in sorted(CACHE.glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        if d.get("status") == "ok":
            rows.append(d)
    print("\n===== AGGREGATE (counts only) =====", flush=True)
    for arm in ARMS:
        for w in WINDOWS:
            sel = [r for r in rows if r["arm"] == arm and r["window"] == w]
            if not sel:
                continue
            acc = [r["accepts_n"] for r in sel]
            tr = [r["trades_n"] for r in sel]
            print("arm=%s window=%s tickers=%d accepts_total=%d accepts_median=%.1f "
                  "trades_total=%d trades_median=%.1f censored=%d"
                  % (arm, w, len(sel), sum(acc), float(np.median(acc)), sum(tr),
                     float(np.median(tr)), sum(r["censored_n"] for r in sel)), flush=True)
    print("\n===== PRE-REGISTERED GATES =====", flush=True)
    for arm in ARMS:
        sel = [r for r in rows if r["arm"] == arm and r["window"] == "selection"]
        ho = [r for r in rows if r["arm"] == arm and r["window"] == "holdout"]
        if sel:
            tot = sum(r["accepts_n"] for r in sel)
            med = float(np.median([r["accepts_n"] for r in sel]))
            ok = tot >= 2000 and med >= 50
            print("COUNT_GATE arm=%s selection_total=%d median_per_ticker=%.1f "
                  "rule=(total>=2000 and median>=50) -> %s"
                  % (arm, tot, med, "PASS" if ok else "FAIL"), flush=True)
        if ho:
            tt = sum(r["trades_n"] for r in ho)
            below = sum(1 for r in ho if r["trades_n"] < 10)
            print("HOLDOUT_FLOOR arm=%s trades_total=%d (floor 300) tickers_below_10=%d/%d "
                  "(derived series, to be verified at the parity gate)"
                  % (arm, tt, below, len(ho)), flush=True)
    print("\nDONE units=%d bad=%d elapsed=%.1fmin" % (n, bad, (time.time() - t0) / 60.0), flush=True)
    print("RUN_STATUS=" + ("OK" if bad == 0 else "DEGRADED"), flush=True)


if __name__ == "__main__":
    main()
