"""Mailbox control plane: caps at send time, rotation, auto-pause on bounce/complaint."""

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from dispatch.mailboxes import (
    handle_delivery_failure,
    pick_mailbox,
    reserve_send,
)
from dispatch.models import Enrollment, Lead, Mailbox, Message, Suppression, Task
from dispatch.queue import Reschedule, claim_one, enqueue, reschedule
from dispatch.tasks.send_email import handle_send_email


def _mailbox(session, address="m1@pool.com", **kwargs) -> Mailbox:
    mailbox = Mailbox(address=address, sending_domain="pool.com", **kwargs)
    session.add(mailbox)
    session.commit()
    return mailbox


def test_reserve_send_increments_and_enforces_cap(session):
    mailbox = _mailbox(session, daily_cap=2)
    assert reserve_send(session, mailbox.id).ok
    assert reserve_send(session, mailbox.id).ok
    third = reserve_send(session, mailbox.id)
    session.commit()

    assert not third.ok
    assert third.retry_at is not None  # next UTC midnight
    session.expire_all()
    assert session.get(Mailbox, mailbox.id).sent_today == 2


def test_cap_resets_lazily_after_reset_time(session, db_now):
    mailbox = _mailbox(session, daily_cap=1)
    assert reserve_send(session, mailbox.id).ok
    assert not reserve_send(session, mailbox.id).ok

    # Time passes the reset boundary.
    session.execute(
        text("UPDATE mailboxes SET cap_reset_at = now() - interval '1 minute' WHERE id = :id"),
        {"id": mailbox.id},
    )
    assert reserve_send(session, mailbox.id).ok
    session.expire_all()
    assert session.get(Mailbox, mailbox.id).sent_today == 1


def test_paused_mailbox_cannot_reserve(session):
    mailbox = _mailbox(session, health="paused", paused_reason="manual")
    reservation = reserve_send(session, mailbox.id)
    assert not reservation.ok
    assert "paused" in reservation.reason


def test_pick_mailbox_skips_paused_and_full(session):
    _mailbox(session, address="paused@pool.com", health="paused")
    full = _mailbox(session, address="full@pool.com", daily_cap=1)
    session.execute(
        text("UPDATE mailboxes SET sent_today = 1 WHERE id = :id"), {"id": full.id}
    )
    available = _mailbox(session, address="ok@pool.com")
    session.commit()

    picked = pick_mailbox(session)
    assert picked is not None and picked.id == available.id


def test_send_over_cap_reschedules_without_consuming_attempt(session, make_enrollment, db_now):
    enrollment = make_enrollment()
    mailbox = session.get(Mailbox, enrollment.mailbox_id)
    mailbox.daily_cap = 0
    session.commit()

    task = enqueue(
        session, "send_email", {"enrollment_id": str(enrollment.id)},
        db_now() - timedelta(seconds=1), idempotency_key=f"send:{enrollment.id}:step:0",
    )
    session.commit()
    claimed = claim_one(session, "w")
    session.commit()
    assert claimed.attempts == 1

    with patch("dispatch.tasks.send_email.ses.send_raw") as mock_send:
        with pytest.raises(Reschedule) as excinfo:
            handle_send_email(session, {"enrollment_id": str(enrollment.id)})
        session.rollback()

    assert mock_send.call_count == 0
    rescheduled = reschedule(session, task.id, excinfo.value.run_at)
    session.commit()
    assert rescheduled.status == "pending"
    assert rescheduled.attempts == 0  # attempt refunded
    assert rescheduled.run_at == excinfo.value.run_at  # the cap reset time


def test_successful_send_consumes_cap(session, make_enrollment):
    enrollment = make_enrollment()
    with patch("dispatch.tasks.send_email.ses.send_raw", return_value="ses-id"):
        handle_send_email(session, {"enrollment_id": str(enrollment.id)})
    session.commit()
    session.expire_all()
    assert session.get(Mailbox, enrollment.mailbox_id).sent_today == 1


@pytest.fixture
def sent_message(session, make_enrollment):
    enrollment = make_enrollment()
    with patch("dispatch.tasks.send_email.ses.send_raw", return_value="ses-provider-id"):
        handle_send_email(session, {"enrollment_id": str(enrollment.id)})
    session.commit()
    return session.execute(select(Message)).scalar_one()


def test_complaint_pauses_mailbox_and_suppresses_lead(session, sent_message):
    handle_delivery_failure(
        session,
        mail={"messageId": "ses-provider-id"},
        recipients=["lead@example.com"],
        kind="complaint",
    )
    session.commit()
    session.expire_all()

    assert session.get(Message, sent_message.id).status == "complained"
    mailbox = session.get(Mailbox, sent_message.mailbox_id)
    assert mailbox.health == "paused"
    assert "complaint" in mailbox.paused_reason
    assert session.execute(select(Suppression)).scalar_one().reason == "complaint"
    enrollment = session.get(Enrollment, sent_message.enrollment_id)
    assert enrollment.state in ("unsubscribed", "completed")  # halted if still live


def test_hard_bounce_halts_lead_and_pauses_on_rate(session, sent_message):
    handle_delivery_failure(
        session,
        mail={"messageId": "ses-provider-id"},
        recipients=["lead@example.com"],
        kind="bounce",
    )
    session.commit()
    session.expire_all()

    assert session.get(Message, sent_message.id).status == "bounced"
    lead = session.execute(select(Lead)).scalar_one()
    assert lead.status == "bounced"
    assert session.execute(select(Suppression)).scalar_one().reason == "hard_bounce"
    # 1 bounce / 1 send = 100% rate -> pause
    assert session.get(Mailbox, sent_message.mailbox_id).health == "paused"


def test_soft_bounce_marks_message_only(session, sent_message):
    handle_delivery_failure(
        session,
        mail={"messageId": "ses-provider-id"},
        recipients=["lead@example.com"],
        kind="soft_bounce",
    )
    session.commit()
    session.expire_all()

    assert session.get(Message, sent_message.id).status == "bounced"
    assert session.execute(select(Lead)).scalar_one().status == "active"
    assert session.execute(select(Suppression)).scalar_one_or_none() is None


def test_sns_bounce_webhook(session, sent_message):
    from dispatch.api.main import app

    notification = {
        "notificationType": "Bounce",
        "bounce": {
            "bounceType": "Permanent",
            "bouncedRecipients": [{"emailAddress": "lead@example.com"}],
        },
        "mail": {"messageId": "ses-provider-id"},
    }
    client = TestClient(app)
    response = client.post(
        "/webhooks/ses-notifications",
        json={"Type": "Notification", "Message": json.dumps(notification)},
    )
    assert response.status_code == 200
    assert response.json() == {"status": "processed"}
    session.expire_all()
    assert session.execute(select(Lead)).scalar_one().status == "bounced"
