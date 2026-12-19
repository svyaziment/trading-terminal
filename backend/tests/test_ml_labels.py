"""Unit tests for backend/app/ml/labels.py.

Verifies:
1. Basic stop / take / timeout exits on controlled data.
2. Conservative tie-breaking (stop wins when both hit in one bar).
3. Gap handling: fill at open when bar opens beyond a barrier.
4. Session cutoff: bars at or after session_end_hour are ignored.
5. Correctness of gross_R, commission_R, net_R on known arithmetic.
6. Degenerate case: no bars in forward window -> no_bars + NaN.
7. compute_label_grid produces the expected cross product.
"""
from __future__ import annotations

import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np
import pandas as pd

from app.ml.labels import (
    compute_label,
    compute_label_grid,
    _EXIT_STOP,
    _EXIT_TAKE,
    _EXIT_TIMEOUT,
    _EXIT_NO_BARS,
)


def _make_df(rows):
    """Build a 1m DataFrame from a list of (timestamp, o, h, l, c) tuples."""
    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close"])
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    return df


class TestStopTake:
    def test_stop_fires(self):
        # Entry 100, sl=99 (distance 1), tp=103 (distance 3). Second bar dips to 98.9 -> stop.
        df = _make_df([
            ("2026-01-02 10:00", 100.0, 100.5, 99.5, 100.0),
            ("2026-01-02 10:01", 100.0, 100.1, 98.9, 99.2),
        ])
        r = compute_label(df, 0, sl_distance=1.0, tp_distance=3.0)
        assert r["exit_reason"] == _EXIT_STOP
        assert r["exit_price"] == 99.0  # filled at barrier
        assert r["bars_held"] == 1

    def test_take_fires(self):
        df = _make_df([
            ("2026-01-02 10:00", 100.0, 100.5, 99.5, 100.0),
            ("2026-01-02 10:01", 100.1, 103.1, 100.0, 103.0),
        ])
        r = compute_label(df, 0, sl_distance=1.0, tp_distance=3.0)
        assert r["exit_reason"] == _EXIT_TAKE
        assert r["exit_price"] == 103.0

    def test_timeout(self):
        # Three calm bars, neither barrier hit.
        df = _make_df([
            ("2026-01-02 10:00", 100.0, 100.3, 99.8, 100.0),
            ("2026-01-02 10:01", 100.0, 100.3, 99.8, 100.1),
            ("2026-01-02 10:02", 100.1, 100.4, 99.9, 100.2),
            ("2026-01-02 10:03", 100.2, 100.5, 100.0, 100.4),
        ])
        r = compute_label(df, 0, sl_distance=1.0, tp_distance=3.0, horizon_bars=3)
        assert r["exit_reason"] == _EXIT_TIMEOUT
        assert r["exit_price"] == 100.4
        assert r["bars_held"] == 3

    def test_stop_wins_on_tie(self):
        # Both barriers hit in one bar (low<=sl AND high>=tp).
        df = _make_df([
            ("2026-01-02 10:00", 100.0, 100.2, 99.8, 100.0),
            ("2026-01-02 10:01", 100.0, 103.5, 98.5, 101.0),
        ])
        r = compute_label(df, 0, sl_distance=1.0, tp_distance=3.0, stop_wins_on_tie=True)
        assert r["exit_reason"] == _EXIT_STOP
        assert r["exit_price"] == 99.0


class TestGaps:
    def test_gap_down_through_stop(self):
        # Open below sl -> fill at open, not at barrier.
        df = _make_df([
            ("2026-01-02 10:00", 100.0, 100.2, 99.8, 100.0),
            ("2026-01-02 10:01", 97.0, 97.5, 96.5, 97.0),  # opens at 97, below sl=99
        ])
        r = compute_label(df, 0, sl_distance=1.0, tp_distance=3.0)
        assert r["exit_reason"] == _EXIT_STOP
        assert r["exit_price"] == 97.0, "gap must fill at open, not at barrier"

    def test_gap_up_through_take(self):
        df = _make_df([
            ("2026-01-02 10:00", 100.0, 100.2, 99.8, 100.0),
            ("2026-01-02 10:01", 105.0, 106.0, 104.5, 105.5),  # opens at 105, above tp=103
        ])
        r = compute_label(df, 0, sl_distance=1.0, tp_distance=3.0)
        assert r["exit_reason"] == _EXIT_TAKE
        assert r["exit_price"] == 105.0, "gap must fill at open, not at barrier"


class TestSession:
    def test_session_cutoff(self):
        # Decision at 18:59, next bar is 19:00 (out of session). Timeout at decision bar.
        df = _make_df([
            ("2026-01-02 18:59", 100.0, 100.2, 99.8, 100.0),
            ("2026-01-02 19:00", 100.1, 100.5, 100.0, 100.4),
        ])
        r = compute_label(df, 0, sl_distance=1.0, tp_distance=3.0, session_end_hour=19)
        assert r["exit_reason"] == _EXIT_NO_BARS, "bar at 19:00 is out of session"
        assert r["bars_held"] == 0
        assert np.isnan(r["net_R"])

    def test_session_cutoff_partial(self):
        # Decision at 18:58, one in-session bar, then 19:00 cuts off.
        df = _make_df([
            ("2026-01-02 18:58", 100.0, 100.2, 99.8, 100.0),
            ("2026-01-02 18:59", 100.0, 100.3, 99.9, 100.1),
            ("2026-01-02 19:00", 100.1, 103.5, 100.0, 103.5),  # would hit take, but out of session
        ])
        r = compute_label(df, 0, sl_distance=1.0, tp_distance=3.0, session_end_hour=19)
        assert r["exit_reason"] == _EXIT_TIMEOUT
        assert r["exit_price"] == 100.1  # 18:59 close
        assert r["bars_held"] == 1


