"""Issue #230: recalculate #130 isolated-C candidates on arms A and C.

Reads:
  analytics/issue-129-sr-support-universe/inputs.json  (config C, universe, volume_order)
  analytics/issue-129-sr-support-universe/results.json (published candidates, for A comparison)
  PostgreSQL via lb228.connect (readonly)

Writes:
  cache/issue-230/recalc130/{arm}/{TICKER}.json (resumable, per-unit)
  cache/issue-230/recalc130/{arm}.json           (merged final, #129-compatible shape)
  cache/issue-230/recalc130/comparison.json      (arm A vs published overlap)

Contract:
  - Arm A uses production build_strategy_context as-is (all leaks preserved).
    Purpose: overlap with published #129 is the parity self-check.
  - Arm C reconstructs indicators+signals from candles, shifts buy_ts by +4h,
    applies window bound ts < a4 + 4h (kills latch), L1/L4 level causality,
    last-closed-bar ATR (SMA formula, matching production geometry).
  - StrategyEvaluator is used UNMODIFIED; for arm C the on_bar loop skips the
    entry call in latch minutes (position exit is still processed).
  - Output format matches #129 per-ticker trades exactly (same keys, same types).
"""
from __future__ import annotations

import argparse
import bisect
import hashlib
import importlib.util
import json
import os
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import pandas as pd


# ---------------------------------------------------------------------------
# Paths and constants
# ---------------------------------------------------------------------------

HERE = Path(__file__).resolve().parent
PKG = HERE
REPO_ROOT = HERE.parents[1]
BACKEND_ROOT = REPO_ROOT / "backend"
SRC228 = REPO_ROOT / "analytics" / "issue-228-levels-labeling-hypotheses" / "src"
ISSUE129 = REPO_ROOT / "analytics" / "issue-129-sr-support-universe"
CACHE = REPO_ROOT / "cache" / "issue-230" / "recalc130"

EXPECTED_SHA_C = "3b7864c4de2cb2c7d271be8c21c7d99c29bfd8a7dd05980b3c5497b6b2aedb1b"
DATE_FROM = "2024-08-01"
DATE_TO = "2026-08-21"
H4 = pd.Timedelta(hours=4)
ONE_MIN = pd.Timedelta(minutes=1)


# ---------------------------------------------------------------------------
# Module loaders (each worker must import fresh under Windows spawn)
# ---------------------------------------------------------------------------

def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


def _init_runtime():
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
    os.environ.setdefault("PSTGRS_PWD", os.environ.get("POSTGRES_PASSWORD", ""))


def _load_all():
    _init_runtime()
    lb = _load_module("i230_lb", SRC228 / "levels_build.py")
    lb.levels_engine(str(REPO_ROOT))
    from app.analytics.strategy_context import build_strategy_context
    from app.analytics.strategy_engine import StrategyEvaluator
    from app.analytics.pattern_registry import normalize_patterns
    from app.analytics.levels_backtest import (
        compute_atr, aggregate_1min_to, build_confirm_series,
    )
    from app.analytics.indicators_manager import IndicatorsManager
    from app.analytics.signal_engine import SignalEngine
    from app.analytics import patterns as P
    return {
        "lb": lb,
        "build_strategy_context": build_strategy_context,
        "StrategyEvaluator": StrategyEvaluator,
        "normalize_patterns": normalize_patterns,
        "compute_atr": compute_atr,
        "aggregate_1min_to": aggregate_1min_to,
        "build_confirm_series": build_confirm_series,
        "IndicatorsManager": IndicatorsManager,
        "SignalEngine": SignalEngine,
        "patterns": P,
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _Res:
    def __init__(self, df):
        self._df = df

    def to_dataframe(self):
        return self._df


class DBShim:
    """Read-only stand-in for DBManager: only select(...).to_dataframe() is used."""

    def __init__(self, conn):
        self.c = conn

    def select(self, sql, params=None):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return _Res(pd.read_sql(sql, self.c, params=params))


def _read_sql(sql, conn, params):
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return pd.read_sql(sql, conn, params=params)


def _cast_ohlc(df):
    for c in ("open", "high", "low", "close"):
        df[c] = pd.to_numeric(df[c], errors="coerce").astype(float)
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    return df


def load_minutes_full(conn, ticker):
    """Minutes clipped to the frozen calendar (same bounds as #228/#230)."""
    sql = ("SELECT timestamp, open, high, low, close, volume "
           "FROM trading.candles_1min_raw "
           "WHERE ticker=%s AND timestamp >= %s AND timestamp < %s "
           "ORDER BY timestamp")
    df = _read_sql(sql, conn, (ticker, DATE_FROM, DATE_TO))
    df = _cast_ohlc(df)
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0)
    return df


