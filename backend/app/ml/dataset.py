"""Dataset assembly for the ML signal source (Issue #224, Path A).

Turns raw 1-minute candles into a labeled feature table. No database access
here; the detached DB builder is a separate step.

Contract:
- Features come from app.ml.features (computed from raw candles only).
- HTF features are as-of: a bar starting at T with duration delta is visible
  only from T + delta, matching the project's last_closed_htf_ts rule.
- Labels come from app.ml.labels.compute_label_grid, per ticker, iloc indices.
- Target is net_R (gross_R minus round-trip commission expressed in R).

Batch assembly is vectorized (merge_asof) and is gated against the
single-point reference build_features_as_of, which stays the inference path.
"""
from __future__ import annotations

from typing import Iterable, Optional, Tuple

import numpy as np
import pandas as pd

from .features import (
    HTF_TIMEFRAMES,
    NON_FEATURE_COLS,
    TIMEFRAME_DELTAS,
    aggregate_1m_to_htf,
    compute_1m_features,
    compute_calendar_features,
    compute_htf_indicators,
)
from .labels import compute_label_grid

REQUIRED_COLUMNS = {"ticker", "timestamp", "open", "high", "low", "close", "volume"}
RAW_PRICE_COLS = {"open", "high", "low", "close", "volume"}
LABEL_INPUT_COLS = ["timestamp", "open", "high", "low", "close"]
_EXCLUDED = NON_FEATURE_COLS | RAW_PRICE_COLS


def prepare_htf_context(
    df_1m: pd.DataFrame,
    timeframes: Optional[Iterable[str]] = None,
) -> dict:
    """Aggregate raw 1m candles to HTF and compute HTF indicators."""
    tfs = list(timeframes) if timeframes is not None else list(HTF_TIMEFRAMES)
    out = {}
    for tf in tfs:
        agg = aggregate_1m_to_htf(df_1m, tf)
        out[tf] = compute_htf_indicators(agg)
    return out


def decision_mask(
    df: pd.DataFrame,
    interval_minutes: int = 30,
    session_start_hour: int = 10,
    session_end_hour: int = 19,
) -> pd.Series:
    """Weekday session bars on a fixed minute grid."""
    if interval_minutes <= 0:
        raise ValueError("interval_minutes must be positive")
    ts = pd.to_datetime(df["timestamp"])
    return (
        (ts.dt.hour >= session_start_hour)
        & (ts.dt.hour < session_end_hour)
        & (ts.dt.dayofweek < 5)
        & (ts.dt.minute % interval_minutes == 0)
    )


def assemble_features_batch(
    g: pd.DataFrame,
    htf_by_tf: dict,
    decision_indices: Iterable[int],
    timeframes: Optional[Iterable[str]] = None,
) -> pd.DataFrame:
    """Vectorized feature assembly for ONE ticker, many decision points.

    Args:
        g: per-ticker 1m frame with features already computed, sorted by
           timestamp, index reset to 0..n-1.
        htf_by_tf: timeframe -> HTF indicator frame for the SAME ticker.
        decision_indices: iloc positions of decision bars in g.
        timeframes: HTF list.

    Returns:
        DataFrame with one row per decision, in the order of decision_indices.
        Column names and values match build_features_as_of; a feature that the
        single-point path omits (no closed HTF bar yet) is NaN here.
    """
    tfs = list(timeframes) if timeframes is not None else list(HTF_TIMEFRAMES)
    idx = np.asarray(list(decision_indices), dtype=int)
    if idx.size == 0:
        return pd.DataFrame()

    dec = g.iloc[idx]
    dec_ts = pd.to_datetime(pd.Series(dec["timestamp"].to_numpy())).reset_index(drop=True)

    cols_1m = [c for c in g.columns if c not in _EXCLUDED]
    block = pd.DataFrame({f"1m_{c}": dec[c].to_numpy() for c in cols_1m})

    for tf in tfs:
        htf_t = htf_by_tf.get(tf)
        if htf_t is None or len(htf_t) == 0:
            continue
        cols_h = [c for c in htf_t.columns if c not in _EXCLUDED]
        if not cols_h:
            continue
        right = htf_t.copy()
        right["_avail_ts"] = pd.to_datetime(right["htf_ts"]) + TIMEFRAME_DELTAS[tf]
        right = right.sort_values("_avail_ts").reset_index(drop=True)
        merged = pd.merge_asof(
            pd.DataFrame({"_dec_ts": dec_ts}),
            right[["_avail_ts"] + cols_h],
            left_on="_dec_ts",
            right_on="_avail_ts",
            direction="backward",
            allow_exact_matches=True,
        )
        for c in cols_h:
            block[f"{tf}_{c}"] = merged[c].to_numpy()

    cal = pd.DataFrame(
        [compute_calendar_features(pd.Timestamp(t)) for t in dec_ts]
    ).reset_index(drop=True)
    return pd.concat([block.reset_index(drop=True), cal], axis=1)


