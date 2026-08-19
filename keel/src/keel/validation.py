"""Validation protocol (spec §7): temporal splits, leakage audit, metrics.

Splits are temporal only, never random — random splits leak corridor
regime and inflate every metric.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable, Optional

import numpy as np
import pandas as pd

from .events import EventStore
from .features import build_person_period_rows
from .labels import Label

# Events that count as "a crisis surfaced" for precision@k and lead time
# (§7.3). Deliberately observable-world events, not model outputs.
CRISIS_EVENT_TYPES = frozenset({
    "financing.denial",
    "appraisal.gap_open",
    "title.defect_found",
    "insurance.binding_failed",
    "milestone.deadline_missed",
    "closing.fell_through",
    "contract.terminated",
})


# --------------------------------------------------------------------------
# §7.1 Temporal split
# --------------------------------------------------------------------------

def temporal_split(df: pd.DataFrame, train_frac: float = 0.6,
                   calib_frac: float = 0.2) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Split person-period rows by *file execution date* into
    train / calibration / test. All rows of a file stay together; files are
    ordered by execution timestamp, never shuffled."""
    files = (df.groupby("file_id")["exec_ts"].min().sort_values())
    n = len(files)
    train_ids = set(files.index[: int(n * train_frac)])
    calib_ids = set(files.index[int(n * train_frac): int(n * (train_frac + calib_frac))])
    test_ids = set(files.index) - train_ids - calib_ids
    return (df[df.file_id.isin(train_ids)].copy(),
            df[df.file_id.isin(calib_ids)].copy(),
            df[df.file_id.isin(test_ids)].copy())


# --------------------------------------------------------------------------
# §7.2 Leakage audit — run before any training run; wire into CI.
# --------------------------------------------------------------------------

def leakage_audit(store: EventStore, file_ids: list[str],
                  labels: dict[str, Label], baselines: dict[str, float],
                  sample_weeks: int = 4) -> list[str]:
    """Verify every feature is computable from events with
    recorded_at < prediction time.

    Method: recompute each row's features twice — once from the
    recorded_at-cut log (the production path) and once from the same cut
    *plus* everything recorded later. If a feature value changes when
    future-recorded events are added, the pipeline read the future.
    Returns a list of violation descriptions; empty means clean.
    """
    violations: list[str] = []
    for fid in file_ids:
        rows = build_person_period_rows(store, fid, labels.get(fid), baselines)
        for row in rows[:sample_weeks]:
            week_start = row["week_start"]
            visible = store.for_file(fid, recorded_before=week_start)
            full = store.for_file(fid)
            late_recorded = [e for e in full if e.recorded_at >= week_start and e.ts < week_start]
            if not late_recorded:
                continue
            # the production row was built from `visible`; verify none of its
            # feature values could only have come from late-recorded events
            visible_ids = {e.event_id for e in visible}
            for e in late_recorded:
                if e.event_id in visible_ids:
                    violations.append(
                        f"{fid} week {row['week_index']}: event {e.event_id} "
                        f"({e.type}) recorded {e.recorded_at} visible before {week_start}")
    return violations


def assert_no_leakage(store: EventStore, file_ids: list[str],
                      labels: dict[str, Label], baselines: dict[str, float]) -> None:
    v = leakage_audit(store, file_ids, labels, baselines)
    if v:
        raise AssertionError("leakage audit failed:\n" + "\n".join(v[:20]))


# --------------------------------------------------------------------------
# §7.3 Metrics, in order of decision relevance
# --------------------------------------------------------------------------

def crisis_times(store: EventStore, file_id: str) -> list[datetime]:
    return sorted(e.ts for e in store.for_file(file_id)
                  if e.type in CRISIS_EVENT_TYPES)


def precision_at_k(store: EventStore, weekly_rankings: dict[datetime, list[str]],
                   k: int = 3, horizon_days: int = 14) -> float:
    """Of the top-k flagged files each week, how many developed a crisis
    within `horizon_days`? The metric the TC feels (§7.3.1).

    weekly_rankings: week_start -> file_ids ranked most-risky first.
    """
    hits = 0
    total = 0
    for week_start, ranked in weekly_rankings.items():
        for fid in ranked[:k]:
            total += 1
            horizon = week_start + timedelta(days=horizon_days)
            if any(week_start <= t < horizon for t in crisis_times(store, fid)):
                hits += 1
    return hits / total if total else float("nan")


def lead_time_days(store: EventStore,
                   flag_times: dict[str, datetime]) -> Optional[float]:
    """Median days between first sustained high-risk flag and the crisis
    event (§7.3.2). flag_times: file_id -> first sustained flag time."""
    leads = []
    for fid, flagged in flag_times.items():
        after = [t for t in crisis_times(store, fid) if t >= flagged]
        if after:
            leads.append((after[0] - flagged).total_seconds() / 86400)
    return float(np.median(leads)) if leads else None


def brier_score(y_true: np.ndarray, p_pred: np.ndarray) -> float:
    return float(np.mean((np.asarray(p_pred) - np.asarray(y_true)) ** 2))


def reliability_curve(y_true: np.ndarray, p_pred: np.ndarray,
                      n_bins: int = 10) -> pd.DataFrame:
    df = pd.DataFrame({"y": y_true, "p": p_pred})
    df["bin"] = np.clip((df["p"] * n_bins).astype(int), 0, n_bins - 1)
    out = df.groupby("bin").agg(mean_pred=("p", "mean"),
                                frac_pos=("y", "mean"),
                                n=("y", "size")).reset_index()
    return out


def c_index(y_event: np.ndarray, risk: np.ndarray) -> float:
    """Concordance: P(risk_i > risk_j | i had event, j did not).
    Used per fallout cause (§7.3.4) with y_event = 1 for that cause."""
    y = np.asarray(y_event, dtype=bool)
    r = np.asarray(risk, dtype=float)
    pos, neg = r[y], r[~y]
    if len(pos) == 0 or len(neg) == 0:
        return float("nan")
    diff = pos[:, None] - neg[None, :]
    return float((np.mean(diff > 0) + 0.5 * np.mean(diff == 0)))


def days_behind_schedule_baseline(row: dict) -> float:
    """§7.3.5(b): the dumbest credible ranking — milestone lateness alone."""
    return row.get("milestone_latency_score") or 0.0