def load_htf(conn, ticker, tf="4h"):
    sql = ("SELECT timestamp, open, high, low, close, volume "
           "FROM trading.candles_aggregated "
           "WHERE ticker=%s AND timeframe=%s ORDER BY timestamp")
    df = _read_sql(sql, conn, (ticker, tf))
    df = _cast_ohlc(df)
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0)
    return df


def make_engine(patterns_mod):
    from app.analytics.signal_engine import SignalEngine
    from app.analytics.patterns import (
        Trend_SMA_Alignment, MR_RSI_Reversal, BO_BB_Squeeze, VOL_Spike,
        VOL_Low_Pullback, PA_Hammer, PA_HangingMan, PA_Engulfing,
        PA_ThreeWhiteSoldiers, PA_ThreeBlackCrows,
    )
    return SignalEngine(patterns=[
        Trend_SMA_Alignment(), MR_RSI_Reversal(), BO_BB_Squeeze(), VOL_Spike(),
        VOL_Low_Pullback(), PA_Hammer(), PA_HangingMan(), PA_Engulfing(),
        PA_ThreeWhiteSoldiers(), PA_ThreeBlackCrows(),
    ])


def reconstruct(htf, ticker, figi, IM, engine):
    """Recompute indicators + signals from candles, full history."""
    im = IM.__new__(IM)
    ind = im.calculate_all_indicators_for_timeframe(htf, "4h")
    ind["ticker"] = ticker
    ind["figi"] = figi
    res = engine.process_dataframe(df=ind, timeframe="4h", lookback_window=len(ind))
    rows = []
    for r in res:
        trig = r.get("triggered_patterns") or []
        buys = [p for p in trig if str(p.get("direction", "")).upper() == "BUY"]
        if not buys:
            continue
        c = r["candle"]
        rows.append(pd.Timestamp(c["timestamp"]))
    return ind, rows


# ---------------------------------------------------------------------------
# Arm A context: production as-is (leaks included)
# ---------------------------------------------------------------------------

def build_context_A(ctxmods, conn, ticker, cfg_norm, minutes):
    ctx = ctxmods["build_strategy_context"](
        DBShim(conn), ticker, cfg_norm, df_1m=minutes
    )
    if ctx.get("status") != "ok":
        raise RuntimeError("arm A context failed: %s" % ctx.get("error"))
    return ctx


# ---------------------------------------------------------------------------
# Arm C context: fully causal
# ---------------------------------------------------------------------------

