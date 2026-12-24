"""Issue #225 timeframe construction on the PROJECT midnight-clock grid.

Pure pandas functions over a raw minute frame (no DB access). Buckets match
backend/app/analytics/candles_1min_aggregator.py:
  15m : date_trunc('hour', ts) + floor(minute/15)*15
  30m : date_trunc('hour', ts) + floor(minute/30)*30
  60m : date_trunc('hour', ts)
  4h  : date_trunc('hour', ts) - (hour % 4)*1h   -> 00/04/08/12/16/20
  1d  : date_trunc('day', ts)
Aggregation matches the project: open=first minute, high=max, low=min,
close=last minute, volume=sum.
"""
from __future__ import annotations

import pandas as pd

TF_LABELS = ["i225_15m", "i225_30m", "i225_60m", "i225_4h", "i225_1d"]


def bucket(ts: pd.Series, tf: str) -> pd.Series:
    """Bucket start timestamps for one timeframe (midnight clock grid)."""
    if tf == "i225_15m":
        return ts.dt.floor("15min")
    if tf == "i225_30m":
        return ts.dt.floor("30min")
    if tf == "i225_60m":
        return ts.dt.floor("1h")
    if tf == "i225_4h":
        return ts.dt.floor("4h")
    if tf == "i225_1d":
        return ts.dt.normalize()
    raise ValueError("unknown timeframe %s" % tf)


def build_tf(df: pd.DataFrame, tf: str) -> pd.DataFrame:
    """Aggregate a sorted raw minute frame into one timeframe.

    df columns: timestamp, open, high, low, close, volume (numeric).
    Returns a frame indexed by bucket start with open/high/low/close/volume.
    """
    d = df[["timestamp", "open", "high", "low", "close", "volume"]].copy()
    d["bucket"] = bucket(d["timestamp"], tf)
    g = d.groupby("bucket", sort=True)
    out = g.agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
    )
    return out
