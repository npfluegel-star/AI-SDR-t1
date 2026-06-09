"""Anthropic personalization: generated copy stored pre-send, API failure -> retry.

The anthropic client is always mocked.
"""

from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select, text

from dispatch.models import Enrollment, Message, SequenceStep
from dispatch.personalize import EmailCopy, generate_copy
from dispatch.tasks.send_email import handle_send_email


@pytest.fixture
def personalized_enrollment(session, make_enrollment):
    enrollment = make_enrollment(
        steps=[(0, "Write a subject about {company}", "Pitch our product to {first_name}")]
    )
    step = session.execute(select(SequenceStep)).scalar_one()
    step.personalize = True
    session.commit()
    return enrollment


def test_generate_copy_calls_anthropic_with_lead_context(session, personalized_enrollment):
    from dispatch.models import Lead

    lead = session.get(Lead, personalized_enrollment.lead_id)
    step = session.execute(select(SequenceStep)).scalar_one()

    parsed = EmailCopy(subject="Hello Acme", body="Generated pitch.")
    mock_client = MagicMock()
    mock_client.messages.parse.return_value = MagicMock(parsed_output=parsed)
    with patch("dispatch.personalize.anthropic.Anthropic", return_value=mock_client):
        copy = generate_copy(lead, step)

    assert copy == parsed
    kwargs = mock_client.messages.parse.call_args.kwargs
    assert kwargs["output_format"] is EmailCopy
    prompt = kwargs["messages"][0]["content"]
    assert "Acme" in prompt  # lead context injected
    assert "Pitch our product" in prompt  # template used as instructions


def test_personalized_copy_stored_on_message(session, personalized_enrollment):
    copy = EmailCopy(subject="Hello Acme", body="Generated pitch.")
    with (
        patch("dispatch.tasks.send_email.generate_copy", return_value=copy) as mock_gen,
        patch("dispatch.tasks.send_email.ses.send_raw", return_value="ses-id"),
    ):
        handle_send_email(session, {"enrollment_id": str(personalized_enrollment.id)})
    session.commit()

    assert mock_gen.call_count == 1
    message = session.execute(select(Message)).scalar_one()
    assert message.subject == "Hello Acme"
    assert message.body.startswith("Generated pitch.")
    assert message.status == "sent"


def test_non_personalized_step_does_not_call_llm(session, make_enrollment):
    enrollment = make_enrollment()
    with (
        patch("dispatch.tasks.send_email.generate_copy") as mock_gen,
        patch("dispatch.tasks.send_email.ses.send_raw", return_value="ses-id"),
    ):
        handle_send_email(session, {"enrollment_id": str(enrollment.id)})
    assert mock_gen.call_count == 0


def test_api_error_fails_task_and_keeps_enrollment_retryable(session, personalized_enrollment):
    with (
        patch(
            "dispatch.tasks.send_email.generate_copy",
            side_effect=RuntimeError("anthropic: overloaded_error"),
        ),
        patch("dispatch.tasks.send_email.ses.send_raw") as mock_send,
    ):
        with pytest.raises(RuntimeError):
            handle_send_email(session, {"enrollment_id": str(personalized_enrollment.id)})
        session.rollback()  # what the worker does on handler failure

    assert mock_send.call_count == 0  # never sent without generated copy
    session.expire_all()
    refreshed = session.get(Enrollment, personalized_enrollment.id)
    assert refreshed.state == "waiting"  # rollback leaves it claimable for the retry
    assert session.execute(select(text("count(*)")).select_from(Message)).scalar_one() == 0