def build_context_C(ctxmods, conn, ticker, cfg_norm, minutes):
    lb = ctxmods["lb"]
    htf = load_htf(conn, ticker, "4h")
    # Production geometry ATR = SMA(14) of TR. Mirror that exactly.
    htf["atr"] = ctxmods["compute_atr"](htf, 14)

    # 1. Levels (raw engine output)
    p = cfg_norm["patterns"]["levels_sr_support"]
    method = "swing+impulse"
    raw_levels = lb.build_levels_raw(
        lb.levels_engine(str(REPO_ROOT)), htf, method,
        swing_window=int(p.get("swing_window", 10)),
    )

    # 2. Causality L1 + L4 (drop levels whose defining bar has no ATR)
    close_map, cmrep = lb.bar_close_map(htf, minutes)
    levels, lrep = lb.apply_causality(raw_levels, htf, close_map, method,
                                      swing_window=int(p.get("swing_window", 10)))

    # 3. Last-closed ATR axis (for per-minute lookup)
    close_axis, atr_vals, _ = lb.last_closed_axis(htf, close_map)

    # 4. atr_by_ts for each a4 in ts_4h: ATR of the last CLOSED 4h bar at a4.
    #    (production uses the forming bar's ATR - defect #30; arm C uses closed.)
    ts_htf = htf["timestamp"].tolist()
    ts_htf_np = np.array([np.datetime64(t) for t in ts_htf])
    a4_atrs = lb.last_closed_at(ts_htf_np, close_axis, atr_vals)
    atr_by_ts = {}
    for a4, atrv in zip(ts_htf, a4_atrs):
        atr_by_ts[a4] = float(atrv) if np.isfinite(atrv) else 0.0

    # 5. Reconstruct signals from candles
    cur = conn.cursor()
    cur.execute("SELECT figi FROM trading.indicators "
                "WHERE ticker=%s AND timeframe='4h' LIMIT 1", (ticker,))
    rr = cur.fetchone()
    cur.close()
    figi = rr[0] if rr else ""
    engine = make_engine(ctxmods["patterns"])
    _ind, buy_ts_raw = reconstruct(htf, ticker, figi, ctxmods["IndicatorsManager"], engine)

    # 6. Shift buy_ts by +4h so the engine's _4h_buy_active reads the signal
    #    only AFTER its bucket has closed. Plus window bound at run time.
    grid = set(pd.DatetimeIndex(ts_htf))
    buy_ts_on_grid = [t for t in buy_ts_raw if pd.Timestamp(t) in grid]
    buy_ts_shifted = sorted(pd.Timestamp(t) + H4 for t in buy_ts_on_grid)

    # 7. Confirm series (production-compatible)
    confirm_series = []
    for w in (cfg_norm.get("confirm_windows") or [10]):
        cs = ctxmods["build_confirm_series"](ctxmods["aggregate_1min_to"](minutes, w))
        confirm_series.append(([c[0] for c in cs], [c[1] for c in cs]))

    return {
        "status": "ok",
        "levels": levels,
        "ts_htf": ts_htf,
        "atr_by_ts": atr_by_ts,
        "buy_ts": buy_ts_shifted,
        "confirm_series": confirm_series,
        "htf_bars": htf,
        "config": cfg_norm,
        "delta": H4,
        "report": {
            "levels_in": int(lrep["in"]),
            "levels_out": int(lrep["out"]),
            "dropped_no_atr": int(lrep["dropped_no_atr"]),
            "close_fallback": int(cmrep["fallback"]),
            "recon_signals": len(buy_ts_raw),
        },
    }


# ---------------------------------------------------------------------------
# Evaluator loops
# ---------------------------------------------------------------------------

def _run_loop(ctxmods, ctx, minutes, arm):
    StrategyEvaluator = ctxmods["StrategyEvaluator"]
    ev = StrategyEvaluator(ctx["config"])
    ev.load_context(
        levels=ctx["levels"],
        ts_4h=ctx["ts_htf"],
        atr_by_ts=ctx["atr_by_ts"],
        buy_ts=ctx["buy_ts"],
        confirm_series=ctx["confirm_series"],
        htf_bars=ctx.get("htf_bars"),
    )
    trades = []
    ts_htf = ctx["ts_htf"]
    delta = ctx.get("delta")
    n = len(minutes)
    for i in range(n):
        row = minutes.iloc[i]
        ts = pd.Timestamp(row["timestamp"])
        # Exit is always processed (stop/take don't depend on the 4h filter).
        if ev.position is not None:
            result = ev.on_bar(row, idx=i)
            if result["action"] == "exit":
                trades.append(result["trade"])
            continue
        # Entry path
        if arm == "C" and delta is not None:
            j = bisect.bisect_right(ts_htf, ts) - 1
            if j < 0:
                continue
            a4 = ts_htf[j]
            if ts >= a4 + delta:
                # Window bound: do NOT call check_entry here (would latch in production).
                continue
        result = ev.on_bar(row, idx=i)
        if result["action"] == "enter":
            # Position opened; next iterations will handle exit via the branch above.
            continue
    return trades


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

