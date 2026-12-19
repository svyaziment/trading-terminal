"""Unit tests for backend/app/ml/indicators.py.

Verifies:
1. Correctness of indicator computations against known values.
2. Causality (no lookahead): changing future data must not affect past values.
3. Edge cases: empty series, single element, all-same values.
"""
from __future__ import annotations

import sys
import os

# Ensure backend is importable
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import numpy as np
import pandas as pd

from app.ml.indicators import (
    sma, ema, true_range, atr, rsi, macd, bollinger, returns, volume_features,
)


def _make_series(n=100, seed=42):
    """Create a synthetic price series for testing."""
    rng = np.random.default_rng(seed)
    returns_arr = rng.normal(0, 0.01, n)
    prices = 100 * np.exp(np.cumsum(returns_arr))
    return pd.Series(prices, name='close')


def _make_ohlcv(n=100, seed=42):
    """Create synthetic OHLCV data."""
    close = _make_series(n, seed)
    rng = np.random.default_rng(seed + 1)
    spread = rng.uniform(0.001, 0.01, n)
    high = close * (1 + spread)
    low = close * (1 - spread)
    open_ = low + (high - low) * rng.uniform(0.2, 0.8, n)
    volume = pd.Series(rng.integers(1000, 100000, n).astype(float))
    return high, low, open_, close, volume


class TestSMA:
    def test_basic(self):
        s = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0])
        result = sma(s, 3)
        assert np.isnan(result.iloc[0])
        assert np.isnan(result.iloc[1])
        assert abs(result.iloc[2] - 2.0) < 1e-10
        assert abs(result.iloc[3] - 3.0) < 1e-10
        assert abs(result.iloc[4] - 4.0) < 1e-10

    def test_window_1(self):
        s = pd.Series([10.0, 20.0, 30.0])
        result = sma(s, 1)
        pd.testing.assert_series_equal(result, s)

    def test_invalid_window(self):
        try:
            sma(pd.Series([1.0]), 0)
            assert False, "Should have raised ValueError"
        except ValueError:
            pass


class TestEMA:
    def test_convergence(self):
        # EMA of constant series should equal the constant
        s = pd.Series([5.0] * 50)
        result = ema(s, 10)
        assert abs(result.iloc[-1] - 5.0) < 1e-10

    def test_responsiveness(self):
        # EMA should respond to price changes faster than SMA
        s = pd.Series([100.0] * 20 + [110.0] * 20)
        ema_result = ema(s, 10)
        sma_result = sma(s, 10)
        # After the jump, EMA should be closer to 110 than SMA
        idx = 25  # 5 bars after the jump
        assert ema_result.iloc[idx] > sma_result.iloc[idx]


class TestRSI:
    def test_range(self):
        close = _make_series(200)
        result = rsi(close, 14)
        valid = result.dropna()
        assert (valid >= 0).all(), f"RSI below 0: {valid.min()}"
        assert (valid <= 100).all(), f"RSI above 100: {valid.max()}"

    def test_all_gains(self):
        # Monotonically increasing prices -> RSI should approach 100
        s = pd.Series(np.arange(1.0, 51.0))
        result = rsi(s, 14)
        assert result.iloc[-1] > 95.0

    def test_all_losses(self):
        # Monotonically decreasing prices -> RSI should approach 0
        s = pd.Series(np.arange(50.0, 0.0, -1.0))
        result = rsi(s, 14)
        assert result.iloc[-1] < 5.0

    def test_warmup_nan(self):
        s = pd.Series(np.random.default_rng(1).uniform(90, 110, 30))
        result = rsi(s, 14)
        # First `period` values should be NaN (min_periods=period)
        assert result.iloc[:13].isna().all()


class TestMACD:
    def test_columns(self):
        close = _make_series(100)
        result = macd(close)
        assert list(result.columns) == ['macd', 'signal', 'histogram']

    def test_histogram_identity(self):
        close = _make_series(100)
        result = macd(close)
        # histogram = macd - signal
        diff = (result['histogram'] - (result['macd'] - result['signal'])).abs()
        assert (diff.dropna() < 1e-10).all()

    def test_flat_market(self):
        # In a flat market, MACD should converge to 0
        s = pd.Series([100.0] * 100)
        result = macd(s)
        assert abs(result['macd'].iloc[-1]) < 1e-10


class TestBollinger:
    def test_columns(self):
        close = _make_series(100)
        result = bollinger(close)
        expected = ['middle', 'upper', 'lower', 'width', 'position']
        assert list(result.columns) == expected

    def test_band_ordering(self):
        close = _make_series(200)
        result = bollinger(close)
        valid = result.dropna()
        assert (valid['upper'] >= valid['middle']).all()
        assert (valid['middle'] >= valid['lower']).all()

    def test_position_range(self):
        # Position should typically be in [0, 1] for normal data
        close = _make_series(500, seed=7)
        result = bollinger(close)
        valid = result['position'].dropna()
        # Most values should be in [0, 1], but extremes can exceed
        in_range = ((valid >= -0.5) & (valid <= 1.5)).mean()
        assert in_range > 0.9, f"Only {in_range:.1%} of positions in expected range"


