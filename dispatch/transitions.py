"""The single legal path for enrollment state changes.

No raw `UPDATE enrollments SET state=...` anywhere else in the codebase.
Every transition is validated against LEGAL_TRANSITIONS and recorded in the
append-only events table.
"""

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from dispatch.models import Enrollment, Event

LEGAL_TRANSITIONS: dict[str, set[str]] = {
    "active": {"waiting", "replied", "bounced", "unsubscribed"},
    "waiting": {"sending", "failed", "replied", "bounced", "unsubscribed"},
    "sending": {"completed", "waiting", "failed", "replied", "bounced", "unsubscribed"},
}


class IllegalTransitionError(Exception):
    pass


def record_event(
    session: Session,
    entity_type: str,
    entity_id: uuid.UUID,
    event_type: str,
    data: dict[str, Any] | None = None,
) -> None:
    session.add(
        Event(
            entity_type=entity_type,
            entity_id=entity_id,
            event_type=event_type,
            data=data or {},
        )
    )


def transition_enrollment(
    session: Session,
    enrollment_id: uuid.UUID,
    from_state: str,
    to_state: str,
    data: dict[str, Any] | None = None,
) -> Enrollment:
    """Validate and apply a state transition, locking the row and writing an event."""
    enrollment = session.execute(
        select(Enrollment)
        .where(Enrollment.id == enrollment_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    if enrollment.state != from_state:
        raise IllegalTransitionError(
            f"enrollment {enrollment_id} is '{enrollment.state}', expected '{from_state}'"
        )
    if to_state not in LEGAL_TRANSITIONS.get(from_state, set()):
        raise IllegalTransitionError(f"illegal transition {from_state} -> {to_state}")
    enrollment.state = to_state
    record_event(
        session,
        "enrollment",
        enrollment.id,
        f"enrollment.{to_state}",
        {"from": from_state, "to": to_state, **(data or {})},
    )
    return enrollment
