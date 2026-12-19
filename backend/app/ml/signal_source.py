"""ML signal source for Issue #224.

Generates trading signals from raw 1m candles using a trained LightGBM model.
"""

from typing import Dict, List, Optional
from datetime import datetime

import numpy as np
import pandas as pd

from app.ml.features import (
    aggregate_1m_to_htf,
    compute_1m_features,
    compute_htf_indicators,
    build_features_as_of,
)
from app.ml.predictor import MLPredictor


class MLSignalSource:
    """Generates ML-based trading signals."""

    def __init__(
        self,
        predictor: MLPredictor,
        k_sl: float = 4.0,
        rr: float = 3.0,
        threshold: float = 0.0,
        commission_pct: float = 0.06,
        max_commission_R: float = 1.0,
    ):
        """Initialize signal source.

        Args:
            predictor: Trained MLPredictor instance
            k_sl: Stop-loss distance in ATR units (default: 4.0)
            rr: Risk-reward ratio (default: 3.0)
            threshold: Minimum predicted net_R to emit a signal (default: 0.0)
        """
        self.predictor = predictor
        self.k_sl = k_sl
        self.rr = rr
        self.threshold = threshold
        self.commission_pct = commission_pct
        self.max_commission_R = max_commission_R

    def generate_signals(
        self,
        df_1m: pd.DataFrame,
        tickers: List[str],
        decision_ts: datetime,
    ) -> List[Dict]:
        """Generate signals for multiple tickers at a single decision point.

        Args:
            df_1m: Raw 1m candles for all tickers (columns: ticker, timestamp, open, high, low, close, volume)
            tickers: List of tickers to evaluate
            decision_ts: Decision timestamp (signals are generated as-of this time)

        Returns:
            List of signal dictionaries, one per ticker that meets the threshold
        """
        signals = []

        for ticker in tickers:
            signal = self._generate_signal_for_ticker(df_1m, ticker, decision_ts)
            if signal is not None:
                signals.append(signal)

        return signals

    def _generate_signal_for_ticker(
        self,
        df_1m: pd.DataFrame,
        ticker: str,
        decision_ts: datetime,
    ) -> Optional[Dict]:
        """Generate a signal for a single ticker.

        Returns None if:
        - Insufficient data
        - Features cannot be computed
        - Prediction is below threshold
        - ATR is invalid (cannot compute stop/take)
        """
        # Filter to this ticker
        df_ticker = df_1m[df_1m['ticker'] == ticker].copy()
        if df_ticker.empty:
            return None

        # Compute 1m features
        df_1m_feat = compute_1m_features(df_ticker)

        # Aggregate to HTF and compute indicators
        htf_context = {}
        for tf in ['30min', '1h', '4h']:
            df_htf = aggregate_1m_to_htf(df_ticker, tf)
            df_htf = compute_htf_indicators(df_htf)
            htf_context[tf] = df_htf

        # Build feature vector as-of decision_ts
        features_dict = build_features_as_of(
            df_1m_feat,
            htf_context,
            decision_ts,
            ticker,
            timeframes=['30min', '1h', '4h'],
        )

        if features_dict is None:
            return None

        # build_features_as_of does not include the categorical ticker; inject
        # it so the predictor can map it to the model's category code (step 8b1).
        features_dict['ticker'] = ticker

        # Make prediction
        predicted_net_r = self.predictor.predict(features_dict)
        if predicted_net_r is None:
            return None

        # Check threshold
        if predicted_net_r < self.threshold:
            return None

        # Get current price and ATR
        entry_price = float(df_ticker.iloc[-1]['close'])
        atr_pct = features_dict.get('1m_atr_pct_60')
        if atr_pct is None or atr_pct <= 0 or not np.isfinite(atr_pct):
            return None

        # Cost-viability gate (step 7a decision, defense-in-depth):
        # commission_R = commission_pct / sl_distance_pct,
        # sl_distance_pct = k_sl * atr_pct (ATR is already in % of price).
        # Reject emission when round-trip commission >= 1 R (micro-stop geometry
        # from the 6d ATR-collapse mechanism). Step 8b measured: this gate removes
        # 0 rows from emitted signals at all tested thresholds (the model already
        # assigns low pred to micro-stop points), but it must be present so that a
        # retrained model or a shifted threshold cannot let them through.
        sl_distance_pct = self.k_sl * atr_pct
        commission_R = self.commission_pct / sl_distance_pct
        if not np.isfinite(commission_R) or commission_R > self.max_commission_R:
            return None

        # Compute stop and take
        atr = atr_pct * entry_price / 100.0
        stop = entry_price - self.k_sl * atr
        take = entry_price + self.rr * self.k_sl * atr

        # Validate geometry
        if not (0 < stop < entry_price < take):
            return None

        # Build signal
        signal = {
            'source': 'ml_model',
            'model_id': self.predictor.model_id,
            'model_version': self.predictor.model_version,
            'features_hash': self.predictor.features_hash,
            'ticker': ticker,
            'side': 'BUY',
            'signal_ts': decision_ts,
            'entry_price': entry_price,
            'stop': stop,
            'take': take,
            'confidence': predicted_net_r,
            'horizon_minutes': 120,
            'score': predicted_net_r,
        }

        return signal
