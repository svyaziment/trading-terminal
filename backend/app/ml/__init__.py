"""ML signal source package (Issue #224).

This package implements the machine learning pipeline for generating
trading signals from raw market data. It is designed to be a
self-contained signal source that feeds into the existing execution
infrastructure without modifying any locked strategy logic.

Modules:
    indicators  - Technical indicator computations (ATR, RSI, MACD, BB, etc.)
    features    - Feature engineering pipeline (1m microstructure + HTF as-of)
    labels      - Triple-barrier labeling for supervised learning
    dataset     - Dataset builder (extraction from DB, caching)
    train       - Model training (LightGBM, walk-forward validation)
    predictor   - Model loading and inference
    signal_source - Signal generation interface for the executor
    backtest    - ML-specific backtesting harness
    positions   - ML position management (including timeout exits)
"""
