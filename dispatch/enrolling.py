"""Shared enrollment creation — the single handoff point into the engine.

Used by the CLI, the API, the score_and_gate task, and review approval, so the
suppression check, mailbox pick, waiting-state setup, and step-0 scheduling are
identical no matter who enrolls.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from dispatch.mailboxes import pick_mailbox
from dispatch.models import Enrollment, Lead, SequenceStep
from dispatch.scheduler import schedule_step
from dispatch.suppression import is_suppressed
from dispatch.transitions import record_event


class EnrollmentBlocked(Exception):
    """The lead must not be enrolled (suppressed, inactive, no mailbox, ...)."""


@dataclass
class EnrollmentResult:
    enrollment: Enrollment
    created: bool


def create_enrollment(session: Session, lead: Lead, sequence_id: uuid.UUID) -> EnrollmentResult:
    """Create a waiting enrollment with step 0 scheduled; idempotent per
    (lead, sequence). Raises EnrollmentBlocked when the lead is not sendable."""
    if lead.status != "active":
        raise EnrollmentBlocked(f"lead {lead.email} is '{lead.status}'")
    if is_suppressed(session, lead.email):
        raise EnrollmentBlocked(f"lead {lead.email} is on the suppression list")

    existing = session.execute(
        select(Enrollment).where(
            Enrollment.lead_id == lead.id, Enrollment.sequence_id == sequence_id
        )
    ).scalar_one_or_none()
    if existing is not None:
        return EnrollmentResult(enrollment=existing, created=False)

    step0 = session.execute(
        select(SequenceStep).where(
            SequenceStep.sequence_id == sequence_id, SequenceStep.step_index == 0
        )
    ).scalar_one_or_none()
    if step0 is None:
        raise EnrollmentBlocked("sequence not found or has no steps")

    mailbox = pick_mailbox(session)
    if mailbox is None:
        raise EnrollmentBlocked("no healthy mailbox with available capacity")

    enrollment = Enrollment(
        lead_id=lead.id, sequence_id=sequence_id, mailbox_id=mailbox.id, state="waiting"
    )
    session.add(enrollment)
    session.flush()
    record_event(
        session, "enrollment", enrollment.id, "enrollment.waiting",
        {"from": None, "to": "waiting", "lead": str(lead.email)},
    )
    schedule_step(session, enrollment, lead, step0)
    return EnrollmentResult(enrollment=enrollment, created=True)
