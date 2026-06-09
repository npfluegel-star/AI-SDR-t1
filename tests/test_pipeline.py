"""Phase-2A end-to-end DRY RUN: signal -> account -> verified contact ->
dossier -> score -> review queue. No enrollment is created (auto_enroll=false).

Drives the real worker (process_one) against the real queue so the chaining,
idempotency keys, and transactions are exercised, not simulated.
"""

from datetime import timedelta

import pytest
from sqlalchemy import select, text

from dispatch.models import (
    Account,
    Enrollment,
    Icp,
    Lead,
    Mailbox,
    ResearchRun,
    ReviewItem,
    Sequence,
    SequenceStep,
    Signal,
    Task,
)
from dispatch.signals import SignalEvent, record_signal
from dispatch.worker import process_one


@pytest.fixture
def icp(session):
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
        name="robotics-vps",
        sequence_id=sequence.id,
        filters={
            "industries": ["Robotics"],
            "employee_bands": ["51-200"],
            "target_titles": ["VP Sales", "Head Revenue"],
            "negative_titles": ["intern", "assistant"],
        },
        signal_weights={"funding": 1.0},
    )
    session.add(icp)
    session.commit()
    return icp


def _seed_signal(session, domain="acme.io", days_ago=0, key="sig-1") -> Signal | None:
    now = session.execute(text("SELECT now()")).scalar_one()
    return record_signal(
        session,
        SignalEvent(
            signal_type="funding",
            source="test",
            dedup_key=key,
            event_at=now - timedelta(days=days_ago),
            domain=domain,
            company_name="Acme Robotics",
            payload={"round": "Series B", "amount_usd": 30_000_000},
        ),
    )


def _drain_queue(max_tasks: int = 50) -> int:
    processed = 0
    while processed < max_tasks and process_one("test-worker"):
        processed += 1
    return processed


def test_signal_dedup_is_noop(session, icp):
    assert _seed_signal(session, key="dup") is not None
    session.commit()
    assert _seed_signal(session, key="dup") is None
    session.commit()
    count = session.execute(select(text("count(*)")).select_from(Signal)).scalar_one()
    assert count == 1


def test_dry_run_loop_ends_in_review_queue_not_enrollment(session, icp):
    signal = _seed_signal(session)
    session.commit()
    assert signal is not None

    processed = _drain_queue()
    assert processed >= 3  # resolve -> research -> score (per verified lead)
    session.expire_all()

    # Account was created from the signal and enriched from the provider.
    account = session.execute(select(Account)).scalar_one()
    assert account.domain == "acme.io"
    assert account.industry == "Robotics"

    # Exactly one verified decision-maker became a lead: Dana (VP of Sales).
    # The intern was vetoed by negative titles even though 'sales' matched;
    # Riley had no email; nothing unverified got through.
    leads = session.execute(select(Lead)).scalars().all()
    assert [str(l.email) for l in leads] == ["dana.vp@acme.io"]
    lead = leads[0]
    assert lead.account_id == account.id
    assert lead.enrichment["email_verification"] == "valid"

    # Research ran and the dossier landed in enrichment, citing the signal.
    run = session.execute(select(ResearchRun)).scalar_one()
    assert run.lead_id == lead.id
    dossier = lead.enrichment["dossier"]
    assert "Dana" in dossier["summary"]
    assert any("funding" in event for event in dossier["recent_events"])

    # The gate sent it to review — and created NO enrollment (dry run).
    item = session.execute(select(ReviewItem)).scalar_one()
    assert item.lead_id == lead.id
    assert item.status == "pending"
    assert item.score > 0.3  # fresh funding signal on a perfect-fit account
    assert session.execute(select(text("count(*)")).select_from(Enrollment)).scalar_one() == 0


def test_stale_signal_never_reaches_review(session, icp):
    _seed_signal(session, days_ago=120, key="stale")  # 4 funding half-lives
    session.commit()
    _drain_queue()
    session.expire_all()

    # Pipeline still resolved + researched, but the gate dropped it: no review.
    assert session.execute(select(text("count(*)")).select_from(ReviewItem)).scalar_one() == 0
    assert session.execute(select(text("count(*)")).select_from(Enrollment)).scalar_one() == 0


def test_rescoring_does_not_duplicate_review_items(session, icp):
    from dispatch.models import Event

    _seed_signal(session, key="one")
    session.commit()
    _drain_queue()
    # A second, distinct signal arrives AFTER contacts are already resolved:
    # it must still reach the gate (scored directly, since resolve/research
    # idempotency keys are already consumed)...
    _seed_signal(session, key="two")
    session.commit()
    _drain_queue()
    session.expire_all()

    scored = session.execute(
        select(Event).where(Event.event_type == "lead.scored")
    ).scalars().all()
    assert len(scored) == 2  # both signals were scored
    # ...but the review queue holds one item per (lead, icp), not duplicates.
    count = session.execute(select(text("count(*)")).select_from(ReviewItem)).scalar_one()
    assert count == 1


def test_review_approve_creates_enrollment(session, icp):
    from dispatch.enrolling import create_enrollment

    _seed_signal(session)
    session.commit()
    _drain_queue()
    session.expire_all()

    item = session.execute(select(ReviewItem)).scalar_one()
    lead = session.get_one(Lead, item.lead_id)
    icp_row = session.get_one(Icp, item.icp_id)

    result = create_enrollment(session, lead, icp_row.sequence_id)
    item.status = "approved"
    session.commit()

    assert result.created
    enrollment = session.execute(select(Enrollment)).scalar_one()
    assert enrollment.state == "waiting"
    # The engine's send task is queued — handoff complete.
    send_task = session.execute(
        select(Task).where(Task.idempotency_key == f"send:{enrollment.id}:step:0")
    ).scalar_one()
    assert send_task.status == "pending"
