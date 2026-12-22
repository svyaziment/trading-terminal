"""Issue #225 support-level detection (point-in-time, no lookahead).

Pure functions over an ordered bar frame. No DB access here: the matrix step
feeds bars from trading.candles_aggregated (timeframe i225_*) into detect_as_of.

Conventions (fixed once, identical across all matrix cells):
  * A bar index p is a local minimum when low[p] is STRICTLY below every other
    bar in low[p-w .. p+w]. Plateaus are NOT minima (avoids flat-region spam).
    It becomes KNOWABLE only at bar p + w (the w future bars must exist).
  * A touch of a level at price L is any bar j with low[j] <= L + touch_tol_atr*ATR[j].
    Counted touches are separated by at least `separate_gap` bars (distinct visits).
  * A level is valid when counted touches >= min_touches.
  * Availability (anti-lookahead): the touch that reaches min_touches at index t
    makes the level tradable only from index t + w. detect_as_of returns a level
    at as_of_idx ONLY if t + w <= as_of_idx.
  * Stop buffer: stop = L - buffer_atr_mult * ATR(at last touch).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class SupportLevel:
    level_price: float
    first_touch_ts: pd.Timestamp
    last_touch_ts: pd.Timestamp
    n_touches: int
    atr_at_last_touch: float
    stop_price: float
    available_idx: int


def _local_minima(low: np.ndarray, lo: int, hi_excl: int, w: int) -> List[int]:
    """Indices p in [lo, hi_excl) whose bar is a local minimum with half-window w.

    Caller guarantees p-w >= 0 and p+w < len(low).
    """
    out = []
    for p in range(lo, hi_excl):
        others = np.concatenate([low[p - w : p], low[p + 1 : p + w + 1]])
        if low[p] < others.min():
            out.append(p)
    return out


def detect_as_of(
    df: pd.DataFrame,
    as_of_idx: int,
    lookback_bars: int,
    min_touches: int,
    w: int = 2,
    touch_tol_atr: float = 0.3,
    separate_gap: int = 3,
    buffer_atr_mult: float = 0.2,
) -> List[SupportLevel]:
    """Return support levels confirmed and tradable at bar `as_of_idx`.

    Uses ONLY bars with index <= as_of_idx (no lookahead). `df` must contain
    columns: ts (datetime-like), low (float), atr (float), sorted ascending by ts.
    """
    n = len(df)
    if n == 0 or as_of_idx < 0 or as_of_idx >= n:
        return []
    if min_touches < 1 or lookback_bars < 1 or w < 1:
        return []

    ts = df["ts"].to_numpy()
    low = df["low"].to_numpy(dtype=float)
    atr = df["atr"].to_numpy(dtype=float)

    lo = max(0, as_of_idx - lookback_bars + 1)
    # A pivot p needs p-w >= lo and p+w <= as_of_idx to be confirmable by now.
    pivots = _local_minima(low, lo + w, as_of_idx - w + 1, w)
    if not pivots:
        return []

    # Greedy causal clustering of pivots by price proximity.
    clusters: List[dict] = []
    for p in pivots:
        tol = touch_tol_atr * atr[p]
        placed = False
        for c in clusters:
            if abs(low[p] - c["price"]) <= max(tol, touch_tol_atr * c["atr"]):
                c["members"].append(p)
                if low[p] < c["price"]:
                    c["price"] = low[p]
                    c["atr"] = atr[p]
                placed = True
                break
        if not placed:
            clusters.append({"members": [p], "price": low[p], "atr": atr[p]})

    levels: List[SupportLevel] = []
    for c in clusters:
        price = c["price"]
        start = c["members"][0]
        counted: List[int] = []
        last = -(10 ** 9)
        for j in range(start, as_of_idx + 1):
            if low[j] <= price + touch_tol_atr * atr[j]:
                if j - last >= separate_gap:
                    counted.append(j)
                    last = j
        if len(counted) < min_touches:
            continue
        reach_touch = counted[min_touches - 1]
        available_idx = reach_touch + w
        if available_idx > as_of_idx:
            continue  # not yet confirmed -> no lookahead
        last_touch = counted[-1]
        atr_lt = float(atr[last_touch])
        levels.append(
            SupportLevel(
                level_price=float(price),
                first_touch_ts=ts[counted[0]],
                last_touch_ts=ts[last_touch],
                n_touches=len(counted),
                atr_at_last_touch=atr_lt,
                stop_price=float(price - buffer_atr_mult * atr_lt),
                available_idx=int(available_idx),
            )
        )

    # Strongest first: more touches, then lower price. Deterministic ordering.
    levels.sort(key=lambda lv: (-lv.n_touches, lv.level_price))
    return levels
