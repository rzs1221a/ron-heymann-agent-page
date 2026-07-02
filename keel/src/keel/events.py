"""Event envelope, taxonomy, and append-only store (spec §3).

Events are immutable facts; state is always a derivation. The store
enforces append-only at the SQLite level with triggers so a bug cannot
silently rewrite history.

The ``ts`` / ``recorded_at`` distinction is load-bearing: feature
computation may only see events with ``recorded_at`` before the
prediction time (spec §7.2). All read paths here take a ``recorded_before``
cutoff for exactly that reason.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable, Optional

# --------------------------------------------------------------------------
# ULID
# --------------------------------------------------------------------------

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_ulid(ts: Optional[datetime] = None) -> str:
    """Generate a ULID: 48-bit ms timestamp + 80 bits randomness, Crockford base32."""
    ms = int((ts.timestamp() if ts else time.time()) * 1000)
    value = (ms << 80) | secrets.randbits(80)
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


# --------------------------------------------------------------------------
# Taxonomy (spec §3.2) — the v0 set, deliberately small.
# Maps event type -> payload keys we recognise (loose validation: unknown
# types are rejected; unknown payload keys are allowed but logged).
# --------------------------------------------------------------------------

EVENT_TAXONOMY: dict[str, tuple[str, ...]] = {
    # contract.*
    "contract.executed": (
        "price", "list_price", "contracted_close_date", "financing_type",
        "contingencies", "concessions", "earnest_amount", "listing_dom",
        "property_age", "property_type", "flood_zone", "hoa",
        "preapproval_verified", "home_sale_contingency",
    ),
    "contract.amended": ("what_changed",),
    "contract.extended": ("new_date", "reason", "distress"),
    "contract.terminated": ("initiator", "stated_reason"),
    # inspection.*
    "inspection.scheduled": ("date",),
    "inspection.completed": (),
    "inspection.report_received": ("issue_count", "severity_max"),
    "inspection.repair_request_sent": ("item_count", "est_cost"),
    "inspection.repair_response": ("response",),  # accepted|countered|refused
    "inspection.contingency_released": (),
    "inspection.contingency_expired": (),
    # appraisal.*
    "appraisal.ordered": (),
    "appraisal.scheduled": ("date",),
    "appraisal.received": ("value", "vs_contract_delta"),
    "appraisal.gap_open": ("amount",),
    "appraisal.gap_resolved": ("mechanism",),
    "appraisal.waived": (),
    # financing.*
    "financing.preapproval_verified": ("lender", "type"),
    "financing.application_submitted": (),
    "financing.conditions_issued": ("count", "classes"),
    "financing.condition_cleared": (),
    "financing.rate_locked": ("rate", "expiry"),
    "financing.lock_expiring": ("expiry",),
    "financing.denial": ("reason",),
    "financing.clear_to_close": (),
    # title.*
    "title.search_ordered": (),
    "title.commitment_received": ("exception_count",),
    "title.defect_found": ("defect_class",),  # lien|judgment|boundary|probate|hoa_estoppel
    "title.defect_cured": (),
    "title.cpl_issued": (),
    # insurance.*
    "insurance.quote_requested": (),
    "insurance.bound": (),
    "insurance.binding_failed": ("reason",),  # roof_age|wind|flood_zone
    # comm.* — metadata only in v0, no content stored (spec §3.2)
    "comm.message": ("channel", "from_role", "to_role", "response_latency_hrs", "thread_id"),
    # docs.*
    "docs.requested": ("doc_class",),
    "docs.received": ("doc_class", "turnaround_hrs"),
    "docs.revised": ("doc_class", "revision_n"),
    "docs.signed": ("doc_class",),
    # milestone.*
    "milestone.deadline_set": ("deadline_class", "date"),
    "milestone.deadline_met": ("deadline_class",),
    "milestone.deadline_missed": ("deadline_class", "days_over"),
    "milestone.deadline_moved": ("deadline_class", "delta_days", "mover_role"),
    # closing.*
    "closing.scheduled": ("date",),
    "closing.cd_issued": (),
    "closing.funds_confirmed": (),
    "closing.closed": ("actual_date",),
    "closing.fell_through": ("initiator", "stated_reason"),
}

ACTOR_ROLES = frozenset({
    "tc", "buyer_agent", "listing_agent", "lender", "title", "inspector",
    "client_buyer", "client_seller", "system",
})

SOURCES = frozenset({"manual", "email_ingest", "boldtrail", "mls", "doc_extract", "api"})


# --------------------------------------------------------------------------
# Envelope (spec §3.1)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Event:
    file_id: str
    ts: datetime                 # when it happened in the world
    recorded_at: datetime        # when Keel learned of it
    type: str                    # dot-namespaced, from EVENT_TAXONOMY
    actor: dict                  # {role, id}
    payload: dict = field(default_factory=dict)
    source: str = "manual"
    confidence: float = 1.0
    schema_version: int = 1
    event_id: str = field(default_factory=new_ulid)

    def validate(self) -> None:
        if self.type not in EVENT_TAXONOMY:
            raise ValueError(f"unknown event type: {self.type}")
        role = self.actor.get("role")
        if role not in ACTOR_ROLES:
            raise ValueError(f"unknown actor role: {role}")
        if self.source not in SOURCES:
            raise ValueError(f"unknown source: {self.source}")
        if not (0.0 <= self.confidence <= 1.0):
            raise ValueError(f"confidence out of range: {self.confidence}")
        if self.ts.tzinfo is None or self.recorded_at.tzinfo is None:
            raise ValueError("ts and recorded_at must be timezone-aware")
        if self.recorded_at < self.ts:
            raise ValueError("recorded_at cannot precede ts")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------
# Append-only store
# --------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    event_id        TEXT PRIMARY KEY,
    file_id         TEXT NOT NULL,
    ts              TEXT NOT NULL,
    recorded_at     TEXT NOT NULL,
    type            TEXT NOT NULL,
    actor           TEXT NOT NULL,
    payload         TEXT NOT NULL,
    source          TEXT NOT NULL,
    confidence      REAL NOT NULL,
    schema_version  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_file ON events (file_id, recorded_at);

CREATE TRIGGER IF NOT EXISTS events_no_update
BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events log is append-only'); END;

CREATE TRIGGER IF NOT EXISTS events_no_delete
BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events log is append-only'); END;
"""


