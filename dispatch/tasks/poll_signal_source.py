"""poll_signal_source: one recurring task per enabled source row.

Mirrors poll_replies: time-bucketed idempotency keys keep the chain
exactly-once, the dead handler re-seeds it so a poisoned poll can't kill
polling forever, and dedup_key makes replays free.
"""

import logging
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from dispatch.models import SignalSourceConfig
from dispatch.queue import enqueue
from dispatch.signals import SOURCE_REGISTRY, record_signal

logger = logging.getLogger(__name__)


def schedule_next_poll(session: Session, source: SignalSourceConfig, after: datetime) -> None:
    run_at = after + timedelta(minutes=source.poll_interval_minutes)
    bucket = run_at.strftime("%Y%m%d%H%M")
    enqueue(
        session,
        "poll_signal_source",
        {"source_id": str(source.id)},
        run_at,
        idempotency_key=f"poll_source:{source.id}:{bucket}",
    )


def seed_signal_pollers(session: Session) -> None:
    """Worker startup: kick off the polling chain for every enabled source."""
    now = session.execute(text("SELECT now()")).scalar_one()
    sources = session.execute(
        select(SignalSourceConfig).where(SignalSourceConfig.enabled.is_(True))
    ).scalars().all()
    for source in sources:
        enqueue(
            session,
            "poll_signal_source",
            {"source_id": str(source.id)},
            now,
            idempotency_key=f"poll_source:{source.id}:seed:{now:%Y%m%d%H%M}",
        )


def handle_poll_signal_source(session: Session, payload: dict[str, Any]) -> None:
    source = session.get_one(SignalSourceConfig, uuid.UUID(payload["source_id"]))
    now = session.execute(text("SELECT now()")).scalar_one()
    if not source.enabled:
        logger.info("poller %s disabled; chain stops", source.name)
        return
    schedule_next_poll(session, source, now)

    impl = SOURCE_REGISTRY.get(source.source_type)
    if impl is None:
        raise ValueError(f"no SignalSource registered for '{source.source_type}'")

    events, new_cursor = impl.fetch(source.config, source.cursor)
    recorded = sum(1 for event in events if record_signal(session, event) is not None)
    source.cursor = new_cursor
    logger.info(
        "poller %s: %d event(s), %d new signal(s), cursor advanced",
        source.name, len(events), recorded,
    )


def on_task_dead(session: Session, payload: dict[str, Any], error: str) -> None:
    """A poll that exhausted retries must not kill the polling chain."""
    source = session.get(SignalSourceConfig, uuid.UUID(payload["source_id"]))
    if source is not None and source.enabled:
        now = session.execute(text("SELECT now()")).scalar_one()
        schedule_next_poll(session, source, now)
