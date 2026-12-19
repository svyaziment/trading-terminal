"""Feature engineering pipeline for the ML signal source (Issue #224).

All feature computations are causal (no lookahead). HTF features use only
CLOSED bars: a bar with start timestamp T and duration delta is available
only after T + delta. This matches the project's `last_closed_htf_ts`
convention (cutoff = ts - delta).

Input: raw 1-minute OHLCV candles (`candles_1min_raw` schema).
Output: a flat feature dict keyed by name for a given decision timestamp.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from app.ml.indicators import sma, ema, atr, rsi, macd, bollinger, volume_features

# Duration of each HTF bar. A bar starting at T is CLOSED at T + delta.
TIMEFRAME_DELTAS = {
    '30min': pd.Timedelta(minutes=30),
    '1h': pd.Timedelta(hours=1),
    '4h': pd.Timedelta(hours=4),
}

# 1m return periods and volume windows (design.md section 3.1)
RET_PERIODS_1M = [1, 5, 15, 30, 60, 120]
VOL_WINDOWS_1M = [20, 60]

# HTF timeframes used for context features (design.md section 3.2)
HTF_TIMEFRAMES = ['30min', '1h', '4h']

# Columns that are identifiers/metadata, not features
NON_FEATURE_COLS = {'ticker', 'figi', 'timestamp', 'htf_ts', 'created_at', 'n_1m_bars'}


def aggregate_1m_to_htf(df_1m: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    """Aggregate 1-minute candles into a higher timeframe.

    Each 1m candle is assigned to the HTF bar it belongs to (by flooring its
    timestamp to the timeframe boundary). Bars are labelled by their START
    timestamp. A bar is only considered closed once its full window has passed.

    Args:
        df_1m: DataFrame with columns [ticker, timestamp, open, high, low, close, volume].
        timeframe: One of '30min', '1h', '4h'.

    Returns:
        DataFrame with columns [ticker, htf_ts, open, high, low, close, volume, n_1m_bars].
    """
    if timeframe not in TIMEFRAME_DELTAS:
        raise ValueError(f"Unknown timeframe: {timeframe}. Use one of {list(TIMEFRAME_DELTAS)}")

    df = df_1m[['ticker', 'timestamp', 'open', 'high', 'low', 'close', 'volume']].copy()
    df['htf_ts'] = df['timestamp'].dt.floor(timeframe)

    grouped = (
        df.groupby(['ticker', 'htf_ts'], as_index=False)
        .agg(
            open=('open', 'first'),
            high=('high', 'max'),
            low=('low', 'min'),
            close=('close', 'last'),
            volume=('volume', 'sum'),
            n_1m_bars=('close', 'count'),
        )
        .sort_values(['ticker', 'htf_ts'])
        .reset_index(drop=True)
    )
    return grouped


def _per_ticker(df: pd.DataFrame, fn) -> pd.DataFrame:
    """Apply `fn(close, high, low, open, volume) -> dict[col]=Series` per ticker."""
    frames = []
    for ticker, g in df.groupby('ticker', sort=False):
        g = g.sort_values('timestamp' if 'timestamp' in g.columns else 'htf_ts')
        close = g['close'].astype(float)
        high = g['high'].astype(float)
        low = g['low'].astype(float)
        open_ = g['open'].astype(float) if 'open' in g.columns else close
        volume = g['volume'].astype(float)
        feats = fn(close, high, low, open_, volume)
        out = g.copy()
        for name, series in feats.items():
            out[name] = series.values
        frames.append(out)
    if not frames:
        return df.copy()
    return pd.concat(frames, ignore_index=True)


def _htf_indicator_fn(close, high, low, open_, volume):
    """Compute all HTF indicator features (design.md section 3.2)."""
    f = {}
    close_safe = close.replace(0, np.nan)

    f['rsi_14'] = rsi(close, 14)

    macd_df = macd(close)
    f['macd_close'] = macd_df['macd'] / close_safe
    f['macd_hist_close'] = macd_df['histogram'] / close_safe

    f['atr_pct'] = atr(high, low, close, 14) / close_safe * 100.0

    bb = bollinger(close)
    f['bb_position'] = bb['position']
    f['bb_width_close'] = bb['width']

    f['close_vs_sma20'] = close / sma(close, 20) - 1.0
    f['close_vs_sma50'] = close / sma(close, 50) - 1.0

    ema12 = ema(close, 12)
    ema26 = ema(close, 26)
    f['ema12_vs_ema26'] = ema12 / ema26.replace(0, np.nan) - 1.0

    vol_sma20 = volume.rolling(20, min_periods=20).mean()
    f['volume_ratio'] = volume / vol_sma20.replace(0, np.nan)

    f['ret_1bar'] = close.pct_change()
    return f


def compute_htf_indicators(df_htf: pd.DataFrame) -> pd.DataFrame:
    """Compute indicator features on an already-aggregated HTF frame."""
    return _per_ticker(df_htf, _htf_indicator_fn)


def _1m_feature_fn(close, high, low, open_, volume):
    """Compute all 1-minute microstructure features (design.md section 3.1)."""
    f = {}
    close_safe = close.replace(0, np.nan)

    for p in RET_PERIODS_1M:
        f[f'ret_{p}'] = close.pct_change(p)

    f['range_pct'] = (high - low) / close_safe
    f['body_pct'] = (close - open_) / open_.replace(0, np.nan)

    hl_range = (high - low).replace(0, np.nan)
    f['close_pos'] = (close - low) / hl_range

    atr_14 = atr(high, low, close, 14)
    atr_60 = atr(high, low, close, 60)
    f['atr_pct_14'] = atr_14 / close_safe * 100.0
    f['atr_pct_60'] = atr_60 / close_safe * 100.0

    vol_feats = volume_features(volume, VOL_WINDOWS_1M)
    for col in vol_feats.columns:
        f[col] = vol_feats[col]

    f['hl_over_atr'] = (high - low) / atr_60.replace(0, np.nan)

    f['dist_sma20'] = close / sma(close, 20) - 1.0
    f['dist_sma60'] = close / sma(close, 60) - 1.0

    f['rsi_14_1m'] = rsi(close, 14)

    f['gap_pct'] = open_ / close.shift(1) - 1.0

    # Number of 1m bars in the trailing 30-bar window (data density proxy)
    f['bars_last_30min'] = (
        pd.Series(1.0, index=close.index).rolling(30, min_periods=1).sum()
    )
    return f


def compute_1m_features(df_1m: pd.DataFrame) -> pd.DataFrame:
    """Compute 1-minute microstructure features."""
    return _per_ticker(df_1m, _1m_feature_fn)


def compute_calendar_features(ts: pd.Timestamp) -> dict:
    """Calendar/session features for a single decision timestamp (design.md 3.3)."""
    hours = ts.hour + ts.minute / 60.0
    return {
        'tod_sin': float(np.sin(2.0 * np.pi * hours / 24.0)),
        'tod_cos': float(np.cos(2.0 * np.pi * hours / 24.0)),
        'minutes_since_open': float(ts.hour * 60 + ts.minute),
        'dow': float(ts.dayofweek),
    }


def get_last_closed_htf_bar(df_htf: pd.DataFrame, decision_ts: pd.Timestamp,
                            timeframe: str) -> pd.Series | None:
    """Return the most recent CLOSED HTF bar for a single ticker.

    A bar with start timestamp T and duration delta is available only when
    decision_ts >= T + delta, i.e. T <= decision_ts - delta. This is the
    as-of rule; using a bar whose window has not fully elapsed would leak
    future information.

    Args:
        df_htf: Pre-aggregated + indicator-enriched HTF frame for ONE ticker,
                with column 'htf_ts' (bar start timestamps).
        decision_ts: The decision moment.
        timeframe: The timeframe of df_htf.

    Returns:
        The last closed bar as a Series, or None if no closed bar exists yet.
    """
    delta = TIMEFRAME_DELTAS[timeframe]
    cutoff = decision_ts - delta
    available = df_htf[df_htf['htf_ts'] <= cutoff]
    if available.empty:
        return None
    # Rows are sorted by htf_ts; the last row is the most recent closed bar.
    return available.iloc[-1]


def build_features_as_of(df_1m_full: pd.DataFrame,
                         df_htf_indicators: dict,
                         decision_ts: pd.Timestamp,
                         ticker: str,
                         timeframes: list | None = None) -> dict:
    """Assemble the full feature vector for one decision point.

    Args:
        df_1m_full: Full 1m candle frame (all tickers), with 1m features
                    already computed via compute_1m_features.
        df_htf_indicators: dict timeframe -> HTF frame with indicators,
                    for the SAME universe, already via compute_htf_indicators.
        decision_ts: The decision moment.
        ticker: The instrument.
        timeframes: HTF list (default HTF_TIMEFRAMES).

    Returns:
        Flat dict of feature_name -> value. Missing/unavailable features are
        omitted (caller may fill with NaN for the model).
    """
    if timeframes is None:
        timeframes = HTF_TIMEFRAMES

    features = {}

    # --- 1m features at the decision bar (last 1m bar <= decision_ts) ---
    mask = (df_1m_full['ticker'] == ticker) & (df_1m_full['timestamp'] <= decision_ts)
    df_t = df_1m_full[mask]
    if not df_t.empty:
        row = df_t.sort_values('timestamp').iloc[-1]
        for col in row.index:
            if col in NON_FEATURE_COLS or col in ('open', 'high', 'low', 'close', 'volume'):
                continue
            features[f'1m_{col}'] = row[col]

    # --- HTF features (as-of, closed bars only) ---
    for tf in timeframes:
        df_htf = df_htf_indicators.get(tf)
        if df_htf is None:
            continue
        df_htf_t = df_htf[df_htf['ticker'] == ticker]
        if df_htf_t.empty:
            continue
        bar = get_last_closed_htf_bar(df_htf_t, decision_ts, tf)
        if bar is None:
            continue
        for col in bar.index:
            if col in NON_FEATURE_COLS or col in ('open', 'high', 'low', 'close', 'volume'):
                continue
            features[f'{tf}_{col}'] = bar[col]

    # --- Calendar features ---
    features.update(compute_calendar_features(pd.Timestamp(decision_ts)))

    return features