def build_dataset(
    df_1m: pd.DataFrame,
    *,
    decision_interval_minutes: int = 30,
    session_start_hour: int = 10,
    session_end_hour: int = 19,
    timeframes: Optional[Iterable[str]] = None,
    rr_ratios: Iterable[float] = (1.5, 2.0, 3.0),
    k_sl: float = 1.0,
    horizon_bars: int = 120,
    commission_pct: float = 0.06,
) -> pd.DataFrame:
    """Build a labeled dataset from raw 1m candles."""
    missing = REQUIRED_COLUMNS - set(df_1m.columns)
    if missing:
        raise ValueError(f"missing required columns: {sorted(missing)}")
    if df_1m.empty:
        return pd.DataFrame()

    tfs = list(timeframes) if timeframes is not None else list(HTF_TIMEFRAMES)
    rr_ratios = tuple(float(x) for x in rr_ratios)

    df = df_1m.sort_values(["ticker", "timestamp"]).reset_index(drop=True)
    df_feat = compute_1m_features(df)
    htf_context = prepare_htf_context(df, tfs)

    rows = []
    for ticker, group in df_feat.groupby("ticker", sort=False):
        g = group.reset_index(drop=True)
        mask = decision_mask(
            g,
            interval_minutes=decision_interval_minutes,
            session_start_hour=session_start_hour,
            session_end_hour=session_end_hour,
        )
        decision_indices = np.flatnonzero(mask.to_numpy()).tolist()
        if not decision_indices:
            continue

        close = g["close"].astype(float)
        atr_abs = close * g["atr_pct_60"].astype(float) / 100.0
        atr_at_decisions = atr_abs.iloc[decision_indices].tolist()

        labels = compute_label_grid(
            g[LABEL_INPUT_COLS],
            decision_indices=decision_indices,
            atr_at_decisions=atr_at_decisions,
            k_sl=k_sl,
            rr_values=rr_ratios,
            horizon_bars=horizon_bars,
            commission_pct=commission_pct,
            session_end_hour=session_end_hour,
        )
        if labels.empty:
            continue

        htf_t = {}
        for tf in tfs:
            frame = htf_context.get(tf)
            if frame is not None and not frame.empty:
                htf_t[tf] = frame[frame["ticker"] == ticker]

        feats = assemble_features_batch(g, htf_t, decision_indices, tfs)
        if feats.empty:
            continue
        feat_arrays = {c: feats[c].to_numpy() for c in feats.columns}
        pos_of = {int(d): p for p, d in enumerate(decision_indices)}

        for lab in labels.itertuples(index=False):
            net_r = float(lab.net_R)
            if not np.isfinite(net_r):
                continue
            p = pos_of[int(lab.decision_idx)]
            row = {c: arr[p] for c, arr in feat_arrays.items()}
            row.update({
                "timestamp": lab.entry_ts,
                "ticker": ticker,
                "rr_ratio": float(lab.rr),
                "k_sl": float(lab.k_sl),
                "atr": float(lab.atr),
                "sl_distance": float(lab.sl_distance),
                "tp_distance": float(lab.tp_distance),
                "entry_price": float(lab.entry_price),
                "entry_ts": lab.entry_ts,
                "exit_price": float(lab.exit_price),
                "exit_ts": lab.exit_ts,
                "exit_reason": lab.exit_reason,
                "bars_held": int(lab.bars_held),
                "gross_R": float(lab.gross_R),
                "commission_R": float(lab.commission_R),
                "net_R": net_r,
            })
            rows.append(row)

    if not rows:
        return pd.DataFrame()

    out = pd.DataFrame(rows)
    meta_cols = [
        "timestamp", "ticker", "rr_ratio", "k_sl", "atr",
        "sl_distance", "tp_distance", "entry_price", "entry_ts",
        "exit_price", "exit_ts",
    ]
    label_cols = ["exit_reason", "bars_held", "gross_R", "commission_R", "net_R"]
    reserved = set(meta_cols) | set(label_cols)
    feature_cols = [c for c in out.columns if c not in reserved]
    return out[feature_cols + meta_cols + label_cols]


def filter_reliable_samples(
    df: pd.DataFrame,
    min_trades_per_ticker: int = 30,
) -> pd.DataFrame:
    """Drop tickers below the project reliability threshold."""
    if df.empty:
        return df.copy()
    counts = df.groupby("ticker").size()
    reliable = counts[counts >= min_trades_per_ticker].index
    return df[df["ticker"].isin(reliable)].copy()


def split_train_test(
    df: pd.DataFrame,
    embargo_days: int = 1,
    train_fraction: float = 0.7,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Simple temporal split with an embargo gap (sanity utility only).

    Model selection uses purged walk-forward in the training step.
    """
    if df.empty:
        return df.copy(), df.copy()
    d = df.sort_values("timestamp").reset_index(drop=True)
    split_idx = int(len(d) * train_fraction)
    if split_idx <= 0 or split_idx >= len(d):
        return d.iloc[:0].copy(), d.iloc[:0].copy()
    train_end = d.iloc[split_idx]["timestamp"]
    test_start = train_end + pd.Timedelta(days=embargo_days)
    train = d[d["timestamp"] <= train_end].copy()
    test = d[d["timestamp"] >= test_start].copy()
    return train, test