class TestATR:
    def test_positive(self):
        high, low, open_, close, _ = _make_ohlcv(200)
        result = atr(high, low, close, 14)
        valid = result.dropna()
        assert (valid > 0).all(), "ATR should be positive"

    def test_warmup(self):
        high, low, open_, close, _ = _make_ohlcv(50)
        result = atr(high, low, close, 14)
        assert result.iloc[:13].isna().all()


class TestReturns:
    def test_columns(self):
        close = _make_series(100)
        result = returns(close, [1, 5, 15])
        assert list(result.columns) == ['ret_1', 'ret_5', 'ret_15']

    def test_ret_1(self):
        s = pd.Series([100.0, 110.0, 99.0])
        result = returns(s, [1])
        assert abs(result['ret_1'].iloc[1] - 0.10) < 1e-10
        assert abs(result['ret_1'].iloc[2] - (-0.10)) < 1e-10


class TestVolumeFeatures:
    def test_columns(self):
        _, _, _, _, volume = _make_ohlcv(100)
        result = volume_features(volume, [20, 60])
        expected = ['vol_ratio_20', 'vol_z_20', 'vol_ratio_60', 'vol_z_60']
        assert list(result.columns) == expected


class TestCausality:
    """Critical test: changing future data must NOT affect past indicator values."""

    def test_rsi_no_lookahead(self):
        close = _make_series(200, seed=99)
        rsi_original = rsi(close, 14)

        # Modify the last 50 values
        modified = close.copy()
        modified.iloc[150:] = modified.iloc[150:] * 2.0

        rsi_modified = rsi(modified, 14)

        # Values before index 150 must be identical
        pd.testing.assert_series_equal(
            rsi_original.iloc[:150],
            rsi_modified.iloc[:150],
            check_names=False,
        )

    def test_sma_no_lookahead(self):
        close = _make_series(200, seed=88)
        sma_original = sma(close, 20)

        modified = close.copy()
        modified.iloc[100:] = 999.0

        sma_modified = sma(modified, 20)

        # Values before index 100 must be identical
        pd.testing.assert_series_equal(
            sma_original.iloc[:100],
            sma_modified.iloc[:100],
            check_names=False,
        )

    def test_atr_no_lookahead(self):
        high, low, open_, close, _ = _make_ohlcv(200, seed=77)
        atr_original = atr(high, low, close, 14)

        # Modify future data
        high_mod = high.copy()
        low_mod = low.copy()
        close_mod = close.copy()
        high_mod.iloc[120:] *= 3.0
        low_mod.iloc[120:] *= 0.5
        close_mod.iloc[120:] *= 2.0

        atr_modified = atr(high_mod, low_mod, close_mod, 14)

        # Values before index 120 must be identical
        pd.testing.assert_series_equal(
            atr_original.iloc[:120],
            atr_modified.iloc[:120],
            check_names=False,
        )

    def test_macd_no_lookahead(self):
        close = _make_series(200, seed=66)
        macd_original = macd(close)

        modified = close.copy()
        modified.iloc[140:] = modified.iloc[140:] * 0.5

        macd_modified = macd(modified)

        pd.testing.assert_series_equal(
            macd_original['macd'].iloc[:140],
            macd_modified['macd'].iloc[:140],
            check_names=False,
        )


def run_all_tests():
    """Run all tests without pytest dependency."""
    test_classes = [
        TestSMA, TestEMA, TestRSI, TestMACD, TestBollinger,
        TestATR, TestReturns, TestVolumeFeatures, TestCausality,
    ]
    total = 0
    passed = 0
    failed = 0
    errors = []

    for cls in test_classes:
        instance = cls()
        methods = [m for m in dir(instance) if m.startswith('test_')]
        for method_name in sorted(methods):
            total += 1
            try:
                getattr(instance, method_name)()
                passed += 1
                print(f"  PASS {cls.__name__}.{method_name}")
            except Exception as e:
                failed += 1
                errors.append(f"  FAIL {cls.__name__}.{method_name}: {e}")
                print(f"  FAIL {cls.__name__}.{method_name}: {e}")

    print(f"\n{'='*60}")
    print(f"Results: {passed}/{total} passed, {failed} failed")
    if errors:
        print("\nFailures:")
        for e in errors:
            print(e)
    print(f"{'='*60}")
    return failed == 0


if __name__ == '__main__':
    success = run_all_tests()
    sys.exit(0 if success else 1)
