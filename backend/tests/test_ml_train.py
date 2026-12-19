"""Tests for backend/app/ml/train.py pure helpers (leak-sensitive functions)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np
import pandas as pd

from app.ml.train import (
    assign_fold,
    embargo_cutoff,
    apply_cost_gate,
    drop_low_information,
    feature_columns,
)


def test_assign_fold_boundaries():
    ts = pd.Series(pd.to_datetime([
        "2024-08-01 00:00", "2024-12-31 23:59", "2025-01-01 00:00", "2025-06-30 23:59",
        "2025-07-01 00:00", "2026-01-01 00:00", "2026-07-01 00:00", "2026-12-07 00:00",
    ]))
    got = assign_fold(ts).tolist()
    assert got == ["2024-H2", "2024-H2", "2025-H1", "2025-H1",
                   "2025-H2", "2026-H1", "2026-H2", "2026-H2"]


def test_embargo_cutoff():
    c = embargo_cutoff(pd.Timestamp("2025-07-01"), horizon_minutes=120, embargo_days=1)
    assert c == pd.Timestamp("2025-06-29 22:00:00")


def test_apply_cost_gate():
    df = pd.DataFrame({"commission_R": [0.05, 0.5, 1.0, 1.01, 2.0]})
    out = apply_cost_gate(df, 1.0)
    assert len(out) == 3
    assert out["commission_R"].max() <= 1.0


def test_drop_low_information():
    df = pd.DataFrame({
        "a": [1.0, 2.0, 3.0],
        "const": [5.0, 5.0, 5.0],
        "all_nan": [np.nan, np.nan, np.nan],
    })
    keep = drop_low_information(df, ["a", "const", "all_nan"])
    assert keep == ["a"]


def test_feature_columns_excludes_meta():
    df = pd.DataFrame({"timestamp": [1], "ticker": ["X"], "net_R": [0.1], "f_ret_1": [0.01]})
    assert feature_columns(df) == ["f_ret_1"]

def test_feature_columns_excludes_fold_bookkeeping():
    df = pd.DataFrame({"fold": ["2025-H1"], "f_ret_1": [0.01], "net_R": [0.1]})
    assert feature_columns(df) == ["f_ret_1"]