class EventStore:
    """Append-only event log backed by SQLite (Postgres/Supabase in prod — sql/)."""

    def __init__(self, path: str = ":memory:"):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._conn = sqlite3.connect(path)
        self._conn.executescript(_SCHEMA)

    def append(self, event: Event) -> str:
        event.validate()
        self._conn.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                event.event_id, event.file_id,
                event.ts.isoformat(), event.recorded_at.isoformat(),
                event.type, json.dumps(event.actor), json.dumps(event.payload),
                event.source, event.confidence, event.schema_version,
            ),
        )
        self._conn.commit()
        return event.event_id

    def append_many(self, events: Iterable[Event]) -> int:
        n = 0
        for e in events:
            self.append(e)
            n += 1
        return n

    def for_file(self, file_id: str, recorded_before: Optional[datetime] = None) -> list[Event]:
        """Events for a file, optionally leakage-cut by recorded_at, ordered by world time."""
        q = "SELECT * FROM events WHERE file_id = ?"
        args: list = [file_id]
        if recorded_before is not None:
            q += " AND recorded_at < ?"
            args.append(recorded_before.isoformat())
        rows = self._conn.execute(q, args).fetchall()
        events = [self._row_to_event(r) for r in rows]
        events.sort(key=lambda e: (e.ts, e.event_id))
        return events

    def file_ids(self) -> list[str]:
        return [r[0] for r in self._conn.execute(
            "SELECT DISTINCT file_id FROM events ORDER BY file_id").fetchall()]

    @staticmethod
    def _row_to_event(r: tuple) -> Event:
        return Event(
            event_id=r[0], file_id=r[1],
            ts=datetime.fromisoformat(r[2]), recorded_at=datetime.fromisoformat(r[3]),
            type=r[4], actor=json.loads(r[5]), payload=json.loads(r[6]),
            source=r[7], confidence=r[8], schema_version=r[9],
        )
