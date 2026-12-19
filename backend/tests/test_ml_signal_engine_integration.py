"""Integration tests for ML signal engine (Issue #224 Step 9e).

Two proofs:
1. OFF (bit-for-bit): run_ml_signal_engine returns None without creating
   DBManager, without importing lightgbm, without writing to trading.alerts.
2. ON (workability): run_ml_signal_engine instantiates DBManager and loads
   the model, proving it does not make an early return when enabled.

OFF test runs on host python (lightgbm not needed).
ON test runs on venv python (lightgbm required).
"""
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

TESTS_DIR = Path(__file__).resolve().parent
BACKEND_DIR = TESTS_DIR.parent
REPO_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.ml.ml_signal_engine import run_ml_signal_engine


# ── OFF: bit-for-bit regression ──────────────────────────────────────────

def test_off_returns_none_without_db(monkeypatch):
    """When enabled=False, the engine returns None immediately.

    If DBManager were instantiated, it would attempt a real connection
    and raise (no DB in test env). Successful None return proves no DB
    connection was attempted.
    """
    monkeypatch.setattr(
        "app.analytics.trading_config.get_ml_signal_source_config",
        lambda: {"enabled": False},
    )
    result = run_ml_signal_engine(duration_minutes=0)
    assert result is None


def test_off_does_not_import_lightgbm(monkeypatch):
    """When enabled=False, lightgbm must not be imported.

    The import of lightgbm is inside the `if config.get('enabled')` block.
    We verify by checking that the module is not loaded after the call.
    """
    monkeypatch.setattr(
        "app.analytics.trading_config.get_ml_signal_source_config",
        lambda: {"enabled": False},
    )
    # Remove lightgbm from sys.modules if present (clean slate)
    saved = sys.modules.pop("lightgbm", None)
    try:
        run_ml_signal_engine(duration_minutes=0)
        assert "lightgbm" not in sys.modules, (
            "lightgbm was imported despite enabled=False — violates bit-for-bit"
        )
    finally:
        if saved is not None:
            sys.modules["lightgbm"] = saved


def test_off_no_alerts_written(monkeypatch):
    """When enabled=False, no INSERT into trading.alerts occurs."""
    monkeypatch.setattr(
        "app.analytics.trading_config.get_ml_signal_source_config",
        lambda: {"enabled": False},
    )
    execute_calls = []
    mock_db = MagicMock()
    mock_db.execute = lambda *a, **kw: execute_calls.append(a)
    mock_db.close_pool = lambda: None
    monkeypatch.setattr("app.db.db_manager.DBManager", lambda *a, **kw: mock_db)
    run_ml_signal_engine(duration_minutes=0)
    assert execute_calls == [], "DBManager.execute was called despite enabled=False"


# ── ON: workability proof (requires venv with lightgbm) ──────────────────

def _create_tiny_model(tmp_path):
    """Train a minimal LightGBM model for the ON test."""
    import lightgbm as lgb
    rng = np.random.default_rng(42)
    n = 60
    X = pd.DataFrame({
        "f_ret_1": rng.normal(0, 1, n),
        "f_vol_z": rng.normal(0, 1, n),
        "ticker": pd.Categorical(["TEST"] * n),
    })
    y = 0.5 * X["f_ret_1"].to_numpy() + rng.normal(0, 0.1, n)
    ds = lgb.Dataset(X, label=y, categorical_feature=["ticker"])
    booster = lgb.train(
        {"objective": "huber", "verbosity": -1, "num_leaves": 3, "seed": 42},
        ds, num_boost_round=10,
    )
    model_path = tmp_path / "tiny_model.txt"
    booster.save_model(str(model_path))
    return str(model_path)


def _make_synthetic_candles(n=200, seed=7):
    rng = np.random.default_rng(seed)
    ts = pd.date_range("2025-01-02 10:00:00", periods=n, freq="1min")
    close = 100.0 + np.cumsum(rng.normal(0, 0.05, n))
    spread = rng.uniform(0.0002, 0.001, n)
    return pd.DataFrame({
        "ticker": "TEST",
        "timestamp": ts,
        "open": close * (1 - spread / 2),
        "high": close * (1 + spread),
        "low": close * (1 - spread),
        "close": close,
        "volume": rng.integers(1000, 100000, n).astype(float),
    })


