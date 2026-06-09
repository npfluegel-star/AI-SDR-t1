"""Scheduling math: retry backoff and lead-local send windows."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from dispatch.models import Enrollment, Lead, SequenceStep
from dispatch.queue import BACKOFF_BASE_MINUTES, enqueue

WINDOW_START_HOUR = 9
WINDOW_END_HOUR = 17
SATURDAY = 5


def backoff_delay(attempts: int) -> timedelta:
    """Delay before the next retry after `attempts` failed attempts."""
    return timedelta(minutes=BACKOFF_BASE_MINUTES**attempts)


def next_send_time(after: datetime, tz: str) -> datetime:
    """Earliest moment >= `after` inside the 9am-5pm lead-local weekday window."""
    local = after.astimezone(ZoneInfo(tz))
    if local.weekday() >= SATURDAY:
        days_to_monday = 7 - local.weekday()
        return (local + timedelta(days=days_to_monday)).replace(
            hour=WINDOW_START_HOUR, minute=0, second=0, microsecond=0
        )
    if local.hour < WINDOW_START_HOUR:
        return local.replace(hour=WINDOW_START_HOUR, minute=0, second=0, microsecond=0)
    if local.hour >= WINDOW_END_HOUR:
        bumped = (local + timedelta(days=1)).replace(
            hour=WINDOW_START_HOUR, minute=0, second=0, microsecond=0
        )
        return next_send_time(bumped, tz)  # the next day may be a weekend
    return local


def schedule_step(
    session: Session,
    enrollment: Enrollment,
    lead: Lead,
    step: SequenceStep,
    base_time: datetime | None = None,
) -> datetime:
    """Set next_run_at and enqueue the send for one step, window-adjusted.

    The idempotency key send:{enrollment}:step:{n} makes re-running any
    scheduler code path a no-op.
    """
    base = base_time or session.execute(text("SELECT now()")).scalar_one()
    run_at = next_send_time(base + timedelta(hours=step.delay_hours), lead.timezone)
    enrollment.next_run_at = run_at
    enqueue(
        session,
        "send_email",
        {"enrollment_id": str(enrollment.id)},
        run_at,
        idempotency_key=f"send:{enrollment.id}:step:{step.step_index}",
    )
    return run_at
