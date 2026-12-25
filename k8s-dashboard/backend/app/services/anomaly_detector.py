"""
Anomaly detection for cluster metrics (Isolation Forest).

Until enough samples exist, simple threshold rules are used instead and the
result says so ("method": "rules").
"""
import logging
from collections import deque
from typing import Any, Dict, List, Tuple

import numpy as np
from sklearn.ensemble import IsolationForest
from sklearn.preprocessing import StandardScaler

from app.utils.clock import now_iso

logger = logging.getLogger(__name__)

MIN_TRAINING_SAMPLES = 50
RETRAIN_EVERY = 50
FAILED_STATES = ("Failed", "Error", "CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull",
                 "CreateContainerConfigError", "OOMKilled")

# metric -> (warning level, anomaly level)
RULES = {
    "cpu_percent": (80, 90),
    "memory_percent": (85, 95),
    "pod_restarts": (3, 5),
    "pod_failed_count": (1, 3),
}


class AnomalyDetector:
    def __init__(self, contamination: float = 0.1, n_estimators: int = 100, random_state: int = 42):
        self._params = dict(contamination=contamination, n_estimators=n_estimators, random_state=random_state)
        self._model = None
        self._scaler = None
        self._features: List[str] = []
        self._samples: deque = deque(maxlen=1000)
        self._since_training = 0
        self._anomalies: deque = deque(maxlen=100)

    @property
    def is_trained(self) -> bool:
        return self._model is not None

    # --------------------------------------------------------------- learning
    def observe(self, metrics: Dict[str, float]) -> None:
        """Add one sample and (re)train when enough new data has arrived."""
        if self._samples and set(self._samples[-1]) != set(metrics):
            # e.g. metrics-server appeared: old samples are no longer comparable
            self._samples.clear()
            self._model = None
            self._since_training = 0
        self._samples.append({k: float(v) for k, v in metrics.items()})
        self._since_training += 1
        if len(self._samples) >= MIN_TRAINING_SAMPLES and (
            not self.is_trained or self._since_training >= RETRAIN_EVERY
        ):
            self._train()

    def _train(self) -> None:
        self._features = sorted(self._samples[0])
        data = np.array([[s[f] for f in self._features] for s in self._samples])
        self._scaler = StandardScaler().fit(data)
        self._model = IsolationForest(**self._params).fit(self._scaler.transform(data))
        self._since_training = 0
        logger.info("Anomaly model trained on %d samples", len(self._samples))

    # -------------------------------------------------------------- detection
    def detect(self, metrics: Dict[str, float], record: bool = False) -> Tuple[bool, float, Dict[str, Any]]:
        """Return (is_anomaly, score 0-1 where higher is worse, details)."""
        if not self.is_trained or set(self._features) != set(metrics):
            result = self.check_rules(metrics)
        else:
            row = np.array([[float(metrics[f]) for f in self._features]])
            raw = float(self._model.decision_function(self._scaler.transform(row))[0])
            is_anomaly = raw < 0
            # decision_function is negative for outliers and rarely below -0.5
            score = min(1.0, -raw / 0.5) if is_anomaly else 0.0
            result = (is_anomaly, score, {
                "method": "isolation_forest",
                "is_anomaly": is_anomaly,
                "raw_score": raw,
                "normalized_score": score,
                "features_analyzed": list(self._features),
                "contributing_factors": self._factors(metrics) if is_anomaly else [],
                "timestamp": now_iso(),
            })
        if record and result[0]:
            self._anomalies.append(result[2])
        return result

    @staticmethod
    def check_rules(metrics: Dict[str, float]) -> Tuple[bool, float, Dict[str, Any]]:
        score, is_anomaly, factors = 0.0, False, []
        for feature, (warning, anomaly) in RULES.items():
            value = float(metrics.get(feature, 0) or 0)
            if value > anomaly:
                is_anomaly, score = True, max(score, 0.9)
                factors.append({"feature": feature, "value": value, "threshold": anomaly})
            elif value > warning:
                score = max(score, 0.5)
                factors.append({"feature": feature, "value": value, "threshold": warning})
        return is_anomaly, score, {
            "method": "rules",
            "is_anomaly": is_anomaly,
            "normalized_score": score,
            "contributing_factors": factors,
            "timestamp": now_iso(),
        }

    def _factors(self, metrics: Dict[str, float]) -> List[Dict[str, Any]]:
        """Metrics that sit far from their own history, most unusual first."""
        factors = []
        for feature in self._features:
            values = np.array([s[feature] for s in self._samples])
            mean, std, current = float(values.mean()), float(values.std()), float(metrics[feature])
            if std == 0:
                if current != mean:
                    factors.append({"feature": feature, "current_value": current, "mean": mean,
                                    "std": 0.0, "z_score": None, "severity": "high"})
                continue
            z = (current - mean) / std
            if abs(z) > 2:
                factors.append({"feature": feature, "current_value": current, "mean": mean, "std": std,
                                "z_score": z, "severity": "high" if abs(z) > 3 else "medium"})
        return sorted(factors, key=lambda f: abs(f["z_score"] or 99), reverse=True)

    # ---------------------------------------------------------------- reports
    def get_anomaly_history(self, limit: int = 20) -> List[Dict[str, Any]]:
        return list(self._anomalies)[-limit:][::-1] if limit > 0 else []

    def get_metrics_summary(self) -> Dict[str, Any]:
        summary: Dict[str, Any] = {
            "total_samples": len(self._samples),
            "samples_needed": max(0, MIN_TRAINING_SAMPLES - len(self._samples)),
            "model_trained": self.is_trained,
            "anomalies_detected": len(self._anomalies),
            "features": {},
        }
        for feature in (self._samples[-1] if self._samples else {}):
            values = np.array([s[feature] for s in self._samples])
            summary["features"][feature] = {
                "min": float(values.min()), "max": float(values.max()),
                "mean": float(values.mean()), "std": float(values.std()),
            }
        return summary
