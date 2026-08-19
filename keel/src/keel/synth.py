"""Synthetic transaction corpus for pipeline development and testing.

NOT training data for production — this exists so the entire pipeline
(events → projection → features → hazard model → validation → triage) can
be built, tested, and demonstrated before live Heymann Williams files
accumulate, and so the leakage audit has something to chew on (§10.5:
recorded_at lags ts, sometimes by days).

The generator draws a latent fragility per file from observable risk
factors, then simulates escrow week by week, emitting taxonomy-valid
events. Outcomes emerge from the simulated events, not from a hidden coin
flip at the end — so the features genuinely predict the labels.
"""

from __future__ import annotations

import random
from datetime import date, datetime, timedelta, timezone

from .events import Event, EventStore, new_ulid
from .labels import FalloutCause, Label, TerminalOutcome

ROLES = ["tc", "buyer_agent", "listing_agent", "lender", "title", "client_buyer"]


def _actor(role: str) -> dict:
    return {"role": role, "id": f"{role}-1"}


class _File:
    def __init__(self, rng: random.Random, exec_dt: datetime, idx: int):
        self.rng = rng
        self.file_id = f"HW-{idx:04d}-{new_ulid(exec_dt)[:6]}"
        self.exec_dt = exec_dt
        self.events: list[Event] = []

        self.financing = rng.choices(
            ["cash", "conv", "fha", "va", "jumbo"], weights=[15, 45, 22, 10, 8])[0]
        self.price = rng.uniform(250_000, 900_000)
        self.list_price = self.price / rng.uniform(0.95, 1.06)
        self.escrow_days = rng.choice([30, 35, 40, 45, 50, 60])
        self.close_date = exec_dt.date() + timedelta(days=self.escrow_days)
        self.earnest_pct = rng.choice([0.01, 0.02, 0.03, 0.05])
        self.preapproved = self.financing == "cash" or rng.random() < 0.7
        self.flood = rng.random() < 0.25
        self.hurricane = 6 <= exec_dt.month <= 11
        self.home_sale = rng.random() < 0.12
        self.contingencies = ["inspection"] + (
            ["financing"] if self.financing != "cash" else []) + (
            ["appraisal"] if self.financing != "cash" and rng.random() < 0.8 else []) + (
            ["home_sale"] if self.home_sale else [])

        # latent fragility from observable factors — features can see its causes
        f = 0.06
        f += {"cash": -0.04, "conv": 0.0, "fha": 0.07, "va": 0.04, "jumbo": 0.05}[self.financing]
        f += 0.05 if not self.preapproved else 0.0
        f += 0.04 if self.earnest_pct <= 0.01 else 0.0
        f += 0.06 if self.home_sale else 0.0
        f += 0.05 if (self.flood and self.hurricane) else 0.0
        f += 0.05 if self.price / self.list_price > 1.03 else 0.0
        f += rng.uniform(-0.02, 0.05)
        self.fragility = max(0.01, min(f, 0.5))

    # -- helpers --------------------------------------------------------
    def emit(self, day: float, type_: str, payload: dict | None = None,
             role: str = "tc", lag_days: float | None = None) -> None:
        ts = self.exec_dt + timedelta(days=day)
        # recorded_at lags ts: usually hours, sometimes days (backfill/email)
        lag = lag_days if lag_days is not None else (
            self.rng.uniform(2, 36) / 24 if self.rng.random() < 0.85
            else self.rng.uniform(1.5, 5))
        self.events.append(Event(
            file_id=self.file_id, ts=ts,
            recorded_at=ts + timedelta(days=lag),
            type=type_, actor=_actor(role), payload=payload or {},
            source=self.rng.choice(["manual", "email_ingest", "api"])))

    def comm(self, day: float, frm: str, to: str, slow: float) -> None:
        self.emit(day, "comm.message",
                  {"channel": "email", "from_role": frm, "to_role": to,
                   "response_latency_hrs": round(self.rng.expovariate(1 / (6 + 40 * slow)), 1),
                   "thread_id": f"t{self.rng.randint(1, 9)}"}, role=frm)


