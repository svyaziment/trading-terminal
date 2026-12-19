"""Technical indicator computations for the ML signal source.

All functions are causal (no lookahead): the value at index i depends
only on data at indices <= i. This is verified by unit tests.

Convention:
    - Input: pandas Series/DataFrame with numeric values.
    - Output: pandas Series/DataFrame aligned with input index.
    - NaN propagation: initial periods where insufficient history exists
      are filled with NaN (not zero), so downstream consumers can
      distinguish "not enough data" from "indicator is zero".
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def sma(series: pd.Series, window: int) -> pd.Series:
    """Simple Moving Average over `window` periods.

    Args:
        series: Price or volume series.
        window: Lookback window size (must be >= 1).

    Returns:
        Series with SMA values; first (window-1) values are NaN.
    """
    if window < 1:
        raise ValueError(f"sma window must be >= 1, got {window}")
    return series.rolling(window=window, min_periods=window).mean()


def ema(series: pd.Series, span: int) -> pd.Series:
    """Exponential Moving Average with given span.

    Uses pandas ewm with adjust=False for recursive EMA.
    The first value equals the first observation (standard warmup).

    Args:
        series: Price series.
        span: EMA span (decay parameter).

    Returns:
        Series with EMA values.
    """
    if span < 1:
        raise ValueError(f"ema span must be >= 1, got {span}")
    return series.ewm(span=span, adjust=False, min_periods=span).mean()


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    """True Range: max(high-low, |high-prev_close|, |low-prev_close|).

    The first value is high-low (no previous close available).

    Args:
        high: High prices.
        low: Low prices.
        close: Close prices.

    Returns:
        Series of true range values.
    """
    prev_close = close.shift(1)
    tr1 = high - low
    tr2 = (high - prev_close).abs()
    tr3 = (low - prev_close).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    # First bar: no prev_close, use high-low
    tr.iloc[0] = high.iloc[0] - low.iloc[0] if len(high) > 0 else np.nan
    return tr


def atr(high: pd.Series, low: pd.Series, close: pd.Series,
        period: int = 14) -> pd.Series:
    """Average True Range using EMA smoothing (Wilder's method).

    Args:
        high: High prices.
        low: Low prices.
        close: Close prices.
        period: ATR period (default 14).

    Returns:
        Series of ATR values; first (period-1) values are NaN.
    """
    tr = true_range(high, low, close)
    # Wilder's smoothing is EMA with alpha=1/period, equivalent to span=2*period-1
    return tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Relative Strength Index (Wilder's smoothing).

    Args:
        close: Close prices.
        period: RSI period (default 14).

    Returns:
        Series of RSI values in [0, 100]; first `period` values are NaN.
    """
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)

    # Wilder's smoothing (EMA with alpha=1/period)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()

    rs = avg_gain / avg_loss.replace(0, np.nan)
    result = 100.0 - (100.0 / (1.0 + rs))
    # When avg_loss is 0 and avg_gain > 0, RSI should be 100
    result = result.where(avg_loss != 0, 100.0)
    # When avg_gain is 0 and avg_loss is 0, RSI is undefined (NaN)
    both_zero = (avg_gain == 0) & (avg_loss == 0)
    result[both_zero] = np.nan
    return result


def macd(close: pd.Series, fast: int = 12, slow: int = 26,
         signal: int = 9) -> pd.DataFrame:
    """MACD (Moving Average Convergence Divergence).

    Args:
        close: Close prices.
        fast: Fast EMA period (default 12).
        slow: Slow EMA period (default 26).
        signal: Signal line EMA period (default 9).

    Returns:
        DataFrame with columns: macd, signal, histogram.
    """
    ema_fast = close.ewm(span=fast, adjust=False, min_periods=fast).mean()
    ema_slow = close.ewm(span=slow, adjust=False, min_periods=slow).mean()
    macd_line = ema_fast - ema_slow
    signal_line = macd_line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    histogram = macd_line - signal_line
    return pd.DataFrame({
        'macd': macd_line,
        'signal': signal_line,
        'histogram': histogram,
    })


def bollinger(close: pd.Series, window: int = 20,
              num_std: float = 2.0) -> pd.DataFrame:
    """Bollinger Bands.

    Args:
        close: Close prices.
        window: Moving average window (default 20).
        num_std: Number of standard deviations (default 2.0).

    Returns:
        DataFrame with columns: middle, upper, lower, width, position.
        - width: (upper - lower) / middle
        - position: (close - lower) / (upper - lower), in [0,1] when
          price is within bands, can exceed when outside.
    """
    middle = close.rolling(window=window, min_periods=window).mean()
    std = close.rolling(window=window, min_periods=window).std()
    upper = middle + num_std * std
    lower = middle - num_std * std
    width = (upper - lower) / middle.replace(0, np.nan)
    band_range = (upper - lower).replace(0, np.nan)
    position = (close - lower) / band_range
    return pd.DataFrame({
        'middle': middle,
        'upper': upper,
        'lower': lower,
        'width': width,
        'position': position,
    })


def returns(close: pd.Series, periods: list[int]) -> pd.DataFrame:
    """Compute simple returns over multiple periods.

    Args:
        close: Close prices.
        periods: List of lookback periods (e.g. [1, 5, 15, 30, 60, 120]).

    Returns:
        DataFrame with columns ret_{period} for each period.
    """
    result = {}
    for p in periods:
        result[f'ret_{p}'] = close.pct_change(periods=p)
    return pd.DataFrame(result)


def volume_features(volume: pd.Series, windows: list[int] = None) -> pd.DataFrame:
    """Volume-based features: SMA ratios and z-scores.

    Args:
        volume: Volume series.
        windows: Windows for SMA (default [20, 60]).

    Returns:
        DataFrame with vol_ratio_{w} and vol_z_{w} columns.
    """
    if windows is None:
        windows = [20, 60]
    result = {}
    vol_float = volume.astype(float)
    for w in windows:
        vol_sma = vol_float.rolling(window=w, min_periods=w).mean()
        vol_std = vol_float.rolling(window=w, min_periods=w).std()
        result[f'vol_ratio_{w}'] = vol_float / vol_sma.replace(0, np.nan)
        result[f'vol_z_{w}'] = (vol_float - vol_sma) / vol_std.replace(0, np.nan)
    return pd.DataFrame(result)
