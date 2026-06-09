"""The send_email task handler.

Idempotency: before doing anything, check whether this (enrollment, step) was
already sent — a worker crash between the SES call and task completion must
never produce a second email when the task is retried.
"""

import logging
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from dispatch.config import get_settings
from dispatch.mailboxes import reserve_send
from dispatch.models import Enrollment, Lead, Mailbox, Message, SequenceStep
from dispatch.personalize import generate_copy
from dispatch.queue import Reschedule
from dispatch.variants import select_variant
from dispatch.replies import halt_enrollment
from dispatch.scheduler import schedule_step
from dispatch.senders import ses
from dispatch.suppression import is_suppressed, unsubscribe_url
from dispatch.transitions import record_event, transition_enrollment

logger = logging.getLogger(__name__)


def render_template(template: str, lead: Lead) -> str:
    return template.format(
        first_name=lead.first_name or "there",
        last_name=lead.last_name or "",
        company=lead.company or "your company",
        title=lead.title or "",
        email=lead.email,
    )


def handle_send_email(session: Session, payload: dict[str, Any]) -> None:
    enrollment_id = uuid.UUID(payload["enrollment_id"])
    enrollment = session.execute(
        select(Enrollment).where(Enrollment.id == enrollment_id).with_for_update()
    ).scalar_one()
    step_index = enrollment.current_step

    sent_count = session.execute(
        select(func.count())
        .select_from(Message)
        .where(
            Message.enrollment_id == enrollment_id,
            Message.direction == "outbound",
            Message.status == "sent",
        )
    ).scalar_one()
    if enrollment.state == "completed" or sent_count > step_index:
        logger.info("send_email no-op: enrollment %s step %s already handled", enrollment_id, step_index)
        return

    if enrollment.state != "waiting":
        # Halted (replied/unsubscribed/bounced/...) after this task was enqueued.
        logger.info(
            "send_email skipped: enrollment %s is '%s', not waiting", enrollment_id, enrollment.state
        )
        return

    lead = session.get_one(Lead, enrollment.lead_id)
    mailbox = session.get_one(Mailbox, enrollment.mailbox_id)
    step = session.execute(
        select(SequenceStep).where(
            SequenceStep.sequence_id == enrollment.sequence_id,
            SequenceStep.step_index == step_index,
        )
    ).scalar_one()

    if lead.status in ("unsubscribed", "bounced"):
        logger.info("send_email skipped: lead %s is '%s'", lead.email, lead.status)
        halt_enrollment(session, enrollment, lead.status, f"lead status {lead.status}")
        return
    if is_suppressed(session, lead.email):
        logger.info("send_email skipped: %s is on the suppression list", lead.email)
        halt_enrollment(session, enrollment, "unsubscribed", "suppression list")
        return

    reservation = reserve_send(session, mailbox.id)
    if not reservation.ok:
        retry_at = reservation.retry_at or (
            session.execute(text("SELECT now()")).scalar_one() + timedelta(hours=1)
        )
        logger.info(
            "send_email deferred: mailbox %s (%s), retrying at %s",
            mailbox.address, reservation.reason, retry_at,
        )
        raise Reschedule(retry_at, reservation.reason or "mailbox unavailable")

    transition_enrollment(session, enrollment_id, "waiting", "sending", {"step": step_index})

    settings = get_settings()
    unsub_url = unsubscribe_url(lead.id)

    # Epsilon-greedy variant choice; steps without variants use their own templates.
    variant = select_variant(session, step)
    subject_template = variant.subject_template if variant else step.subject_template
    body_template = variant.body_template if variant else step.body_template

    if step.personalize:
        copy = generate_copy(lead, step, subject_template, body_template)
        subject, body = copy.subject, copy.body
    else:
        subject = render_template(subject_template, lead)
        body = render_template(body_template, lead)
    body = f"{body}\n\n--\nDon't want these emails? Unsubscribe: {unsub_url}\n"
    smtp_message_id = f"<{uuid.uuid4()}@{mailbox.sending_domain}>"

    # The exact copy goes on the message row before the SES call.
    message = Message(
        enrollment_id=enrollment_id,
        lead_id=lead.id,
        mailbox_id=mailbox.id,
        direction="outbound",
        subject=subject,
        body=body,
        smtp_message_id=smtp_message_id,
        status="queued",
        variant_id=variant.id if variant else None,
    )
    session.add(message)
    session.flush()

    try:
        provider_message_id = ses.send_raw(
            from_address=mailbox.address,
            from_display_name=mailbox.display_name or settings.from_display_name,
            to_address=lead.email,
            subject=subject,
            body=body,
            smtp_message_id=smtp_message_id,
            list_unsubscribe_url=unsub_url,
        )
    except Exception:
        # Back to waiting so the queue's retry (with backoff) can re-run cleanly.
        # The handler transaction rolls back, discarding the queued message row.
        transition_enrollment(session, enrollment_id, "sending", "waiting", {"step": step_index})
        raise

    message.provider_message_id = provider_message_id
    message.sent_at = session.execute(text("SELECT now()")).scalar_one()
    message.status = "sent"
    record_event(
        session,
        "message",
        message.id,
        "message.sent",
        {"enrollment_id": str(enrollment_id), "step": step_index, "to": lead.email},
    )

    next_step = session.execute(
        select(SequenceStep).where(
            SequenceStep.sequence_id == enrollment.sequence_id,
            SequenceStep.step_index == step_index + 1,
        )
    ).scalar_one_or_none()
    if next_step is None:
        transition_enrollment(session, enrollment_id, "sending", "completed", {"step": step_index})
        return

    enrollment.current_step = step_index + 1
    transition_enrollment(
        session, enrollment_id, "sending", "waiting", {"step": step_index, "next_step": step_index + 1}
    )
    run_at = schedule_step(session, enrollment, lead, next_step, base_time=message.sent_at)
    record_event(
        session,
        "enrollment",
        enrollment_id,
        "enrollment.step_scheduled",
        {"step": step_index + 1, "run_at": run_at.isoformat()},
    )


def on_task_dead(session: Session, payload: dict[str, Any], error: str) -> None:
    """When a send task exhausts its retries, the enrollment is failed."""
    enrollment_id = uuid.UUID(payload["enrollment_id"])
    enrollment = session.get_one(Enrollment, enrollment_id)
    if enrollment.state == "waiting":
        transition_enrollment(
            session, enrollment_id, "waiting", "failed", {"error": error[:500]}
        )
