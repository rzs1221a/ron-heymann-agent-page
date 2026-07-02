"""Hazard model v0 (spec §6).

Discrete-time competing-risks hazard, factorized into two binary heads:

    h_f(t) = P(fallout during week t | survived to t)
    h_c(t) = P(close  during week t | survived to t, no fallout in t)

The factorization (rather than one multiclass model) is deliberate:
LightGBM supports monotonic constraints only for binary/regression
objectives, and the constraints are both cheap regularization and the
explainability guarantee the spec demands. The multinomial hazard of §2 is
recovered exactly by composition: P(fallout,t) = h_f, P(close,t) =
(1-h_f)·h_c, P(continue,t) = (1-h_f)(1-h_c).

Cause head: multinomial over fallout causes conditional on a fallout week,
blended with the empirical cause frequency (an empirical-Bayes shrink —
at 15–25 fallout events the prior does real work).

Auxiliary heads (§6): P(appraisal gap), P(conditions issued),
P(deadline missed) within 14 days — trained on the frequent intermediate
labels; their predictions are exposed as early-warning outputs.

Calibration: isotonic regression fit on a temporal holdout (§6, §7).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from sklearn.isotonic import IsotonicRegression

from . import MODEL_VERSION
from .features import (AUX_TARGETS, CATEGORICAL_FEATURES, FEATURE_NAMES,
                       FEATURE_REGISTRY)

LGBM_PARAMS = dict(
    n_estimators=300,
    learning_rate=0.05,
    num_leaves=7,          # shallow: n is small, regularization is the game
    min_child_samples=20,
    reg_alpha=1.0,
    reg_lambda=5.0,
    subsample=0.9,
    subsample_freq=1,
    colsample_bytree=0.8,
    verbose=-1,
)


@dataclass
class OutcomeDistribution:
    """Calibrated distribution over terminal outcomes for one file-week."""
    p_close_on_time: float
    p_close_late: float
    p_fallout: float
    expected_delay_days: float
    cause_probs: dict[str, float]
    hazard_fallout_next_week: float
    aux: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "p_close_on_time": round(self.p_close_on_time, 4),
            "p_close_late": round(self.p_close_late, 4),
            "p_fallout": round(self.p_fallout, 4),
            "expected_delay_days": round(self.expected_delay_days, 1),
            "cause_probs": {k: round(v, 4) for k, v in self.cause_probs.items()},
            "hazard_fallout_next_week": round(self.hazard_fallout_next_week, 4),
            "aux": {k: round(v, 4) for k, v in self.aux.items()},
        }


def feature_snapshot_hash(features: dict) -> str:
    canon = json.dumps(
        {k: (None if (isinstance(v, float) and np.isnan(v)) else v)
         for k, v in sorted(features.items()) if k in FEATURE_NAMES},
        sort_keys=True, default=str)
    return hashlib.sha256(canon.encode()).hexdigest()[:16]


def _matrix(df: pd.DataFrame) -> pd.DataFrame:
    X = df.reindex(columns=FEATURE_NAMES)
    for c in CATEGORICAL_FEATURES:
        X[c] = X[c].astype("category")
    for c in X.columns:
        if c not in CATEGORICAL_FEATURES:
            X[c] = pd.to_numeric(X[c], errors="coerce")
    return X


class KeelHazardModel:
    """Two-head discrete hazard + cause head + auxiliary heads + isotonic calibration."""

    def __init__(self) -> None:
        self.version = MODEL_VERSION
        self.fitted_at: Optional[datetime] = None
        monotone = [f.monotone for f in FEATURE_REGISTRY]
        self._fallout = LGBMClassifier(**LGBM_PARAMS, monotone_constraints=monotone)
        # close-hazard: monotone constraints are stated vs the *fallout*
        # hazard; the close head is left unconstrained.
        self._close = LGBMClassifier(**LGBM_PARAMS)
        self._aux = {name: LGBMClassifier(**LGBM_PARAMS) for name in AUX_TARGETS}
        self._iso_fallout: Optional[IsotonicRegression] = None
        self._iso_close: Optional[IsotonicRegression] = None
        self._cause_freq: dict[str, float] = {}
        self._cause_model: Optional[LGBMClassifier] = None
        self._cause_classes: list[str] = []

    # ------------------------------------------------------------------
    def fit(self, train: pd.DataFrame, calib: Optional[pd.DataFrame] = None) -> "KeelHazardModel":
        """``train``/``calib`` are person-period frames from features.build_dataset.

        ``calib`` must be a *temporal* holdout (files executed after the
        training cutoff) — calibration on a random slice would inherit the
        leak §7.1 warns about.
        """
        X = _matrix(train)
        y_fall = (train["label"] == "fallout").astype(int).to_numpy()
        self._fallout.fit(X, y_fall)

        no_fall = train[train["label"] != "fallout"]
        self._close.fit(_matrix(no_fall), (no_fall["label"] == "close").astype(int).to_numpy())

        for name in AUX_TARGETS:
            self._aux[name].fit(X, train[name].astype(int).to_numpy())

        # cause head on fallout weeks, shrunk toward empirical frequency
        falls = train[(train["label"] == "fallout") & train["fallout_cause"].notna()]
        if len(falls):
            counts = falls["fallout_cause"].value_counts(normalize=True)
            self._cause_freq = counts.to_dict()
            self._cause_classes = sorted(counts.index)
            if len(self._cause_classes) >= 2 and len(falls) >= 10:
                self._cause_model = LGBMClassifier(
                    n_estimators=100, num_leaves=4, min_child_samples=5,
                    reg_lambda=10.0, verbose=-1)
                self._cause_model.fit(_matrix(falls), falls["fallout_cause"])

        if calib is not None and len(calib) >= 30:
            Xc = _matrix(calib)
            raw_f = self._fallout.predict_proba(Xc)[:, 1]
            self._iso_fallout = IsotonicRegression(
                y_min=1e-4, y_max=1 - 1e-4, out_of_bounds="clip").fit(
                raw_f, (calib["label"] == "fallout").astype(int))
            nc = calib[calib["label"] != "fallout"]
            if len(nc) >= 30:
                raw_c = self._close.predict_proba(_matrix(nc))[:, 1]
                self._iso_close = IsotonicRegression(
                    y_min=1e-4, y_max=1 - 1e-4, out_of_bounds="clip").fit(
                    raw_c, (nc["label"] == "close").astype(int))

        self.fitted_at = datetime.utcnow()
        return self

    # ------------------------------------------------------------------
    def hazards(self, rows: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
        """Per-row (h_fallout, h_close), calibrated where a calibrator exists."""
        X = _matrix(rows)
        h_f = self._fallout.predict_proba(X)[:, 1]
        h_c = self._close.predict_proba(X)[:, 1]
        if self._iso_fallout is not None:
            h_f = self._iso_fallout.predict(h_f)
        if self._iso_close is not None:
            h_c = self._iso_close.predict(h_c)
        return h_f, h_c

    def aux_predictions(self, rows: pd.DataFrame) -> dict[str, np.ndarray]:
        X = _matrix(rows)
        return {name: m.predict_proba(X)[:, 1] for name, m in self._aux.items()}

    def cause_distribution(self, row: pd.DataFrame) -> dict[str, float]:
        if not self._cause_freq:
            return {}
        if self._cause_model is None:
            return dict(self._cause_freq)
        probs = self._cause_model.predict_proba(_matrix(row))[0]
        model_dist = dict(zip(self._cause_model.classes_, probs))
        # empirical-Bayes shrink: 50/50 blend of model and corpus frequency
        return {c: 0.5 * model_dist.get(c, 0.0) + 0.5 * self._cause_freq.get(c, 0.0)
                for c in set(model_dist) | set(self._cause_freq)}

    # ------------------------------------------------------------------
    def predict_file(self, current_row: dict, horizon_weeks: int = 16) -> OutcomeDistribution:
        """Compose per-week hazards into an outcome distribution.

        Landmarking approximation: covariates are frozen at their current
        values except the deterministic clock features (week_index,
        days_to_contracted_close, lock_runway_days), which advance week by
        week. Residual survival mass past the horizon is assigned to
        close-late (a deal that drags past horizon is a late deal, not a
        free pass).
        """
        base = dict(current_row)
        rows = []
        for k in range(horizon_weeks):
            r = dict(base)
            r["week_index"] = base.get("week_index", 0) + k
            for clock in ("days_to_contracted_close", "lock_runway_days"):
                if base.get(clock) is not None:
                    r[clock] = base[clock] - 7 * k
            rows.append(r)
        frame = pd.DataFrame(rows)
        h_f, h_c = self.hazards(frame)

        surv = 1.0
        p_fallout = 0.0
        p_on_time = 0.0
        p_late = 0.0
        delay_mass = 0.0
        dtc = base.get("days_to_contracted_close")
        for k in range(horizon_weeks):
            pf = surv * h_f[k]
            pc = surv * (1 - h_f[k]) * h_c[k]
            p_fallout += pf
            days_past = (7 * (k + 1)) - dtc if dtc is not None else 0
            if dtc is None or days_past <= 0:
                p_on_time += pc
            else:
                p_late += pc
                delay_mass += pc * days_past
            surv *= (1 - h_f[k]) * (1 - h_c[k])
        # residual mass -> late at horizon
        if surv > 0:
            p_late += surv
            if dtc is not None:
                delay_mass += surv * max(7 * horizon_weeks - dtc, 7)

        total = p_on_time + p_late + p_fallout
        p_on_time, p_late, p_fallout = (p_on_time / total, p_late / total, p_fallout / total)

        aux = {name: float(v[0]) for name, v in self.aux_predictions(frame.iloc[[0]]).items()}
        cause = self.cause_distribution(frame.iloc[[0]])
        return OutcomeDistribution(
            p_close_on_time=float(p_on_time),
            p_close_late=float(p_late),
            p_fallout=float(p_fallout),
            expected_delay_days=float(delay_mass / p_late) if p_late > 1e-9 else 0.0,
            cause_probs=cause,
            hazard_fallout_next_week=float(h_f[0]),
            aux=aux,
        )
