"""Issue #228 Step 4b: synthetic tests for the levels_build causality contract.

No DB access. Runs as a plain script (python tests/test_levels_build.py) and is
also pytest-compatible (test_* functions with plain asserts).

Fixtures use BOTH observed bar-labeling conventions:
  * midnight-labeled daily bars (i225_1d): bar 00:00, minutes 10:00..17:59
  * open-labeled 4h bars (i225_4h): bar 08/12/16:00, minutes 08:00..19:59
"""
from __future__ import annotations

import hashlib
import sys
import traceback
from pathlib import Path

sys.dont_write_bytecode = True

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
import levels_build as lb

ROOT = lb.find_root()
LE = lb.levels_engine(ROOT)

# Recorded in the Step-0 snapshot. A mismatch means the engine differs from the
# snapshot we reasoned about -- reported loudly, never silently "fixed".
ENGINE_SHA = {
    "backend/app/analytics/levels_engine.py":
        "d56f905033a1578af6dd323efe2dc7d16c9f7fe35dd223ec291251b0165101a7",
    "backend/app/analytics/strategy_engine.py":
        "2500f8ee1ddd16b78348a0ecfa71eaa8865f00e66def58fa3535dd58f0f1453e",
}

REGISTERED = []


def reg(fn):
    REGISTERED.append(fn)
    return fn


def _weekdays(n, start="2024-01-01"):
    out, d = [], pd.Timestamp(start)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += pd.Timedelta(days=1)
    return out


def _minutes(days, start_min=600, end_min=1080, overrides=None):
    ts = []
    for k, d in enumerate(days):
        e = (overrides or {}).get(k, end_min)
        ts.extend(list(pd.date_range(d + pd.Timedelta(minutes=start_min),
                                     d + pd.Timedelta(minutes=e),
                                     freq="1min", inclusive="left")))
    return pd.DataFrame({"timestamp": pd.to_datetime(ts), "open": 100.0,
                         "high": 100.0, "low": 100.0, "close": 100.0})


SW_H = [100, 102, 110, 104, 102, 100, 98, 96, 94, 92, 90, 88, 86, 84]
SW_L = [96, 98, 106, 100, 98, 96, 94, 90, 86, 88, 90, 92, 94, 96]


def swing_tf(nan_idx=(), atr=None):
    """14 midnight-labeled daily bars. With w=2 exactly two fractals:
    resistance 110 defined at i=2 (avail i=4), support 86 defined at i=8 (avail i=10)."""
    days = _weekdays(14)
    a = list(atr) if atr is not None else [1.0] * 14
    for i in nan_idx:
        a[i] = float("nan")
    df = pd.DataFrame({"timestamp": pd.to_datetime(days),
                       "open": [x + 0.1 for x in SW_L], "high": SW_H, "low": SW_L,
                       "close": [x - 0.1 for x in SW_H], "atr": a})
    return df, days


def impulse_tf():
    days = _weekdays(10)
    o = [100.0] * 10; c = [100.2] * 10; h = [100.5] * 10; l = [99.5] * 10
    o[4], c[4], h[4], l[4] = 100.0, 105.0, 105.2, 99.8   # green impulse -> support 100
    o[6], c[6], h[6], l[6] = 105.0, 100.0, 105.2, 99.8   # red impulse -> resistance 105
    df = pd.DataFrame({"timestamp": pd.to_datetime(days), "open": o, "high": h,
                       "low": l, "close": c, "atr": [1.0] * 10})
    return df, days


def h4_tf():
    days = _weekdays(4)
    ts = [d + pd.Timedelta(hours=hh) for d in days for hh in (8, 12, 16)]
    n = len(ts)
    df = pd.DataFrame({"timestamp": pd.to_datetime(ts),
                       "open": [100.0] * n, "high": [101.0] * n,
                       "low": [99.0] * n, "close": [100.5] * n,
                       "atr": [float(i + 1) for i in range(n)]})
    return df, days


# --- nominal spacing -------------------------------------------------------
@reg
def test_nominal_delta_daily():
    tf, _ = swing_tf()
    assert lb.nominal_delta(tf) == pd.Timedelta(days=1)


