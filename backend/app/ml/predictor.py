"""ML model predictor for Issue #224.

Loads a trained LightGBM model and makes predictions on new data.
Validates feature compatibility via features_hash.

Categorical features (the ticker) are handled by mapping the raw category
value (e.g. "SBER") to the integer code LightGBM uses internally. The
category lists are read from the model's pandas_categorical metadata, so the
mapping always matches what the model was trained on (step 8b1 diagnostics).
"""

import json
import hashlib
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd


class MLPredictor:
    """Loads and runs a trained LightGBM model."""

    def __init__(
        self,
        model_path: str,
        feature_names: List[str],
        categorical_features: Optional[List[str]] = None,
    ):
        """Initialize predictor.

        Args:
            model_path: Path to LightGBM model file
                (e.g., cache/ml/models/full/model_2026-H2.txt)
            feature_names: Ordered list of feature names used during training
            categorical_features: Ordered list of categorical feature names,
                aligned one-to-one with the model's pandas_categorical entries.
                Each must appear in feature_names. For this model: ["ticker"].
        """
        import lightgbm as lgb

        self.model_path = Path(model_path)
        if not self.model_path.exists():
            raise FileNotFoundError(f"Model file not found: {model_path}")

        self.model = lgb.Booster(model_file=str(self.model_path))
        self.feature_names = list(feature_names)
        self.features_hash = self._compute_features_hash()
        self.model_id = self.model_path.stem  # e.g., "model_2026-H2"
        self.model_version = "1.0"

        self.categorical_features = list(categorical_features or [])
        pandas_cat = self.model.pandas_categorical or []
        if len(self.categorical_features) != len(pandas_cat):
            raise ValueError(
                f"categorical_features has {len(self.categorical_features)} entries "
                f"but model.pandas_categorical has {len(pandas_cat)}"
            )
        self._cat_code_by_name: Dict[str, Dict[Any, int]] = {}
        self._cat_list_by_name: Dict[str, List[Any]] = {}
        for name, categories in zip(self.categorical_features, pandas_cat):
            if name not in self.feature_names:
                raise ValueError(f"categorical feature {name!r} not in feature_names")
            cats = list(categories)
            self._cat_list_by_name[name] = cats
            self._cat_code_by_name[name] = {c: i for i, c in enumerate(cats)}

    def _compute_features_hash(self) -> str:
        """Compute hash of feature names for compatibility check."""
        feature_list_str = json.dumps(self.feature_names, sort_keys=True)
        return hashlib.sha256(feature_list_str.encode()).hexdigest()[:16]

    def category_names(self, feature_name: str) -> Optional[List[Any]]:
        """Return the category list for a categorical feature, or None."""
        return self._cat_list_by_name.get(feature_name)

    def _encode(self, name: str, value: Any) -> Optional[float]:
        """Encode one feature value to a float for the model input vector.

        Returns None only for an unknown categorical value. Numeric None or
        non-numeric values become NaN, which LightGBM handles natively.
        """
        if name in self._cat_code_by_name:
            code = self._cat_code_by_name[name].get(value)
            return None if code is None else float(code)
        if value is None:
            return float("nan")
        try:
            return float(value)
        except (TypeError, ValueError):
            return float("nan")

    def predict(self, features_dict: Dict[str, Any]) -> Optional[float]:
        """Make a prediction for a single decision point.

        Categorical features (e.g. ticker) must be supplied as their raw
        category value (string); they are mapped to integer codes here.

        Returns:
            Predicted net_R value, or None if a feature is missing or a
            categorical value is unknown.
        """
        missing = set(self.feature_names) - set(features_dict.keys())
        if missing:
            return None

        vec = []
        for name in self.feature_names:
            encoded = self._encode(name, features_dict[name])
            if encoded is None:
                return None
            vec.append(encoded)

        feature_vector = np.array(vec, dtype=np.float64)
        prediction = self.model.predict(feature_vector.reshape(1, -1))[0]
        return float(prediction)

    def predict_batch(self, features_df: pd.DataFrame) -> Optional[np.ndarray]:
        """Make predictions for multiple decision points.

        Categorical columns must hold raw category values; they are mapped to
        integer codes. Returns None if a column is missing or any categorical
        value is unknown.
        """
        missing = set(self.feature_names) - set(features_df.columns)
        if missing:
            return None

        df = features_df[self.feature_names].copy()
        for name in self.categorical_features:
            code_map = self._cat_code_by_name[name]
            df[name] = df[name].map(code_map)
            if df[name].isna().any():
                return None
        X = df.values.astype(np.float64)
        return self.model.predict(X)
