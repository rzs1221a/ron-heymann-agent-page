from datetime import datetime, timedelta, timezone

import pytest

from keel.events import Event
from keel.labels import (FalloutCause, Label, LabelStore, TerminalOutcome,
                         resolve_on_time)
from keel.state import project_file_state

T0 = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


def ev(day, type_, payload=None, rec_lag_hrs=1):
    ts = T0 + timedelta(days=day)
    return Event(file_id="F1", ts=ts, recorded_at=ts + timedelta(hours=rec_lag_hrs),
                 type=type_, actor={"role": "tc", "id": "tc-1"}, payload=payload or {})


def contract(close_days=40):
    return ev(0, "contract.executed", {
        "price": 500000, "list_price": 490000,
        "contracted_close_date": (T0 + timedelta(days=close_days)).date().isoformat(),
        "financing_type": "conv", "contingencies": ["inspection", "financing"],
        "earnest_amount": 10000})


def test_projection_tracks_open_risk_inventory():
    events = [
        contract(),
        ev(10, "financing.conditions_issued", {"count": 3}),
        ev(12, "financing.condition_cleared"),
        ev(14, "title.defect_found", {"defect_class": "lien"}),
        ev(15, "appraisal.gap_open", {"amount": 20000}),
    ]
    s = project_file_state(events)
    assert len(s.open_conditions) == 2
    assert len(s.open_defects) == 1
    assert s.open_gap_amount == 20000
    s2 = project_file_state(events + [ev(16, "appraisal.gap_resolved", {"mechanism": "split"})])
    assert s2.open_gap_amount == 0


def test_moving_target_rule_distress_extension_does_not_move_yardstick():
    # closes on day 50 vs contracted day 40
    base = [contract(40)]
    closed = ev(50, "closing.closed",
                {"actual_date": (T0 + timedelta(days=50)).date().isoformat()})

    # distress extension to day 55: still judged late vs day 40
    distress = project_file_state(base + [
        ev(30, "contract.extended",
           {"new_date": (T0 + timedelta(days=55)).date().isoformat(),
            "reason": "lender delay", "distress": True}), closed])
    outcome, delay = resolve_on_time(distress)
    assert outcome == TerminalOutcome.CLOSED_LATE and delay == 10
    assert distress.distress_extensions == 1

    # non-distress amendment to day 55: on time
    clean = project_file_state(base + [
        ev(30, "contract.extended",
           {"new_date": (T0 + timedelta(days=55)).date().isoformat(),
            "reason": "seller convenience", "distress": False}), closed])
    assert resolve_on_time(clean)[0] == TerminalOutcome.CLOSED_ON_TIME


def test_label_store_immutable_and_forced_choice():
    store = LabelStore()
    with pytest.raises(ValueError, match="cause"):
        Label(file_id="F1", outcome=TerminalOutcome.FELL_THROUGH,
              labeled_at=T0, labeler="tc-1").validate()
    with pytest.raises(ValueError, match="free text"):
        Label(file_id="F1", outcome=TerminalOutcome.FELL_THROUGH,
              labeled_at=T0, labeler="tc-1", cause=FalloutCause.OTHER).validate()
    store.set(Label(file_id="F1", outcome=TerminalOutcome.FELL_THROUGH,
                    labeled_at=T0, labeler="tc-1",
                    cause=FalloutCause.FIN_DENIAL, trigger_event_id="X"))
    with pytest.raises(ValueError, match="already labeled"):
        store.set(Label(file_id="F1", outcome=TerminalOutcome.CLOSED_ON_TIME,
                        labeled_at=T0, labeler="tc-1"))
    # audit flag is the one mutable field; fallout labels lead the queue
    assert store.audit_queue() == ["F1"]
    store.mark_audited("F1")
    assert store.audit_queue() == []
