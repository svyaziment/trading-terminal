"""Triple-barrier labeling for the ML signal source (Issue #224).

Computes the target variable `net_R` for each decision point using raw
1-minute forward data. The label geometry matches the stop/take plan that
the executor would actually submit, so train/serve alignment holds by
construction.

Contract (design.md section 4):
- entry = close of the decision bar.
- sl = k_sl * ATR(60) on 1m, tp = RR * sl (both in absolute price units).
- Scan forward up to H bars or session end, whichever is first.
- Gap through a barrier -> fill at open (realistic gap handling).
- Both barriers hit in one bar -> stop wins (conservative, matches
  backtest_models.ExitRule.stop_wins_on_tie).
- Neither barrier hit -> timeout at close of last scanned bar.
- gross_R = (exit_price - entry_price) / sl_distance (signed, in R units).
- commission_R = commission_pct / sl_distance_pct (round-trip, in R units).
- net_R = gross_R - commission_R (TARGET).
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

import numpy as np
import pandas as pd


_EXIT_STOP = "stop"
_EXIT_TAKE = "take"
_EXIT_TIMEOUT = "timeout"
_EXIT_NO_BARS = "no_bars"

VALID_EXIT_REASONS = frozenset({_EXIT_STOP, _EXIT_TAKE, _EXIT_TIMEOUT, _EXIT_NO_BARS})


def _bar_hour(ts: Any) -> Optional[int]:
    """Robust hour extraction for pandas Timestamp / datetime / naive values."""
    hour = getattr(ts, "hour", None)
    if hour is None and isinstance(ts, str):
        try:
            hour = pd.Timestamp(ts).hour
        except Exception:
            return None
    return hour


def compute_label(
    df_1m: pd.DataFrame,
    decision_idx: int,
    sl_distance: float,
    tp_distance: float,
    *,
    horizon_bars: int = 120,
    commission_pct: float = 0.06,
    stop_wins_on_tie: bool = True,
    session_end_hour: int = 19,
) -> Dict[str, Any]:
    """Compute the triple-barrier label for ONE decision.

    The function is pure and deterministic: given the same forward bars, it
    always returns the same exit price, exit reason and net_R.

    Args:
        df_1m: 1m candles sorted by timestamp ascending. Must contain columns
            `timestamp`, `open`, `high`, `low`, `close`.
        decision_idx: iloc index of the decision bar in df_1m.
        sl_distance: stop distance in absolute price units (positive).
        tp_distance: take distance in absolute price units (positive).
        horizon_bars: maximum forward bars to scan (default 120).
        commission_pct: round-trip commission in percent points, e.g. 0.06.
        stop_wins_on_tie: if both barriers fire on the same bar, stop wins.
        session_end_hour: bars with hour >= this are outside the session;
            scanning stops at the last in-session bar.

    Returns:
        dict with keys: entry_price, entry_ts, exit_price, exit_ts, exit_reason,
        bars_held, gross_R, commission_R, net_R. If no bars are available in
        the forward window (decision_idx is the last row or first forward bar
        is already out of session), exit_reason='no_bars' and net_R is NaN.
    """
    if df_1m is None or len(df_1m) == 0:
        raise ValueError("df_1m is empty")
    if decision_idx < 0 or decision_idx >= len(df_1m):
        raise IndexError(f"decision_idx {decision_idx} out of range [0, {len(df_1m)})")
    if sl_distance <= 0 or tp_distance <= 0:
        raise ValueError(f"distances must be positive: sl={sl_distance}, tp={tp_distance}")

    entry_row = df_1m.iloc[decision_idx]
    entry_price = float(entry_row["close"])
    entry_ts = entry_row["timestamp"]
    sl_level = entry_price - sl_distance
    tp_level = entry_price + tp_distance

    max_scan = min(decision_idx + horizon_bars, len(df_1m) - 1)

    exit_price: Optional[float] = None
    exit_ts = None
    exit_reason: Optional[str] = None
    bars_held = 0

    for i in range(decision_idx + 1, max_scan + 1):
        row = df_1m.iloc[i]
        ts = row["timestamp"]
        h_hour = _bar_hour(ts)
        if h_hour is not None and h_hour >= session_end_hour:
            # Outside session: stop scanning, timeout at previous bar (or no_bars).
            break
        bars_held += 1
        o = float(row["open"])
        h = float(row["high"])
        l = float(row["low"])

        # Gap handling: if the bar opens beyond a barrier, fill at open.
        if o <= sl_level:
            exit_price = o
            exit_ts = ts
            exit_reason = _EXIT_STOP
            break
        if o >= tp_level:
            exit_price = o
            exit_ts = ts
            exit_reason = _EXIT_TAKE
            break

        hit_stop = l <= sl_level
        hit_take = h >= tp_level
        if hit_stop and hit_take:
            if stop_wins_on_tie:
                exit_price = sl_level
                exit_reason = _EXIT_STOP
            else:
                exit_price = tp_level
                exit_reason = _EXIT_TAKE
            exit_ts = ts
            break
        if hit_stop:
            exit_price = sl_level
            exit_ts = ts
            exit_reason = _EXIT_STOP
            break
        if hit_take:
            exit_price = tp_level
            exit_ts = ts
            exit_reason = _EXIT_TAKE
            break

    if exit_reason is None:
        if bars_held == 0:
            # Nothing to hold: degenerate case, mark as unusable.
            return {
                "entry_price": entry_price,
                "entry_ts": entry_ts,
                "exit_price": np.nan,
                "exit_ts": np.nan,
                "exit_reason": _EXIT_NO_BARS,
                "bars_held": 0,
                "gross_R": np.nan,
                "commission_R": np.nan,
                "net_R": np.nan,
            }
        last_row = df_1m.iloc[decision_idx + bars_held]
        exit_price = float(last_row["close"])
        exit_ts = last_row["timestamp"]
        exit_reason = _EXIT_TIMEOUT

    gross_R = (exit_price - entry_price) / sl_distance
    sl_distance_pct = sl_distance / entry_price * 100.0
    commission_R = commission_pct / sl_distance_pct if sl_distance_pct > 0 else 0.0
    net_R = gross_R - commission_R

    return {
        "entry_price": entry_price,
        "entry_ts": entry_ts,
        "exit_price": exit_price,
        "exit_ts": exit_ts,
        "exit_reason": exit_reason,
        "bars_held": bars_held,
        "gross_R": gross_R,
        "commission_R": commission_R,
        "net_R": net_R,
    }


def compute_label_grid(
    df_1m: pd.DataFrame,
    decision_indices: Iterable[int],
    atr_at_decisions: Iterable[float],
    *,
    k_sl: float = 1.0,
    rr_values: Iterable[float] = (1.5, 2.0, 3.0),
    horizon_bars: int = 120,
    commission_pct: float = 0.06,
    session_end_hour: int = 19,
) -> pd.DataFrame:
    """Apply compute_label over (decision_idx, RR) pairs.

    Args:
        df_1m: 1m candles (same contract as compute_label).
        decision_indices: iloc indices of decision bars.
        atr_at_decisions: ATR(60) value on each decision bar, aligned with
            decision_indices. NaN or non-positive ATR rows are skipped.
        k_sl: stop = k_sl * ATR.
        rr_values: reward/risk ratios to enumerate.
        Other args: see compute_label.

    Returns:
        DataFrame with one row per (decision, rr) combination. Columns include
        the label fields plus decision_idx, rr, k_sl, atr.
    """
    rr_values = tuple(rr_values)
    rows: List[Dict[str, Any]] = []
    for idx, atr_val in zip(decision_indices, atr_at_decisions):
        if atr_val is None:
            continue
        if isinstance(atr_val, float) and np.isnan(atr_val):
            continue
        atr_f = float(atr_val)
        if atr_f <= 0:
            continue
        sl_distance = k_sl * atr_f
        for rr in rr_values:
            tp_distance = float(rr) * sl_distance
            label = compute_label(
                df_1m,
                int(idx),
                sl_distance,
                tp_distance,
                horizon_bars=horizon_bars,
                commission_pct=commission_pct,
                session_end_hour=session_end_hour,
            )
            label["decision_idx"] = int(idx)
            label["rr"] = float(rr)
            label["k_sl"] = float(k_sl)
            label["atr"] = atr_f
            label["sl_distance"] = sl_distance
            label["tp_distance"] = tp_distance
            rows.append(label)
    return pd.DataFrame(rows)