@reg
def test_nominal_delta_4h():
    tf, _ = h4_tf()
    assert lb.nominal_delta(tf) == pd.Timedelta(hours=4)


# --- empirical bar close map ----------------------------------------------
@reg
def test_close_map_midnight_daily():
    tf, days = swing_tf()
    cm, rep = lb.bar_close_map(tf, _minutes(days))
    assert cm[pd.Timestamp(days[0])] == days[0] + pd.Timedelta(hours=18)
    assert rep["fallback"] == 0 and rep["bars"] == 14


@reg
def test_close_map_open_4h():
    tf, days = h4_tf()
    cm, rep = lb.bar_close_map(tf, _minutes(days, 480, 1200))
    ts0 = pd.Timestamp(tf["timestamp"].iloc[0])
    assert cm[ts0] == ts0 + pd.Timedelta(hours=4)
    assert rep["fallback"] == 0


@reg
def test_close_map_short_session_is_earlier_than_delta():
    tf, days = h4_tf()
    m = _minutes(days, 480, 1200, overrides={2: 958})   # day 2 ends 15:58
    cm, _ = lb.bar_close_map(tf, m)
    bar = days[2] + pd.Timedelta(hours=12)
    assert cm[bar] == days[2] + pd.Timedelta(minutes=958)
    assert cm[bar] < bar + pd.Timedelta(hours=4)


@reg
def test_close_map_empty_bucket_fallback_is_reported():
    tf, days = h4_tf()
    keep = [d for k, d in enumerate(days) if k != 1]
    cm, rep = lb.bar_close_map(tf, _minutes(keep, 480, 1200))
    assert rep["fallback"] == 3 and rep["mapped"] == 9
    bar = days[1] + pd.Timedelta(hours=8)
    assert cm[bar] == bar + pd.Timedelta(hours=4)


@reg
def test_close_map_monotonic():
    tf, days = swing_tf()
    _, rep = lb.bar_close_map(tf, _minutes(days))
    assert rep["monotonic_close"] is True


# --- L2: last CLOSED bar, never the forming one ---------------------------
@reg
def test_last_closed_excludes_forming_bar():
    tf, days = swing_tf(atr=[float(i + 1) for i in range(14)])
    cm, _ = lb.bar_close_map(tf, _minutes(days))
    axis, atr, _ = lb.last_closed_axis(tf, cm)
    t = np.array([np.datetime64(days[5] + pd.Timedelta(hours=12))])
    got = lb.last_closed_at(t, axis, atr)
    assert got[0] == 5.0, got          # bar 4 closed, bar 5 still forming


@reg
def test_last_closed_exact_boundary_counts():
    tf, days = swing_tf(atr=[float(i + 1) for i in range(14)])
    cm, _ = lb.bar_close_map(tf, _minutes(days))
    axis, atr, _ = lb.last_closed_axis(tf, cm)
    t = np.array([np.datetime64(days[5] + pd.Timedelta(hours=18))])
    assert lb.last_closed_at(t, axis, atr)[0] == 6.0


@reg
def test_last_closed_before_first_close_is_nan():
    tf, days = swing_tf()
    cm, _ = lb.bar_close_map(tf, _minutes(days))
    axis, atr, _ = lb.last_closed_axis(tf, cm)
    t = np.array([np.datetime64(days[0] + pd.Timedelta(hours=10))])
    assert np.isnan(lb.last_closed_at(t, axis, atr)[0])


# --- L1: availability ------------------------------------------------------
@reg
def test_swing_availability_uses_confirming_bar_close():
    tf, days = swing_tf()
    cm, _ = lb.bar_close_map(tf, _minutes(days))
    raw = lb.build_levels_raw(LE, tf, "swing", swing_window=2)
    assert len(raw) == 2, raw
    out, rep = lb.apply_causality(raw, tf, cm, "swing", swing_window=2)
    sup = out[out["type"] == "support"].iloc[0]
    assert sup["available_from_ts_raw"] == pd.Timestamp(days[10])
    assert sup["available_from_ts"] == days[10] + pd.Timedelta(hours=18)
    assert rep["negative_lag"] == 0


