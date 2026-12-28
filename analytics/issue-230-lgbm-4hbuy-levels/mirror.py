"""Issue #230 - fast mirror of the canonical levels_reversal_4hbuy entry/exit logic.

Production code is imported READ-ONLY and never modified. Protocol constants (exclusions,
smoke set, windows) are parsed from the FROZEN prereg.md, never hardcoded here.

Arms
  A  production replica: tables as-is, forming-bar ATR, signal active from the bucket OPEN,
     no upper bound on the bar window (the latch is reproduced deliberately).
  B  causal signal availability only: stored ON-GRID signals, previous-bucket rule, no bound.
  C  fully causal: reconstructed indicators+signals, L1/L4 level availability, last-closed
     ATR, previous-bucket rule WITH the explicit window bound ts < a4 + delta.

Two production details that must not be "simplified":
  * levels are queried at a4 (the active 4h bucket OPEN), NOT at the minute timestamp;
  * geometry ATR is compute_atr = SMA(14) of TR (levels_backtest), while the signal feature
    atr_pct comes from IndicatorsManager.calculate_atr = Wilder EWM. Arm C changes WHICH
    bar is read, never the formula.
NaN ATR is NOT a rejection: production does float(x or 0.0), so NaN propagates and only the
0.5*ATR extension branch dies. The mirror reproduces that by NaN-propagating comparisons.
"""
from __future__ import annotations

import importlib.util
import re
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
SRC228 = ROOT / "analytics" / "issue-228-levels-labeling-hypotheses" / "src"
PREREG = ROOT / "reports" / "230-issue-230-lgbm-4hbuy-levels" / "prereg.md"
ONE_MIN = pd.Timedelta(minutes=1)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


lb = _load("i230_lb", SRC228 / "levels_build.py")
lq = _load("i230_lq", SRC228 / "level_query.py")
le = lb.levels_engine(str(ROOT))

from app.analytics.strategy_context import build_strategy_context          # noqa: E402
from app.analytics.trading_config import get_strategy                      # noqa: E402
from app.analytics.pattern_registry import normalize_patterns              # noqa: E402
from app.analytics.indicators_manager import IndicatorsManager             # noqa: E402
from app.analytics.signal_engine import SignalEngine                       # noqa: E402
from app.analytics import patterns as P                                    # noqa: E402
from app.analytics.levels_backtest import (                                # noqa: E402
    compute_atr, aggregate_1min_to, build_confirm_series,
)

PATTERN_CLASSES = (
    "Trend_SMA_Alignment", "MR_RSI_Reversal", "BO_BB_Squeeze", "VOL_Spike",
    "VOL_Low_Pullback", "PA_Hammer", "PA_HangingMan", "PA_Engulfing",
    "PA_ThreeWhiteSoldiers", "PA_ThreeBlackCrows",
)
STRATEGY = "levels_reversal_4hbuy"


def protocol():
    """Read the frozen protocol. Ticker literals in code are forbidden by SOP."""
    txt = PREREG.read_bytes().decode("utf-8")
    out = {}
    for key in ("UNIVERSE_EXCLUDE", "HEADLINE_EXCLUDE", "SMOKE_TICKERS"):
        vals = []
        for line in txt.split("\n"):
            s = line.strip()
            if s.startswith("- "):
                s = s[2:].strip()
            if s.startswith(key + "="):
                vals = [x.strip() for x in s.split("=", 1)[1].split(",") if x.strip()]
        if not vals:
            raise RuntimeError("protocol line missing: %s" % key)
        out[key] = vals
    for tag, key in (("SELECTION", "selection"), ("HOLDOUT_2026", "holdout")):
        m = re.search(tag + r"[^\n]*?(\d{4}-\d{2}-\d{2})\s*\.\.\s*(\d{4}-\d{2}-\d{2})", txt)
        if not m:
            raise RuntimeError("protocol window missing: %s" % tag)
        out[key] = (pd.Timestamp(m.group(1)), pd.Timestamp(m.group(2)) + pd.Timedelta(days=1))
    return out


