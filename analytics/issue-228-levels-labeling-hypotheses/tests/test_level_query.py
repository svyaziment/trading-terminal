"""Issue #228 Step 6a: level_query must answer EXACTLY like levels_engine. No DB.
Frames are avail-sorted (the documented production contract); query timestamps are
deliberately unordered in the parity/order tests (the module must not depend on order)."""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

sys.dont_write_bytecode = True
import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
import levels_build as lb
import level_query as lq

ROOT = lb.find_root()
LE = lb.levels_engine(ROOT)
COLS = ["available_from_ts", "defined_ts", "level_price", "type", "method",
        "atr", "zone_lower", "zone_upper"]
REG = []


def reg(fn):
    REG.append(fn)
    return fn


def row(avail_h, price, typ, atr=1.0, method="swing"):
    a = pd.Timestamp("2024-01-01") + pd.Timedelta(hours=avail_h)
    return {"available_from_ts": a, "defined_ts": a - pd.Timedelta(hours=4),
            "level_price": float(price), "type": typ, "method": method, "atr": float(atr),
            "zone_lower": float(price - 0.5 * atr), "zone_upper": float(price + 0.5 * atr)}


def frame(rows):
    return pd.DataFrame(rows, columns=COLS)


def at(hours):
    return np.array([np.datetime64(pd.Timestamp("2024-01-01") + pd.Timedelta(hours=h))
                     for h in hours])


def random_levels(n=40, seed=228):
    rng = np.random.default_rng(seed)
    hours = np.sort(rng.integers(0, 200, n))   # avail-sorted (production contract)
    rows = []
    for i, h in enumerate(hours):
        p = float(rng.choice([95.0, 100.0, 105.0, round(float(rng.uniform(90, 110)), 2)]))
        atr = float(rng.uniform(0.5, 3.0))
        typ = "support" if rng.random() < 0.5 else "resistance"
        rows.append(row(int(h), p, typ, atr, "swing" if i % 2 else "impulse"))
    return frame(rows)


@reg
def test_empty_frame():
    ix = lq.LevelIndex(frame([]))
    t, p = at([1, 2]), np.array([100.0, 101.0])
    assert (ix.nearest_support_scan(t, p) == -1).all()
    assert (ix.nearest_resistance_scan(t, p) == -1).all()
    assert (ix.veto_scan(t, p) == -1).all()


@reg
def test_support_strictly_below():
    df = frame([row(0, 100.0, "support")])
    ix = lq.LevelIndex(df)
    got = ix.nearest_support_scan(at([1, 1, 1]), np.array([100.01, 100.0, 99.99]))
    assert list(got) == [0, -1, -1], got


@reg
def test_availability_boundary():
    df = frame([row(5, 100.0, "support")])
    ix = lq.LevelIndex(df)
    got = ix.nearest_support_scan(at([4, 5, 6]), np.array([105.0] * 3))
    assert list(got) == [-1, 0, 0], got


@reg
def test_support_tie_takes_first_row():
    df = frame([row(1, 100.0, "support", atr=1.0), row(2, 100.0, "support", atr=3.0)])
    ix = lq.LevelIndex(df)
    i = int(ix.nearest_support_scan(at([3]), np.array([105.0]))[0])
    assert i == 0
    assert ix.as_engine_dict(i) == LE.nearest_level_at(df, pd.Timestamp("2024-01-01 03:00"), 105.0, "support")


@reg
def test_support_picks_highest_below():
    df = frame([row(0, 90.0, "support"), row(0, 95.0, "support"), row(0, 105.0, "support")])
    ix = lq.LevelIndex(df)
    assert int(ix.nearest_support_scan(at([1]), np.array([100.0]))[0]) == 1


@reg
def test_support_above_market_never_returned():
    df = frame([row(0, 120.0, "support")])
    ix = lq.LevelIndex(df)
    assert int(ix.nearest_support_scan(at([1]), np.array([100.0]))[0]) == -1


@reg
def test_resistance_strictly_above_and_tie():
    # avail-sorted: rows 0 and 1 tie at 110, row 2 at 105
    df = frame([row(0, 110.0, "resistance"),
                row(1, 110.0, "resistance", atr=2.0),
                row(2, 105.0, "resistance")])
    ix = lq.LevelIndex(df)
    got = ix.nearest_resistance_scan(at([3, 3, 3]), np.array([100.0, 105.0, 110.0]))
    # p=100 -> {110,110,105} min=105 -> row2 ; p=105 -> {110,110} tie -> row0 ; p=110 -> none (strict)
    assert list(got) == [2, 0, -1], got


@reg
def test_veto_inclusive_bounds():
    df = frame([row(0, 100.0, "resistance", atr=2.0)])   # zone [99, 101]
    ix = lq.LevelIndex(df)
    got = ix.veto_scan(at([1] * 4), np.array([99.0, 101.0, 98.999, 101.001]))
    assert list(got) == [0, 0, -1, -1], got


