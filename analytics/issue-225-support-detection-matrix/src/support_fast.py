"""Issue #225: vectorized support detector, semantically identical to support.detect_as_of.

COST FIX (Step 16d): the strict-local-minimum mask depends ONLY on (low, w), never on
as_of_idx or lookback. The previous version recomputed it over the whole series inside every
call, making a full generation pass O(n^2): on i225_15m (~68k bars) a single unit took hours.
Now the mask is computed once per series by strict_local_min_mask() (fully vectorized with
sliding_window_view) and passed in via pivot_mask; per-call work is window-sized.

Semantics preserved exactly: strict local minimum on a self-exclusive window, greedy price
clustering, separate_gap touch counting, availability = reach_touch + w, stop = level -
buffer_atr_mult * ATR at the last touch. No bare imports: SupportLevel is injected.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view


def strict_local_min_mask(low: np.ndarray, w: int) -> np.ndarray:
    """Boolean mask: low[p] < min(all OTHER bars in [p-w, p+w]).

    Vectorized. Positions without w bars on both sides stay False (cannot be confirmed).
    Compute ONCE per series and reuse across all detect_as_of calls.
    """
    low = np.asarray(low, dtype=float)
    n = len(low)
    mask = np.zeros(n, dtype=bool)
    if n < 2 * w + 1:
        return mask
    win = sliding_window_view(low, 2 * w + 1)      # shape (n-2w, 2w+1), window starts at p-w
    left_min = win[:, :w].min(axis=1)
    right_min = win[:, w + 1:].min(axis=1)
    centers = low[w:n - w]
    mask[w:n - w] = (centers < left_min) & (centers < right_min)
    return mask


def detect_as_of(df, as_of_idx, lookback_bars, min_touches, w=2, touch_tol_atr=0.3,
                 separate_gap=3, buffer_atr_mult=0.2, support_level_cls=None,
                 pivot_mask=None):
    """Window-restricted mirror of support.detect_as_of. Returns SupportLevel instances."""
    n = len(df)
    if n == 0 or as_of_idx < 0 or as_of_idx >= n:
        return []
    if min_touches < 1 or lookback_bars < 1 or w < 1:
        return []
    if support_level_cls is None:
        raise ValueError("support_level_cls must be provided (no bare imports)")

    ts = df["ts"].to_numpy()
    low = df["low"].to_numpy(dtype=float)
    atr = df["atr"].to_numpy(dtype=float)

    lo = max(0, as_of_idx - lookback_bars + 1)
    start_p = max(lo + w, w)
    end_p = min(as_of_idx - w + 1, n - w)
    if end_p <= start_p:
        return []

    if pivot_mask is None:
        pivot_mask = strict_local_min_mask(low, w)
    pivots = (np.flatnonzero(pivot_mask[start_p:end_p]) + start_p).tolist()
    if not pivots:
        return []

    clusters = []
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

    levels = []
    for c in clusters:
        price = c["price"]
        start = c["members"][0]
        seg_low = low[start:as_of_idx + 1]
        seg_atr = atr[start:as_of_idx + 1]
        touched = np.flatnonzero(seg_low <= price + touch_tol_atr * seg_atr) + start
        if touched.size == 0:
            continue
        counted = [int(touched[0])]
        for j in touched[1:]:
            if j - counted[-1] >= separate_gap:
                counted.append(int(j))
        if len(counted) < min_touches:
            continue
        available_idx = counted[min_touches - 1] + w
        if available_idx > as_of_idx:
            continue
        last_touch = counted[-1]
        atr_lt = float(atr[last_touch])
        levels.append(support_level_cls(
            level_price=float(price),
            first_touch_ts=ts[counted[0]],
            last_touch_ts=ts[last_touch],
            n_touches=len(counted),
            atr_at_last_touch=atr_lt,
            stop_price=float(price - buffer_atr_mult * atr_lt),
            available_idx=int(available_idx),
        ))
    levels.sort(key=lambda lv: (-lv.n_touches, lv.level_price))
    return levels