def connect():
    c = lb.connect(str(ROOT))
    c.set_session(readonly=True, autocommit=True)
    return c


def universe(conn):
    pr = protocol()
    ex = set(pr["UNIVERSE_EXCLUDE"])
    return [t for t in lb.resolve_research_universe(conn) if t not in ex]


def canonical_config():
    raw = get_strategy(STRATEGY)
    cfg = normalize_patterns(raw)
    p = cfg["patterns"]["levels_reversal"]
    exp = {"level_timeframe": "4h", "swing_window": lb.SWING_WINDOW,
           "impulse_body_ratio": lb.BODY_RATIO, "impulse_atr_mult": lb.IMPULSE_ATR_MULT,
           "zone_atr_mult": lb.ZONE_ATR_MULT}
    for k, v in exp.items():
        got = p.get(k)
        if isinstance(v, float):
            ok = abs(float(got) - v) < 1e-12
        else:
            ok = got == v
        if not ok:
            raise RuntimeError("config/228 param mismatch %s: %r vs %r" % (k, got, v))
    if list(p.get("level_method", [])) != ["swing", "impulse"]:
        raise RuntimeError("level_method mismatch: %r" % (p.get("level_method"),))
    return raw, cfg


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
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return _Res(pd.read_sql(sql, self.c, params=params))


def _sql(conn, sql, params):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return pd.read_sql(sql, conn, params=params)


def load_minutes(conn, ticker, bounds):
    m, stats = lb.load_minutes(conn, ticker, bounds)
    return m, stats


def load_htf(conn, ticker, tf="4h"):
    df = _sql(conn, "SELECT timestamp, open, high, low, close, volume "
                    "FROM trading.candles_aggregated WHERE ticker=%s AND timeframe=%s "
                    "ORDER BY timestamp", (ticker, tf))
    for c in ("open", "high", "low", "close"):
        df[c] = pd.to_numeric(df[c], errors="coerce").astype(float)
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0)
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    return df


def make_engine():
    return SignalEngine(patterns=[getattr(P, n)() for n in PATTERN_CLASSES])


def reconstruct(cand, ticker, figi):
    """Amendment 7: indicators AND signals recomputed from candles over FULL history."""
    im = IndicatorsManager.__new__(IndicatorsManager)   # no DBManager, static math only
    ind = im.calculate_all_indicators_for_timeframe(cand, "4h")
    ind["ticker"] = ticker
    ind["figi"] = figi
    res = make_engine().process_dataframe(df=ind, timeframe="4h", lookback_window=len(ind))
    rows = []
    for r in res:
        trig = r.get("triggered_patterns") or []
        buys = [p for p in trig if str(p.get("direction", "")).upper() == "BUY"]
        if not buys:
            continue
        c = r["candle"]
        s = r.get("summary") or {}
        close = c.get("close")
        atr14 = c.get("atr_14")
        rows.append({
            "timestamp": pd.Timestamp(c["timestamp"]),
            "names": tuple(sorted(str(p.get("name")) for p in buys)),
            "total_signals": int(s.get("total_patterns", 0)),
            "buy_signals": int(s.get("buy_signals", 0)),
            "sell_signals": int(s.get("sell_signals", 0)),
            "confidence": max([float(p["strength"]) for p in buys
                               if p.get("strength") is not None] or [np.nan]),
            "rsi": c.get("rsi_14"), "macd": c.get("macd"),
            "bb_position": c.get("bb_position"), "volume_ratio": c.get("volume_ratio"),
            "atr_pct": (float(atr14) / float(close) * 100.0
                        if atr14 is not None and close not in (None, 0) else np.nan),
        })
    sig = pd.DataFrame(rows)
    return ind, sig


