"""The send_email handler: transitions, idempotency, failure paths.

boto3/SES is always mocked — no real email leaves the test suite.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select, text

from dispatch.models import Enrollment, Event, Message, Task
from dispatch.queue import claim_one, enqueue, fail
from dispatch.tasks.send_email import handle_send_email, on_task_dead
from dispatch.transitions import IllegalTransitionError, transition_enrollment


@pytest.fixture
def mock_send():
    with patch("dispatch.tasks.send_email.ses.send_raw", return_value="ses-message-id-123") as m:
        yield m


def test_happy_path_sends_and_completes(session, make_enrollment, mock_send):
    enrollment = make_enrollment()
    handle_send_email(session, {"enrollment_id": str(enrollment.id)})
    session.commit()
    session.expire_all()

    refreshed = session.get(Enrollment, enrollment.id)
    assert refreshed.state == "completed"

    message = session.execute(select(Message)).scalar_one()
    assert message.direction == "outbound"
    assert message.status == "sent"
    assert message.provider_message_id == "ses-message-id-123"
    assert message.smtp_message_id.startswith("<") and message.smtp_message_id.endswith(
        "@dispatch-test.com>"
    )
    assert message.subject == "subject Ada"
    assert message.body.startswith("body Acme")
    assert "/unsubscribe?token=" in message.body  # CAN-SPAM footer
    assert message.sent_at is not None

    event_types = session.execute(select(Event.event_type).order_by(Event.created_at)).scalars().all()
    assert "enrollment.sending" in event_types
    assert "message.sent" in event_types
    assert "enrollment.completed" in event_types

    kwargs = mock_send.call_args.kwargs
    assert kwargs["to_address"] == "lead@example.com"
    assert kwargs["smtp_message_id"] == message.smtp_message_id


def test_rerun_after_completion_is_noop(session, make_enrollment, mock_send):
    enrollment = make_enrollment()
    handle_send_email(session, {"enrollment_id": str(enrollment.id)})
    session.commit()

    # Crashed-and-retried task must never double-send.
    handle_send_email(session, {"enrollment_id": str(enrollment.id)})
    session.commit()

    assert mock_send.call_count == 1
    count = session.execute(select(text("count(*)")).select_from(Message)).scalar_one()
    assert count == 1


def test_halted_enrollment_is_not_sent(session, make_enrollment, mock_send):
    enrollment = make_enrollment(state="completed")
    handle_send_email(session, {"enrollment_id": str(enrollment.id)})
    assert mock_send.call_count == 0


def test_ses_error_returns_enrollment_to_waiting_and_task_retries(session, make_enrollment, db_now):
    enrollment = make_enrollment()
    task = enqueue(
        session,
        "send_email",
        {"enrollment_id": str(enrollment.id)},
        db_now() - timedelta(seconds=1),
        idempotency_key=f"send:{enrollment.id}:step:0",
    )
    session.commit()
    claim_one(session, "w")
    session.commit()

    with patch(
        "dispatch.tasks.send_email.ses.send_raw",
        side_effect=RuntimeError("MessageRejected: Email address is not verified"),
    ):
        with pytest.raises(RuntimeError):
            handle_send_email(session, {"enrollment_id": str(enrollment.id)})
        session.rollback()  # the worker rolls back the failed handler transaction

    failed = fail(session, task.id, "MessageRejected: Email address is not verified")
    session.commit()
    session.expire_all()

    refreshed = session.get(Enrollment, enrollment.id)
    assert refreshed.state == "waiting"  # ready for the retry
    assert failed.status == "pending"
    assert "MessageRejected" in failed.last_error
    assert session.execute(select(text("count(*)")).select_from(Message)).scalar_one() == 0


def test_dead_task_fails_enrollment(session, make_enrollment):
    enrollment = make_enrollment()
    on_task_dead(session, {"enrollment_id": str(enrollment.id)}, "gave up")
    session.commit()
    session.expire_all()

    refreshed = session.get(Enrollment, enrollment.id)
    assert refreshed.state == "failed"
    event = session.execute(
        select(Event).where(Event.event_type == "enrollment.failed")
    ).scalar_one()
    assert event.data["error"] == "gave up"


def test_multi_step_schedules_next_step(session, make_enrollment, mock_send, db_now):
    enrollment = make_enrollment(
        steps=[(0, "step zero", "body zero"), (1, "step one", "body one")]
    )
    handle_send_email(session, {"enrollment_id": str(enrollment.id)})
    session.commit()
    session.expire_all()

    refreshed = session.get(Enrollment, enrollment.id)
    assert refreshed.state == "waiting"
    assert refreshed.current_step == 1
    assert refreshed.next_run_at is not None

    task = session.execute(
        select(Task).where(Task.idempotency_key == f"send:{enrollment.id}:step:1")
    ).scalar_one()
    assert task.status == "pending"
    assert task.run_at == refreshed.next_run_at
    # delay_hours=24 then clamped into the 9-17 weekday window: never < 24h out.
    assert task.run_at - db_now() >= timedelta(hours=23, minutes=59)

    # Step 1 goes out and the enrollment finishes.
    handle_send_email(session, {"enrollment_id": str(enrollment.id)})
    session.commit()
    session.expire_all()
    assert session.get(Enrollment, enrollment.id).state == "completed"
    assert mock_send.call_count == 2
    subjects = session.execute(
        select(Message.subject).order_by(Message.created_at)
    ).scalars().all()
    assert subjects == ["step zero", "step one"]


def test_illegal_transition_raises(session, make_enrollment):
    enrollment = make_enrollment(state="completed")
    with pytest.raises(IllegalTransitionError):
        transition_enrollment(session, enrollment.id, "completed", "waiting")
    with pytest.raises(IllegalTransitionError):
        transition_enrollment(session, enrollment.id, "waiting", "sending")
