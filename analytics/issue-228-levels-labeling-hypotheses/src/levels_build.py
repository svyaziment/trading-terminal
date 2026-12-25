"""Issue #228: causal level construction on top of backend levels_engine.

The engine is imported AS IS and never modified. Every causality fix lives here.

L1  available_from_ts -> empirical CLOSE of the confirming bar.
    Engine: swing avail = ts[i+window], impulse avail = ts[i]. Both are OPEN or
    MIDNIGHT labels, so raw values leak one HTF bar. Measured on i225_*:
    23.83 h (1d, midnight-labeled) and 4.00 h (4h, open-labeled).
    Fix: avail -> last minute inside that bucket + 1 minute.
L2  ATR for the entry band / stop distance = ATR of the LAST CLOSED HTF bar
    (defect #30 analogue; production reads atr_by_ts[forming bar]).
L3  zone_lower / zone_upper keep the engine ATR-at-definition (causal, unchanged).
L4  levels defined on a bar with missing ATR are DROPPED and counted:
    build_levels fills them with the FULL-SERIES median ATR = look-ahead.

This module also owns the frozen data window (calendar #225) and the research
universe, which is resolved FROM DATA (never hardcoded; trading_universe holds
only the 15-name live subset, while the research foundation covers 28 names).

Tie-breaking contract of the engine (must be reproduced by any fast mirror):
  nearest_level_at  support: max level_price among active, first index on ties
                    resistance: min level_price among active, first index on ties
                    comparisons are STRICT (level_price < price / > price)
  overlapping_resistance_zone_at: native zone only, inclusive bounds,
                    closest |level_price - price| wins, first index on ties
"""
from __future__ import annotations

import importlib.util
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

SWING_WINDOW = 10
BODY_RATIO = 0.7
IMPULSE_ATR_MULT = 1.5
ZONE_ATR_MULT = 0.5
TF_LABELS = ("i225_1d", "i225_4h")
LEVEL_METHODS = ("swing", "impulse", "swing+impulse")
ONE_MIN = pd.Timedelta(minutes=1)

SRC225 = ("analytics", "issue-225-support-detection-matrix", "src")


def find_root(start=None):
    p = Path(start) if start else Path(__file__).resolve()
    p = p.parent if p.is_file() else p
    for _ in range(10):
        if (p / ".git").is_dir() and (p / "backend").is_dir():
            return p
        if p.parent == p:
            break
        p = p.parent
    raise RuntimeError("repo root not found from %s" % p)


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def levels_engine(root):
    bp = str(Path(root) / "backend")
    if bp not in sys.path:
        sys.path.insert(0, bp)
    import app.analytics.levels_engine as le
    return le


def connect(root):
    bf = load_module("i228_bf", Path(root).joinpath(*SRC225) / "backfill_raw.py")
    conn = bf.connect()
    try:
        conn.autocommit = True
    except Exception:
        pass
    return conn


def resolve_research_universe(conn, tfs=TF_LABELS):
    """Tickers present in EVERY level-source timeframe. Resolved from data."""
    cur = conn.cursor()
    sets = []
    for tf in tfs:
        cur.execute(
            "SELECT DISTINCT ticker FROM trading.candles_aggregated "
            "WHERE timeframe=%s ORDER BY 1", (tf,))
        sets.append({r[0] for r in cur.fetchall()})
    cur.close()
    if not sets:
        return []
    return sorted(set.intersection(*sets))


def load_calendar(root):
    p = Path(root) / "cache" / "issue-225" / "trading_calendar.csv"
    cal = pd.read_csv(p)
    dts = pd.to_datetime(cal["date"])
    dates = [d.date() for d in dts]
    dow = dts.dt.weekday.to_numpy()
    rep = {
        "rows": len(dates),
        "first": str(dates[0]) if dates else None,
        "last": str(dates[-1]) if dates else None,
        "duplicates": int(pd.Series(dates).duplicated().sum()),
        "monotonic": bool(all(dates[i] < dates[i + 1] for i in range(len(dates) - 1))),
        "weekend_rows": int((dow >= 5).sum()),
        "dow_mismatch": int((dow != cal["dow"].to_numpy()).sum()) if "dow" in cal.columns else -1,
    }
    return dates, rep