def causality_samples(ind, sig, n_required=5):
    """prereg 7.2: >= n_required NON-VACUOUS truncated-pass checks (vacuous ones do not count)."""
    if sig.empty:
        raise RuntimeError("no reconstructed signals: causality cannot be sampled")
    eng = make_engine()
    full = {}
    for r in eng.process_dataframe(df=ind, timeframe="4h", lookback_window=len(ind)):
        full[pd.Timestamp(r["candle"]["timestamp"])] = tuple(
            sorted(str(p.get("name")) for p in (r.get("triggered_patterns") or [])))
    picks = [pd.Timestamp(t) for t in sig["timestamp"].tolist()]
    step = max(1, len(picks) // (n_required * 2))
    done, bad = 0, 0
    for ts in picks[::step]:
        i = int(np.flatnonzero(ind["timestamp"].to_numpy() == np.datetime64(ts))[0])
        sub = ind.iloc[:i + 1].copy()
        got = None
        for r in eng.process_dataframe(df=sub, timeframe="4h", lookback_window=len(sub)):
            if pd.Timestamp(r["candle"]["timestamp"]) == ts:
                got = tuple(sorted(str(p.get("name"))
                                   for p in (r.get("triggered_patterns") or [])))
        exp = full.get(ts)
        if not exp:
            continue                      # vacuous sample: does not count
        done += 1
        if got != exp:
            bad += 1
        if done >= n_required:
            break
    if done < n_required:
        raise RuntimeError("only %d non-vacuous causality samples (need %d)" % (done, n_required))
    if bad:
        raise RuntimeError("causality mismatches=%d" % bad)
    return done, bad


def _np_ts(x):
    return np.asarray(pd.to_datetime(pd.Series(list(x))).to_numpy(), dtype="datetime64[ns]")


def build_context(conn, ticker, arm, window, cfg_raw, cfg, minutes_full=None):
    """Everything the vectorized gate needs. Arm A uses the production context builder."""
    d0, d1 = window
    if minutes_full is None:
        minutes_full, _ = load_minutes(conn, ticker, (d0, d1))
    df_1m = minutes_full[(minutes_full["timestamp"] >= d0)
                         & (minutes_full["timestamp"] < d1)].reset_index(drop=True)
    if df_1m.empty:
        raise RuntimeError("empty minute window %s %s" % (ticker, window))

    p = cfg["patterns"]["levels_reversal"]
    wins = p.get("confirm_windows", cfg.get("confirm_windows", [10]))
    if isinstance(wins, int):
        wins = [wins]

    rep = {"arm": arm, "ticker": ticker}
    if arm in ("A", "B"):
        ctx = build_strategy_context(DBShim(conn), ticker, cfg_raw, df_1m=df_1m)
        if ctx.get("status") != "ok":
            raise RuntimeError("context failed: %s" % ctx.get("error"))
        levels = ctx["levels"]
        htf = ctx["htf_bars"]
        ts_htf = _np_ts(ctx["ts_htf"])
        atr_arr = np.asarray([ctx["atr_by_ts"].get(t, np.nan) for t in ctx["ts_htf"]], float)
        confirm = [(_np_ts(t), np.asarray(c, float)) for t, c in ctx["confirm_series"]]
        buy_all = _np_ts(ctx["buy_ts"])
        grid = set(pd.DatetimeIndex(ctx["ts_htf"]))
        buy_buckets = _np_ts([t for t in ctx["buy_ts"] if pd.Timestamp(t) in grid])
        rep["offgrid"] = int(len(ctx["buy_ts"]) - len(buy_buckets))
        atr_mode = "forming"
        delta = lb.nominal_delta(htf)
        close_axis = atr_vals = None
    else:
        cand = load_htf(conn, ticker, p.get("level_timeframe", "4h"))
        cand["atr"] = compute_atr(cand, 14)          # SMA of TR - production geometry formula
        raw_levels = lb.build_levels_raw(le, cand, "swing+impulse", int(p.get("swing_window", 10)))
        close_map, cmrep = lb.bar_close_map(cand, minutes_full)
        levels, crep = lb.apply_causality(raw_levels, cand, close_map, "swing+impulse",
                                          int(p.get("swing_window", 10)))
        close_axis, atr_vals, _cv = lb.last_closed_axis(cand, close_map)
        ts_htf = _np_ts(cand["timestamp"])
        atr_arr = cand["atr"].to_numpy(float)
        confirm = []
        for w in wins:
            cs = build_confirm_series(aggregate_1min_to(df_1m, w))
            confirm.append((_np_ts([c[0] for c in cs]), np.asarray([c[1] for c in cs], float)))
        cur = conn.cursor()
        cur.execute("SELECT figi FROM trading.indicators WHERE ticker=%s AND timeframe='4h' LIMIT 1",
                    (ticker,))
        row = cur.fetchone()
        cur.close()
        _ind, sig = reconstruct(cand, ticker, row[0] if row else "")
        buy_buckets = _np_ts(sig["timestamp"].tolist()) if len(sig) else _np_ts([])
        buy_all = buy_buckets
        atr_mode = "last_closed"
        delta = lb.nominal_delta(cand)
        rep["levels_in"] = crep["in"]
        rep["levels_out"] = crep["out"]
        rep["dropped_no_atr"] = crep["dropped_no_atr"]
        rep["close_fallback"] = cmrep["fallback"]
        rep["recon_signals"] = int(len(sig))

    for (times, _c), w in zip(confirm, wins):
        if len(times) < 2:
            raise RuntimeError("confirm series too short (%s %s w=%s)" % (ticker, arm, w))
        per = pd.Timestamp(times[1]) - pd.Timestamp(times[0])
        if per != pd.Timedelta(minutes=int(w)):
            raise RuntimeError("WINDOW RULE violated: %s %s w=%s period=%s" % (ticker, arm, w, per))

    buy_buckets = np.sort(buy_buckets)
    return {
        "arm": arm, "cfg": cfg, "minutes": df_1m, "LI": lq.LevelIndex(levels),
        "ts_htf": ts_htf, "atr_arr": atr_arr, "atr_mode": atr_mode,
        "close_axis": close_axis, "atr_vals": atr_vals,
        "confirm": confirm, "buy_all": np.sort(buy_all), "buy_buckets": buy_buckets,
        "delta": np.timedelta64(int(delta.value), "ns"), "report": rep,
        "buy_shifted": np.sort(buy_buckets + np.timedelta64(int(delta.value), "ns")),
    }


def _prev_hit(sorted_vals, target):
    if len(sorted_vals) == 0:
        return np.zeros(len(target), dtype=bool)
    j = np.searchsorted(sorted_vals, target, side="left")
    ok = j < len(sorted_vals)
    jj = np.minimum(j, len(sorted_vals) - 1)
    return ok & (sorted_vals[jj] == target)


def evaluate(ctx):
    """Vectorized replica of StrategyEvaluator._check_entry_body (canonical default branch)."""
    m = ctx["minutes"]
    ts = m["timestamp"].to_numpy()
    px = m["close"].to_numpy(float)
    cfg = ctx["cfg"]
    e0, e1 = cfg.get("entry_window", (7, 19))
    rr = cfg.get("risk_reward") or {}
    ratio = float(rr.get("reward", 2.0)) / float(rr.get("risk", 1.0))
    rt = float(cfg.get("commission_pct", 0.06)) / 100.0
    hours = pd.DatetimeIndex(ts).hour.to_numpy()

    k = np.searchsorted(ctx["ts_htf"], ts, side="right") - 1
    ok = (hours >= e0) & (hours < e1) & (k >= 0)
    a4 = ctx["ts_htf"][np.maximum(k, 0)]

    LI = ctx["LI"]
    sup = LI.nearest_support_scan(a4, px)      # production queries at a4, NOT at ts
    res = LI.nearest_resistance_scan(a4, px)
    veto = LI.veto_scan(a4, px)
    ok &= (sup >= 0) & (res >= 0) & (veto < 0)
    si = np.maximum(sup, 0)
    ri = np.maximum(res, 0)
    zl, zu = LI.zl[si], LI.zu[si]

    if ctx["atr_mode"] == "forming":
        atr = ctx["atr_arr"][np.maximum(k, 0)]
    else:
        atr = lb.last_closed_at(ts, ctx["close_axis"], ctx["atr_vals"])

    with np.errstate(invalid="ignore"):
        zone = ((zl <= px) & (px <= zu)) | ((zu < px) & (px <= zu + 0.5 * atr))
        ok &= zone
        for times, closes in ctx["confirm"]:
            j = np.searchsorted(times, ts, side="right") - 1
            hc = np.where(j >= 0, closes[np.maximum(j, 0)], np.nan)
            ok &= (j >= 0) & (hc > zu)

        if ctx["arm"] == "A":
            i = np.searchsorted(ctx["buy_all"], ts, side="right") - 1
            sig = ctx["buy_all"][np.maximum(i, 0)]
            ok &= (i >= 0) & (sig <= ts) & (sig >= a4)
        else:
            sh = ctx["buy_shifted"]
            if len(sh) == 0:
                ok &= False
            else:
                j2 = np.searchsorted(sh, ts, side="right") - 1
                sg = sh[np.maximum(j2, 0)]
                ok &= (j2 >= 0) & (sg <= ts) & (sg >= a4)
            if ctx["arm"] == "C":
                ok &= ts < (a4 + ctx["delta"])

        stop = LI.price[si]
        take = LI.price[ri]
        ok &= stop < px
        risk = px - stop
        reward = take - px
        ok &= (risk > 0) & (reward >= ratio * risk + rt * px)

    return {"accept": ok, "stop": stop, "take": take, "sup": sup, "res": res,
            "a4": a4, "atr": atr, "zl": zl, "zu": zu, "k": k}


def sequential(ctx, ev):
    """Production on_bar semantics: fill close[t]*(1+slip), exit scan from t+1, stop first."""
    m = ctx["minutes"]
    ts = m["timestamp"].to_numpy()
    px = m["close"].to_numpy(float)
    lows = m["low"].to_numpy(float)
    highs = m["high"].to_numpy(float)
    cfg = ctx["cfg"]
    slip = float(cfg.get("slippage_pct", 0.0)) / 100.0
    rt = float(cfg.get("commission_pct", 0.06)) / 100.0
    trades, censored, cursor = [], 0, 0
    for i in np.flatnonzero(ev["accept"]):
        i = int(i)
        if i < cursor:
            continue
        entry = px[i]
        entry_exec = entry * (1.0 + slip)
        stop, take = float(ev["stop"][i]), float(ev["take"][i])
        hs = np.flatnonzero(lows[i + 1:] <= stop)
        ht = np.flatnonzero(highs[i + 1:] >= take)
        fs = int(hs[0]) if hs.size else None
        ft = int(ht[0]) if ht.size else None
        if fs is None and ft is None:
            censored += 1
            cursor = len(m)
            break
        if fs is not None and (ft is None or fs <= ft):
            j, reason, out = i + 1 + fs, "stop", stop
        else:
            j, reason, out = i + 1 + ft, "take", take
        gross = (out * (1.0 - slip) / entry_exec - 1.0) * 100.0
        trades.append({
            "entry_ts": str(pd.Timestamp(ts[i])), "exit_ts": str(pd.Timestamp(ts[j])),
            "entry_price": float(entry), "exit_price": float(out), "exit_reason": reason,
            "bars_held": int(j - i), "net_return_pct": round(gross - rt * 100.0, 5),
        })
        cursor = j + 1
    return trades, censored
