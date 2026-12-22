import os
import sys
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import numpy as np
import pandas as pd

from labeling import label_long_setup, resolve_timeout_idx

FAILURES = []


def check(name, cond):
    print(("PASS  " if cond else "FAIL  ") + name)
    if not cond:
        FAILURES.append(name)


def bars(spec, start="2024-01-02 10:00"):
    ts = pd.date_range(start, periods=len(spec), freq="1min").to_numpy()
    o = np.array([x[0] for x in spec], float)
    h = np.array([x[1] for x in spec], float)
    l = np.array([x[2] for x in spec], float)
    c = np.array([x[3] for x in spec], float)
    return ts, o, h, l, c


ENTRY, STOP, TAKE = 100.0, 99.0, 103.0  # risk 1.0, rr 3

# 1) Take hit -> label 1, exit at take
ts, o, h, l, c = bars([(100, 100.5, 99.5, 100), (100.5, 102, 100, 101.5),
                       (101.5, 103.5, 101, 103)])
r = label_long_setup(ts, o, h, l, c, 0, ENTRY, STOP, TAKE, 10)
check("take_label", r.label == 1 and r.exit_reason == "take")
check("take_price", abs(r.exit_price - TAKE) < 1e-9)
check("take_bars_held", r.bars_held == 3)
check("take_mae", abs(r.mae_R - 0.5) < 1e-9)
check("take_mfe", abs(r.mfe_R - 3.5) < 1e-9)

# 2) Stop hit -> label 0, exit at stop
ts, o, h, l, c = bars([(100, 100.2, 99.5, 99.8), (99.8, 100, 98.8, 99)])
r = label_long_setup(ts, o, h, l, c, 0, ENTRY, STOP, TAKE, 10)
check("stop_label", r.label == 0 and r.exit_reason == "stop")
check("stop_price", abs(r.exit_price - STOP) < 1e-9)
check("stop_bars_held", r.bars_held == 2)
check("stop_mae", abs(r.mae_R - 1.2) < 1e-9)

# 3) Both levels in one bar -> STOP wins
ts, o, h, l, c = bars([(100, 100.1, 99.9, 100), (100, 104, 98, 101)])
r = label_long_setup(ts, o, h, l, c, 0, ENTRY, STOP, TAKE, 10)
check("both_in_bar_is_stop", r.label == 0 and r.exit_reason == "stop")
check("both_in_bar_exit_at_stop", abs(r.exit_price - STOP) < 1e-9)

# 4) Timeout -> label 0, exit at close of last allowed bar
ts, o, h, l, c = bars([(100, 101, 99.5, 100.5), (100.5, 102, 100, 101),
                       (101, 102.5, 100.5, 102), (102, 102.5, 101, 101.5),
                       (101.5, 102, 101, 101.8)])
r = label_long_setup(ts, o, h, l, c, 0, ENTRY, STOP, TAKE, 4)
check("timeout_label", r.label == 0 and r.exit_reason == "timeout")
check("timeout_exit_at_close", abs(r.exit_price - 101.8) < 1e-9)
check("timeout_bars_held", r.bars_held == 5)

# 5) Gap through stop -> exit at the open (worse than stop)
ts, o, h, l, c = bars([(100, 100.2, 99.5, 99.7), (98.5, 99, 98, 98.2)])
r = label_long_setup(ts, o, h, l, c, 0, ENTRY, STOP, TAKE, 10)
check("gap_stop_label", r.label == 0 and r.exit_reason == "gap_stop")
check("gap_stop_exit_at_open", abs(r.exit_price - 98.5) < 1e-9)

# 6) resolve_timeout_idx over a 3-day calendar
ts6 = pd.to_datetime(["2024-01-02 10:00", "2024-01-02 10:01", "2024-01-02 10:02",
                      "2024-01-03 10:00", "2024-01-03 10:01",
                      "2024-01-04 10:00", "2024-01-04 10:01"]).to_numpy()
cal = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
check("timeout_idx_horizon2", resolve_timeout_idx(ts6, 0, cal, 2) == 6)
check("timeout_idx_horizon1", resolve_timeout_idx(ts6, 0, cal, 1) == 4)

print("---")
if FAILURES:
    print("LABELING_TESTS_FAIL count=%d: %s" % (len(FAILURES), ", ".join(FAILURES)))
    sys.exit(1)
print("LABELING_TESTS_OK all passed")