def generate_file(rng: random.Random, exec_dt: datetime, idx: int
                  ) -> tuple[list[Event], Label]:
    """Simulate one escrow. Returns (events, terminal label)."""
    f = _File(rng, exec_dt, idx)
    fr = f.fragility

    f.emit(0, "contract.executed", {
        "price": round(f.price), "list_price": round(f.list_price),
        "contracted_close_date": f.close_date.isoformat(),
        "financing_type": f.financing, "contingencies": f.contingencies,
        "earnest_amount": round(f.price * f.earnest_pct),
        "listing_dom": rng.randint(3, 90), "property_age": rng.randint(0, 60),
        "flood_zone": f.flood, "hoa": rng.random() < 0.4,
        "preapproval_verified": f.preapproved,
        "home_sale_contingency": f.home_sale}, lag_days=0.05)
    f.emit(0.5, "milestone.deadline_set",
           {"deadline_class": "inspection", "date": (exec_dt.date() + timedelta(days=12)).isoformat()})

    fallout: tuple[float, FalloutCause] | None = None  # (day, cause)
    drag = 0.0   # accumulated schedule slip in days

    # --- inspection track (days 5-14) ---
    insp_day = 7 + rng.expovariate(1 / (2 + 8 * fr))
    f.emit(insp_day - 2, "inspection.scheduled", {"date": (exec_dt + timedelta(days=insp_day)).date().isoformat()}, role="inspector")
    f.emit(insp_day, "inspection.completed", role="inspector")
    issues = rng.randint(0, 4) + (3 if rng.random() < fr else 0)
    f.emit(insp_day + 1, "inspection.report_received",
           {"issue_count": issues, "severity_max": min(issues, 5)}, role="inspector")
    if issues >= 4:
        f.emit(insp_day + 3, "inspection.repair_request_sent",
               {"item_count": issues, "est_cost": issues * 900}, role="buyer_agent")
        resp = rng.choices(["accepted", "countered", "refused"],
                           weights=[6, 3, 1 + 6 * fr])[0]
        f.emit(insp_day + 5, "inspection.repair_response", {"response": resp}, role="listing_agent")
        if resp == "refused" and rng.random() < 0.6:
            fallout = (insp_day + 7, FalloutCause.INSPECTION_WALKAWAY)
        else:
            drag += 3
    if fallout is None:
        f.emit(insp_day + 6, "inspection.contingency_released", role="buyer_agent")
        f.emit(insp_day + 6.1, "milestone.deadline_met", {"deadline_class": "inspection"})

    # --- financing track ---
    if f.financing != "cash" and (fallout is None or fallout[0] > 6):
        f.emit(2 + 4 * fr, "financing.application_submitted", role="lender")
        f.emit(4, "financing.rate_locked",
               {"rate": round(rng.uniform(5.8, 7.2), 2),
                "expiry": (exec_dt.date() + timedelta(days=f.escrow_days + rng.choice([-5, 0, 5, 10]))).isoformat()},
               role="lender")
        n_cond = rng.randint(0, 2) + (rng.randint(2, 5) if rng.random() < 2.2 * fr else 0)
        if n_cond:
            cond_day = 12 + rng.uniform(0, 6)
            f.emit(cond_day, "financing.conditions_issued",
                   {"count": n_cond, "classes": ["income", "asset"][:max(1, n_cond // 2)]},
                   role="lender")
            cleared = 0
            for i in range(n_cond):
                clear_day = cond_day + (i + 1) * rng.uniform(2, 5 + 18 * fr)
                if clear_day < f.escrow_days + 20:
                    f.emit(clear_day, "financing.condition_cleared", role="lender")
                    cleared += 1
            if cleared < n_cond and rng.random() < 0.55 and fallout is None:
                fallout = (f.escrow_days - rng.uniform(0, 8), FalloutCause.FIN_CONDITIONS)
            drag += (n_cond - cleared) * 4 + n_cond
        if fallout is None and rng.random() < 0.9 * fr:
            fallout = (18 + rng.uniform(0, 15), FalloutCause.FIN_DENIAL)
            f.emit(fallout[0] - 1, "financing.denial", {"reason": "dti"}, role="lender")

    # --- appraisal track ---
    if "appraisal" in f.contingencies and (fallout is None or fallout[0] > 20):
        f.emit(8, "appraisal.ordered", role="lender")
        appr_day = 18 + rng.expovariate(1 / (2 + 10 * fr))
        over_ask = f.price / f.list_price > 1.02
        gap_p = 0.10 + (0.30 if over_ask else 0) + 0.4 * fr
        if rng.random() < gap_p:
            gap = f.price * rng.uniform(0.01, 0.06)
            f.emit(appr_day, "appraisal.received",
                   {"value": round(f.price - gap), "vs_contract_delta": -round(gap)}, role="lender")
            f.emit(appr_day + 0.5, "appraisal.gap_open", {"amount": round(gap)})
            if rng.random() < 0.65:
                f.emit(appr_day + rng.uniform(3, 9), "appraisal.gap_resolved",
                       {"mechanism": rng.choice(["price_reduction", "cash", "split"])})
                drag += 5
            elif fallout is None:
                fallout = (appr_day + rng.uniform(4, 10), FalloutCause.APPRAISAL_GAP)
        else:
            f.emit(appr_day, "appraisal.received",
                   {"value": round(f.price * rng.uniform(1.0, 1.04)), "vs_contract_delta": 0},
                   role="lender")

    # --- title track ---
    f.emit(3, "title.search_ordered", role="title")
    f.emit(14 + 8 * fr, "title.commitment_received", {"exception_count": rng.randint(0, 3)}, role="title")
    if rng.random() < 0.06 + 0.5 * fr:
        d_day = 16 + rng.uniform(0, 10)
        f.emit(d_day, "title.defect_found",
               {"defect_class": rng.choice(["lien", "judgment", "hoa_estoppel", "probate"])},
               role="title")
        if rng.random() < 0.75:
            f.emit(d_day + rng.uniform(4, 14), "title.defect_cured", role="title")
            drag += 6
        elif fallout is None:
            fallout = (d_day + rng.uniform(7, 16), FalloutCause.TITLE_DEFECT)

    # --- insurance track (corridor-critical) ---
    f.emit(6, "insurance.quote_requested", role="buyer_agent")
    unbindable_p = 0.03 + (0.18 if (f.flood and f.hurricane) else 0.02 if f.flood else 0)
    if rng.random() < unbindable_p:
        f.emit(15, "insurance.binding_failed",
               {"reason": "flood_zone" if f.flood else "roof_age"}, role="buyer_agent")
        if rng.random() < 0.5 and fallout is None:
            fallout = (22 + rng.uniform(0, 8), FalloutCause.INSURANCE_UNBINDABLE)
        else:
            f.emit(24, "insurance.bound", role="buyer_agent")
            drag += 4
    else:
        f.emit(12 + rng.uniform(0, 8), "insurance.bound", role="buyer_agent")

    # --- home-sale contingency / remorse ---
    if f.home_sale and rng.random() < 0.30 and fallout is None:
        fallout = (rng.uniform(14, f.escrow_days), FalloutCause.HOME_SALE_CONTINGENCY)
    if fallout is None and rng.random() < 0.3 * fr:
        fallout = (rng.uniform(5, 15), FalloutCause.BUYER_REMORSE)
    if fallout is None and rng.random() < 0.01:
        fallout = (rng.uniform(10, f.escrow_days), FalloutCause.FORCE_MAJEURE)

    end_day = fallout[0] if fallout else None

    # --- comms & docs cadence, weekly, degrading with fragility ---
    horizon = end_day if end_day else f.escrow_days + drag
    day = 1.0
    while day < horizon:
        # healthy files chat steadily; fragile files go quiet in stretches
        if rng.random() > 0.35 * fr * 2:
            frm, to = rng.sample(ROLES, 2)
            f.comm(day, frm, to, slow=fr)
        if rng.random() < 0.5:
            f.emit(day + 0.2, "docs.requested", {"doc_class": "disclosure"})
            f.emit(day + 0.2 + rng.uniform(0.2, 1 + 6 * fr), "docs.received",
                   {"doc_class": "disclosure",
                    "turnaround_hrs": round(rng.uniform(4, 24 + 200 * fr), 1)})
        if rng.random() < 0.6 * fr:
            f.emit(day + 0.5, "docs.revised", {"doc_class": "contract", "revision_n": 2})
        day += rng.uniform(1.5, 4)

    # --- schedule stress: missed deadlines & extensions from drag ---
    if drag > 4:
        f.emit(min(20.0, horizon - 1), "milestone.deadline_missed",
               {"deadline_class": "financing", "days_over": int(drag // 2)})
    distress = fallout is not None or drag > 12
    yardstick_days = f.escrow_days
    if drag > 8 and horizon > 25:
        f.emit(f.escrow_days - 8, "contract.extended",
               {"new_date": (f.close_date + timedelta(days=int(drag))).isoformat(),
                "reason": "lender delay", "distress": distress})
        if not distress:
            # non-distress amendment moves the on-time yardstick (§4.1)
            yardstick_days = f.escrow_days + int(drag)

    # --- terminal ---
    week_of_death = None
    if fallout:
        d, cause = fallout
        f.emit(d, "closing.fell_through",
               {"initiator": "buyer", "stated_reason": cause.value.lower()},
               role="buyer_agent", lag_days=0.2)
        week_of_death = int(d // 7)
        outcome, delay = TerminalOutcome.FELL_THROUGH, None
        trigger = f.events[-1].event_id
    else:
        cause, trigger = None, None
        actual = f.escrow_days + max(0, drag - rng.uniform(0, 4))
        f.emit(actual - 5, "closing.scheduled",
               {"date": (exec_dt + timedelta(days=actual)).date().isoformat()})
        f.emit(actual - 3, "closing.cd_issued", role="lender")
        if f.financing != "cash":
            f.emit(actual - 4, "financing.clear_to_close", role="lender")
        f.emit(actual, "closing.funds_confirmed", role="title")
        f.emit(actual, "closing.closed",
               {"actual_date": (exec_dt + timedelta(days=actual)).date().isoformat()},
               role="title", lag_days=0.1)
        # on-time judged vs non-distress-amended date (§4.1); distress
        # extensions don't move the yardstick, so drag makes files late
        late_by = actual - yardstick_days
        if late_by > 0.5:
            outcome, delay = TerminalOutcome.CLOSED_LATE, int(late_by)
        else:
            outcome, delay = TerminalOutcome.CLOSED_ON_TIME, None

    label = Label(
        file_id=f.file_id, outcome=outcome,
        labeled_at=f.events[-1].ts + timedelta(hours=rng.uniform(2, 70)),
        labeler="tc-1", delay_days=delay, cause=cause,
        cause_free_text=None, trigger_event_id=trigger,
        week_of_death=week_of_death)
    return f.events, label


def generate_corpus(n_files: int = 200, seed: int = 7,
                    start: date = date(2025, 1, 6),
                    span_days: int = 540) -> tuple[EventStore, dict[str, Label]]:
    rng = random.Random(seed)
    store = EventStore()
    labels: dict[str, Label] = {}
    for i in range(n_files):
        exec_dt = datetime.combine(
            start + timedelta(days=rng.uniform(0, span_days)),
            datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=rng.randint(9, 17))
        events, label = generate_file(rng, exec_dt, i)
        store.append_many(events)
        labels[label.file_id] = label
    return store, labels