@reg
def test_impulse_availability_uses_own_bar_close():
    tf, days = impulse_tf()
    cm, _ = lb.bar_close_map(tf, _minutes(days))
    raw = lb.build_levels_raw(LE, tf, "impulse")
    assert len(raw) == 2, raw
    out, rep = lb.apply_causality(raw, tf, cm, "impulse")
    row = out[out["defined_ts"] == pd.Timestamp(days[4])].iloc[0]
    assert row["available_from_ts_raw"] == pd.Timestamp(days[4])
    assert row["available_from_ts"] == days[4] + pd.Timedelta(hours=18)
    assert rep["negative_lag"] == 0


@reg
def test_no_level_available_before_its_raw_availability():
    tf, days = swing_tf()
    cm, _ = lb.bar_close_map(tf, _minutes(days))
    raw = lb.build_levels_raw(LE, tf, "swing+impulse", swing_window=2)
    out, rep = lb.apply_causality(raw, tf, cm, "swing+impulse", swing_window=2)
    assert (out["available_from_ts"] >= out["available_from_ts_raw"]).all()
    assert rep["negative_lag"] == 0 and rep["min_lag_h"] > 0


# --- L4: full-series-median leak removed ----------------------------------
@reg
def test_l4_drops_levels_defined_without_atr():
    tf, days = swing_tf(nan_idx=(0, 1, 2))
    cm, _ = lb.bar_close_map(tf, _minutes(days))
    raw = lb.build_levels_raw(LE, tf, "swing", swing_window=2)
    assert len(raw) == 2
    out, rep = lb.apply_causality(raw, tf, cm, "swing", swing_window=2)
    assert rep["dropped_no_atr"] == 1, rep
    assert rep["out"] == 1
    assert (out["type"] == "support").all()


@reg
def test_l4_keeps_everything_when_atr_complete():
    tf, days = swing_tf()
    cm, _ = lb.bar_close_map(tf, _minutes(days))
    raw = lb.build_levels_raw(LE, tf, "swing", swing_window=2)
    out, rep = lb.apply_causality(raw, tf, cm, "swing", swing_window=2)
    assert rep["dropped_no_atr"] == 0 and rep["out"] == 2


# --- L3: zones untouched ---------------------------------------------------
@reg
def test_zones_keep_atr_at_definition():
    tf, days = swing_tf()
    cm, _ = lb.bar_close_map(tf, _minutes(days))
    raw = lb.build_levels_raw(LE, tf, "swing", swing_window=2)
    out, _ = lb.apply_causality(raw, tf, cm, "swing", swing_window=2)
    m = raw.set_index(["defined_ts", "level_price"])
    for _, r in out.iterrows():
        src = m.loc[(r["defined_ts"], r["level_price"])]
        assert abs(r["zone_lower"] - float(src["zone_lower"])) < 1e-12
        assert abs(r["zone_upper"] - float(src["zone_upper"])) < 1e-12
    sup = out[out["type"] == "support"].iloc[0]
    assert abs(sup["zone_lower"] - 85.5) < 1e-9
    assert abs(sup["zone_upper"] - 86.5) < 1e-9


# --- composition / tags / robustness --------------------------------------
@reg
def test_composition_parity():
    tf, days = swing_tf()
    keys = ["available_from_ts", "defined_ts", "level_price", "type", "method"]
    sw = lb.build_levels_raw(LE, tf, "swing", swing_window=2)
    im = lb.build_levels_raw(LE, tf, "impulse", swing_window=2)
    both = lb.build_levels_raw(LE, tf, "swing+impulse", swing_window=2)
    cat = pd.concat([sw, im], ignore_index=True).sort_values(keys).reset_index(drop=True)
    bb = both.sort_values(keys).reset_index(drop=True)
    assert cat[keys].equals(bb[keys])


@reg
def test_method_and_window_tags():
    tf, days = swing_tf()
    cm, _ = lb.bar_close_map(tf, _minutes(days))
    for meth, win in (("swing", 2), ("impulse", 0), ("swing+impulse", 2)):
        raw = lb.build_levels_raw(LE, tf, meth, swing_window=2)
        out, _ = lb.apply_causality(raw, tf, cm, meth, swing_window=2)
        assert (out["level_method"] == meth).all()
        assert (out["swing_window"] == win).all()


