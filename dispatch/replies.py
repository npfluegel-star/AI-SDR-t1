"""Inbound reply ingestion, shared by the IMAP poller and the SNS webhook.

Thread matching: the In-Reply-To / References headers of a reply contain the
RFC 5322 Message-ID we set on the outbound mail (messages.smtp_message_id).
A matched reply instantly halts the enrollment and cancels queued sends.
"""

import logging
import uuid
from dataclasses import dataclass, field
from typing import Sequence

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from dispatch.models import Enrollment, Lead, Message
from dispatch.personalize import classify_reply_sentiment
from dispatch.queue import cancel_pending_sends, enqueue
from dispatch.transitions import record_event, transition_enrollment

logger = logging.getLogger(__name__)

HALTABLE_STATES = ("active", "waiting", "sending")


@dataclass
class InboundEmail:
    from_address: str
    subject: str | None = None
    body: str | None = None
    message_id: str | None = None
    in_reply_to: str | None = None
    references: Sequence[str] = field(default_factory=tuple)

    def referenced_message_ids(self) -> list[str]:
        ids = list(self.references)
        if self.in_reply_to:
            ids.append(self.in_reply_to)
        return [i.strip() for i in ids if i and i.strip()]


def halt_enrollment(
    session: Session, enrollment: Enrollment, to_state: str, reason: str
) -> None:
    """Move a live enrollment to a terminal halt state and cancel queued sends."""
    if enrollment.state not in HALTABLE_STATES:
        return
    transition_enrollment(
        session, enrollment.id, enrollment.state, to_state, {"reason": reason}
    )
    cancelled = cancel_pending_sends(session, enrollment.id)
    if cancelled:
        record_event(
            session,
            "enrollment",
            enrollment.id,
            "enrollment.sends_cancelled",
            {"task_ids": [str(t) for t in cancelled], "reason": reason},
        )


def halt_enrollments_for_lead(
    session: Session, lead_id: uuid.UUID, to_state: str, reason: str
) -> list[Enrollment]:
    enrollments = session.execute(
        select(Enrollment)
        .where(Enrollment.lead_id == lead_id, Enrollment.state.in_(HALTABLE_STATES))
        .with_for_update()
    ).scalars().all()
    for enrollment in enrollments:
        halt_enrollment(session, enrollment, to_state, reason)
    return list(enrollments)


def ingest_inbound(session: Session, inbound: InboundEmail, source: str) -> Message | None:
    """Match an inbound email to its thread and halt the enrollment.

    Primary match: In-Reply-To/References against our outbound smtp_message_id.
    Fallback: sender address against a known lead (replies from some clients
    drop threading headers). Returns the stored inbound Message, or None if
    the email couldn't be attributed to anything we sent.
    """
    matched: Message | None = None
    referenced = inbound.referenced_message_ids()
    if referenced:
        matched = session.execute(
            select(Message).where(
                Message.direction == "outbound",
                Message.smtp_message_id.in_(referenced),
            )
        ).scalars().first()

    lead: Lead | None = None
    if matched is not None:
        lead = session.get(Lead, matched.lead_id)
    else:
        lead = session.execute(
            select(Lead).where(Lead.email == inbound.from_address)
        ).scalar_one_or_none()

    if lead is None:
        logger.info("inbound from %s (%s): no thread or lead match, ignoring", inbound.from_address, source)
        return None

    enrollment: Enrollment | None = None
    if matched is not None and matched.enrollment_id is not None:
        enrollment = session.get(Enrollment, matched.enrollment_id)

    mailbox_id = matched.mailbox_id if matched is not None else None
    if mailbox_id is None:
        any_message = session.execute(
            select(Message).where(Message.lead_id == lead.id, Message.direction == "outbound")
        ).scalars().first()
        if any_message is None:
            logger.info("inbound from %s (%s): lead known but nothing sent yet, ignoring", lead.email, source)
            return None
        mailbox_id = any_message.mailbox_id
        enrollment = enrollment or session.get(Enrollment, any_message.enrollment_id)

    received_at = session.execute(text("SELECT now()")).scalar_one()
    sentiment = classify_reply_sentiment(inbound.body or inbound.subject or "")
    message = Message(
        enrollment_id=enrollment.id if enrollment is not None else None,
        lead_id=lead.id,
        mailbox_id=mailbox_id,
        direction="inbound",
        subject=inbound.subject,
        body=inbound.body,
        smtp_message_id=inbound.message_id,
        sent_at=received_at,
        status="sent",
        sentiment=sentiment,
    )
    session.add(message)
    session.flush()
    record_event(
        session,
        "message",
        message.id,
        "message.reply_received",
        {
            "from": inbound.from_address,
            "source": source,
            "matched_via": "thread" if matched is not None else "from_address",
        },
    )

    halted = halt_enrollments_for_lead(session, lead.id, "replied", f"reply via {source}")
    logger.info(
        "reply from %s (%s): halted %d enrollment(s)", lead.email, source, len(halted)
    )

    if sentiment == "positive":
        # The last mile (checkpoint 2F): a positive reply kicks meeting booking.
        enqueue(
            session,
            "propose_meeting",
            {"message_id": str(message.id)},
            received_at,
            idempotency_key=f"book:{message.id}",
        )
    return message