def frozen_bounds(dates):
    """[start, end) covering the frozen calendar; minutes outside are clipped."""
    return pd.Timestamp(dates[0]), pd.Timestamp(dates[-1]) + pd.Timedelta(days=1)


def _read_sql(sql, conn, params):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return pd.read_sql(sql, conn, params=params)


def _cast_ohlc(df):
    for c in ("open", "high", "low", "close"):
        df[c] = pd.to_numeric(df[c], errors="coerce").astype(float)
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    return df


def load_tf_frame(conn, ticker, tf):
    b = _read_sql("SELECT timestamp, open, high, low, close FROM trading.candles_aggregated "
                  "WHERE ticker=%s AND timeframe=%s ORDER BY timestamp", conn, (ticker, tf))
    i = _read_sql("SELECT timestamp, atr_14 FROM trading.indicators "
                  "WHERE ticker=%s AND timeframe=%s ORDER BY timestamp", conn, (ticker, tf))
    b = _cast_ohlc(b)
    i["atr_14"] = pd.to_numeric(i["atr_14"], errors="coerce").astype(float)
    i["timestamp"] = pd.to_datetime(i["timestamp"])
    return b.merge(i[["timestamp", "atr_14"]], on="timestamp", how="left").rename(
        columns={"atr_14": "atr"})


def load_minutes(conn, ticker, bounds=None):
    """Minute frame clipped to the frozen window. Returns (frame, stats)."""
    sql = ("SELECT timestamp, open, high, low, close FROM trading.candles_1min_raw "
           "WHERE ticker=%s")
    params = [ticker]
    if bounds is not None:
        sql += " AND timestamp >= %s AND timestamp < %s"
        params.extend([bounds[0].to_pydatetime(), bounds[1].to_pydatetime()])
    sql += " ORDER BY timestamp"
    m = _cast_ohlc(_read_sql(sql, conn, tuple(params)))
    cur = conn.cursor()
    cur.execute("SELECT count(*) FROM trading.candles_1min_raw WHERE ticker=%s", (ticker,))
    total = int(cur.fetchone()[0])
    cur.close()
    return m, {"rows_total": total, "rows_used": len(m), "rows_clipped": total - len(m)}


def nominal_delta(tf_df):
    ts = tf_df["timestamp"].to_numpy()
    if len(ts) < 2:
        return pd.Timedelta(days=1)
    d = np.diff(ts).astype("timedelta64[ns]").astype(np.int64)
    return pd.Timedelta(int(np.median(d)), unit="ns")


def bar_close_map(tf_df, minute_df):
    """ts -> empirical close of that bucket (last minute inside + 1 minute).

    Bucket end = next bar timestamp; the last bucket uses the median spacing.
    Empty buckets fall back to ts + nominal delta and are reported, never hidden.
    """
    ts = tf_df["timestamp"].to_numpy()
    if len(ts) == 0:
        return {}, {"bars": 0, "mapped": 0, "fallback": 0,
                    "monotonic_close": True, "nominal_delta_h": 0.0}
    mts = minute_df["timestamp"].to_numpy()
    delta = nominal_delta(tf_df)
    ends = np.empty(len(ts), dtype=ts.dtype)
    ends[:-1] = ts[1:]
    ends[-1] = ts[-1] + np.timedelta64(delta.value, "ns")
    lo = np.searchsorted(mts, ts, "left")
    hi = np.searchsorted(mts, ends, "left")
    cm, fallback = {}, 0
    for k in range(len(ts)):
        if hi[k] > lo[k]:
            cm[pd.Timestamp(ts[k])] = pd.Timestamp(mts[hi[k] - 1]) + ONE_MIN
        else:
            cm[pd.Timestamp(ts[k])] = pd.Timestamp(ts[k]) + delta
            fallback += 1
    vals = [cm[pd.Timestamp(t)] for t in ts]
    mono = all(vals[i] < vals[i + 1] for i in range(len(vals) - 1))
    return cm, {"bars": len(ts), "mapped": len(ts) - fallback, "fallback": fallback,
                "monotonic_close": bool(mono),
                "nominal_delta_h": delta.total_seconds() / 3600.0}


