"""Epsilon-greedy variant selection, attribution, and sentiment plumbing."""

import random
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import select

from dispatch.models import Message, SequenceStep, StepVariant
from dispatch.replies import InboundEmail, ingest_inbound
from dispatch.tasks.send_email import handle_send_email
from dispatch.variants import select_variant, variant_stats


class FixedRandom(random.Random):
    """Deterministic rng: fixed value for random(), first element for choice()."""

    def __init__(self, value: float):
        super().__init__(0)
        self._value = value

    def random(self) -> float:
        return self._value


@pytest.fixture
def step_with_variants(session, make_enrollment):
    enrollment = make_enrollment()
    step = session.execute(select(SequenceStep)).scalar_one()
    a = StepVariant(step_id=step.id, variant_index=0, subject_template="A subj", body_template="A body")
    b = StepVariant(step_id=step.id, variant_index=1, subject_template="B subj", body_template="B body")
    session.add_all([a, b])
    session.commit()
    return enrollment, step, a, b


def test_step_without_variants_selects_none(session, make_enrollment):
    make_enrollment()
    step = session.execute(select(SequenceStep)).scalar_one()
    assert select_variant(session, step, rng=FixedRandom(0.99)) is None


def test_explore_picks_random_variant(session, step_with_variants):
    _, step, a, _ = step_with_variants
    # rng below epsilon (0.1) -> explore -> choice() of a seeded Random(0)
    chosen = select_variant(session, step, rng=FixedRandom(0.05))
    assert chosen is not None and chosen.id in (a.id, step_with_variants[3].id)


def test_exploit_tries_unsent_variants_first(session, step_with_variants):
    _, step, a, b = step_with_variants
    chosen = select_variant(session, step, rng=FixedRandom(0.99))
    assert chosen.id == a.id  # neither sent yet; lowest index first


def test_exploit_picks_best_positive_rate(session, step_with_variants):
    enrollment, step, a, b = step_with_variants
    lead_id, mailbox_id = enrollment.lead_id, enrollment.mailbox_id

    # In production each message lands in its own transaction, so created_at
    # values differ; set them explicitly here since this is one transaction.
    base = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

    def add_message(direction, minutes, variant=None, sentiment=None):
        m = Message(
            enrollment_id=enrollment.id, lead_id=lead_id, mailbox_id=mailbox_id,
            direction=direction, status="sent", sentiment=sentiment,
            variant_id=variant.id if variant else None,
            created_at=base + timedelta(minutes=minutes),
        )
        session.add(m)
        session.flush()
        return m

    # A: 2 sends, 0 positives. B: 2 sends, 1 positive reply after its send.
    add_message("outbound", 0, variant=a)
    add_message("outbound", 1, variant=a)
    add_message("outbound", 2, variant=b)
    add_message("outbound", 3, variant=b)
    add_message("inbound", 4, sentiment="positive")
    session.commit()

    stats = {s.variant.id: s for s in variant_stats(session, [a, b])}
    assert stats[a.id].sends == 2 and stats[a.id].positive_replies == 0
    assert stats[b.id].sends == 2 and stats[b.id].positive_replies == 1

    chosen = select_variant(session, step, rng=FixedRandom(0.99))
    assert chosen.id == b.id


def test_send_records_variant_on_message(session, step_with_variants):
    enrollment, step, a, b = step_with_variants
    with patch("dispatch.tasks.send_email.ses.send_raw", return_value="ses-id"):
        handle_send_email(session, {"enrollment_id": str(enrollment.id)})
    session.commit()

    message = session.execute(
        select(Message).where(Message.direction == "outbound")
    ).scalar_one()
    assert message.variant_id in (a.id, b.id)
    chosen = session.get(StepVariant, message.variant_id)
    assert message.subject == chosen.subject_template


def test_reply_sentiment_stored_on_ingest(session, step_with_variants):
    enrollment, *_ = step_with_variants
    with patch("dispatch.tasks.send_email.ses.send_raw", return_value="ses-id"):
        handle_send_email(session, {"enrollment_id": str(enrollment.id)})
    session.commit()
    smtp_id = session.execute(
        select(Message.smtp_message_id).where(Message.direction == "outbound")
    ).scalar_one()

    with patch("dispatch.replies.classify_reply_sentiment", return_value="positive") as mock_classify:
        reply = ingest_inbound(
            session,
            InboundEmail(
                from_address="lead@example.com",
                body="Yes, let's set up a call!",
                in_reply_to=smtp_id,
            ),
            source="imap",
        )
    session.commit()

    assert mock_classify.call_count == 1
    assert reply.sentiment == "positive"
