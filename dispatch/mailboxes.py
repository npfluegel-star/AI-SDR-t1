"""Mailbox control plane (checkpoint 5): pool rotation, daily caps enforced at
send time, health scoring, auto-pause on bounce/complaint."""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from dispatch.models import Mailbox, Message
from dispatch.transitions import record_event

logger = logging.getLogger(__name__)

BOUNCE_RATE_WINDOW = 50
BOUNCE_RATE_PAUSE_THRESHOLD = 0.05


def next_utc_midnight(now: datetime) -> datetime:
    return (now.astimezone(timezone.utc) + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )


def pick_mailbox(session: Session) -> Mailbox | None:
    """Least-recently-used healthy mailbox with remaining daily capacity.

    SKIP LOCKED so concurrent enrollments don't all pile onto one row.
    """
    return session.execute(
        select(Mailbox)
        .where(Mailbox.health == "healthy", Mailbox.sent_today < Mailbox.daily_cap)
        .order_by(Mailbox.updated_at)
        .with_for_update(skip_locked=True)
        .limit(1)
    ).scalars().first()


@dataclass
class SendReservation:
    ok: bool
    retry_at: datetime | None = None
    reason: str | None = None


def reserve_send(session: Session, mailbox_id: uuid.UUID) -> SendReservation:
    """Consume one unit of the mailbox's daily cap, enforced at send time.

    Locks the mailbox row, lazily resets the counter past cap_reset_at, and
    either increments sent_today or tells the caller when to retry.
    """
    # populate_existing: re-read attributes under the lock even if the instance
    # is already in the identity map — we must see the committed counter values.
    mailbox = session.execute(
        select(Mailbox)
        .where(Mailbox.id == mailbox_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    now = session.execute(text("SELECT now()")).scalar_one()

    if mailbox.cap_reset_at is None or now >= mailbox.cap_reset_at:
        mailbox.sent_today = 0
        mailbox.cap_reset_at = next_utc_midnight(now)

    if mailbox.health != "healthy":
        return SendReservation(ok=False, reason=f"mailbox {mailbox.health}: {mailbox.paused_reason}")
    if mailbox.sent_today >= mailbox.daily_cap:
        return SendReservation(ok=False, retry_at=mailbox.cap_reset_at, reason="daily cap reached")

    mailbox.sent_today += 1
    return SendReservation(ok=True)


def pause_mailbox(session: Session, mailbox: Mailbox, reason: str) -> None:
    if mailbox.health == "paused":
        return
    mailbox.health = "paused"
    mailbox.paused_reason = reason
    record_event(session, "mailbox", mailbox.id, "mailbox.paused", {"reason": reason})
    logger.warning("mailbox %s paused: %s", mailbox.address, reason)


def resume_mailbox(session: Session, mailbox: Mailbox) -> None:
    mailbox.health = "healthy"
    mailbox.paused_reason = None
    record_event(session, "mailbox", mailbox.id, "mailbox.resumed", {})


def hard_bounce_rate(session: Session, mailbox_id: uuid.UUID) -> float:
    """Bounce rate over the mailbox's last BOUNCE_RATE_WINDOW outbound messages."""
    recent = (
        select(Message.status)
        .where(Message.mailbox_id == mailbox_id, Message.direction == "outbound")
        .order_by(Message.created_at.desc())
        .limit(BOUNCE_RATE_WINDOW)
        .subquery()
    )
    total, bounced = session.execute(
        select(
            func.count(),
            func.count().filter(recent.c.status == "bounced"),
        ).select_from(recent)
    ).one()
    if total == 0:
        return 0.0
    return bounced / total


def handle_delivery_failure(
    session: Session, mail: dict, recipients: list[str], kind: str
) -> None:
    """Settle a bounce/complaint: mark the message, suppress + halt the lead,
    and review the sending mailbox's health.

    kind: 'bounce' (hard), 'soft_bounce', or 'complaint'.
    """
    from dispatch.models import Lead
    from dispatch.replies import halt_enrollments_for_lead
    from dispatch.suppression import suppress

    message: Message | None = None
    provider_id = mail.get("messageId")
    if provider_id:
        message = session.execute(
            select(Message).where(Message.provider_message_id == provider_id)
        ).scalar_one_or_none()

    mailbox: Mailbox | None = None
    if message is not None:
        message.status = "complained" if kind == "complaint" else "bounced"
        mailbox = session.get(Mailbox, message.mailbox_id)
        record_event(
            session, "message", message.id, f"message.{message.status}",
            {"recipients": recipients},
        )

    for email in recipients:
        lead = session.execute(select(Lead).where(Lead.email == email)).scalar_one_or_none()
        if lead is None:
            continue
        if kind == "bounce":
            lead.status = "bounced"
            suppress(session, email, reason="hard_bounce", source="ses")
            record_event(session, "lead", lead.id, "lead.bounced", {"email": email})
            halt_enrollments_for_lead(session, lead.id, "bounced", "hard bounce")
        elif kind == "complaint":
            suppress(session, email, reason="complaint", source="ses")
            record_event(session, "lead", lead.id, "lead.complained", {"email": email})
            halt_enrollments_for_lead(session, lead.id, "unsubscribed", "spam complaint")
        # soft bounce: message marked, no lead-level action

    if mailbox is not None and kind in ("bounce", "complaint"):
        review_mailbox_health(session, mailbox, "complaint" if kind == "complaint" else "bounce")


def review_mailbox_health(session: Session, mailbox: Mailbox, cause: str) -> None:
    """Auto-pause: any complaint, or hard-bounce rate over the threshold."""
    if cause == "complaint":
        pause_mailbox(session, mailbox, "spam complaint received")
        return
    rate = hard_bounce_rate(session, mailbox.id)
    if rate > BOUNCE_RATE_PAUSE_THRESHOLD:
        pause_mailbox(
            session, mailbox,
            f"hard bounce rate {rate:.0%} over last {BOUNCE_RATE_WINDOW} sends",
        )
