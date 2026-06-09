"""Signal recording and the SignalSource interface.

Signals are append-only and deduped on dedup_key, so any poller can be retried
or replayed without double-counting. Recording a signal kicks the pipeline:
resolve contacts for every active ICP against the signal's account.
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterator, Protocol

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from dispatch.models import Account, Icp, Lead, Signal
from dispatch.queue import enqueue
from dispatch.transitions import record_event


@dataclass
class SignalEvent:
    """A normalized event from any source, before persistence."""

    signal_type: str
    source: str
    dedup_key: str
    event_at: datetime
    domain: str | None = None
    company_name: str | None = None
    strength: float = 1.0
    payload: dict[str, Any] = field(default_factory=dict)


class SignalSource(Protocol):
    """One implementation per source; each runs as a recurring queue task.

    fetch() returns events newer than `cursor` plus the advanced cursor —
    incremental, so pollers never re-pay for old data.
    """

    source_type: str

    def fetch(self, config: dict[str, Any], cursor: dict[str, Any]) -> tuple[list[SignalEvent], dict[str, Any]]: ...


# source_type -> implementation. Sources self-register on import; the slots
# for licensed intent data and web de-anon stay empty until a vendor exists.
SOURCE_REGISTRY: dict[str, SignalSource] = {}


def register_source(source: SignalSource) -> None:
    SOURCE_REGISTRY[source.source_type] = source


def upsert_account(session: Session, domain: str, name: str | None = None, **fields: Any) -> Account:
    """Signals can arrive before discovery — create the account as 'candidate'."""
    stmt = (
        pg_insert(Account)
        .values(domain=domain.lower(), name=name, **fields)
        .on_conflict_do_nothing(index_elements=["domain"])
        .returning(Account.id)
    )
    inserted = session.execute(stmt).scalar_one_or_none()
    if inserted is not None:
        account = session.get_one(Account, inserted)
        record_event(session, "account", account.id, "account.created", {"domain": domain})
        return account
    return session.execute(
        select(Account).where(Account.domain == domain.lower())
    ).scalar_one()


def record_signal(session: Session, event: SignalEvent) -> Signal | None:
    """Persist one signal; dedup_key conflict is a no-op (returns None).

    On a new signal, enqueue resolve_contacts for each active ICP so the
    account gets a human attached. Idempotency keys make re-kicks free.
    """
    account: Account | None = None
    if event.domain:
        account = upsert_account(session, event.domain, name=event.company_name)

    stmt = (
        pg_insert(Signal)
        .values(
            account_id=account.id if account else None,
            signal_type=event.signal_type,
            source=event.source,
            payload=event.payload,
            strength=event.strength,
            event_at=event.event_at,
            dedup_key=event.dedup_key,
        )
        .on_conflict_do_nothing(index_elements=["dedup_key"])
        .returning(Signal.id)
    )
    signal_id = session.execute(stmt).scalar_one_or_none()
    if signal_id is None:
        return None  # duplicate — already recorded
    signal = session.get_one(Signal, signal_id)
    record_event(
        session, "signal", signal.id, "signal.detected",
        {"type": event.signal_type, "source": event.source, "domain": event.domain},
    )

    if account is not None:
        now = session.execute(text("SELECT now()")).scalar_one()
        icps = session.execute(select(Icp).where(Icp.status == "active")).scalars().all()
        existing_leads = session.execute(
            select(Lead).where(Lead.account_id == account.id, Lead.status == "active")
        ).scalars().all()
        for icp in icps:
            if existing_leads:
                # Contacts already resolved for this account: a later signal
                # must still reach the gate — score it directly per lead.
                # (resolve:{account}:{icp} is a one-time key; without this,
                # signal #2 onward would silently never be scored.)
                for lead in existing_leads:
                    enqueue(
                        session,
                        "score_and_gate",
                        {
                            "lead_id": str(lead.id),
                            "icp_id": str(icp.id),
                            "signal_id": str(signal.id),
                        },
                        now,
                        idempotency_key=f"score:{lead.id}:{signal.id}",
                    )
            else:
                enqueue(
                    session,
                    "resolve_contacts",
                    {"account_id": str(account.id), "icp_id": str(icp.id)},
                    now,
                    idempotency_key=f"resolve:{account.id}:{icp.id}",
                )
    return signal


def unconsumed_signals(session: Session, account_id: uuid.UUID) -> Iterator[Signal]:
    yield from session.execute(
        select(Signal)
        .where(Signal.account_id == account_id, Signal.consumed_at.is_(None))
        .order_by(Signal.event_at.desc())
    ).scalars()
