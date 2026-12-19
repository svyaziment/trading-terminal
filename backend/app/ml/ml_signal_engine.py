"""ML signal engine for Issue #224.

Runs MLSignalSource on live data and writes signals to trading.alerts.
Gated by ml_signal_source_enabled flag (default False). When OFF, this
module does nothing and the terminal behavior is bit-for-bit unchanged.

Integration architecture (from step 9a/9b diagnostics):
- Signals are written to trading.alerts with signal_source='ml_model'
- paper_trader.process_signals reads from trading.alerts and calls
  executor.process_signal, which applies all risk gates
- This ensures ML signals go through the same risk gates as other signals
"""

import json
import logging
import time
from typing import Dict, List, Optional

import pandas as pd

logger = logging.getLogger(__name__)


def ml_signal_to_alert_format(ml_signal: Dict) -> Dict:
    """Convert MLSignalSource output to trading.alerts format.

    ML signal format:
        {ticker, entry_price, stop, take, source, signal_ts, confidence, score, ...}

    Alert format (consumed by paper_trader.process_signals):
        {ticker, price, support_level, take_level, rr_ratio, signal_source,
         window_mode, timestamp, ...}
    """
    entry = ml_signal['entry_price']
    stop = ml_signal['stop']
    take = ml_signal['take']
    risk = entry - stop
    reward = take - entry
    rr_ratio = (reward / risk) if risk > 0 else None

    return {
        'ticker': ml_signal['ticker'],
        'price': entry,
        'support_level': stop,
        'take_level': take,
        'rr_ratio': round(rr_ratio, 4) if rr_ratio is not None else None,
        'signal_source': 'ml_model',
        'window_mode': 'window',
        'rr_mode': 'all',
        'timestamp': ml_signal['signal_ts'].isoformat() if hasattr(ml_signal['signal_ts'], 'isoformat') else str(ml_signal['signal_ts']),
        # ML-specific metadata (stored in alerts.details)
        'model_id': ml_signal.get('model_id'),
        'model_version': ml_signal.get('model_version'),
        'features_hash': ml_signal.get('features_hash'),
        'confidence': ml_signal.get('confidence'),
        'horizon_minutes': ml_signal.get('horizon_minutes'),
        'score': ml_signal.get('score'),
    }


def get_recent_candles_for_ml(db, ticker: str, minutes: int = 600, now_ref=None) -> pd.DataFrame:
    """Query 1m candles for a ticker as-of now_ref within a trailing window.

    now_ref must be naive MSK wall-clock (the same convention as the candle
    table). The upper bound removes lookahead; the lower bound bounds the
    feature warm-up window. Callers must normalize an aware now (e.g. the
    AWARE _now_msk) via .replace(tzinfo=None) before passing it here.
    """
    if now_ref is None:
        raise ValueError("now_ref is required; wall-clock UTC must never be used")
    now_ref = pd.Timestamp(now_ref)
    if now_ref.tzinfo is not None:
        raise ValueError("now_ref must be naive to match candle timestamps")
    cutoff = now_ref - pd.Timedelta(minutes=minutes)
    df = db.select(
        "SELECT ticker, timestamp, open, high, low, close, volume "
        "FROM trading.candles_1min_raw "
        "WHERE ticker = %s AND timestamp >= %s AND timestamp <= %s "
        "ORDER BY timestamp",
        (ticker, cutoff, now_ref),
    ).to_dataframe()
    if df.empty:
        return df
    for c in ['open', 'high', 'low', 'close', 'volume']:
        df[c] = pd.to_numeric(df[c], errors='coerce')
    df['timestamp'] = pd.to_datetime(df['timestamp'])
    return df


def save_ml_signal(db, signal: Dict):
    """Write an ML signal to trading.alerts in the standard format."""
    try:
        alert = ml_signal_to_alert_format(signal)
        db.execute(
            "INSERT INTO trading.alerts (alert_type, ticker, message, details, created_at) "
            "VALUES (%s, %s, %s, %s, now())",
            ('signal', alert['ticker'],
             f"Signal ml_model: {alert['ticker']} @ {alert['price']:.2f} "
             f"(support {alert['support_level']:.2f}, take {alert['take_level']:.2f})",
             json.dumps(alert, default=str)),
        )
        logger.info(f"ML SIGNAL: {alert['ticker']} @ {alert['price']:.4f} "
                    f"(stop {alert['support_level']:.2f}, take {alert['take_level']:.2f})")
    except Exception as e:
        logger.error(f"save_ml_signal error: {e}")


