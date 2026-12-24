"""Issue #225 defect #34 regression: the entry minute must be EXECUTABLE.

A limit buy at `level` fills only if the minute traded at or below it (low <= level).
Minutes wholly above the level are NOT fillable; minutes wholly below are downside
breaks (PO: not traded). Both must be rejected by models A (clean) and C (held).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import numpy as np

from setup_generator import _entry_minute

FAILURES = []


def check(name, cond):
    print(("PASS  " if cond else "FAIL  ") + name)
    if not cond:
        FAILURES.append(name)


LVL = 100.0
TOL_PRICE = 100.3          # level + 0.3*ATR with ATR=1


def arr(v):
    return np.asarray(v, dtype=float)


# minute semantics: (low, high, close)
ABOVE = (101.0, 103.0, 102.0)      # wholly ABOVE level -> no fill at 100
BELOW = (95.0, 99.0, 97.0)         # wholly BELOW level -> downside break
STRADDLE_UP = (99.0, 102.0, 101.0)  # traded at level, closed above -> A and C
STRADDLE_DN = (99.0, 102.0, 99.5)   # traded at level, closed below -> A only
GAP_DOWN_STRADDLE = (98.0, 101.0, 100.5)  # opened below level -> fill at level is pessimistic


def call(minutes, rule):
    lo = arr([m[0] for m in minutes])
    hi = arr([m[1] for m in minutes])
    cl = arr([m[2] for m in minutes])
    return _entry_minute(hi, lo, cl, 0, len(minutes), LVL, TOL_PRICE, rule)


check("clean_rejects_minute_wholly_above", call([ABOVE], "clean") is None)
check("held_rejects_minute_wholly_above", call([ABOVE], "held") is None)
check("clean_rejects_minute_wholly_below", call([BELOW], "clean") is None)
check("held_rejects_minute_wholly_below", call([BELOW], "held") is None)
check("clean_accepts_straddle", call([STRADDLE_UP], "clean") == 0)
check("held_accepts_straddle_close_above", call([STRADDLE_UP], "held") == 0)
check("clean_accepts_straddle_close_below", call([STRADDLE_DN], "clean") == 0)
check("held_rejects_straddle_close_below", call([STRADDLE_DN], "held") is None)
check("clean_accepts_gap_down_straddle", call([GAP_DOWN_STRADDLE], "clean") == 0)
check("held_accepts_gap_down_straddle", call([GAP_DOWN_STRADDLE], "held") == 0)

# first-match ordering: a non-fillable minute must NOT consume the entry
check("clean_skips_nonfillable_then_takes_straddle",
      call([ABOVE, STRADDLE_UP], "clean") == 1)
check("held_skips_nonfillable_then_takes_straddle",
      call([ABOVE, STRADDLE_UP], "held") == 1)
check("clean_all_nonfillable_returns_none", call([ABOVE, ABOVE], "clean") is None)

# `any` is the literal task-spec control and must stay unchanged
check("any_still_fires_on_low_touch", call([BELOW], "any") == 0)
check("any_ignores_minutes_above_touch_price", call([ABOVE], "any") is None)

try:
    call([STRADDLE_UP], "bogus")
    check("unknown_rule_raises", False)
except ValueError:
    check("unknown_rule_raises", True)

print("---")
if FAILURES:
    print("FILL_RULE_TESTS_FAIL count=%d: %s" % (len(FAILURES), ", ".join(FAILURES)))
    sys.exit(1)
print("FILL_RULE_TESTS_OK all passed")