@reg
def test_veto_includes_resistance_below_market():
    df = frame([row(0, 90.0, "resistance", atr=4.0)])    # zone [88, 92]
    ix = lq.LevelIndex(df)
    assert int(ix.veto_scan(at([1]), np.array([91.0]))[0]) == 0


@reg
def test_veto_native_zone_only_no_extension():
    df = frame([row(0, 100.0, "resistance", atr=1.0)])   # zone [99.5, 100.5]
    ix = lq.LevelIndex(df)
    assert int(ix.veto_scan(at([1]), np.array([100.8]))[0]) == -1


@reg
def test_veto_closest_wins_and_tie_first_row():
    df = frame([row(0, 100.4, "resistance", atr=2.0),   # zone [99.4,101.4]
                row(1, 99.0, "resistance", atr=2.0),    # zone [98,100]
                row(2, 101.0, "resistance", atr=2.0)])  # zone [100,102]
    ix = lq.LevelIndex(df)
    # p=100: all three zones contain it; |.|=0.4,1.0,1.0 -> closest row0
    assert int(ix.veto_scan(at([3]), np.array([100.0]))[0]) == 0
    df2 = frame([row(1, 99.0, "resistance", atr=2.0),
                 row(2, 101.0, "resistance", atr=2.0)])
    # p=100: equidistant -> first row
    assert int(lq.LevelIndex(df2).veto_scan(at([3]), np.array([100.0]))[0]) == 0


@reg
def test_veto_without_resistances():
    df = frame([row(0, 100.0, "support", atr=4.0)])
    assert int(lq.LevelIndex(df).veto_scan(at([1]), np.array([100.0]))[0]) == -1


@reg
def test_unsorted_frame_raises():
    df = frame([row(5, 100.0, "support"), row(1, 95.0, "support")])
    try:
        lq.LevelIndex(df)
    except ValueError:
        return
    raise AssertionError("unsorted frame must raise")


@reg
def test_missing_column_raises():
    df = frame([row(0, 100.0, "support")]).drop(columns=["zone_upper"])
    try:
        lq.LevelIndex(df)
    except ValueError:
        return
    raise AssertionError("missing column must raise")


@reg
def test_determinism():
    df = random_levels()
    ix = lq.LevelIndex(df)
    t = at(range(0, 210, 7))
    p = np.linspace(88, 112, len(t))
    a = ix.nearest_support_scan(t, p), ix.nearest_resistance_scan(t, p), ix.veto_scan(t, p)
    b = ix.nearest_support_scan(t, p), ix.nearest_resistance_scan(t, p), ix.veto_scan(t, p)
    for x, y in zip(a, b):
        assert np.array_equal(x, y)


@reg
def test_scan_order_independent():
    """Defect #39 regression: forward and reversed query order give identical answers."""
    df = random_levels(30, seed=11)
    ix = lq.LevelIndex(df)
    rng = np.random.default_rng(3)
    hours = rng.integers(0, 210, 200)
    prices = rng.uniform(88, 112, 200)
    tarr = at([int(h) for h in hours])
    rev = np.arange(len(hours))[::-1]
    for fn in (ix.nearest_support_scan, ix.nearest_resistance_scan, ix.veto_scan):
        fwd = fn(tarr, prices)
        bwd = fn(tarr[rev], prices[rev])
        assert np.array_equal(fwd[rev], bwd), fn.__name__


@reg
def test_randomized_parity_vs_engine():
    df = random_levels(40, seed=228)
    ix = lq.LevelIndex(df)
    rng = np.random.default_rng(7)
    hours = rng.integers(-5, 210, 500)     # deliberately unordered
    prices = rng.uniform(85, 115, 500)
    tarr = at([int(h) for h in hours])
    si = ix.nearest_support_scan(tarr, prices)
    ri = ix.nearest_resistance_scan(tarr, prices)
    vi = ix.veto_scan(tarr, prices)
    bad = 0
    for k in range(len(hours)):
        t = pd.Timestamp(tarr[k]); p = float(prices[k])
        if ix.as_engine_dict(si[k]) != LE.nearest_level_at(df, t, p, "support"):
            bad += 1
        if ix.as_engine_dict(ri[k]) != LE.nearest_level_at(df, t, p, "resistance"):
            bad += 1
        if ix.as_engine_dict(vi[k]) != LE.overlapping_resistance_zone_at(df, t, p):
            bad += 1
    assert bad == 0, "parity mismatches=%d" % bad


def main():
    passed, failed = 0, []
    for fn in REG:
        try:
            fn(); passed += 1
            print("PASS %s" % fn.__name__, flush=True)
        except Exception as e:
            failed.append(fn.__name__)
            print("FAIL %s: %s: %s" % (fn.__name__, type(e).__name__, e), flush=True)
            traceback.print_exc(file=sys.stdout)
    print("TESTS: passed=%d total=%d failed=%s"
          % (passed, len(REG), ",".join(failed) or "none"), flush=True)
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