def run_ml_signal_engine(
    tickers: Optional[List[str]] = None,
    duration_minutes: int = 60,
    check_interval_sec: int = 30,
    now_fn=None,
):
    """Main loop: MLSignalSource.generate_signals on live data, signals to alerts.

    Gated by ml_signal_source_enabled flag. When OFF, returns immediately.
    """
    from app.analytics.trading_config import get_ml_signal_source_config
    from app.db.db_manager import DBManager

    config = get_ml_signal_source_config()
    if not config.get('enabled', False):
        logger.info("ML signal source disabled (ml_signal_source_enabled=False). Skipping.")
        return

    # Import ML modules only when enabled (avoid loading lightgbm when OFF)
    from app.ml.predictor import MLPredictor
    from app.ml.signal_source import MLSignalSource

    model_path = config['model_path']
    k_sl = config['k_sl']
    rr = config['rr']
    threshold = config['threshold']
    candles_lookback = config.get('candles_lookback_minutes', 600)

    # Load model and extract feature names
    import lightgbm as lgb
    booster = lgb.Booster(model_file=model_path)
    feature_names = booster.feature_name()
    categorical_features = ['ticker'] if 'ticker' in feature_names else []

    predictor = MLPredictor(model_path, feature_names, categorical_features=categorical_features)
    signal_source = MLSignalSource(
        predictor, k_sl=k_sl, rr=rr, threshold=threshold,
        commission_pct=float(config.get('commission_pct', 0.06)),
        max_commission_R=float(config.get('max_commission_R', 1.0)),
    )

    # Get tickers
    if tickers is None:
        from app.analytics.trading_config import LIVE_UNIVERSE
        tickers = list(LIVE_UNIVERSE)

    logger.info(f"ML signal engine: {len(tickers)} tickers, model={model_path}, "
                f"k_sl={k_sl}, rr={rr}, threshold={threshold}, "
                f"duration {duration_minutes} min")

    if now_fn is None:
        from app.analytics.online_signals import _now_msk
        now_fn = _now_msk

    db = DBManager()
    start_time = time.time()
    signals_emitted = 0

    try:
        while (time.time() - start_time) < (duration_minutes * 60):
            now = time.time()

            # now_fn may return AWARE (production _now_msk = UTC+3) or already
            # NAIVE (tests). .replace(tzinfo=None) strips the offset in the aware
            # case and is a no-op in the naive case, yielding naive MSK wall-clock
            # that matches the naive candle timestamps. This reproduces the
            # canonical pattern from online_signals.py lines 82/94/273.
            now_msk = pd.Timestamp(now_fn()).replace(tzinfo=None)

            # Query candles for all tickers, with a per-ticker freshness guard.
            all_candles = []
            stale_max = pd.Timedelta(minutes=float(config.get('max_stale_minutes', 60)))
            for tk in tickers:
                df = get_recent_candles_for_ml(
                    db, tk, minutes=candles_lookback, now_ref=now_msk)
                if df.empty:
                    continue
                last_ts = df['timestamp'].max()
                if now_msk - last_ts > stale_max:
                    logger.warning(
                        "ML stale skip: %s last_ts=%s age>%s", tk, last_ts, stale_max)
                    continue
                all_candles.append(df)

            if all_candles:
                df_1m = pd.concat(all_candles, ignore_index=True)
                decision_ts = now_msk

                # Generate signals
                signals = signal_source.generate_signals(df_1m, tickers, decision_ts)

                # Write signals to alerts
                for sig in signals:
                    save_ml_signal(db, sig)
                    signals_emitted += 1

            # Wait for next check
            elapsed = time.time() - now
            if elapsed < check_interval_sec:
                time.sleep(check_interval_sec - elapsed)

    except KeyboardInterrupt:
        logger.info("ML signal engine interrupted")
    finally:
        db.close_pool()
        logger.info(f"ML signal engine finished: {signals_emitted} signals emitted")


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="ML signal engine (Issue #224)")
    ap.add_argument("--duration", type=int, default=60,
                    help="run duration in minutes (matches online_signals.py pattern)")
    ap.add_argument("--interval", type=int, default=30,
                    help="check interval in seconds")
    ap.add_argument("--tickers", default=None,
                    help="comma-separated ticker list; default = LIVE_UNIVERSE")
    args = ap.parse_args()
    tickers = [t.strip() for t in args.tickers.split(",")] if args.tickers else None
    run_ml_signal_engine(
        tickers=tickers,
        duration_minutes=args.duration,
        check_interval_sec=args.interval,
    )
