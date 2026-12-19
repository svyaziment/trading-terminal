"""Tests for app.ml.dataset (Issue #224 Step 4d-1).

Run from backend/:
    python -m pytest tests/test_ml_dataset.py -v
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np
import pandas as pd

from app.ml.dataset import (
    build_dataset,
    decision_mask,
    filter_reliable_samples,
    prepare_htf_context,
    split_train_test,
)


def _make_1m(n=300, ticker="TEST", start="2024-01-02 10:00:00", seed=42):
    rng = np.random.default_rng(seed)
    ts = pd.date_range(start=start, periods=n, freq="1min")
    close = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.0005, n)))
    spread = rng.uniform(0.0002, 0.001, n)
    high = close * (1 + spread)
    low = close * (1 - spread)
    open_ = low + (high - low) * rng.uniform(0.2, 0.8, n)
    volume = rng.integers(1000, 50000, n).astype(float)
    return pd.DataFrame({
        "ticker": ticker,
        "timestamp": ts,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    })


def test_prepare_htf_context_shapes():
    df = _make_1m(n=240)
    ctx = prepare_htf_context(df, ["30min", "1h"])
    assert set(ctx) == {"30min", "1h"}
    assert len(ctx["30min"]) == 8
    assert len(ctx["1h"]) == 4
    assert "rsi_14" in ctx["30min"].columns


def test_decision_mask_session_and_interval():
    ts = pd.to_datetime([
        "2024-01-02 09:59:00",  # before session
        "2024-01-02 10:00:00",  # valid
        "2024-01-02 10:15:00",  # not on 30-min grid
        "2024-01-02 10:30:00",  # valid
        "2024-01-02 18:30:00",  # valid
        "2024-01-02 19:00:00",  # session end excluded
        "2024-01-06 10:00:00",  # Saturday
    ])
    df = pd.DataFrame({"timestamp": ts})
    mask = decision_mask(df, interval_minutes=30)
    assert mask.tolist() == [False, True, False, True, True, False, False]


def test_build_dataset_columns_and_no_raw_prices():
    df = _make_1m(n=300)
    out = build_dataset(
        df,
        decision_interval_minutes=30,
        timeframes=["30min"],
        rr_ratios=[2.0],
        horizon_bars=30,
    )
    assert len(out) > 0
    for col in ("net_R", "rr_ratio", "exit_reason", "timestamp", "ticker"):
        assert col in out.columns
    for raw in ("open", "high", "low", "close", "volume"):
        assert raw not in out.columns
    assert set(out["rr_ratio"].unique()) == {2.0}
    assert set(out["exit_reason"].unique()).issubset({"stop", "take", "timeout"})


def test_future_mutation_does_not_change_earlier_features():
    df = _make_1m(n=300)
    decision_ts = pd.Timestamp("2024-01-02 11:00:00")
    out1 = build_dataset(
        df,
        decision_interval_minutes=30,
        timeframes=["30min"],
        rr_ratios=[2.0],
        horizon_bars=30,
    )
    row1 = out1[out1["timestamp"] == decision_ts]
    assert len(row1) == 1

    mutated = df.copy()
    future = mutated["timestamp"] > pd.Timestamp("2024-01-02 12:00:00")
    mutated.loc[future, "close"] *= 2.0
    mutated.loc[future, "high"] *= 2.0
    out2 = build_dataset(
        mutated,
        decision_interval_minutes=30,
        timeframes=["30min"],
        rr_ratios=[2.0],
        horizon_bars=30,
    )
    row2 = out2[out2["timestamp"] == decision_ts]
    assert len(row2) == 1

    feature_cols = [
        c for c in out1.columns
        if c.startswith(("1m_", "30min_"))
        or c in ("tod_sin", "tod_cos", "minutes_since_open", "dow")
    ]
    assert feature_cols
    for col in feature_cols:
        v1 = row1.iloc[0][col]
        v2 = row2.iloc[0][col]
        if pd.isna(v1) and pd.isna(v2):
            continue
        assert v1 == v2, f"feature {col} changed by future mutation"


def test_filter_reliable_samples():
    df = pd.DataFrame({
        "ticker": ["A"] * 50 + ["B"] * 20 + ["C"] * 5,
        "net_R": np.random.default_rng(1).normal(size=75),
    })
    filtered = filter_reliable_samples(df, min_trades_per_ticker=30)
    assert len(filtered) == 50
    assert set(filtered["ticker"].unique()) == {"A"}


def test_split_train_test_embargo():
    ts = pd.date_range("2024-01-01", periods=100, freq="1h")
    df = pd.DataFrame({
        "timestamp": ts,
        "ticker": "TEST",
        "net_R": np.random.default_rng(2).normal(size=100),
    })
    train, test = split_train_test(df, embargo_days=1)
    assert len(train) > 0
    assert len(test) > 0
    assert train["timestamp"].max() < test["timestamp"].min()
    gap_days = (test["timestamp"].min() - train["timestamp"].max()).days
    assert gap_days >= 1
