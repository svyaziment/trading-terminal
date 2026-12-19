"""Tests for ML signal engine (Issue #224)."""

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

TESTS_DIR = Path(__file__).resolve().parent
BACKEND_DIR = TESTS_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.ml.ml_signal_engine import ml_signal_to_alert_format


def test_ml_signal_to_alert_format():
    """Test conversion from ML signal format to alert format."""
    ml_signal = {
        'source': 'ml_model',
        'model_id': 'model_2026-H2',
        'model_version': '1.0',
        'features_hash': 'abc123',
        'ticker': 'SBER',
        'side': 'BUY',
        'signal_ts': pd.Timestamp('2025-01-02 10:30:00'),
        'entry_price': 280.0,
        'stop': 275.0,
        'take': 295.0,
        'confidence': 0.15,
        'horizon_minutes': 120,
        'score': 0.15,
    }
    alert = ml_signal_to_alert_format(ml_signal)
    assert alert['ticker'] == 'SBER'
    assert alert['price'] == 280.0
    assert alert['support_level'] == 275.0
    assert alert['take_level'] == 295.0
    assert alert['signal_source'] == 'ml_model'
    assert alert['window_mode'] == 'window'
    assert alert['rr_ratio'] == 3.0  # (295-280)/(280-275) = 15/5 = 3.0
    assert alert['model_id'] == 'model_2026-H2'
    assert alert['confidence'] == 0.15


def test_ml_signal_to_alert_format_zero_risk():
    """Test conversion when risk is zero (stop == entry)."""
    ml_signal = {
        'ticker': 'GAZP',
        'entry_price': 100.0,
        'stop': 100.0,
        'take': 110.0,
        'signal_ts': pd.Timestamp('2025-01-02 10:30:00'),
    }
    alert = ml_signal_to_alert_format(ml_signal)
    assert alert['rr_ratio'] is None  # risk=0, so rr_ratio is None


def test_config_flag_default():
    """Test that ml_signal_source_enabled defaults to False."""
    from app.analytics.trading_config import ML_SIGNAL_SOURCE
    assert ML_SIGNAL_SOURCE['enabled'] is False


def test_config_getter_returns_dict():
    """Test that get_ml_signal_source_config returns a dict with expected keys."""
    from app.analytics.trading_config import get_ml_signal_source_config
    config = get_ml_signal_source_config()
    assert isinstance(config, dict)
    assert 'enabled' in config
    assert 'model_path' in config
    assert 'k_sl' in config
    assert 'rr' in config
    assert 'threshold' in config
    assert config['enabled'] is False  # default
