"""file_state projection (spec §3.3).

Rebuildable from the log at any timestamp. Features are computed from this
projection *as of* week boundaries — never from live state — so training
and inference see identical feature semantics.

The projection consumes events already filtered by ``recorded_at < as_of``
(the caller does the leakage cut via EventStore.for_file); within that set
events are replayed in world-time (``ts``) order.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

from .events import Event


@dataclass
class OpenItem:
    opened_ts: datetime
    detail: dict = field(default_factory=dict)


@dataclass
class FileState:
    file_id: str
    as_of: Optional[datetime] = None

    # contract terms (from contract.executed)
    executed_ts: Optional[datetime] = None
    price: Optional[float] = None
    list_price: Optional[float] = None
    contracted_close_date: Optional[date] = None      # original, at execution
    effective_close_date: Optional[date] = None       # after non-distress amendments
    financing_type: Optional[str] = None
    contingencies: list = field(default_factory=list)
    earnest_amount: Optional[float] = None
    listing_dom: Optional[int] = None
    property_age: Optional[int] = None
    flood_zone: bool = False
    hoa: bool = False
    preapproval_verified_at_execution: bool = False
    home_sale_contingency: bool = False

    # open-risk inventory
    open_conditions: list[OpenItem] = field(default_factory=list)
    open_defects: list[OpenItem] = field(default_factory=list)
    open_gap_amount: float = 0.0
    rate_lock_expiry: Optional[date] = None

    # deadline behaviour
    deadlines: dict[str, date] = field(default_factory=dict)
    deadlines_missed: int = 0
    deadlines_moved: int = 0
    cum_deadline_delta_days: int = 0
    distress_extensions: int = 0

    # progress markers
    milestones_hit: dict[str, datetime] = field(default_factory=dict)
    financing_application_submitted: bool = False
    clear_to_close: bool = False
    insurance_bound: bool = False
    insurance_binding_failed: bool = False

    # terminal
    terminal: Optional[str] = None          # closed | fell_through
    terminal_ts: Optional[datetime] = None
    actual_close_date: Optional[date] = None

    # raw log slice retained for windowed (comm/docs/momentum) features
    events: list[Event] = field(default_factory=list)

    # ---- convenience -------------------------------------------------
    def days_to_contracted_close(self, on: date) -> Optional[int]:
        if self.contracted_close_date is None:
            return None
        return (self.contracted_close_date - on).days

    def next_deadline_in_days(self, on: date) -> Optional[int]:
        future = [(d - on).days for d in self.deadlines.values() if d >= on]
        return min(future) if future else None

    def lock_runway_days(self, on: date) -> Optional[int]:
        if self.rate_lock_expiry is None:
            return None
        return (self.rate_lock_expiry - on).days


def _parse_date(v) -> Optional[date]:
    if v is None:
        return None
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


# Milestone markers used for latency-vs-baseline features (spec §5.2).
MILESTONE_EVENTS = (
    "financing.application_submitted",
    "inspection.completed",
    "appraisal.received",
    "title.commitment_received",
    "insurance.bound",
    "financing.clear_to_close",
    "closing.cd_issued",
)


def project_file_state(events: list[Event], as_of: Optional[datetime] = None) -> FileState:
    """Replay events (already leakage-cut by caller) into a FileState."""
    if not events:
        raise ValueError("cannot project state from zero events")
    state = FileState(file_id=events[0].file_id, as_of=as_of)
    state.events = list(events)

    for e in events:
        p = e.payload
        t = e.type

        if t == "contract.executed":
            state.executed_ts = e.ts
            state.price = p.get("price")
            state.list_price = p.get("list_price")
            state.contracted_close_date = _parse_date(p.get("contracted_close_date"))
            state.effective_close_date = state.contracted_close_date
            state.financing_type = p.get("financing_type")
            state.contingencies = p.get("contingencies", [])
            state.earnest_amount = p.get("earnest_amount")
            state.listing_dom = p.get("listing_dom")
            state.property_age = p.get("property_age")
            state.flood_zone = bool(p.get("flood_zone", False))
            state.hoa = bool(p.get("hoa", False))
            state.preapproval_verified_at_execution = bool(p.get("preapproval_verified", False))
            state.home_sale_contingency = bool(p.get("home_sale_contingency", False))

        elif t == "contract.extended":
            new_date = _parse_date(p.get("new_date"))
            if p.get("distress"):
                state.distress_extensions += 1
                # distress extensions do NOT move the on-time yardstick (§4.1)
            elif new_date is not None:
                state.effective_close_date = new_date

        elif t == "financing.application_submitted":
            state.financing_application_submitted = True
        elif t == "financing.conditions_issued":
            for _ in range(int(p.get("count", 1))):
                state.open_conditions.append(OpenItem(opened_ts=e.ts))
        elif t == "financing.condition_cleared":
            if state.open_conditions:
                state.open_conditions.pop(0)
        elif t == "financing.rate_locked":
            state.rate_lock_expiry = _parse_date(p.get("expiry"))
        elif t == "financing.clear_to_close":
            state.clear_to_close = True

        elif t == "title.defect_found":
            state.open_defects.append(OpenItem(opened_ts=e.ts, detail=p))
        elif t == "title.defect_cured":
            if state.open_defects:
                state.open_defects.pop(0)

        elif t == "appraisal.gap_open":
            state.open_gap_amount = float(p.get("amount", 0.0))
        elif t == "appraisal.gap_resolved":
            state.open_gap_amount = 0.0

        elif t == "insurance.bound":
            state.insurance_bound = True
            state.insurance_binding_failed = False
        elif t == "insurance.binding_failed":
            state.insurance_binding_failed = True

        elif t == "milestone.deadline_set":
            d = _parse_date(p.get("date"))
            if d:
                state.deadlines[p.get("deadline_class", "unknown")] = d
        elif t == "milestone.deadline_met":
            state.deadlines.pop(p.get("deadline_class", "unknown"), None)
        elif t == "milestone.deadline_missed":
            state.deadlines_missed += 1
            state.deadlines.pop(p.get("deadline_class", "unknown"), None)
        elif t == "milestone.deadline_moved":
            state.deadlines_moved += 1
            state.cum_deadline_delta_days += int(p.get("delta_days", 0))
            cls = p.get("deadline_class", "unknown")
            if cls in state.deadlines:
                state.deadlines[cls] += timedelta(days=int(p.get("delta_days", 0)))

        elif t == "closing.closed":
            state.terminal = "closed"
            state.terminal_ts = e.ts
            state.actual_close_date = _parse_date(p.get("actual_date")) or e.ts.date()
        elif t in ("closing.fell_through", "contract.terminated"):
            state.terminal = "fell_through"
            state.terminal_ts = e.ts

        if t in MILESTONE_EVENTS and t not in state.milestones_hit:
            state.milestones_hit[t] = e.ts

    return state
