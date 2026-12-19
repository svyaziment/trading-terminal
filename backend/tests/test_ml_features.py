"""Unit tests for backend/app/ml/features.py.

Focus:
1. Aggregation correctness (OHLCV folding into HTF bars).
2. AS-OF correctness: a decision must never see an HTF bar whose window has
   not fully elapsed (the critical leakage guard).
3. Full feature-vector assembly.
"""
from __future__ import annotations

import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import numpy as np
import pandas as pd

from app.ml.features import (
    TIMEFRAME_DELTAS,
    aggregate_1m_to_htf,
    compute_htf_indicators,
    compute_1m_features,
    compute_calendar_features,
    get_last_closed_htf_bar,
    build_features_as_of,
)


def _make_1m(ticker='SBER', n_hours=12, start='2025-01-15 10:00:00', seed=42):
    """Synthetic 1-minute candles for one ticker."""
    rng = np.random.default_rng(seed)
    ts = pd.date_range(start=start, periods=n_hours * 60, freq='1min')
    rets = rng.normal(0, 0.0005, len(ts))
    close = 100 * np.exp(np.cumsum(rets))
    spread = rng.uniform(0.0002, 0.001, len(ts))
    high = close * (1 + spread)
    low = close * (1 - spread)
    open_ = low + (high - low) * rng.uniform(0.2, 0.8, len(ts))
    volume = rng.integers(1000, 50000, len(ts)).astype(float)
    return pd.DataFrame({
        'ticker': ticker, 'timestamp': ts, 'open': open_,
        'high': high, 'low': low, 'close': close, 'volume': volume,
    })


class TestAggregation:
    def test_4h_boundaries(self):
        df = _make_1m(n_hours=9)  # 10:00 .. 18:59
        agg = aggregate_1m_to_htf(df, '4h')
        # Bars should start at 08:00 and 12:00 (floor of 10:00 and 14:00+)
        starts = sorted(agg['htf_ts'].unique())
        assert all(s.hour % 4 == 0 and s.minute == 0 for s in starts), \
            f"4h bars not aligned: {starts}"

    def test_ohlc_folding(self):
        df = _make_1m(n_hours=1)  # single 1h bar
        agg = aggregate_1m_to_htf(df, '1h')
        assert len(agg) == 1, f"Expected 1 bar, got {len(agg)}"
        bar = agg.iloc[0]
        assert bar['open'] == df.iloc[0]['open']
        assert bar['close'] == df.iloc[-1]['close']
        assert bar['high'] == df['high'].max()
        assert bar['low'] == df['low'].min()
        assert bar['volume'] == df['volume'].sum()
        assert bar['n_1m_bars'] == 60

    def test_multi_ticker(self):
        a = _make_1m('SBER', n_hours=2)
        b = _make_1m('GAZP', n_hours=2, seed=7)
        agg = aggregate_1m_to_htf(pd.concat([a, b], ignore_index=True), '1h')
        assert set(agg['ticker'].unique()) == {'SBER', 'GAZP'}
        assert len(agg) == 4  # 2 tickers x 2 hours


