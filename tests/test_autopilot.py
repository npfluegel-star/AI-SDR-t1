"""The autonomous path (2C), discovery, and the booking trigger (2F):
auto-enroll behind cap + kill switch; the engine takes over at enrollment."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select, text

from dispatch.models import (
    Account,
    Enrollment,
    Icp,
    Lead,
    Mailbox,
    ReviewItem,
    Sequence,
    SequenceStep,
    Signal,
    Task,
)
from dispatch.signals import SignalEvent, record_signal
from dispatch.tasks.discover_accounts import handle_discover_accounts
from dispatch.worker import process_one


@pytest.fixture
def auto_icp(session):
    mailbox = Mailbox(address="pool@dispatch-test.com", sending_domain="dispatch-test.com")
    sequence = Sequence(name="outreach", status="active")
    session.add_all([mailbox, sequence])
    session.flush()
    session.add(
        SequenceStep(
            sequence_id=sequence.id, step_index=0, delay_hours=0,
            subject_template="s {first_name}", body_template="b {company}",
        )
    )
    icp = Icp(
        name="auto-icp",
        sequence_id=sequence.id,
        filters={
            "industries": ["Robotics"],
            "target_titles": ["VP Sales"],
            "negative_titles": ["intern"],
        },
        auto_enroll=True,
        daily_enroll_cap=10,
    )
    session.add(icp)
    session.commit()
    return icp


def _seed(session, key="auto-sig"):
    now = session.execute(text("SELECT now()")).scalar_one()
    record_signal(
        session,
        SignalEvent(
            signal_type="funding", source="test", dedup_key=key,
            event_at=now, domain="acme.io", company_name="Acme Robotics",
        ),
    )
    session.commit()


def _drain(max_tasks=50):
    n = 0
    while n < max_tasks and process_one("autopilot-test"):
        n += 1
    return n


def test_autopilot_enrolls_and_engine_takes_over(session, auto_icp):
    _seed(session)
    _drain()
    session.expire_all()

    enrollment = session.execute(select(Enrollment)).scalar_one()
    assert enrollment.state == "waiting"
    lead = session.get_one(Lead, enrollment.lead_id)
    assert str(lead.email) == "dana.vp@acme.io"

    # No review item — the autopilot branch took it.
    assert session.execute(select(text("count(*)")).select_from(ReviewItem)).scalar_one() == 0
    # Signal consumed exactly once; cap slot used.
    assert session.execute(select(Signal.consumed_at)).scalar_one() is not None
    assert session.get_one(Icp, auto_icp.id).enrolled_today == 1
    # The engine's send task exists: handoff complete.
    send_task = session.execute(
        select(Task).where(Task.idempotency_key == f"send:{enrollment.id}:step:0")
    ).scalar_one()
    assert send_task.status == "pending"


def test_daily_cap_reschedules_gate_without_burning_attempt(session, auto_icp):
    auto_icp.daily_enroll_cap = 0
    session.commit()
    _seed(session)
    _drain()
    session.expire_all()

    # No enrollment; the gate task went back to pending at the cap reset.
    assert session.execute(select(text("count(*)")).select_from(Enrollment)).scalar_one() == 0
    gate_task = session.execute(
        select(Task).where(Task.task_type == "score_and_gate")
    ).scalar_one()
    assert gate_task.status == "pending"
    assert gate_task.attempts == 0  # refunded
    now = session.execute(text("SELECT now()")).scalar_one()
    assert gate_task.run_at > now + timedelta(hours=1)  # next UTC midnight


def test_kill_switch_env_forces_review_queue(session, auto_icp):
    from dispatch.config import get_settings

    settings = get_settings()
    with patch.object(settings, "autopilot_enabled", False):
        _seed(session)
        _drain()
    session.expire_all()

    assert session.execute(select(text("count(*)")).select_from(Enrollment)).scalar_one() == 0
    item = session.execute(select(ReviewItem)).scalar_one()
    assert item.status == "pending"  # fell back to DRY-RUN behavior


def test_paused_icp_never_auto_enrolls(session, auto_icp):
    auto_icp.status = "paused"
    session.commit()
    _seed(session)
    _drain()
    session.expire_all()
    # resolve_contacts skips paused ICPs entirely: no leads, no enrollments.
    assert session.execute(select(text("count(*)")).select_from(Enrollment)).scalar_one() == 0
    assert session.execute(select(text("count(*)")).select_from(Lead)).scalar_one() == 0


def test_discover_accounts_qualifies_and_chains(session, auto_icp):
    handle_discover_accounts(session, {"icp_id": str(auto_icp.id)})
    session.commit()
    session.expire_all()

    accounts = {a.domain: a for a in session.execute(select(Account)).scalars()}
    # Fixture data: acme.io is Robotics (fit 1.0 -> qualified); globex.com is
    # Logistics (fit 0 -> stays candidate).
    assert accounts["acme.io"].status == "qualified"
    assert accounts["globex.com"].status == "candidate"

    resolve_tasks = session.execute(
        select(Task).where(Task.task_type == "resolve_contacts")
    ).scalars().all()
    assert len(resolve_tasks) == 1  # only the qualified account chains


def test_positive_reply_triggers_meeting_proposal(session, auto_icp):
    from dispatch.models import Event
    from dispatch.replies import InboundEmail, ingest_inbound

    _seed(session)
    _drain()
    session.expire_all()
    smtp_id_holder = {}

    # Simulate the engine having sent step 0 so the reply can thread.
    enrollment = session.execute(select(Enrollment)).scalar_one()
    with patch("dispatch.tasks.send_email.ses.send_raw", return_value="ses-id"):
        from dispatch.tasks.send_email import handle_send_email

        handle_send_email(session, {"enrollment_id": str(enrollment.id)})
    session.commit()
    from dispatch.models import Message

    smtp_id = session.execute(
        select(Message.smtp_message_id).where(Message.direction == "outbound")
    ).scalar_one()

    with patch("dispatch.replies.classify_reply_sentiment", return_value="positive"):
        ingest_inbound(
            session,
            InboundEmail(
                from_address="dana.vp@acme.io",
                body="Sounds great — let's talk next week",
                in_reply_to=smtp_id,
            ),
            source="imap",
        )
    session.commit()

    _drain()  # runs the propose_meeting task
    session.expire_all()
    proposal = session.execute(
        select(Event).where(Event.event_type == "meeting.proposed")
    ).scalar_one()
    assert len(proposal.data["slots"]) == 3
