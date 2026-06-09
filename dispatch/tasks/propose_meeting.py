"""propose_meeting: the last mile from positive reply toward 'booked'.

Triggered by reply ingestion when sentiment is positive. The provider is a
stub (see providers/booking.py); the trigger, task, and audit trail are real
so a calendar vendor can drop in without touching the pipeline.
"""

import logging
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from dispatch.models import Lead, Message
from dispatch.providers.booking import default_booking_provider
from dispatch.transitions import record_event

logger = logging.getLogger(__name__)


def handle_propose_meeting(session: Session, payload: dict[str, Any]) -> None:
    reply = session.get_one(Message, uuid.UUID(payload["message_id"]))
    lead = session.get_one(Lead, reply.lead_id)
    now = session.execute(text("SELECT now()")).scalar_one()

    proposal = default_booking_provider().propose_slots(lead.timezone, now)
    record_event(
        session, "lead", lead.id, "meeting.proposed",
        {
            "reply_message_id": str(reply.id),
            "slots": [slot.isoformat() for slot in proposal.slots],
            "note": proposal.booking_note,
        },
    )
    logger.info(
        "meeting proposed to %s: %s", lead.email,
        ", ".join(s.isoformat() for s in proposal.slots),
    )
