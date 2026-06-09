"""Postgres-backed task queue primitives. The most important code in the repo.

Every state change here is a single SQL statement so concurrent workers and
crashed processes can never corrupt the queue: claiming uses
FOR UPDATE SKIP LOCKED, enqueueing uses ON CONFLICT DO NOTHING on the
idempotency key, and abandoned 'running' tasks are reaped back to 'pending'.
"""

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from dispatch.models import Task

BACKOFF_BASE_MINUTES = 2


def _get_fresh(session: Session, task_id: uuid.UUID) -> Task:
    """Load a Task bypassing the identity-map cache.

    claim_one/reap update rows with raw SQL, so an ORM instance already in the
    session can be stale; mutating a stale instance makes SQLAlchemy skip
    'unchanged' attributes on flush.
    """
    task = session.get_one(Task, task_id)
    session.refresh(task)
    return task


def enqueue(
    session: Session,
    task_type: str,
    payload: dict[str, Any],
    run_at: datetime,
    idempotency_key: str,
    max_attempts: int = 5,
) -> Task:
    """Insert a task; on idempotency_key conflict, no-op and return the existing task."""
    stmt = (
        pg_insert(Task)
        .values(
            task_type=task_type,
            payload=payload,
            run_at=run_at,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
        )
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
        .returning(Task.id)
    )
    inserted_id = session.execute(stmt).scalar_one_or_none()
    if inserted_id is not None:
        return session.get_one(Task, inserted_id)
    return session.execute(
        select(Task).where(Task.idempotency_key == idempotency_key)
    ).scalar_one()


CLAIM_SQL = text(
    """
    UPDATE tasks
    SET status = 'running', locked_at = now(), locked_by = :worker_id,
        attempts = attempts + 1, updated_at = now()
    WHERE id = (
        SELECT id FROM tasks
        WHERE status = 'pending' AND run_at <= now()
        ORDER BY run_at
        FOR UPDATE SKIP LOCKED
        LIMIT 1
    )
    RETURNING id
    """
)


def claim_one(session: Session, worker_id: str) -> Task | None:
    """Atomically claim the oldest due pending task. Safe under concurrency."""
    claimed_id = session.execute(CLAIM_SQL, {"worker_id": worker_id}).scalar_one_or_none()
    if claimed_id is None:
        return None
    return _get_fresh(session, claimed_id)


def complete(session: Session, task_id: uuid.UUID) -> None:
    task = _get_fresh(session, task_id)
    task.status = "done"
    task.locked_at = None
    task.locked_by = None


def fail(session: Session, task_id: uuid.UUID, error: str) -> Task:
    """Record a failure: retry with exponential backoff, or mark dead at max_attempts."""
    task = _get_fresh(session, task_id)
    task.last_error = error
    task.locked_at = None
    task.locked_by = None
    if task.attempts >= task.max_attempts:
        task.status = "dead"
    else:
        task.status = "pending"
        task.run_at = session.execute(text("SELECT now()")).scalar_one() + timedelta(
            minutes=BACKOFF_BASE_MINUTES**task.attempts
        )
    return task


class Reschedule(Exception):
    """Raised by a handler to push the task to a later run_at without counting
    the claim as a failed attempt (e.g. mailbox daily cap reached)."""

    def __init__(self, run_at: datetime, reason: str):
        super().__init__(reason)
        self.run_at = run_at
        self.reason = reason


def reschedule(session: Session, task_id: uuid.UUID, run_at: datetime) -> Task:
    """Return a claimed task to pending at a later time, refunding the attempt."""
    task = _get_fresh(session, task_id)
    task.status = "pending"
    task.run_at = run_at
    task.attempts = max(task.attempts - 1, 0)
    task.locked_at = None
    task.locked_by = None
    return task


CANCEL_PENDING_SQL = text(
    """
    UPDATE tasks
    SET status = 'cancelled', updated_at = now()
    WHERE status = 'pending'
      AND task_type = 'send_email'
      AND payload->>'enrollment_id' = :enrollment_id
    RETURNING id
    """
)


def cancel_pending_sends(session: Session, enrollment_id: uuid.UUID) -> list[uuid.UUID]:
    """Cancel queued sends for a halted enrollment (reply/unsubscribe/bounce)."""
    rows = session.execute(
        CANCEL_PENDING_SQL, {"enrollment_id": str(enrollment_id)}
    ).scalars().all()
    return list(rows)


REAP_SQL = text(
    """
    UPDATE tasks
    SET status = 'pending', locked_at = NULL, locked_by = NULL, updated_at = now()
    WHERE status = 'running' AND locked_at < now() - make_interval(mins => :max_age)
    RETURNING id
    """
)


def reap_stale_locks(session: Session, max_age_minutes: int = 10) -> list[uuid.UUID]:
    """Recover tasks abandoned mid-run (worker crash/restart) back to pending."""
    rows = session.execute(REAP_SQL, {"max_age": max_age_minutes}).scalars().all()
    return list(rows)
