"""Parity gate: batch feature assembly must equal the single-point reference.

Run from backend/:
    python -m pytest tests/test_ml_dataset_batch.py -v
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np
import pandas as pd

from app.ml.dataset import (
    assemble_features_batch,
    build_dataset,
    decision_mask,
    prepare_htf_context,
)
from app.ml.features import build_features_as_of, compute_1m_features


def _make_1m(n=1500, ticker="AAA", start="2024-01-02 07:00:00", seed=42):
    rng = np.random.default_rng(seed)
    ts = pd.date_range(start=start, periods=n, freq="1min")
    close = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.0005, n)))
    spread = rng.uniform(0.0002, 0.001, n)
    high = close * (1 + spread)
    low = close * (1 - spread)
    open_ = low + (high - low) * rng.uniform(0.2, 0.8, n)
    volume = rng.integers(1000, 50000, n).astype(float)
    return pd.DataFrame({
        "ticker": ticker, "timestamp": ts, "open": open_,
        "high": high, "low": low, "close": close, "volume": volume,
    })


def test_batch_equals_single_point_reference():
    df = pd.concat(
        [_make_1m(1500, "AAA", seed=1), _make_1m(1500, "BBB", seed=2)],
        ignore_index=True,
    ).sort_values(["ticker", "timestamp"]).reset_index(drop=True)

    tfs = ["30min", "1h", "4h"]
    feat = compute_1m_features(df)
    htf = prepare_htf_context(df, tfs)

    checked = 0
    for ticker, group in feat.groupby("ticker", sort=False):
        g = group.reset_index(drop=True)
        idxs = np.flatnonzero(decision_mask(g).to_numpy()).tolist()
        assert idxs, "no decision points in synthetic frame"
        htf_t = {tf: htf[tf][htf[tf]["ticker"] == ticker] for tf in tfs}
        batch = assemble_features_batch(g, htf_t, idxs, tfs)
        assert len(batch) == len(idxs)

        for p, i in enumerate(idxs):
            ts = g.iloc[i]["timestamp"]
            ref = build_features_as_of(feat, htf, ts, ticker, tfs)
            got = batch.iloc[p]
            for key in set(ref) | set(batch.columns):
                a = ref.get(key, np.nan)
                b = got.get(key, np.nan)
                if pd.isna(a) and pd.isna(b):
                    continue
                assert a == b, (
                    f"{ticker} {ts} feature {key}: batch={b!r} reference={a!r}"
                )
                checked += 1
    assert checked > 0, "parity gate compared nothing"


def test_batch_respects_htf_close_boundary():
    df = _make_1m(600, "AAA", start="2024-01-02 07:00:00")
    feat = compute_1m_features(df)
    htf = prepare_htf_context(feat, ["1h"])
    g = feat.reset_index(drop=True)
    htf_t = {"1h": htf["1h"][htf["1h"]["ticker"] == "AAA"]}

    # 08:30 decision: the 08:00 hourly bar has NOT closed yet.
    idx = int(np.flatnonzero((g["timestamp"] == pd.Timestamp("2024-01-02 08:30:00")).to_numpy())[0])
    batch = assemble_features_batch(g, htf_t, [idx], ["1h"])
    ref = build_features_as_of(feat, htf, pd.Timestamp("2024-01-02 08:30:00"), "AAA", ["1h"])
    assert batch.iloc[0].get("1h_rsi_14", np.nan) == ref.get("1h_rsi_14", np.nan) or (
        pd.isna(batch.iloc[0].get("1h_rsi_14", np.nan)) and pd.isna(ref.get("1h_rsi_14", np.nan))
    )


def test_build_dataset_still_produces_labels():
    out = build_dataset(
        _make_1m(1500, "AAA"),
        timeframes=["30min"],
        rr_ratios=[2.0],
        horizon_bars=30,
    )
    assert len(out) > 0
    assert "net_R" in out.columns
    for raw in ("open", "high", "low", "close", "volume"):
        assert raw not in out.columns


def test_empty_decision_set_returns_empty_frame():
    g = compute_1m_features(_make_1m(10, "AAA")).reset_index(drop=True)
    assert assemble_features_batch(g, {}, [], ["1h"]).empty