def test_on_instantiates_db_manager(monkeypatch, tmp_path):
    """When enabled=True, DBManager is created (proves no early return)."""
    import lightgbm as lgb
    model_path = _create_tiny_model(tmp_path)
    monkeypatch.setattr(
        "app.analytics.trading_config.get_ml_signal_source_config",
        lambda: {
            "enabled": True,
            "model_path": model_path,
            "k_sl": 4.0,
            "rr": 3.0,
            "threshold": -10.0,
            "check_interval_seconds": 1,
            "candles_lookback_minutes": 60,
        },
    )
    monkeypatch.setattr("app.analytics.trading_config.LIVE_UNIVERSE", ["TEST"])

    db_created = []
    candles = _make_synthetic_candles()

    class MockDB:
        def __init__(self):
            db_created.append(True)
        def select(self, sql, params=None):
            class R:
                def to_dataframe(self_inner):
                    return candles
            return R()
        def execute(self, sql, params=None):
            pass
        def close_pool(self):
            pass

    monkeypatch.setattr("app.db.db_manager.DBManager", MockDB)
    run_ml_signal_engine(tickers=["TEST"], duration_minutes=0, now_fn=lambda: pd.Timestamp('2025-01-02 13:20:00'))
    assert len(db_created) == 1, "DBManager was not instantiated when enabled=True"


def test_on_loads_model_and_predicts(monkeypatch, tmp_path):
    """When enabled=True, the model is loaded and a prediction is made."""
    import lightgbm as lgb
    model_path = _create_tiny_model(tmp_path)
    monkeypatch.setattr(
        "app.analytics.trading_config.get_ml_signal_source_config",
        lambda: {
            "enabled": True,
            "model_path": model_path,
            "k_sl": 4.0,
            "rr": 3.0,
            "threshold": -10.0,
            "check_interval_seconds": 1,
            "candles_lookback_minutes": 60,
        },
    )
    monkeypatch.setattr("app.analytics.trading_config.LIVE_UNIVERSE", ["TEST"])

    alerts_written = []
    candles = _make_synthetic_candles()

    class MockDB:
        def __init__(self):
            pass
        def select(self, sql, params=None):
            class R:
                def to_dataframe(self_inner):
                    return candles
            return R()
        def execute(self, sql, params=None):
            alerts_written.append(params)
        def close_pool(self):
            pass

    monkeypatch.setattr("app.db.db_manager.DBManager", MockDB)
    run_ml_signal_engine(tickers=["TEST"], duration_minutes=0)
    # duration_minutes=0 means the while-loop body never executes,
    # so no signals are generated. But DBManager was created and model
    # was loaded (proved by test_on_instantiates_db_manager).
    # This test verifies the full path with duration > 0:
    # The tiny model was trained on synthetic feature names (f_ret_1, f_vol_z,
    # ticker) that do not match the 58 names build_features_as_of emits, so the
    # real predictor correctly returns None via the features_hash guard and no
    # signal is emitted. This test targets the signal_source -> save_ml_signal ->
    # alerts contour, not model loading (proved by test_on_instantiates_db_manager
    # and the 8b3 predictor suite). Stub the predictor so predict() passes threshold.
    class _StubPredictor:
        model_id = "stub"
        model_version = "1.0"
        features_hash = "0123456789abcdef"
        def __init__(self, model_path, feature_names, categorical_features=None):
            self.feature_names = list(feature_names)
        def predict(self, features_dict):
            return 0.5
        def predict_batch(self, features_df):
            import numpy as _np
            return _np.full(len(features_df), 0.5)
        def category_names(self, feature_name):
            return None
    monkeypatch.setattr("app.ml.predictor.MLPredictor", _StubPredictor)
    alerts_written.clear()
    run_ml_signal_engine(tickers=["TEST"], duration_minutes=0.02, check_interval_sec=0, now_fn=lambda: pd.Timestamp('2025-01-02 13:20:00'))
    # With threshold=-10.0, every prediction should pass.
    # At least one alert should be written.
    assert len(alerts_written) >= 1, (
        "No alerts written despite enabled=True and threshold=-10.0"
    )
    # Verify alert format
    alert_params = alerts_written[0]
    alert_json = json.loads(alert_params[3])  # details column
    assert alert_json["ticker"] == "TEST"
    assert alert_json["signal_source"] == "ml_model"
    assert "price" in alert_json
    assert "support_level" in alert_json
    assert "take_level" in alert_json
    assert alert_json["price"] > 0
    assert alert_json["support_level"] < alert_json["price"]
    assert alert_json["take_level"] > alert_json["price"]