def build_levels_raw(le, tf_df, method, swing_window=SWING_WINDOW):
    """Engine call with the pre-registered fixed parameters."""
    if method not in LEVEL_METHODS:
        raise ValueError("unknown level_method %r" % method)
    return le.build_levels(
        tf_df,
        swing_windows=(swing_window,),
        body_ratio=BODY_RATIO,
        impulse_atr_mult=IMPULSE_ATR_MULT,
        zone_atr_mult=ZONE_ATR_MULT,
        include_swing=("swing" in method),
        include_impulse=("impulse" in method),
    )


def apply_causality(levels, tf_df, close_map, method, swing_window=SWING_WINDOW):
    """Apply L1 + L4, tag the cell, keep the raw availability for the lag report."""
    extra = ["available_from_ts_raw", "lag_hours", "level_method", "swing_window"]
    if levels is None or len(levels) == 0:
        base = list(levels.columns) if levels is not None else []
        return pd.DataFrame(columns=base + extra), {
            "in": 0, "out": 0, "dropped_no_atr": 0, "unmapped_avail": 0,
            "min_lag_h": float("nan"), "negative_lag": 0}
    out = levels.copy().reset_index(drop=True)
    rep = {"in": len(out)}

    atr_map = dict(zip(tf_df["timestamp"], tf_df["atr"]))
    def_atr = pd.to_numeric(out["defined_ts"].map(atr_map), errors="coerce").to_numpy(float)
    bad = (~np.isfinite(def_atr)) | (def_atr <= 0)
    rep["dropped_no_atr"] = int(bad.sum())
    out = out.loc[~bad].reset_index(drop=True)

    if len(out):
        cm = pd.DataFrame({"available_from_ts": list(close_map.keys()),
                           "_corr": list(close_map.values())})
        out = out.merge(cm, on="available_from_ts", how="left")
        miss = out["_corr"].isna()
        rep["unmapped_avail"] = int(miss.sum())
        if bool(miss.any()):
            out.loc[miss, "_corr"] = out.loc[miss, "available_from_ts"] + nominal_delta(tf_df)
        out["available_from_ts_raw"] = out["available_from_ts"]
        out["available_from_ts"] = out["_corr"]
        out = out.drop(columns=["_corr"])
        out["lag_hours"] = (out["available_from_ts"] - out["available_from_ts_raw"]
                            ).dt.total_seconds() / 3600.0
    else:
        rep["unmapped_avail"] = 0
        out["available_from_ts_raw"] = out["available_from_ts"]
        out["lag_hours"] = pd.Series(dtype=float)

    out["level_method"] = method
    out["swing_window"] = int(swing_window) if "swing" in method else 0
    out = out.sort_values(["available_from_ts", "defined_ts", "level_price", "type", "method"]
                          ).reset_index(drop=True)
    rep["out"] = len(out)
    rep["min_lag_h"] = float(out["lag_hours"].min()) if len(out) else float("nan")
    rep["negative_lag"] = int((out["lag_hours"] < 0).sum()) if len(out) else 0
    return out, rep


def last_closed_axis(tf_df, close_map):
    """Sorted close timestamps of HTF bars + their ATR/close, for as-of lookups."""
    ts = tf_df["timestamp"].to_numpy()
    closes = np.array([np.datetime64(close_map[pd.Timestamp(t)]) for t in ts])
    order = np.argsort(closes)
    return (closes[order],
            tf_df["atr"].to_numpy(float)[order],
            tf_df["close"].to_numpy(float)[order])


def last_closed_at(minute_ts, close_axis, values):
    """Value of the LAST CLOSED HTF bar at each minute (NaN before the first close).

    Vectorized replacement for the per-bar bisect; strictly causal: a bar counts
    only from its close timestamp onward (defect #30 fix).
    """
    minute_ts = np.asarray(minute_ts)
    idx = np.searchsorted(close_axis, minute_ts, side="right") - 1
    out = np.full(len(minute_ts), np.nan, dtype=float)
    ok = idx >= 0
    out[ok] = np.asarray(values, dtype=float)[idx[ok]]
    return out