class TestAsOf:
    """Critical: decisions must not see unclosed HTF bars."""

    def test_bar_not_visible_before_close(self):
        df = _make_1m(n_hours=5)  # 10:00 .. 14:59
        agg = aggregate_1m_to_htf(df, '1h')
        agg = compute_htf_indicators(agg)

        # The 10:00 bar closes at 11:00. At 10:59 it must NOT be visible.
        bar = get_last_closed_htf_bar(agg, pd.Timestamp('2025-01-15 10:59:00'), '1h')
        assert bar is None, "Bar 10:00 visible before it closed at 11:00 - LOOKAHEAD!"

    def test_bar_visible_exactly_at_close(self):
        df = _make_1m(n_hours=5)
        agg = compute_htf_indicators(aggregate_1m_to_htf(df, '1h'))

        # At exactly 11:00 the 10:00 bar has just closed -> visible.
        bar = get_last_closed_htf_bar(agg, pd.Timestamp('2025-01-15 11:00:00'), '1h')
        assert bar is not None, "Bar 10:00 should be visible at 11:00"
        assert bar['htf_ts'] == pd.Timestamp('2025-01-15 10:00:00')

    def test_most_recent_closed_bar(self):
        df = _make_1m(n_hours=5)
        agg = compute_htf_indicators(aggregate_1m_to_htf(df, '1h'))

        # At 13:30, closed bars are 10:00, 11:00, 12:00 (13:00 not closed yet).
        bar = get_last_closed_htf_bar(agg, pd.Timestamp('2025-01-15 13:30:00'), '1h')
        assert bar['htf_ts'] == pd.Timestamp('2025-01-15 12:00:00'), \
            f"Expected 12:00 bar, got {bar['htf_ts']}"

    def test_4h_as_of(self):
        df = _make_1m(n_hours=10)  # 10:00 .. 19:59
        agg = compute_htf_indicators(aggregate_1m_to_htf(df, '4h'))

        # 08:00 4h bar closes at 12:00. At 11:59 not visible; at 12:00 visible.
        assert get_last_closed_htf_bar(agg, pd.Timestamp('2025-01-15 11:59:00'), '4h') is None
        bar = get_last_closed_htf_bar(agg, pd.Timestamp('2025-01-15 12:00:00'), '4h')
        assert bar is not None and bar['htf_ts'] == pd.Timestamp('2025-01-15 08:00:00')

    def test_future_change_does_not_affect_past_features(self):
        """Mutating candles AFTER decision_ts must not change features AT decision_ts."""
        df = _make_1m(n_hours=8)
        decision_ts = pd.Timestamp('2025-01-15 13:30:00')

        f1 = compute_1m_features(df)
        agg1 = compute_htf_indicators(aggregate_1m_to_htf(f1, '1h'))
        vec1 = build_features_as_of(f1, {'1h': agg1}, decision_ts, 'SBER', ['1h'])

        # Corrupt everything after 13:30
        df2 = df.copy()
        df2.loc[df2['timestamp'] > decision_ts, 'close'] *= 5.0
        df2.loc[df2['timestamp'] > decision_ts, 'high'] *= 5.0

        f2 = compute_1m_features(df2)
        agg2 = compute_htf_indicators(aggregate_1m_to_htf(f2, '1h'))
        vec2 = build_features_as_of(f2, {'1h': agg2}, decision_ts, 'SBER', ['1h'])

        common = set(vec1) & set(vec2)
        assert common, "No common features to compare"
        for k in sorted(common):
            v1, v2 = vec1[k], vec2[k]
            if pd.isna(v1) and pd.isna(v2):
                continue
            assert v1 == v2, f"Feature {k} changed by future data: {v1} != {v2} - LOOKAHEAD!"


class TestCalendar:
    def test_values(self):
        ts = pd.Timestamp('2025-01-15 13:30:00')  # Wednesday
        f = compute_calendar_features(ts)
        assert f['minutes_since_open'] == 13 * 60 + 30
        assert f['dow'] == 2  # Wednesday = 2 (Mon=0)
        assert -1.0 <= f['tod_sin'] <= 1.0
        assert -1.0 <= f['tod_cos'] <= 1.0


class TestBuildVector:
    def test_full_vector_has_expected_groups(self):
        df = _make_1m(n_hours=8)
        f1m = compute_1m_features(df)
        htf = {
            tf: compute_htf_indicators(aggregate_1m_to_htf(f1m, tf))
            for tf in ['30min', '1h', '4h']
        }
        decision_ts = pd.Timestamp('2025-01-15 15:30:00')
        vec = build_features_as_of(f1m, htf, decision_ts, 'SBER')

        keys = set(vec)
        assert any(k.startswith('1m_') for k in keys), "Missing 1m features"
        assert any(k.startswith('30min_') for k in keys), "Missing 30min features"
        assert any(k.startswith('1h_') for k in keys), "Missing 1h features"
        assert any(k.startswith('4h_') for k in keys), "Missing 4h features"
        assert 'tod_sin' in keys and 'dow' in keys, "Missing calendar features"

    def test_no_raw_price_columns(self):
        df = _make_1m(n_hours=6)
        f1m = compute_1m_features(df)
        htf = {'1h': compute_htf_indicators(aggregate_1m_to_htf(f1m, '1h'))}
        vec = build_features_as_of(f1m, htf, pd.Timestamp('2025-01-15 14:30:00'), 'SBER')
        for k in vec:
            base = k.split('_', 1)[-1]
            assert base not in ('open', 'high', 'low', 'close', 'volume'), \
                f"Raw price column leaked into features: {k}"


def run_all_tests():
    test_classes = [TestAggregation, TestAsOf, TestCalendar, TestBuildVector]
    total = passed = failed = 0
    errors = []
    for cls in test_classes:
        inst = cls()
        for name in sorted(m for m in dir(inst) if m.startswith('test_')):
            total += 1
            try:
                getattr(inst, name)()
                passed += 1
                print(f"  PASS {cls.__name__}.{name}")
            except Exception as e:
                failed += 1
                errors.append(f"  FAIL {cls.__name__}.{name}: {e}")
                print(f"  FAIL {cls.__name__}.{name}: {e}")
    print(f"\n{'='*60}\nResults: {passed}/{total} passed, {failed} failed")
    for e in errors:
        print(e)
    print('='*60)
    return failed == 0


if __name__ == '__main__':
    success = run_all_tests()
    sys.exit(0 if success else 1)
