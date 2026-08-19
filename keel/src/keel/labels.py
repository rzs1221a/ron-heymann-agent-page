"""Label taxonomy and labeling protocol (spec §4).

Labels are the scarcest asset in the company. The store enforces:
  - exactly one terminal label per file, immutable once set;
  - forced choice (no default) — the caller must pass an explicit outcome;
  - fallout requires a cause code; OTHER requires free text;
  - causes cite the triggering event_id where one exists.

The moving-target rule (§4.1) lives in ``resolve_on_time``: on-time is
judged against the close date as of execution or the latest *non-distress*
amendment — distress extensions never move the yardstick.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from typing import Optional

from .state import FileState


class TerminalOutcome(str, Enum):
    CLOSED_ON_TIME = "CLOSED_ON_TIME"
    CLOSED_LATE = "CLOSED_LATE"
    FELL_THROUGH = "FELL_THROUGH"


class FalloutCause(str, Enum):
    FIN_DENIAL = "FIN_DENIAL"
    FIN_CONDITIONS = "FIN_CONDITIONS"
    APPRAISAL_GAP = "APPRAISAL_GAP"
    INSPECTION_WALKAWAY = "INSPECTION_WALKAWAY"
    TITLE_DEFECT = "TITLE_DEFECT"
    INSURANCE_UNBINDABLE = "INSURANCE_UNBINDABLE"
    BUYER_REMORSE = "BUYER_REMORSE"
    SELLER_DEFAULT = "SELLER_DEFAULT"
    HOME_SALE_CONTINGENCY = "HOME_SALE_CONTINGENCY"
    FORCE_MAJEURE = "FORCE_MAJEURE"   # excluded from training and Certified coverage
    OTHER = "OTHER"


# Causes excluded from model training (§4.2): force majeure is not deal
# physics, it is weather. Files are treated as censored at week-of-death.
TRAINING_EXCLUDED_CAUSES = frozenset({FalloutCause.FORCE_MAJEURE})


@dataclass(frozen=True)
class Label:
    file_id: str
    outcome: TerminalOutcome
    labeled_at: datetime
    labeler: str
    delay_days: Optional[int] = None                 # CLOSED_LATE only
    cause: Optional[FalloutCause] = None             # FELL_THROUGH only
    cause_free_text: Optional[str] = None            # required when cause == OTHER
    trigger_event_id: Optional[str] = None           # welds the label to the log
    week_of_death: Optional[int] = None              # FELL_THROUGH only

    def validate(self) -> None:
        if self.outcome == TerminalOutcome.FELL_THROUGH:
            if self.cause is None:
                raise ValueError("FELL_THROUGH requires a cause code")
            if self.cause == FalloutCause.OTHER and not self.cause_free_text:
                raise ValueError("OTHER cause requires free text (audited monthly)")
        else:
            if self.cause is not None:
                raise ValueError("cause is only valid for FELL_THROUGH")
        if self.outcome == TerminalOutcome.CLOSED_LATE and self.delay_days is None:
            raise ValueError("CLOSED_LATE requires delay_days")


def resolve_on_time(state: FileState) -> tuple[TerminalOutcome, int]:
    """Apply the §4.1 moving-target rule to a closed file's projected state.

    Returns (outcome, delay_days). The yardstick is ``effective_close_date``,
    which the projection advances only on non-distress amendments.
    """
    if state.terminal != "closed" or state.actual_close_date is None:
        raise ValueError("resolve_on_time only applies to closed files")
    yardstick: Optional[date] = state.effective_close_date or state.contracted_close_date
    if yardstick is None:
        raise ValueError("file has no contracted close date")
    delay = (state.actual_close_date - yardstick).days
    if delay <= 0:
        return TerminalOutcome.CLOSED_ON_TIME, 0
    return TerminalOutcome.CLOSED_LATE, delay


_SCHEMA = """
CREATE TABLE IF NOT EXISTS labels (
    file_id          TEXT PRIMARY KEY,
    outcome          TEXT NOT NULL,
    labeled_at       TEXT NOT NULL,
    labeler          TEXT NOT NULL,
    delay_days       INTEGER,
    cause            TEXT,
    cause_free_text  TEXT,
    trigger_event_id TEXT,
    week_of_death    INTEGER,
    audited          INTEGER NOT NULL DEFAULT 0
);
CREATE TRIGGER IF NOT EXISTS labels_immutable
BEFORE UPDATE OF file_id, outcome, delay_days, cause, cause_free_text,
    trigger_event_id, week_of_death ON labels
BEGIN SELECT RAISE(ABORT, 'terminal labels are immutable once set'); END;

CREATE TRIGGER IF NOT EXISTS labels_no_delete
BEFORE DELETE ON labels
BEGIN SELECT RAISE(ABORT, 'terminal labels are immutable once set'); END;
"""


class LabelStore:
    """One immutable terminal label per file. Audit flag is the only mutable field."""

    def __init__(self, path: str = ":memory:"):
        self._conn = sqlite3.connect(path)
        self._conn.executescript(_SCHEMA)

    def set(self, label: Label) -> None:
        label.validate()
        try:
            self._conn.execute(
                "INSERT INTO labels (file_id, outcome, labeled_at, labeler, delay_days,"
                " cause, cause_free_text, trigger_event_id, week_of_death)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    label.file_id, label.outcome.value, label.labeled_at.isoformat(),
                    label.labeler, label.delay_days,
                    label.cause.value if label.cause else None,
                    label.cause_free_text, label.trigger_event_id, label.week_of_death,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"file {label.file_id} already labeled") from exc
        self._conn.commit()

    def get(self, file_id: str) -> Optional[Label]:
        r = self._conn.execute(
            "SELECT file_id, outcome, labeled_at, labeler, delay_days, cause,"
            " cause_free_text, trigger_event_id, week_of_death FROM labels WHERE file_id=?",
            (file_id,),
        ).fetchone()
        if r is None:
            return None
        return Label(
            file_id=r[0], outcome=TerminalOutcome(r[1]),
            labeled_at=datetime.fromisoformat(r[2]), labeler=r[3],
            delay_days=r[4], cause=FalloutCause(r[5]) if r[5] else None,
            cause_free_text=r[6], trigger_event_id=r[7], week_of_death=r[8],
        )

    def mark_audited(self, file_id: str) -> None:
        self._conn.execute("UPDATE labels SET audited=1 WHERE file_id=?", (file_id,))
        self._conn.commit()

    def all(self) -> dict[str, Label]:
        ids = [r[0] for r in self._conn.execute("SELECT file_id FROM labels").fetchall()]
        return {fid: self.get(fid) for fid in ids}

    def audit_queue(self) -> list[str]:
        """Founder audit (§4.3): all unaudited fallout labels first."""
        return [r[0] for r in self._conn.execute(
            "SELECT file_id FROM labels WHERE audited=0"
            " ORDER BY CASE outcome WHEN 'FELL_THROUGH' THEN 0 ELSE 1 END, labeled_at"
        ).fetchall()]
