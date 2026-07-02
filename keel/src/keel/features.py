"""Feature registry and person-period row construction (spec §2, §5).

Hard cap: 35 features. Every feature carries a rationale and a fair-housing
note (§5.4) — the registry *is* the compliance document.

Rows are person-periods: one per (file, week-in-escrow), features computed
from events with ``recorded_at`` strictly before the week start, labeled
with what happened during the week (continue | close | fallout).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Optional

import pandas as pd

from .events import Event, EventStore
from .labels import Label, TerminalOutcome, TRAINING_EXCLUDED_CAUSES
from .state import MILESTONE_EVENTS, FileState, project_file_state

FEATURE_CAP = 35

# Monotone direction is w.r.t. the FALLOUT hazard: +1 = risk non-decreasing
# in the feature, -1 = non-increasing, 0 = unconstrained (spec §6).
@dataclass(frozen=True)
class FeatureSpec:
    name: str
    klass: str            # static | dynamic | context
    monotone: int         # -1 | 0 | +1 vs fallout hazard
    rationale: str
    fair_housing: str = "No protected-class content or proxy."
    categorical: bool = False


FEATURE_REGISTRY: list[FeatureSpec] = [
    # ---- static (§5.1) ------------------------------------------------
    FeatureSpec("price_list_ratio", "static", 0,
                "Over-ask contracts carry appraisal-gap exposure."),
    FeatureSpec("financing_type", "static", 0,
                "Cash/conv/FHA/VA/jumbo have different fallout physics.",
                categorical=True),
    FeatureSpec("escrow_length_days", "static", 0,
                "Short escrows compress every downstream latency."),
    FeatureSpec("n_contingencies", "static", 1,
                "Each contingency is a live exit door."),
    FeatureSpec("earnest_pct", "static", -1,
                "Skin in the game deters walkaways."),
    FeatureSpec("listing_dom", "static", 0,
                "Stale listings correlate with condition/price issues."),
    FeatureSpec("property_age", "static", 0,
                "Older stock drives inspection and insurability risk."),
    FeatureSpec("flood_zone", "static", 1,
                "Physical-risk geography only (§5.4): insurability risk.",
                fair_housing="Physical-risk level geography — permitted class."),
    FeatureSpec("hoa", "static", 0,
                "Estoppel/HOA docs are a known title-side delay source."),
    FeatureSpec("preapproval_verified", "static", -1,
                "Verified preapproval at execution derisks financing."),
    FeatureSpec("hurricane_season", "static", 1,
                "Jun–Nov binding windows close abruptly in FL corridor."),
    FeatureSpec("home_sale_contingency", "static", 1,
                "Buyer's concurrent sale is a coupled failure mode."),
    # ---- dynamic (§5.2) -----------------------------------------------
    FeatureSpec("week_index", "dynamic", 0,
                "Hazard is time-varying; week-in-escrow is the clock."),
    FeatureSpec("days_to_contracted_close", "dynamic", 0,
                "Runway remaining against the yardstick date."),
    FeatureSpec("events_last_week", "dynamic", 0,
                "Momentum: dead files go quiet, dying files go loud."),
    FeatureSpec("events_wow_delta", "dynamic", 0,
                "Week-over-week activity trend."),
    FeatureSpec("docs_turnaround_hrs_median", "dynamic", 1,
                "Slow document turnaround is early-stage drag."),
    FeatureSpec("doc_revision_count", "dynamic", 1,
                "Redraft churn signals disputes."),
    FeatureSpec("comm_median_latency_hrs", "dynamic", 1,
                "Response latency by role this week — cadence is the signal."),
    FeatureSpec("comm_longest_silence_days", "dynamic", 1,
                "Longest silent gap; a stalled channel leads the crisis."),
    FeatureSpec("silent_role_pairs", "dynamic", 1,
                "Role-pairs with zero contact in 7 days (lender-TC stall)."),
    FeatureSpec("open_conditions", "dynamic", 1,
                "Open underwriting conditions inventory."),
    FeatureSpec("max_condition_age_days", "dynamic", 1,
                "Aging conditions are the ones that kill files."),
    FeatureSpec("open_defects", "dynamic", 1,
                "Uncured title defects."),
    FeatureSpec("gap_open_pct_price", "dynamic", 1,
                "Unresolved appraisal gap as % of price."),
    FeatureSpec("days_to_next_deadline", "dynamic", -1,
                "Imminent hard deadlines raise event risk (risk rises as it falls)."),
    FeatureSpec("lock_runway_days", "dynamic", -1,
                "Rate-lock expiry vs projected close."),
    FeatureSpec("deadlines_missed", "dynamic", 1,
                "Missed deadlines to date."),
    FeatureSpec("deadlines_moved", "dynamic", 1,
                "Deadline churn count."),
    FeatureSpec("cum_deadline_delta_days", "dynamic", 1,
                "Cumulative slip absorbed by the schedule."),
    FeatureSpec("distress_extensions", "dynamic", 1,
                "TC-flagged distress extensions (§4.1)."),
    FeatureSpec("milestone_latency_score", "dynamic", 1,
                "Mean days-late vs corridor-median milestone latency — the moat feature."),
    FeatureSpec("insurance_binding_failed", "dynamic", 1,
                "Failed binding attempt — corridor-critical hard trigger."),
    # ---- context (§5.3) — earn their place at v1; rate level included as
    # an optional pass-through so the plumbing exists.
    FeatureSpec("rate_level_30yr", "context", 0,
                "Macro regime; temporal validation must prove it (§5.3)."),
]

assert len(FEATURE_REGISTRY) <= FEATURE_CAP, "feature cap (35) exceeded — §5 is a hard cap"

FEATURE_NAMES = [f.name for f in FEATURE_REGISTRY]
CATEGORICAL_FEATURES = [f.name for f in FEATURE_REGISTRY if f.categorical]
MONOTONE_CONSTRAINTS = [f.monotone for f in FEATURE_REGISTRY]

# Corridor milestone latency baselines, in days from execution (§5.2):
# bootstrap from TC priors for the first ~50 files, then compute from the log.
DEFAULT_CORRIDOR_BASELINES: dict[str, float] = {
    "financing.application_submitted": 5,
    "inspection.completed": 10,
    "appraisal.received": 21,
    "title.commitment_received": 18,
    "insurance.bound": 20,
    "financing.clear_to_close": 38,
    "closing.cd_issued": 42,
}


def compute_corridor_baselines(store: EventStore, file_ids: list[str],
                               min_files: int = 50) -> dict[str, float]:
    """Median observed milestone latency across closed files; falls back to
    TC priors until the corpus is dense enough."""
    if len(file_ids) < min_files:
        return dict(DEFAULT_CORRIDOR_BASELINES)
    latencies: dict[str, list[float]] = {m: [] for m in MILESTONE_EVENTS}
    for fid in file_ids:
        events = store.for_file(fid)
        exec_ts = next((e.ts for e in events if e.type == "contract.executed"), None)
        if exec_ts is None:
            continue
        for e in events:
            if e.type in latencies:
                latencies[e.type].append((e.ts - exec_ts).total_seconds() / 86400)
    return {
        m: (median(v) if v else DEFAULT_CORRIDOR_BASELINES[m])
        for m, v in latencies.items()
    }


# --------------------------------------------------------------------------
# Feature computation for one (file, week) — leakage-safe by construction:
# the caller passes only events with recorded_at < week_start.
# --------------------------------------------------------------------------

def compute_features(state: FileState, week_index: int, week_start: datetime,
                     baselines: dict[str, float],
                     rate_level_30yr: Optional[float] = None) -> dict:
    on = week_start.date()
    exec_ts = state.executed_ts or week_start
    week_ago = week_start - timedelta(days=7)
    two_weeks_ago = week_start - timedelta(days=14)

    recent = [e for e in state.events if e.ts >= week_ago]
    prev = [e for e in state.events if two_weeks_ago <= e.ts < week_ago]

    comms = [e for e in recent if e.type == "comm.message"]
    latencies = [e.payload.get("response_latency_hrs") for e in comms
                 if e.payload.get("response_latency_hrs") is not None]

    # longest silent gap across all events in the last 14 days
    window = sorted([e.ts for e in state.events if e.ts >= two_weeks_ago]) or [week_start]
    gaps = [(b - a).total_seconds() / 86400 for a, b in zip(window, window[1:])]
    tail_gap = (week_start - window[-1]).total_seconds() / 86400
    longest_silence = max(gaps + [tail_gap]) if (gaps or tail_gap >= 0) else 0.0

    # role-pairs with zero contact in the trailing 7 days, among pairs that
    # were ever in contact on this file
    all_pairs = {(e.payload.get("from_role"), e.payload.get("to_role"))
                 for e in state.events if e.type == "comm.message"}
    recent_pairs = {(e.payload.get("from_role"), e.payload.get("to_role")) for e in comms}
    silent_pairs = len(all_pairs - recent_pairs)

    docs_recv = [e for e in state.events if e.type == "docs.received"]
    turnarounds = [e.payload.get("turnaround_hrs") for e in docs_recv
                   if e.payload.get("turnaround_hrs") is not None]

    # milestone latency vs corridor baseline: for milestones past their
    # expected day, days late (hit late, or still missing); early hits count 0.
    lateness: list[float] = []
    day_in_escrow = (week_start - exec_ts).total_seconds() / 86400
    for m, expected in baselines.items():
        hit = state.milestones_hit.get(m)
        if hit is not None:
            lateness.append(max(0.0, (hit - exec_ts).total_seconds() / 86400 - expected))
        elif day_in_escrow > expected:
            lateness.append(day_in_escrow - expected)
    latency_score = sum(lateness) / len(lateness) if lateness else 0.0

    cond_ages = [(week_start - c.opened_ts).total_seconds() / 86400
                 for c in state.open_conditions]

    price = state.price or 0.0
    return {
        # static
        "price_list_ratio": (price / state.list_price) if state.list_price else None,
        "financing_type": state.financing_type,
        "escrow_length_days": (
            (state.contracted_close_date - exec_ts.date()).days
            if state.contracted_close_date else None),
        "n_contingencies": len(state.contingencies),
        "earnest_pct": (state.earnest_amount / price) if (state.earnest_amount and price) else None,
        "listing_dom": state.listing_dom,
        "property_age": state.property_age,
        "flood_zone": int(state.flood_zone),
        "hoa": int(state.hoa),
        "preapproval_verified": int(state.preapproval_verified_at_execution),
        "hurricane_season": int(6 <= exec_ts.month <= 11),
        "home_sale_contingency": int(state.home_sale_contingency),
        # dynamic
        "week_index": week_index,
        "days_to_contracted_close": state.days_to_contracted_close(on),
        "events_last_week": len(recent),
        "events_wow_delta": len(recent) - len(prev),
        "docs_turnaround_hrs_median": median(turnarounds) if turnarounds else None,
        "doc_revision_count": sum(1 for e in state.events if e.type == "docs.revised"),
        "comm_median_latency_hrs": median(latencies) if latencies else None,
        "comm_longest_silence_days": longest_silence,
        "silent_role_pairs": silent_pairs,
        "open_conditions": len(state.open_conditions),
        "max_condition_age_days": max(cond_ages) if cond_ages else 0.0,
        "open_defects": len(state.open_defects),
        "gap_open_pct_price": (state.open_gap_amount / price) if price else 0.0,
        "days_to_next_deadline": state.next_deadline_in_days(on),
        "lock_runway_days": state.lock_runway_days(on),
        "deadlines_missed": state.deadlines_missed,
        "deadlines_moved": state.deadlines_moved,
        "cum_deadline_delta_days": state.cum_deadline_delta_days,
        "distress_extensions": state.distress_extensions,
        "milestone_latency_score": latency_score,
        "insurance_binding_failed": int(
            state.insurance_binding_failed and not state.insurance_bound),
        # context
        "rate_level_30yr": rate_level_30yr,
    }


# --------------------------------------------------------------------------
# Person-period construction (§2)
# --------------------------------------------------------------------------

# Auxiliary self-labeling targets (§4.3): did the event occur within the
# next 14 days? ~10× more frequent than fallout; regularize the sparse head.
AUX_TARGETS = {
    "aux_appraisal_gap": ("appraisal.gap_open",),
    "aux_conditions_issued": ("financing.conditions_issued",),
    "aux_deadline_missed": ("milestone.deadline_missed",),
}


def build_person_period_rows(store: EventStore, file_id: str,
                             label: Optional[Label],
                             baselines: dict[str, float],
                             snapshot_at: Optional[datetime] = None,
                             max_weeks: int = 26) -> list[dict]:
    """One row per (file, week-in-escrow).

    Features use only events recorded before the week start (leakage cut in
    the store query). Week label is what happened during the week:
    continue | close | fallout. In-flight files yield censored rows
    (all 'continue') — the survival framing uses every observed week.
    """
    all_events = store.for_file(file_id)
    exec_ts = next((e.ts for e in all_events if e.type == "contract.executed"), None)
    if exec_ts is None:
        return []

    terminal_ts: Optional[datetime] = None
    outcome: Optional[str] = None
    if label is not None:
        if label.outcome == TerminalOutcome.FELL_THROUGH:
            outcome = "fallout"
            if label.cause in TRAINING_EXCLUDED_CAUSES:
                outcome = None  # censor at week-of-death (§4.2)
        else:
            outcome = "close"
        terminal_ts = next(
            (e.ts for e in all_events
             if e.type in ("closing.closed", "closing.fell_through", "contract.terminated")),
            None)

    end = min(filter(None, [terminal_ts, snapshot_at, exec_ts + timedelta(weeks=max_weeks)]))

    rows = []
    for w in range(max_weeks):
        week_start = exec_ts + timedelta(weeks=w)
        week_end = week_start + timedelta(weeks=1)
        if week_start >= end and w > 0:
            break
        # leakage cut: only events Keel had recorded before the week start
        visible = store.for_file(file_id, recorded_before=week_start)
        if not visible:
            continue
        state = project_file_state(visible, as_of=week_start)
        if state.terminal is not None:
            break  # file already terminal before this week started
        feats = compute_features(state, w, week_start, baselines)

        if terminal_ts is not None and week_start <= terminal_ts < week_end:
            week_label = outcome or "censored"
        else:
            week_label = "continue"
        if week_label == "censored":
            break  # force-majeure death week: drop, file censored here

        row = {"file_id": file_id, "week_start": week_start,
               "exec_ts": exec_ts, "label": week_label,
               "fallout_cause": (label.cause.value
                                 if (week_label == "fallout" and label and label.cause)
                                 else None),
               **feats}
        # auxiliary targets: event of that type occurs in [week_start, +14d)
        horizon = week_start + timedelta(days=14)
        for aux, types in AUX_TARGETS.items():
            row[aux] = int(any(
                e.type in types and week_start <= e.ts < horizon for e in all_events))
        rows.append(row)
        if week_label != "continue":
            break
    return rows


def build_dataset(store: EventStore, labels: dict[str, Label],
                  baselines: Optional[dict[str, float]] = None,
                  snapshot_at: Optional[datetime] = None) -> pd.DataFrame:
    baselines = baselines or dict(DEFAULT_CORRIDOR_BASELINES)
    rows: list[dict] = []
    for fid in store.file_ids():
        rows.extend(build_person_period_rows(
            store, fid, labels.get(fid), baselines, snapshot_at=snapshot_at))
    df = pd.DataFrame(rows)
    if not df.empty:
        df["financing_type"] = df["financing_type"].astype("category")
    return df
