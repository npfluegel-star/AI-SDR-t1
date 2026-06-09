"""score_and_gate task: fit x signal x freshness, then the gate.

DRY-RUN by default: unless the ICP has auto_enroll AND autopilot is on AND the
daily cap has room, qualified leads land in the review queue for a human.
The auto path re-checks every safety gate (verified, suppression, freshness)
at decision time — scores computed earlier are not trusted blindly.
"""

import logging
import uuid
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from dispatch.config import get_settings
from dispatch.enrolling import EnrollmentBlocked, create_enrollment
from dispatch.mailboxes import next_utc_midnight
from dispatch.models import Account, Icp, Lead, ReviewItem, Signal
from dispatch.queue import Reschedule
from dispatch.scoring import DEFAULT_ENROLL_THRESHOLD, composite_score
from dispatch.transitions import record_event

logger = logging.getLogger(__name__)


def _reserve_icp_slot(session: Session, icp: Icp) -> bool | None:
    """Per-ICP daily enroll cap, mirroring the mailbox cap pattern.

    Returns True when a slot was consumed, False when over cap (caller
    reschedules to the reset time).
    """
    locked = session.execute(
        select(Icp).where(Icp.id == icp.id).with_for_update().execution_options(
            populate_existing=True
        )
    ).scalar_one()
    now = session.execute(text("SELECT now()")).scalar_one()
    if locked.enroll_reset_at is None or now >= locked.enroll_reset_at:
        locked.enrolled_today = 0
        locked.enroll_reset_at = next_utc_midnight(now)
    if locked.enrolled_today >= locked.daily_enroll_cap:
        return False
    locked.enrolled_today += 1
    return True


def queue_for_review(
    session: Session, lead: Lead, icp: Icp, signal: Signal | None, score: float, reason: str
) -> None:
    """Idempotent on (lead, icp): re-scoring refreshes rather than duplicates."""
    stmt = (
        pg_insert(ReviewItem)
        .values(
            lead_id=lead.id,
            icp_id=icp.id,
            signal_id=signal.id if signal else None,
            score=score,
            reason=reason,
        )
        .on_conflict_do_nothing(index_elements=["lead_id", "icp_id"])
        .returning(ReviewItem.id)
    )
    item_id = session.execute(stmt).scalar_one_or_none()
    if item_id is not None:
        record_event(
            session, "review_item", item_id, "review.queued",
            {"lead": str(lead.email), "icp": icp.name, "score": score, "reason": reason},
        )
        logger.info("review queued: %s for ICP %s (score %.3f)", lead.email, icp.name, score)


def handle_score_and_gate(session: Session, payload: dict[str, Any]) -> None:
    lead = session.get_one(Lead, uuid.UUID(payload["lead_id"]))
    icp = session.get_one(Icp, uuid.UUID(payload["icp_id"]))
    signal = session.get_one(Signal, uuid.UUID(payload["signal_id"]))

    if signal.consumed_at is not None:
        logger.info("score skipped: signal %s already consumed", signal.id)
        return
    account = session.get(Account, lead.account_id) if lead.account_id else None
    if account is None:
        logger.info("score skipped: lead %s has no account", lead.email)
        return

    now = session.execute(text("SELECT now()")).scalar_one()
    scores = composite_score(account, icp, signal, now)
    account.fit_score = scores["fit"]
    record_event(
        session, "lead", lead.id, "lead.scored",
        {"icp": icp.name, "signal_id": str(signal.id), **scores},
    )

    threshold = float(icp.filters.get("enroll_threshold", DEFAULT_ENROLL_THRESHOLD))
    if scores["composite"] < threshold:
        logger.info(
            "below threshold: %s scored %.3f < %.2f (fit=%.2f signal=%.2f freshness=%.2f)",
            lead.email, scores["composite"], threshold,
            scores["fit"], scores["signal"], scores["freshness"],
        )
        return

    settings = get_settings()
    autopilot = settings.autopilot_enabled and icp.auto_enroll and icp.status == "active"
    if not autopilot:
        queue_for_review(
            session, lead, icp, signal, scores["composite"],
            reason=f"fit={scores['fit']} signal={scores['signal']} freshness={scores['freshness']}",
        )
        return

    # Autonomous path (checkpoint 2C): every gate re-checked at decision time.
    if lead.enrichment.get("email_verification") != "valid":
        logger.warning("auto-enroll refused: %s not verified", lead.email)
        return
    slot = _reserve_icp_slot(session, icp)
    if not slot:
        raise Reschedule(
            session.execute(select(Icp.enroll_reset_at).where(Icp.id == icp.id)).scalar_one(),
            f"ICP {icp.name} daily enroll cap reached",
        )
    try:
        result = create_enrollment(session, lead, icp.sequence_id)
    except EnrollmentBlocked as blocked:
        logger.warning("auto-enroll blocked: %s", blocked)
        return
    signal.consumed_at = now
    record_event(
        session, "enrollment", result.enrollment.id, "enrollment.auto_created",
        {"lead": str(lead.email), "icp": icp.name, "score": scores["composite"]},
    )
    logger.info("auto-enrolled %s into %s (score %.3f)", lead.email, icp.name, scores["composite"])
