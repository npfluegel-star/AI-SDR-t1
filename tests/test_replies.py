"""Reply ingestion: thread matching, instant halt, both ingestion paths."""

import json
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from dispatch.models import Enrollment, Message, Task
from dispatch.queue import enqueue
from dispatch.replies import InboundEmail, ingest_inbound
from dispatch.tasks.send_email import handle_send_email


@pytest.fixture
def sent_enrollment(session, make_enrollment, db_now):
    """An enrollment with one outbound message and a pending step-1 task."""
    enrollment = make_enrollment(
        steps=[(0, "step zero", "body zero"), (1, "step one", "body one")]
    )
    with patch("dispatch.tasks.send_email.ses.send_raw", return_value="ses-id"):
        handle_send_email(session, {"enrollment_id": str(enrollment.id)})
    session.commit()
    return enrollment


def _outbound_smtp_id(session) -> str:
    return session.execute(
        select(Message.smtp_message_id).where(Message.direction == "outbound")
    ).scalar_one()


def test_reply_matched_via_in_reply_to_halts_enrollment(session, sent_enrollment):
    smtp_id = _outbound_smtp_id(session)
    inbound = InboundEmail(
        from_address="lead@example.com",
        subject="Re: step zero",
        body="interested, tell me more",
        message_id="<reply-1@their-mail.com>",
        in_reply_to=smtp_id,
    )
    message = ingest_inbound(session, inbound, source="imap")
    session.commit()
    session.expire_all()

    assert message is not None
    assert message.direction == "inbound"
    assert message.enrollment_id == sent_enrollment.id

    refreshed = session.get(Enrollment, sent_enrollment.id)
    assert refreshed.state == "replied"

    # The queued step-1 send is cancelled.
    task = session.execute(
        select(Task).where(Task.idempotency_key == f"send:{sent_enrollment.id}:step:1")
    ).scalar_one()
    assert task.status == "cancelled"


def test_reply_matched_via_references(session, sent_enrollment):
    smtp_id = _outbound_smtp_id(session)
    inbound = InboundEmail(
        from_address="lead@example.com",
        message_id="<reply-2@their-mail.com>",
        references=["<unrelated@x.com>", smtp_id],
    )
    assert ingest_inbound(session, inbound, source="sns") is not None
    session.commit()
    session.expire_all()
    assert session.get(Enrollment, sent_enrollment.id).state == "replied"


def test_reply_without_headers_falls_back_to_from_address(session, sent_enrollment):
    inbound = InboundEmail(from_address="lead@example.com", body="stop emailing me")
    message = ingest_inbound(session, inbound, source="imap")
    session.commit()
    session.expire_all()
    assert message is not None
    assert session.get(Enrollment, sent_enrollment.id).state == "replied"


def test_unmatched_inbound_is_ignored_safely(session, sent_enrollment):
    inbound = InboundEmail(
        from_address="stranger@nowhere.com",
        message_id="<x@y.com>",
        in_reply_to="<not-ours@z.com>",
    )
    assert ingest_inbound(session, inbound, source="imap") is None
    session.commit()
    session.expire_all()
    assert session.get(Enrollment, sent_enrollment.id).state == "waiting"


def test_send_refused_after_reply(session, sent_enrollment):
    smtp_id = _outbound_smtp_id(session)
    ingest_inbound(
        session,
        InboundEmail(from_address="lead@example.com", in_reply_to=smtp_id),
        source="imap",
    )
    session.commit()

    # Even if a send task somehow still runs (cancellation raced), it must no-op.
    with patch("dispatch.tasks.send_email.ses.send_raw") as mock_send:
        handle_send_email(session, {"enrollment_id": str(sent_enrollment.id)})
    assert mock_send.call_count == 0


def test_sns_subscription_confirmation_is_confirmed():
    from dispatch.api.main import app

    client = TestClient(app)
    with patch("dispatch.api.main.httpx.AsyncClient") as mock_client:
        mock_client.return_value.__aenter__.return_value.get = AsyncMock()
        response = client.post(
            "/webhooks/ses-inbound",
            json={"Type": "SubscriptionConfirmation", "SubscribeURL": "https://sns/confirm"},
        )
    assert response.status_code == 200
    assert response.json() == {"status": "subscription confirmed"}
    mock_client.return_value.__aenter__.return_value.get.assert_awaited_once_with(
        "https://sns/confirm"
    )


def test_sns_notification_ingests_reply(session, sent_enrollment):
    from dispatch.api.main import app

    smtp_id = _outbound_smtp_id(session)
    notification = {
        "notificationType": "Received",
        "mail": {
            "source": "lead@example.com",
            "headers": [
                {"name": "In-Reply-To", "value": smtp_id},
                {"name": "Message-ID", "value": "<sns-reply@their-mail.com>"},
            ],
            "commonHeaders": {"from": ["Ada <lead@example.com>"], "subject": "Re: step zero"},
        },
    }
    client = TestClient(app)
    response = client.post(
        "/webhooks/ses-inbound",
        json={"Type": "Notification", "Message": json.dumps(notification)},
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ingested"}
    session.expire_all()
    assert session.get(Enrollment, sent_enrollment.id).state == "replied"


def test_poll_replies_reschedules_itself(session, db_now):
    from dispatch.tasks.poll_replies import handle_poll_replies

    handle_poll_replies(session, {})
    session.commit()
    task = session.execute(
        select(Task).where(Task.task_type == "poll_replies")
    ).scalar_one()
    assert task.status == "pending"
    assert task.idempotency_key.startswith("poll_replies:")
    assert timedelta(seconds=55) <= task.run_at - db_now() <= timedelta(seconds=65)