@reg
def test_empty_levels_frame_is_safe():
    tf, days = swing_tf()
    cm, _ = lb.bar_close_map(tf, _minutes(days))
    empty = lb.build_levels_raw(LE, tf, "impulse")
    empty = empty.iloc[0:0]
    out, rep = lb.apply_causality(empty, tf, cm, "impulse")
    assert len(out) == 0 and rep["out"] == 0
    for c in ("available_from_ts_raw", "lag_hours", "level_method", "swing_window"):
        assert c in out.columns


@reg
def test_determinism():
    tf, days = swing_tf()
    m = _minutes(days)
    cm1, _ = lb.bar_close_map(tf, m)
    cm2, _ = lb.bar_close_map(tf, m)
    a, _ = lb.apply_causality(lb.build_levels_raw(LE, tf, "swing+impulse", 2), tf, cm1,
                              "swing+impulse", 2)
    b, _ = lb.apply_causality(lb.build_levels_raw(LE, tf, "swing+impulse", 2), tf, cm2,
                              "swing+impulse", 2)
    pd.testing.assert_frame_equal(a, b)


@reg
def test_frozen_bounds():
    dates = [pd.Timestamp("2024-01-01").date(), pd.Timestamp("2024-01-02").date(),
             pd.Timestamp("2024-01-05").date()]
    lo, hi = lb.frozen_bounds(dates)
    assert lo == pd.Timestamp("2024-01-01")
    assert hi == pd.Timestamp("2024-01-06")


@reg
def test_window_tag_follows_argument_not_default():
    """Defect #37 guard: the tag records the window ACTUALLY used, not a constant."""
    tf, days = swing_tf()
    cm, _ = lb.bar_close_map(tf, _minutes(days))
    tags = []
    for w in (2, 3):
        raw = lb.build_levels_raw(LE, tf, "swing", swing_window=w)
        assert len(raw) >= 1, (w, len(raw))
        out, _ = lb.apply_causality(raw, tf, cm, "swing", swing_window=w)
        assert (out["swing_window"] == w).all()
        tags.append(int(out["swing_window"].iloc[0]))
    assert tags == [2, 3], tags


@reg
def test_window_tag_preregistered_10():
    """The grid uses window=10: exercise it on a fixture long enough for w=10."""
    n = 40
    days = _weekdays(n)
    lows = [100.0 + abs(i - 15) for i in range(n)]
    highs = [x + 4.0 for x in lows]
    tf = pd.DataFrame({"timestamp": pd.to_datetime(days),
                       "open": [x + 0.1 for x in lows], "high": highs, "low": lows,
                       "close": [x - 0.1 for x in highs], "atr": [1.0] * n})
    cm, _ = lb.bar_close_map(tf, _minutes(days))
    raw = lb.build_levels_raw(LE, tf, "swing", swing_window=10)
    assert len(raw) >= 1, len(raw)
    out, rep = lb.apply_causality(raw, tf, cm, "swing", swing_window=10)
    assert (out["swing_window"] == 10).all()
    assert (out["level_method"] == "swing").all()
    assert rep["dropped_no_atr"] == 0
    raw_i = lb.build_levels_raw(LE, tf, "impulse", swing_window=10)
    out_i, _ = lb.apply_causality(raw_i, tf, cm, "impulse", swing_window=10)
    assert len(out_i) >= 1
    assert (out_i["swing_window"] == 0).all()


def main():
    print("engine integrity (vs Step-0 snapshot):")
    for rel, want in ENGINE_SHA.items():
        p = ROOT / rel
        got = hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else "MISSING"
        print("  %s %s got=%s" % ("MATCH" if got == want else "MISMATCH", rel, got))
    passed, failed = 0, []
    for fn in REGISTERED:
        try:
            fn()
            passed += 1
            print("PASS %s" % fn.__name__, flush=True)
        except Exception as e:
            failed.append(fn.__name__)
            print("FAIL %s: %s: %s" % (fn.__name__, type(e).__name__, e), flush=True)
            traceback.print_exc(file=sys.stdout)
    print("TESTS: passed=%d total=%d failed=%s"
          % (passed, len(REGISTERED), ",".join(failed) or "none"))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
