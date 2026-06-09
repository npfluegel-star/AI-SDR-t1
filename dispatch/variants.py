"""Variant selection and attribution (checkpoint 6).

Epsilon-greedy: with probability epsilon explore a random active variant,
otherwise exploit the variant with the best positive-reply rate. A reply is
attributed to the variant of the last outbound message in its enrollment
before the reply arrived.
"""

import random
import uuid
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from dispatch.config import get_settings
from dispatch.models import Message, SequenceStep, StepVariant


def active_variants(session: Session, step: SequenceStep) -> list[StepVariant]:
    return list(
        session.execute(
            select(StepVariant)
            .where(StepVariant.step_id == step.id, StepVariant.active.is_(True))
            .order_by(StepVariant.variant_index)
        ).scalars()
    )


def attribute_reply(session: Session, reply: Message) -> uuid.UUID | None:
    """The variant credited with a reply: last outbound message of the same
    enrollment sent before the reply."""
    if reply.enrollment_id is None:
        return None
    last_outbound = session.execute(
        select(Message)
        .where(
            Message.enrollment_id == reply.enrollment_id,
            Message.direction == "outbound",
            Message.created_at <= reply.created_at,
        )
        .order_by(Message.created_at.desc())
        .limit(1)
    ).scalars().first()
    return last_outbound.variant_id if last_outbound is not None else None


@dataclass
class VariantStats:
    variant: StepVariant
    sends: int
    positive_replies: int

    @property
    def positive_rate(self) -> float:
        return self.positive_replies / self.sends if self.sends else 0.0


def variant_stats(session: Session, variants: list[StepVariant]) -> list[VariantStats]:
    by_id = {v.id: VariantStats(v, 0, 0) for v in variants}

    send_counts = session.execute(
        select(Message.variant_id, func.count())
        .where(Message.direction == "outbound", Message.variant_id.in_(by_id.keys()))
        .group_by(Message.variant_id)
    ).all()
    for variant_id, count in send_counts:
        by_id[variant_id].sends = count

    positives = session.execute(
        select(Message).where(
            Message.direction == "inbound", Message.sentiment == "positive"
        )
    ).scalars().all()
    for reply in positives:
        variant_id = attribute_reply(session, reply)
        if variant_id in by_id:
            by_id[variant_id].positive_replies += 1

    return list(by_id.values())


def select_variant(
    session: Session, step: SequenceStep, rng: random.Random | None = None
) -> StepVariant | None:
    """Epsilon-greedy choice over the step's active variants (None if it has none)."""
    variants = active_variants(session, step)
    if not variants:
        return None
    rng = rng or random.Random()

    if rng.random() < get_settings().variant_epsilon:
        return rng.choice(variants)

    stats = variant_stats(session, variants)
    untried = [s for s in stats if s.sends == 0]
    if untried:
        return untried[0].variant  # try everything once before exploiting
    return max(stats, key=lambda s: s.positive_rate).variant
