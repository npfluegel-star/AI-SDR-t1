"""The single worker process.

Poll loop: reap stale locks -> claim one due task -> dispatch on task_type ->
execute the handler in its own transaction -> complete/fail in another.
Claiming and completing happen in separate transactions from the handler so a
handler crash leaves the task 'running' for the stale-lock reaper to recover —
that is the restart-survival mechanism.
"""

import logging
import socket
import time
import traceback
import uuid
from typing import Any, Callable

from sqlalchemy.orm import Session

from dispatch.config import get_settings
from dispatch.db import session_scope
from dispatch.queue import Reschedule, claim_one, complete, fail, reap_stale_locks, reschedule
from dispatch.tasks.poll_replies import (
    handle_poll_replies,
    on_task_dead as poll_replies_dead,
    seed_poll_replies,
)
from dispatch.tasks.discover_accounts import handle_discover_accounts
from dispatch.tasks.poll_signal_source import (
    handle_poll_signal_source,
    on_task_dead as poll_source_dead,
    seed_signal_pollers,
)
from dispatch.tasks.propose_meeting import handle_propose_meeting
from dispatch.tasks.research_prospect import handle_research_prospect
from dispatch.tasks.resolve_contacts import handle_resolve_contacts
from dispatch.tasks.score_and_gate import handle_score_and_gate
from dispatch.tasks.send_email import handle_send_email, on_task_dead as send_email_dead

import dispatch.signal_sources  # noqa: F401  — registers SignalSource impls

logger = logging.getLogger(__name__)

Handler = Callable[[Session, dict[str, Any]], None]
DeadHandler = Callable[[Session, dict[str, Any], str], None]

HANDLERS: dict[str, Handler] = {
    "send_email": handle_send_email,
    "poll_replies": handle_poll_replies,
    "poll_signal_source": handle_poll_signal_source,
    "discover_accounts": handle_discover_accounts,
    "resolve_contacts": handle_resolve_contacts,
    "research_prospect": handle_research_prospect,
    "score_and_gate": handle_score_and_gate,
    "propose_meeting": handle_propose_meeting,
}

# Called once when a task exhausts max_attempts, to settle dependent state.
DEAD_HANDLERS: dict[str, DeadHandler] = {
    "send_email": send_email_dead,
    "poll_replies": poll_replies_dead,
    "poll_signal_source": poll_source_dead,
}


def process_one(worker_id: str) -> bool:
    """Claim and execute a single due task. Returns True if a task was processed."""
    with session_scope() as session:
        task = claim_one(session, worker_id)
    if task is None:
        return False

    logger.info(
        "claimed task %s type=%s attempt=%d/%d",
        task.id, task.task_type, task.attempts, task.max_attempts,
    )
    handler = HANDLERS.get(task.task_type)
    if handler is None:
        with session_scope() as session:
            dead = fail(session, task.id, f"unknown task_type '{task.task_type}'")
            dead.status = "dead"
        logger.error("task %s dead: unknown task_type %s", task.id, task.task_type)
        return True

    try:
        with session_scope() as session:
            handler(session, task.payload)
    except Reschedule as resched:
        with session_scope() as session:
            reschedule(session, task.id, resched.run_at)
        logger.info("task %s rescheduled to %s: %s", task.id, resched.run_at, resched.reason)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        logger.warning("task %s failed: %s\n%s", task.id, error, traceback.format_exc())
        with session_scope() as session:
            failed = fail(session, task.id, error)
            if failed.status == "dead":
                logger.error("task %s dead after %d attempts", task.id, failed.attempts)
                dead_handler = DEAD_HANDLERS.get(task.task_type)
                if dead_handler is not None:
                    dead_handler(session, task.payload, error)
    else:
        with session_scope() as session:
            complete(session, task.id)
        logger.info("task %s done", task.id)
    return True


def run_worker(worker_id: str | None = None, once: bool = False) -> None:
    settings = get_settings()
    worker_id = worker_id or f"{socket.gethostname()}:{uuid.uuid4().hex[:8]}"
    logger.info("worker %s starting (poll every %.1fs)", worker_id, settings.worker_poll_interval_seconds)

    with session_scope() as session:
        seed_poll_replies(session)
        seed_signal_pollers(session)

    while True:
        with session_scope() as session:
            reaped = reap_stale_locks(session, settings.stale_lock_minutes)
        if reaped:
            logger.warning("reaped %d stale task(s): %s", len(reaped), reaped)

        processed = process_one(worker_id)
        if once and not processed:
            return
        if not processed:
            time.sleep(settings.worker_poll_interval_seconds)
