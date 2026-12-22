"""Issue #225 long-setup labeling on minute bars (R:R 1:3, no lookahead).

Pure functions over ordered minute OHLC arrays. No DB access here: the setup
step feeds minute bars plus the entry/stop/take geometry produced by support.py.

Conventions (fixed once, identical across all matrix cells):
  * entry_price = level_price. risk_R = entry - stop (> 0 for a valid long).
    take = entry + rr * risk (rr = 3 by default upstream).
  * The scan starts AT the entry minute bar (inclusive) and only moves forward.
  * STOP is checked before TAKE, so a bar that touches both levels resolves to
    STOP (the "both in one bar -> stop" rule).
  * A gap through a level (bar opens beyond it) exits at the OPEN price, which
    is worse than the level for a stop and better for a take.
  * Timeout: if neither level is hit by timeout_idx, exit at close[timeout_idx]
    with label 0 and exit_reason "timeout" (the timeout class is kept separately).
  * mae_R = (entry - min_low_held) / risk_R; mfe_R = (max_high_held - entry) / risk_R.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Sequence

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class LabelResult:
    label: int            # 1 = take hit, 0 = stop / timeout
    exit_reason: str      # 'take' | 'stop' | 'gap_take' | 'gap_stop' | 'timeout'
    entry_price: float
    stop_price: float
    take_price: float
    exit_price: float
    exit_idx: int
    bars_held: int
    mae_R: float
    mfe_R: float
    risk_R: float


def _result(label, reason, entry, stop, take, exit_price, exit_idx, entry_idx,
            min_low, max_high, risk):
    return LabelResult(
        label=int(label),
        exit_reason=reason,
        entry_price=float(entry),
        stop_price=float(stop),
        take_price=float(take),
        exit_price=float(exit_price),
        exit_idx=int(exit_idx),
        bars_held=int(exit_idx - entry_idx + 1),
        mae_R=float((entry - min_low) / risk),
        mfe_R=float((max_high - entry) / risk),
        risk_R=float(risk),
    )


def label_long_setup(ts, open_, high, low, close, entry_idx,
                     level_price, stop_price, take_price, timeout_idx):
    """Label one long setup by scanning minute bars from entry_idx forward.

    Args:
        ts, open_, high, low, close: aligned arrays sorted ascending by time.
        entry_idx: index of the minute bar where the level is touched (entry).
        level_price: entry price (the support level).
        stop_price / take_price: protective and target levels (stop < entry < take).
        timeout_idx: last bar index allowed by the horizon (end of the 2nd trading day).

    Returns a LabelResult. Raises ValueError on degenerate geometry.
    """
    entry = float(level_price)
    stop = float(stop_price)
    take = float(take_price)
    risk = entry - stop
    if risk <= 0:
        raise ValueError("invalid geometry: stop must be below entry (risk > 0)")
    if take <= entry:
        raise ValueError("invalid geometry: take must be above entry")
    n = len(close)
    if not (0 <= entry_idx < n):
        raise ValueError("entry_idx out of range")
    last = min(int(timeout_idx), n - 1)
    if last < entry_idx:
        raise ValueError("timeout_idx must be >= entry_idx")

    min_low = float("inf")
    max_high = float("-inf")
    for i in range(entry_idx, last + 1):
        o = float(open_[i]); h = float(high[i]); l = float(low[i])
        min_low = min(min_low, l)
        max_high = max(max_high, h)
        if i > entry_idx:
            if o <= stop:
                return _result(0, "gap_stop", entry, stop, take, o, i, entry_idx,
                               min_low, max_high, risk)
            if o >= take:
                return _result(1, "gap_take", entry, stop, take, o, i, entry_idx,
                               min_low, max_high, risk)
        if l <= stop:  # stop first -> also covers "both in one bar"
            return _result(0, "stop", entry, stop, take, stop, i, entry_idx,
                           min_low, max_high, risk)
        if h >= take:
            return _result(1, "take", entry, stop, take, take, i, entry_idx,
                           min_low, max_high, risk)
    return _result(0, "timeout", entry, stop, take, float(close[last]), last,
                   entry_idx, min_low, max_high, risk)


def resolve_timeout_idx(ts, entry_idx, trading_dates, horizon_days=2):
    """Return the last bar index on the trading day `horizon_days` after the entry day.

    `trading_dates` is the sorted empirical calendar (sequence of datetime.date).
    If the entry day is missing from the calendar, the first date >= entry day is used.
    """
    entry_date = pd.Timestamp(ts[entry_idx]).date()
    dates: List = list(trading_dates)
    if not dates:
        return len(ts) - 1
    if entry_date in dates:
        pos = dates.index(entry_date)
    else:
        pos = None
        for k, d in enumerate(dates):
            if d >= entry_date:
                pos = k
                break
        if pos is None:
            return len(ts) - 1
    tpos = min(pos + int(horizon_days), len(dates) - 1)
    timeout_date = dates[tpos]
    idx = entry_idx
    for k in range(entry_idx, len(ts)):
        if pd.Timestamp(ts[k]).date() <= timeout_date:
            idx = k
        else:
            break
    return idx
