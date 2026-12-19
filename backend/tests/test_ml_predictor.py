"""Tests for ML predictor categorical-ticker handling (Issue #224).

Feature names and the ticker category list are derived from the trained model
itself, so the tests stay in lockstep with whatever the walk-forward produced.
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

TESTS_DIR = Path(__file__).resolve().parent
BACKEND_DIR = TESTS_DIR.parent
REPO_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.ml.predictor import MLPredictor

MODEL_PATH = REPO_ROOT / "cache" / "ml" / "models" / "full" / "model_2026-H2.txt"
CATEGORICAL = ["ticker"]


@pytest.fixture(scope="module")
def booster():
    if not MODEL_PATH.exists():
        pytest.skip(f"Model file not found: {MODEL_PATH}")
    import lightgbm as lgb
    return lgb.Booster(model_file=str(MODEL_PATH))


@pytest.fixture(scope="module")
def feature_names(booster):
    return list(booster.feature_name())


@pytest.fixture(scope="module")
def predictor(booster, feature_names):
    return MLPredictor(str(MODEL_PATH), feature_names, categorical_features=CATEGORICAL)


def _zero_features(feature_names, ticker):
    features = {name: 0.0 for name in feature_names}
    features["ticker"] = ticker
    return features


def test_model_has_ticker_categorical(booster, feature_names):
    assert "ticker" in feature_names
    cats = booster.pandas_categorical
    assert len(cats) == 1
    assert len(cats[0]) == 28


def test_predictor_exposes_categories(predictor):
    cats = predictor.category_names("ticker")
    assert cats is not None
    assert len(cats) == 28
    assert "SBER" in cats


def test_predict_with_ticker_string(predictor, feature_names):
    pred = predictor.predict(_zero_features(feature_names, "SBER"))
    assert isinstance(pred, float)
    assert np.isfinite(pred)


def test_predict_matches_numeric_code_path(predictor, feature_names, booster):
    # ticker='AFKS' must equal booster.predict on a numeric vector whose ticker
    # entry is the AFKS integer code (0). AFKS is the first stored category.
    pred_str = predictor.predict(_zero_features(feature_names, "AFKS"))
    vec = np.zeros(len(feature_names), dtype=np.float64)
    pred_num = booster.predict(vec.reshape(1, -1))[0]
    assert abs(pred_str - pred_num) < 1e-9


def test_predict_unknown_ticker_returns_none(predictor, feature_names):
    assert predictor.predict(_zero_features(feature_names, "NOT_A_TICKER")) is None


def test_predict_missing_feature_returns_none(predictor, feature_names):
    features = _zero_features(feature_names, "SBER")
    del features[feature_names[0]]
    assert predictor.predict(features) is None


def test_predict_handles_nan_numeric_features(predictor, feature_names):
    features = _zero_features(feature_names, "SBER")
    numeric = [n for n in feature_names if n != "ticker"]
    features[numeric[0]] = np.nan
    pred = predictor.predict(features)
    assert pred is None or isinstance(pred, float)


def test_predict_batch_with_ticker_strings(predictor, feature_names):
    n = 3
    df = pd.DataFrame({name: np.zeros(n) for name in feature_names})
    df["ticker"] = ["SBER", "GAZP", "AFKS"]
    preds = predictor.predict_batch(df)
    assert preds is not None
    assert len(preds) == n
    assert np.isfinite(preds).all()


def test_predict_batch_unknown_ticker_returns_none(predictor, feature_names):
    n = 2
    df = pd.DataFrame({name: np.zeros(n) for name in feature_names})
    df["ticker"] = ["SBER", "NOT_A_TICKER"]
    assert predictor.predict_batch(df) is None


def test_different_tickers_give_different_predictions(predictor, feature_names):
    pa = predictor.predict(_zero_features(feature_names, "SBER"))
    pb = predictor.predict(_zero_features(feature_names, "AFKS"))
    assert pa is not None and pb is not None
    assert abs(pa - pb) > 1e-6


def test_signal_source_injects_ticker():
    """signal_source must add 'ticker' to the feature dict before predicting."""
    from app.ml.signal_source import MLSignalSource

    class _RecordingPredictor:
        def __init__(self):
            self.received = None
            self.model_id = "test-model"
            self.model_version = "1.0"
            self.features_hash = "0123456789abcdef"

        def predict(self, features_dict):
            self.received = dict(features_dict)
            return 0.5

    rec = _RecordingPredictor()
    source = MLSignalSource(rec, k_sl=4.0, rr=3.0, threshold=0.0)

    n = 800
    rng = np.random.default_rng(7)
    ts = pd.date_range("2025-01-02 10:00:00", periods=n, freq="1min")
    close = 100.0 + np.cumsum(rng.normal(0, 0.05, n))
    open_ = close + rng.normal(0, 0.01, n)
    high = np.maximum(open_, close) + np.abs(rng.normal(0.02, 0.01, n))
    low = np.minimum(open_, close) - np.abs(rng.normal(0.02, 0.01, n))
    df = pd.DataFrame({
        "ticker": "SBER",
        "timestamp": ts,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": rng.integers(1000, 100000, n).astype(float),
    })
    source.generate_signals(df, ["SBER"], ts[-1])
    assert rec.received is not None, "predictor.predict was never called"
    assert rec.received.get("ticker") == "SBER"

def test_commission_gate_rejects_micro_stop():
    """Defense-in-depth: when commission_R > max_commission_R, no signal is emitted
    even if the predictor returns a value above threshold. This closes the 7a decision
    gap (gate was train-only) and protects against a retrained model or shifted
    threshold letting micro-stop geometry through.
    """
    from app.ml.signal_source import MLSignalSource

    class _AlwaysPositivePredictor:
        model_id = "stub"
        model_version = "1.0"
        features_hash = "0123456789abcdef"
        def __init__(self, *a, **kw):
            pass
        def predict(self, features_dict):
            return 0.5
        def category_names(self, feature_name):
            return None

    n = 800
    rng = np.random.default_rng(7)
    ts = pd.date_range("2025-01-02 10:00:00", periods=n, freq="1min")
    close = 100.0 + np.cumsum(rng.normal(0, 0.05, n))
    open_ = close + rng.normal(0, 0.01, n)
    high = np.maximum(open_, close) + np.abs(rng.normal(0.02, 0.01, n))
    low = np.minimum(open_, close) - np.abs(rng.normal(0.02, 0.01, n))
    df = pd.DataFrame({
        "ticker": "SBER",
        "timestamp": ts,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": rng.integers(1000, 100000, n).astype(float),
    })

    # Normal ATR: commission_R = 0.06 / (4.0 * atr_pct). With atr_pct ~ 0.03,
    # sl_distance_pct = 0.12, commission_R = 0.5 < 1.0 -> signal emitted.
    src_normal = MLSignalSource(
        _AlwaysPositivePredictor(), k_sl=4.0, rr=3.0, threshold=0.0,
        commission_pct=0.06, max_commission_R=1.0,
    )
    sigs_normal = src_normal.generate_signals(df, ["SBER"], ts[-1])
    assert len(sigs_normal) >= 1, "normal ATR must pass the commission gate"

    # Micro-stop: force atr_pct so small that commission_R > 1.0.
    # commission_R = 0.06 / (4.0 * atr_pct) > 1.0  =>  atr_pct < 0.015.
    # Flat price series -> ATR(60) collapses -> atr_pct ~ 0.
    flat = 100.0 + np.zeros(n)
    df_flat = pd.DataFrame({
        "ticker": "SBER",
        "timestamp": ts,
        "open": flat,
        "high": flat,
        "low": flat,
        "close": flat,
        "volume": rng.integers(1000, 100000, n).astype(float),
    })
    sigs_flat = src_normal.generate_signals(df_flat, ["SBER"], ts[-1])
    assert sigs_flat == [], (
        "micro-stop ATR must be rejected by the commission gate even when "
        "pred > threshold; got %d signals" % len(sigs_flat)
    )


def test_commission_gate_threshold_independent():
    """The commission gate fires BEFORE the threshold check, so it rejects
    micro-stop emissions regardless of the threshold value (including a
    hypothetical negative threshold that would otherwise let them through).
    """
    from app.ml.signal_source import MLSignalSource

    class _AlwaysPositivePredictor:
        model_id = "stub"
        model_version = "1.0"
        features_hash = "0123456789abcdef"
        def __init__(self, *a, **kw):
            pass
        def predict(self, features_dict):
            return 0.5
        def category_names(self, feature_name):
            return None

    n = 800
    rng = np.random.default_rng(7)
    ts = pd.date_range("2025-01-02 10:00:00", periods=n, freq="1min")
    flat = 100.0 + np.zeros(n)
    df_flat = pd.DataFrame({
        "ticker": "SBER",
        "timestamp": ts,
        "open": flat,
        "high": flat,
        "low": flat,
        "close": flat,
        "volume": rng.integers(1000, 100000, n).astype(float),
    })

    # Even with threshold=-10.0 (everything passes), the commission gate must reject.
    src_loose = MLSignalSource(
        _AlwaysPositivePredictor(), k_sl=4.0, rr=3.0, threshold=-10.0,
        commission_pct=0.06, max_commission_R=1.0,
    )
    sigs = src_loose.generate_signals(df_flat, ["SBER"], ts[-1])
    assert sigs == [], (
        "commission gate must fire before threshold; loose threshold must not "
        "let micro-stop through; got %d signals" % len(sigs)
    )
