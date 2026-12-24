import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import numpy as np
import pandas as pd

from support import detect_as_of

FAILURES = []


def check(name, cond):
    if cond:
        print("PASS  %s" % name)
    else:
        print("FAIL  %s" % name)
        FAILURES.append(name)


def make_df(lows, atr=1.0):
    lows = np.asarray(lows, dtype=float)
    n = len(lows)
    return pd.DataFrame(
        {
            "ts": pd.date_range("2024-01-01", periods=n, freq="1h"),
            "low": lows,
            "atr": np.full(n, atr, dtype=float),
        }
    )


def triple_bottom():
    lows = np.full(40, 105.0)
    for p in (5, 15, 25):
        lows[p] = 100.0
    return make_df(lows)


# 1) Triple bottom -> one level, price 100, 3 touches, stop 99.8
df = triple_bottom()
lv = detect_as_of(df, as_of_idx=30, lookback_bars=40, min_touches=3, w=2,
                  touch_tol_atr=0.3, separate_gap=3, buffer_atr_mult=0.2)
check("triple_bottom_count", len(lv) == 1)
if lv:
    check("triple_bottom_price", abs(lv[0].level_price - 100.0) < 1e-9)
    check("triple_bottom_touches", lv[0].n_touches == 3)
    check("triple_bottom_stop", abs(lv[0].stop_price - 99.8) < 1e-9)
    check("triple_bottom_available", lv[0].available_idx == 25 + 2)

# 2) No lookahead: perturbing bars AFTER as_of must not change the result
df2 = triple_bottom()
df2.loc[31:39, "low"] = 50.0
lv_a = detect_as_of(df, as_of_idx=30, lookback_bars=40, min_touches=3)
lv_b = detect_as_of(df2, as_of_idx=30, lookback_bars=40, min_touches=3)
same = (len(lv_a) == len(lv_b)) and all(
    x.level_price == y.level_price and x.n_touches == y.n_touches
    and x.available_idx == y.available_idx for x, y in zip(lv_a, lv_b)
)
check("no_lookahead_after_asof", same)

# 3) min_touches not met -> no level
df3 = make_df(np.full(40, 105.0))
df3.loc[5, "low"] = 100.0
df3.loc[15, "low"] = 100.0
lv3 = detect_as_of(df3, as_of_idx=30, lookback_bars=40, min_touches=3)
check("min_touches_not_met", len(lv3) == 0)

# 4) separate_gap: touches 1 bar apart count once -> not enough
df4 = make_df(np.full(40, 105.0))
df4.loc[5, "low"] = 100.0
df4.loc[6, "low"] = 100.0
lv4 = detect_as_of(df4, as_of_idx=30, lookback_bars=40, min_touches=2, separate_gap=3)
check("separate_gap_collapses_close_touches", len(lv4) == 0)
# ... but touches separated by >= gap count separately -> level present
df4b = make_df(np.full(40, 105.0))
df4b.loc[5, "low"] = 100.0
df4b.loc[9, "low"] = 100.0
lv4b = detect_as_of(df4b, as_of_idx=30, lookback_bars=40, min_touches=2, separate_gap=3)
check("separate_gap_counts_spaced_touches", len(lv4b) == 1 and lv4b[0].n_touches == 2)

# 5) Availability: level appears only once reach_touch + w <= as_of_idx
df5 = make_df(np.full(40, 105.0))
df5.loc[25, "low"] = 100.0
lv_early = detect_as_of(df5, as_of_idx=26, lookback_bars=40, min_touches=1, w=2)
lv_ready = detect_as_of(df5, as_of_idx=27, lookback_bars=40, min_touches=1, w=2)
check("not_available_before_confirmation", len(lv_early) == 0)
check("available_at_confirmation", len(lv_ready) == 1 and lv_ready[0].available_idx == 27)

print("---")
if FAILURES:
    print("SUPPORT_TESTS_FAIL count=%d: %s" % (len(FAILURES), ", ".join(FAILURES)))
    sys.exit(1)
print("SUPPORT_TESTS_OK all passed")
