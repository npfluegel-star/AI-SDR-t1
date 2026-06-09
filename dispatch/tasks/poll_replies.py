"""IMAP reply polling (ingestion path A).

A self-rescheduling recurring task: each run polls UNSEEN messages and then
enqueues the next poll with a time-bucketed idempotency key, so overlapping
schedulers still produce exactly one poll per interval.
"""

import email
import email.policy
import imaplib
import logging
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from dispatch.config import get_settings
from dispatch.queue import enqueue
from dispatch.replies import InboundEmail, ingest_inbound

logger = logging.getLogger(__name__)


def parse_email_message(msg: EmailMessage) -> InboundEmail:
    body = ""
    body_part = msg.get_body(preferencelist=("plain", "html"))
    if body_part is not None:
        body = body_part.get_content()
    references = (msg.get("References") or "").split()
    from_address = email.utils.parseaddr(msg.get("From", ""))[1]
    return InboundEmail(
        from_address=from_address,
        subject=msg.get("Subject"),
        body=body,
        message_id=msg.get("Message-ID"),
        in_reply_to=msg.get("In-Reply-To"),
        references=references,
    )


def fetch_unseen(host: str, port: int, user: str, password: str) -> list[InboundEmail]:
    inbound: list[InboundEmail] = []
    with imaplib.IMAP4_SSL(host, port) as imap:
        imap.login(user, password)
        imap.select("INBOX")
        _, data = imap.search(None, "UNSEEN")
        for num in data[0].split():
            _, msg_data = imap.fetch(num, "(RFC822)")
            raw = msg_data[0][1]
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            inbound.append(parse_email_message(msg))
    return inbound


def schedule_next_poll(session: Session, after: datetime) -> None:
    settings = get_settings()
    run_at = after + timedelta(seconds=settings.imap_poll_interval_seconds)
    bucket = run_at.strftime("%Y%m%d%H%M%S")
    enqueue(session, "poll_replies", {}, run_at, idempotency_key=f"poll_replies:{bucket}")


def seed_poll_replies(session: Session) -> None:
    """Called at worker startup: kick off the polling chain if IMAP is configured."""
    settings = get_settings()
    if not settings.imap_host:
        return
    now = session.execute(text("SELECT now()")).scalar_one()
    enqueue(session, "poll_replies", {}, now, idempotency_key=f"poll_replies:seed:{now:%Y%m%d%H%M}")


def handle_poll_replies(session: Session, payload: dict[str, Any]) -> None:
    settings = get_settings()
    now = session.execute(text("SELECT now()")).scalar_one()
    schedule_next_poll(session, now)

    if not settings.imap_host:
        return
    for inbound in fetch_unseen(
        settings.imap_host, settings.imap_port, settings.imap_user, settings.imap_password
    ):
        ingest_inbound(session, inbound, source="imap")


def on_task_dead(session: Session, payload: dict[str, Any], error: str) -> None:
    """An IMAP poll that exhausted its retries must not kill the polling chain."""
    now = session.execute(text("SELECT now()")).scalar_one()
    schedule_next_poll(session, now)
