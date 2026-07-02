"""Cold-start points heuristic (spec §6).

Transparent, ships in CloseOS triage on day one, and is the baseline the
model must beat under the §7 protocol before it replaces this. Operates on
the same feature dict the model consumes, so the two are always comparable
row-for-row.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class HeuristicResult:
    score: int
    reasons: list[str]

    @property
    def band(self) -> str:
        if self.score >= 60:
            return "intervention"
        if self.score >= 25:
            return "broker_visibility"
        return "green"


# (condition, points, reason) — every rule cites the signal it fires on so
# the TC sees *why* a file is ranked, not just that it is.
def score_file(features: dict) -> HeuristicResult:
    pts = 0
    reasons: list[str] = []

    def add(p: int, reason: str) -> None:
        nonlocal pts
        pts += p
        reasons.append(f"+{p} {reason}")

    if (features.get("gap_open_pct_price") or 0) > 0:
        add(30, "open appraisal gap")
    missed = features.get("deadlines_missed") or 0
    if missed:
        add(min(15 * missed, 45), f"{missed} missed deadline(s)")
    if (features.get("silent_role_pairs") or 0) >= 1 and (features.get("week_index", 0) >= 2):
        add(20, "silent channel ≥7 days (stalled role-pair)")
    lock = features.get("lock_runway_days")
    dtc = features.get("days_to_contracted_close")
    if lock is not None and dtc is not None and lock < dtc:
        add(20, "rate lock expires before contracted close")
    if (features.get("distress_extensions") or 0) > 0:
        add(25, "distress-flagged extension")
    if features.get("insurance_binding_failed"):
        add(30, "insurance binding failed")
    if (features.get("open_defects") or 0) > 0:
        add(15, "uncured title defect")
    age = features.get("max_condition_age_days") or 0
    if age > 14:
        add(15, f"underwriting condition open {age:.0f} days")
    if (features.get("comm_longest_silence_days") or 0) > 7:
        add(10, "file silent >7 days")
    if (features.get("milestone_latency_score") or 0) > 7:
        add(10, "milestones running >1 week behind corridor baseline")

    return HeuristicResult(score=pts, reasons=reasons)


# Hard triggers (§8): any of these forces intervention language regardless
# of the model's probability output.
HARD_TRIGGER_FEATURES = (
    "insurance_binding_failed",
)


def has_hard_trigger(features: dict) -> bool:
    if features.get("insurance_binding_failed"):
        return True
    if (features.get("gap_open_pct_price") or 0) > 0.05:
        return True
    lock = features.get("lock_runway_days")
    return lock is not None and lock < 7
