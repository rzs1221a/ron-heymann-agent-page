"""Serving: prediction log + triage (spec §7.4, §8).

The prediction log is the company's track record, the audit trail for
Certified, and free future training data. It is append-only and it ships
before the first score does — every inference passes through here.

Triage bands (§8, thresholds are product decisions — tune with the TC):
    < 5%   fallout risk  -> client surface stays green
    5–15%                -> broker visibility
    > 15%  or hard trigger -> intervention language
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from .heuristic import HeuristicResult, has_hard_trigger, score_file
from .model import OutcomeDistribution, feature_snapshot_hash

_SCHEMA = """
CREATE TABLE IF NOT EXISTS predictions (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id               TEXT NOT NULL,
    ts                    TEXT NOT NULL,
    model_version         TEXT NOT NULL,
    feature_snapshot_hash TEXT NOT NULL,
    output_distribution   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pred_file ON predictions (file_id, ts);

CREATE TRIGGER IF NOT EXISTS predictions_no_update
BEFORE UPDATE ON predictions
BEGIN SELECT RAISE(ABORT, 'prediction log is append-only'); END;

CREATE TRIGGER IF NOT EXISTS predictions_no_delete
BEFORE DELETE ON predictions
BEGIN SELECT RAISE(ABORT, 'prediction log is append-only'); END;
"""


class PredictionLog:
    def __init__(self, path: str = ":memory:"):
        self._conn = sqlite3.connect(path)
        self._conn.executescript(_SCHEMA)

    def record(self, file_id: str, ts: datetime, model_version: str,
               features: dict, output: dict) -> str:
        h = feature_snapshot_hash(features)
        self._conn.execute(
            "INSERT INTO predictions (file_id, ts, model_version,"
            " feature_snapshot_hash, output_distribution) VALUES (?,?,?,?,?)",
            (file_id, ts.isoformat(), model_version, h, json.dumps(output)))
        self._conn.commit()
        return h

    def for_file(self, file_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT ts, model_version, feature_snapshot_hash, output_distribution"
            " FROM predictions WHERE file_id=? ORDER BY ts", (file_id,)).fetchall()
        return [{"ts": r[0], "model_version": r[1],
                 "feature_snapshot_hash": r[2],
                 "output_distribution": json.loads(r[3])} for r in rows]

    def count(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]


# --------------------------------------------------------------------------
# Triage
# --------------------------------------------------------------------------

GREEN_MAX = 0.05
BROKER_MAX = 0.15


@dataclass
class TriageEntry:
    file_id: str
    p_fallout: float
    band: str                       # green | broker_visibility | intervention
    hard_trigger: bool
    recommended_action: str
    heuristic: HeuristicResult
    output: Optional[OutcomeDistribution] = None


def _band(p_fallout: float, hard_trigger: bool) -> str:
    if hard_trigger or p_fallout > BROKER_MAX:
        return "intervention"
    if p_fallout > GREEN_MAX:
        return "broker_visibility"
    return "green"


def _recommend(features: dict, heuristic: HeuristicResult) -> str:
    """The score must arrive with a recommended action, or it's a dashboard
    — and Kedge doesn't build dashboards (§9)."""
    if heuristic.reasons:
        top = heuristic.reasons[0].split(" ", 1)[1]
        return f"Act on: {top}. " + (
            f"Also: {heuristic.reasons[1].split(' ', 1)[1]}" if len(heuristic.reasons) > 1 else "")
    return "No open risk signals; hold weekly cadence."


def triage_file(file_id: str, features: dict,
                output: Optional[OutcomeDistribution] = None) -> TriageEntry:
    heur = score_file(features)
    trigger = has_hard_trigger(features)
    if output is not None:
        p = output.p_fallout
    else:
        # heuristic-only mode (cold start): map points to a pseudo-probability
        p = min(heur.score / 100.0, 0.95)
    return TriageEntry(
        file_id=file_id, p_fallout=p, band=_band(p, trigger),
        hard_trigger=trigger,
        recommended_action=_recommend(features, heur),
        heuristic=heur, output=output)


def morning_triage(entries: list[TriageEntry]) -> list[TriageEntry]:
    """Rank the TC's active files by risk, hard triggers first (§1)."""
    return sorted(entries, key=lambda e: (not e.hard_trigger, -e.p_fallout))