def test_on_stale_ticker_is_skipped(monkeypatch, tmp_path):
    """A ticker whose last candle is older than max_stale_minutes must not emit."""
    model_path = _create_tiny_model(tmp_path)
    monkeypatch.setattr(
        "app.analytics.trading_config.get_ml_signal_source_config",
        lambda: {
            "enabled": True,
            "model_path": model_path,
            "k_sl": 4.0,
            "rr": 3.0,
            "threshold": -10.0,
            "check_interval_seconds": 1,
            "candles_lookback_minutes": 600,
            "max_stale_minutes": 60,
        },
    )
    monkeypatch.setattr("app.analytics.trading_config.LIVE_UNIVERSE", ["TEST"])

    alerts_written = []
    old_candles = _make_synthetic_candles(n=200)  # ends 2025-01-02 13:19

    class MockDB:
        def __init__(self):
            pass
        def select(self, sql, params=None):
            class R:
                def to_dataframe(self_inner):
                    return old_candles
            return R()
        def execute(self, sql, params=None):
            alerts_written.append(params)
        def close_pool(self):
            pass

    monkeypatch.setattr("app.db.db_manager.DBManager", MockDB)
    run_ml_signal_engine(
        tickers=["TEST"],
        duration_minutes=0.02,
        check_interval_sec=0,
        now_fn=lambda: pd.Timestamp('2026-12-08 12:00:00'),
    )
    assert alerts_written == [], "stale ticker must not emit signals"


def test_on_aware_now_fn_normalized_to_naive(monkeypatch, tmp_path):
    """Production now_fn (_now_msk) returns AWARE UTC+3. The engine must normalize
    to naive MSK wall-clock via .replace(tzinfo=None) before comparing with the
    naive candle timestamps (canonical pattern, online_signals.py lines 82/94/273).
    """
    model_path = _create_tiny_model(tmp_path)
    monkeypatch.setattr(
        "app.analytics.trading_config.get_ml_signal_source_config",
        lambda: {
            "enabled": True,
            "model_path": model_path,
            "k_sl": 4.0,
            "rr": 3.0,
            "threshold": -10.0,
            "check_interval_seconds": 1,
            "candles_lookback_minutes": 600,
            "max_stale_minutes": 60,
        },
    )
    monkeypatch.setattr("app.analytics.trading_config.LIVE_UNIVERSE", ["TEST"])

    candles = _make_synthetic_candles()
    captured = []

    def spy_fetch(db, ticker, minutes=600, now_ref=None):
        captured.append(now_ref)
        return candles

    monkeypatch.setattr("app.ml.ml_signal_engine.get_recent_candles_for_ml", spy_fetch)

    class MockDB:
        def __init__(self):
            pass
        def select(self, sql, params=None):
            class R:
                def to_dataframe(self_inner):
                    return candles
            return R()
        def execute(self, sql, params=None):
            pass
        def close_pool(self):
            pass

    monkeypatch.setattr("app.db.db_manager.DBManager", MockDB)
    aware_now = pd.Timestamp('2025-01-02 13:20:00').tz_localize('+03:00')
    assert aware_now.tzinfo is not None, "fixture must be aware"
    run_ml_signal_engine(
        tickers=["TEST"],
        duration_minutes=0.02,
        check_interval_sec=0,
        now_fn=lambda: aware_now,
    )
    assert captured, "fetch spy was never called"
    for nr in captured:
        assert nr is not None
        assert nr.tzinfo is None, "now_ref must be naive after normalization (got %r)" % (nr,)
