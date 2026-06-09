"""Unsubscribe tokens, the suppression list, and the CAN-SPAM halt."""

import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from dispatch.models import Enrollment, Lead, Suppression
from dispatch.suppression import (
    is_suppressed,
    make_unsubscribe_token,
    suppress,
    verify_unsubscribe_token,
)
from dispatch.tasks.send_email import handle_send_email


def test_token_round_trip():
    lead_id = uuid.uuid4()
    token = make_unsubscribe_token(lead_id)
    assert verify_unsubscribe_token(token) == lead_id


def test_tampered_token_rejected():
    lead_id = uuid.uuid4()
    token = make_unsubscribe_token(lead_id)
    payload, sig = token.split(".")
    other_payload = uuid.uuid4().hex
    assert verify_unsubscribe_token(f"{other_payload}.{sig}") is None
    assert verify_unsubscribe_token(f"{payload}.{'0' * len(sig)}") is None
    assert verify_unsubscribe_token("garbage") is None
    assert verify_unsubscribe_token("") is None


def test_unsubscribe_endpoint_halts_everything(session, make_enrollment):
    from dispatch.api.main import app

    enrollment = make_enrollment()
    lead = session.get(Lead, enrollment.lead_id)
    token = make_unsubscribe_token(lead.id)

    client = TestClient(app)
    response = client.get("/unsubscribe", params={"token": token})
    assert response.status_code == 200
    assert "unsubscribed" in response.text

    session.expire_all()
    assert session.get(Lead, lead.id).status == "unsubscribed"
    assert session.get(Enrollment, enrollment.id).state == "unsubscribed"
    suppression = session.execute(select(Suppression)).scalar_one()
    assert suppression.email == "lead@example.com"
    assert suppression.reason == "unsubscribe_link"

    # Idempotent: clicking the link again is fine.
    assert client.get("/unsubscribe", params={"token": token}).status_code == 200
    assert client.get("/unsubscribe", params={"token": "bad.token"}).status_code == 400


def test_suppressed_lead_is_never_sent(session, make_enrollment):
    enrollment = make_enrollment()
    suppress(session, "lead@example.com", reason="manual")
    session.commit()
    assert is_suppressed(session, "lead@example.com")

    with patch("dispatch.tasks.send_email.ses.send_raw") as mock_send:
        handle_send_email(session, {"enrollment_id": str(enrollment.id)})
    session.commit()
    session.expire_all()

    assert mock_send.call_count == 0
    assert session.get(Enrollment, enrollment.id).state == "unsubscribed"


def test_outbound_email_contains_unsubscribe_link(session, make_enrollment):
    from dispatch.models import Message

    enrollment = make_enrollment()
    with patch("dispatch.tasks.send_email.ses.send_raw", return_value="ses-id") as mock_send:
        handle_send_email(session, {"enrollment_id": str(enrollment.id)})
    session.commit()

    message = session.execute(select(Message)).scalar_one()
    assert "/unsubscribe?token=" in message.body
    assert mock_send.call_args.kwargs["list_unsubscribe_url"].startswith("http")