def _worker(payload):
    ticker, arm, cfg_raw = payload
    ctxmods = _load_all()
    cfg_norm = ctxmods["normalize_patterns"](cfg_raw)
    # Per-unit cache (resumable)
    unit_cache = CACHE / arm / (ticker + ".json")
    if unit_cache.exists():
        try:
            cached = json.loads(unit_cache.read_text(encoding="utf-8"))
            if cached.get("status") == "ok":
                cached["cached"] = True
                return cached
        except Exception:
            pass

    conn = ctxmods["lb"].connect(str(REPO_ROOT))
    conn.set_session(readonly=True, autocommit=True)
    out = {"ticker": ticker, "arm": arm, "status": "ok", "cached": False}
    t0 = time.time()
    try:
        minutes = load_minutes_full(conn, ticker)
        if minutes.empty:
            raise RuntimeError("no minutes for %s" % ticker)
        if arm == "A":
            ctx = build_context_A(ctxmods, conn, ticker, cfg_norm, minutes)
        else:
            ctx = build_context_C(ctxmods, conn, ticker, cfg_norm, minutes)
            out["report"] = ctx.get("report", {})
        trades = _run_loop(ctxmods, ctx, minutes, arm)
        # Emit in #129 shape
        compact = []
        for t in trades:
            compact.append({
                "ticker": ticker,
                "entry_ts": str(t.get("entry_ts")),
                "exit_ts": str(t.get("exit_ts")),
                "entry_price": t.get("entry_price"),
                "exit_price": t.get("exit_price"),
                "exit_reason": t.get("exit_reason"),
                "net_return_pct": t.get("net_return_pct"),
                "bars_held": t.get("bars_held"),
                "source": t.get("source", "levels_sr_support"),
            })
        out["trades"] = compact
        out["n"] = len(compact)
        out["minutes"] = int(len(minutes))
    except Exception as e:
        out.update(status="error", error="%s %s" % (type(e).__name__, str(e)[:300]),
                   trace=traceback.format_exc()[-1500:], trades=[], n=0)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    out["elapsed"] = round(time.time() - t0, 1)
    unit_cache.parent.mkdir(parents=True, exist_ok=True)
    unit_cache.write_text(json.dumps(out, ensure_ascii=False, default=str),
                          encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

def load_published():
    inputs = json.loads((ISSUE129 / "inputs.json").read_text(encoding="utf-8"))
    results = json.loads((ISSUE129 / "results.json").read_text(encoding="utf-8"))
    cfg_raw = (inputs.get("configs") or {}).get("C", {}).get("config")
    sha = (inputs.get("configs") or {}).get("C", {}).get("config_sha256")
    if sha != EXPECTED_SHA_C:
        raise RuntimeError("published config SHA %s != expected %s" % (sha, EXPECTED_SHA_C))
    # Recompute to be paranoid
    canonical = json.dumps(cfg_raw, ensure_ascii=False, sort_keys=True, default=str)
    if hashlib.sha256(canonical.encode("utf-8")).hexdigest() != EXPECTED_SHA_C:
        raise RuntimeError("recomputed config SHA != expected")
    universe = list(inputs.get("lab_universe") or [])
    volume_order = list(inputs.get("volume_order") or universe)
    by_ticker = ((results.get("runs") or {}).get("C") or {}).get("by_ticker") or {}
    published = {}
    failed = []
    for tk in universe:
        row = by_ticker.get(tk) or {}
        if row.get("status") != "success":
            failed.append(tk)
            continue
        published[tk] = list(row.get("trades") or [])
    return {
        "cfg_raw": cfg_raw,
        "universe": universe,
        "volume_order": volume_order,
        "published": published,
        "failed": failed,
        "expected_n": sum(len(v) for v in published.values()),
    }


def overlap_score(new_trades, pub_trades):
    """(intersection, new_only, pub_only) keyed by (entry_ts, entry_price)."""
    def key(t):
        return (str(t.get("entry_ts")), float(t.get("entry_price") or 0))
    a = {key(t): t for t in new_trades}
    b = {key(t): t for t in pub_trades}
    inter = set(a) & set(b)
    return len(inter), len(set(a) - set(b)), len(set(b) - set(a))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--arms", nargs="+", default=("A", "C"))
    args = ap.parse_args()

    CACHE.mkdir(parents=True, exist_ok=True)
    for arm in args.arms:
        (CACHE / arm).mkdir(parents=True, exist_ok=True)

    snap = load_published()
    print("PUBLISHED universe=%d expected_n=%d failed=%s"
          % (len(snap["universe"]), snap["expected_n"], snap["failed"] or "[]"),
          flush=True)

    for arm in args.arms:
        units = [(tk, arm, snap["cfg_raw"]) for tk in snap["universe"]]
        n = len(units)
        print("\n===== ARM %s: START units=%d workers=%d ====="
              % (arm, n, args.workers), flush=True)
        t0 = time.time()
        done = 0
        merged = {}
        with ProcessPoolExecutor(max_workers=max(1, args.workers)) as ex:
            futs = {ex.submit(_worker, u): u for u in units}
            for fut in as_completed(futs):
                r = fut.result()
                done += 1
                merged[r["ticker"]] = r
                tag = " CACHED" if r.get("cached") else ""
                extra = ""
                if r.get("status") == "ok":
                    extra = " n=%d min=%d" % (r.get("n"), r.get("minutes"))
                else:
                    extra = " ERROR %s" % r.get("error")
                print("[arm %s] [%d/%d] %s%s%s ETA=%.1fmin"
                      % (arm, done, n, r["ticker"], tag, extra,
                         (n - done) * (time.time() - t0) / max(done, 1) / 60.0),
                      flush=True)

        # Merge into a single file per arm (matches #129 runs.C.by_ticker shape)
        merged_out = {
            "arm": arm,
            "date_from": DATE_FROM,
            "date_to": DATE_TO,
            "config_sha256": EXPECTED_SHA_C,
            "by_ticker": {},
        }
        for tk in snap["volume_order"]:
            r = merged.get(tk)
            if not r:
                continue
            merged_out["by_ticker"][tk] = {
                "code": "C",
                "ticker": tk,
                "status": r.get("status"),
                "engine": "recalc130_%s" % arm,
                "bars_1min": r.get("minutes"),
                "trades": r.get("trades", []),
                "n": r.get("n", 0),
                "error": r.get("error"),
                "report": r.get("report"),
            }
        out_path = CACHE / (arm + ".json")
        out_path.write_text(json.dumps(merged_out, ensure_ascii=False, indent=2, default=str),
                            encoding="utf-8")
        print("WROTE %s bytes=%d" % (out_path, out_path.stat().st_size), flush=True)

        # Arm A vs published overlap
        if arm == "A":
            rows = []
            tot_new = tot_pub = tot_inter = 0
            for tk in snap["universe"]:
                r = merged.get(tk)
                pub = snap["published"].get(tk, [])
                if not r or r.get("status") != "ok":
                    rows.append({"ticker": tk, "status": (r or {}).get("status"),
                                 "new": 0, "published": len(pub),
                                 "inter": 0, "new_only": 0, "pub_only": len(pub)})
                    tot_pub += len(pub)
                    continue
                inter, new_only, pub_only = overlap_score(r.get("trades", []), pub)
                rows.append({"ticker": tk, "status": "ok",
                             "new": r.get("n", 0), "published": len(pub),
                             "inter": inter, "new_only": new_only, "pub_only": pub_only})
                tot_new += r.get("n", 0)
                tot_pub += len(pub)
                tot_inter += inter
            cmp_path = CACHE / "comparison.json"
            cmp_path.write_text(json.dumps({
                "arm": "A",
                "published_total": snap["expected_n"],
                "new_total": tot_new,
                "overlap_total": tot_inter,
                "overlap_pct_of_published":
                    (100.0 * tot_inter / max(snap["expected_n"], 1)),
                "overlap_pct_of_new":
                    (100.0 * tot_inter / max(tot_new, 1)),
                "per_ticker": rows,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            print("WROTE %s" % cmp_path, flush=True)
            print("OVERLAP published=%d new=%d inter=%d "
                  "(%.1f%% of published, %.1f%% of new)"
                  % (tot_pub, tot_new, tot_inter,
                     100.0 * tot_inter / max(tot_pub, 1),
                     100.0 * tot_inter / max(tot_new, 1)),
                  flush=True)

    print("\nALL_DONE elapsed=%.1fmin" % ((time.time() - t0) / 60.0), flush=True)
    print("RECALC130_STATUS=OK", flush=True)


if __name__ == "__main__":
    main()