class TestArithmetic:
    def test_gross_and_net_on_take(self):
        df = _make_df([
            ("2026-01-02 10:00", 100.0, 100.2, 99.8, 100.0),
            ("2026-01-02 10:01", 100.1, 103.1, 100.0, 103.0),
        ])
        # sl=1, tp=3 -> RR=3. Take hit -> gross_R = (103-100)/1 = 3.
        # sl_distance_pct = 1/100 * 100 = 1.0%. commission_R = 0.06 / 1.0 = 0.06 R.
        # net_R = 3 - 0.06 = 2.94.
        r = compute_label(df, 0, sl_distance=1.0, tp_distance=3.0, commission_pct=0.06)
        assert abs(r["gross_R"] - 3.0) < 1e-12
        assert abs(r["commission_R"] - 0.06) < 1e-12
        assert abs(r["net_R"] - 2.94) < 1e-12

    def test_gross_and_net_on_stop(self):
        df = _make_df([
            ("2026-01-02 10:00", 100.0, 100.2, 99.8, 100.0),
            ("2026-01-02 10:01", 100.0, 100.1, 98.9, 99.2),
        ])
        # sl=1 -> gross_R = (99-100)/1 = -1. commission_R = 0.06. net_R = -1.06.
        r = compute_label(df, 0, sl_distance=1.0, tp_distance=3.0, commission_pct=0.06)
        assert abs(r["gross_R"] - (-1.0)) < 1e-12
        assert abs(r["net_R"] - (-1.06)) < 1e-12

    def test_timeout_gross_r(self):
        df = _make_df([
            ("2026-01-02 10:00", 100.0, 100.2, 99.8, 100.0),
            ("2026-01-02 10:01", 100.0, 100.3, 99.9, 100.5),
        ])
        # timeout at 100.5, sl=1 -> gross_R = 0.5.
        r = compute_label(df, 0, sl_distance=1.0, tp_distance=3.0, horizon_bars=1)
        assert r["exit_reason"] == _EXIT_TIMEOUT
        assert abs(r["gross_R"] - 0.5) < 1e-12


class TestDegenerate:
    def test_decision_at_last_row(self):
        df = _make_df([
            ("2026-01-02 10:00", 100.0, 100.2, 99.8, 100.0),
        ])
        r = compute_label(df, 0, sl_distance=1.0, tp_distance=3.0)
        assert r["exit_reason"] == _EXIT_NO_BARS
        assert np.isnan(r["net_R"])

    def test_invalid_inputs(self):
        df = _make_df([("2026-01-02 10:00", 100.0, 100.2, 99.8, 100.0)])
        try:
            compute_label(df, 5, 1.0, 3.0)
            assert False, "expected IndexError"
        except IndexError:
            pass
        try:
            compute_label(df, 0, -1.0, 3.0)
            assert False, "expected ValueError"
        except ValueError:
            pass


class TestGrid:
    def test_grid_shape(self):
        df = _make_df([
            ("2026-01-02 10:00", 100.0, 100.2, 99.8, 100.0),
            ("2026-01-02 10:01", 100.0, 103.1, 99.9, 103.0),  # take at RR=3
        ])
        atr = [0.5]
        out = compute_label_grid(
            df,
            decision_indices=[0],
            atr_at_decisions=atr,
            k_sl=1.0,
            rr_values=(1.5, 2.0, 3.0),
            horizon_bars=1,
        )
        assert len(out) == 3
        assert sorted(out["rr"].tolist()) == [1.5, 2.0, 3.0]
        # For all three RRs, take should fire on the second bar.
        for _, row in out.iterrows():
            assert row["exit_reason"] == _EXIT_TAKE
            assert row["atr"] == 0.5
            assert row["k_sl"] == 1.0
            assert abs(row["sl_distance"] - 0.5) < 1e-12

    def test_grid_skips_bad_atr(self):
        df = _make_df([
            ("2026-01-02 10:00", 100.0, 100.2, 99.8, 100.0),
            ("2026-01-02 10:01", 100.0, 100.3, 99.9, 100.1),
        ])
        out = compute_label_grid(
            df,
            decision_indices=[0, 0, 0],
            atr_at_decisions=[0.5, np.nan, -1.0],
            rr_values=(2.0,),
            horizon_bars=1,
        )
        # Only the first (valid ATR) should produce rows.
        assert len(out) == 1


def run_all_tests():
    test_classes = [TestStopTake, TestGaps, TestSession, TestArithmetic, TestDegenerate, TestGrid]
    total = passed = failed = 0
    errors = []
    for cls in test_classes:
        inst = cls()
        for name in sorted(m for m in dir(inst) if m.startswith("test_")):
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
    print("=" * 60)
    return failed == 0


if __name__ == "__main__":
    success = run_all_tests()
    sys.exit(0 if success else 1)
