import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from keel.events import EVENT_TAXONOMY, Event, EventStore, new_ulid

NOW = datetime(2026, 3, 2, 12, 0, tzinfo=timezone.utc)


def make_event(**kw):
    defaults = dict(
        file_id="F1", ts=NOW, recorded_at=NOW + timedelta(hours=1),
        type="contract.executed", actor={"role": "tc", "id": "tc-1"},
        payload={"price": 400000})
    defaults.update(kw)
    return Event(**defaults)


def test_ulid_sortable_and_unique():
    ids = [new_ulid(NOW + timedelta(seconds=i)) for i in range(50)]
    assert ids == sorted(ids)
    assert len(set(ids)) == 50
    assert all(len(u) == 26 for u in ids)


def test_taxonomy_rejects_unknown_type():
    with pytest.raises(ValueError, match="unknown event type"):
        make_event(type="contract.ghosted").validate()


def test_recorded_at_cannot_precede_ts():
    with pytest.raises(ValueError, match="recorded_at"):
        make_event(recorded_at=NOW - timedelta(hours=1)).validate()


def test_append_only_enforced_at_db_level():
    store = EventStore()
    store.append(make_event())
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store._conn.execute("UPDATE events SET type='contract.amended'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store._conn.execute("DELETE FROM events")


def test_recorded_before_cutoff_hides_late_events():
    store = EventStore()
    store.append(make_event())
    late = make_event(type="appraisal.gap_open", payload={"amount": 10000},
                      ts=NOW + timedelta(days=1),
                      recorded_at=NOW + timedelta(days=5))
    store.append(late)
    # world-time says day 1, but Keel only learned on day 5:
    visible = store.for_file("F1", recorded_before=NOW + timedelta(days=3))
    assert [e.type for e in visible] == ["contract.executed"]
    assert len(store.for_file("F1")) == 2


def test_taxonomy_covers_spec_domains():
    domains = {t.split(".")[0] for t in EVENT_TAXONOMY}
    assert domains == {"contract", "inspection", "appraisal", "financing",
                       "title", "insurance", "comm", "docs", "milestone", "closing"}
