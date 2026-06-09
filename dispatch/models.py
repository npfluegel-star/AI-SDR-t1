import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import CITEXT, JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Shared conventions: uuid pk, created_at/updated_at, nullable tenant_id."""

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=text("now()"),
        onupdate=text("now()"),
        nullable=False,
    )
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)


LEAD_STATUSES = ("active", "unsubscribed", "bounced")
ACCOUNT_STATUSES = ("candidate", "qualified", "rejected")
ICP_STATUSES = ("active", "paused", "archived")
SIGNAL_TYPES = (
    "funding",
    "job_change",
    "hiring",
    "tech_adopt",
    "news",
    "intent_licensed",  # licensed intent firehose — slot only, no implementation
    "web_visit",  # website de-anonymization — slot only, no implementation
)
REVIEW_STATUSES = ("pending", "approved", "rejected")
MAILBOX_HEALTHS = ("healthy", "warming", "paused")
SEQUENCE_STATUSES = ("draft", "active", "archived")
ENROLLMENT_STATES = (
    "active",
    "waiting",
    "sending",
    "completed",
    "replied",
    "bounced",
    "unsubscribed",
    "failed",
)
MESSAGE_DIRECTIONS = ("outbound", "inbound")
MESSAGE_STATUSES = ("queued", "sent", "bounced", "complained", "failed")
TASK_STATUSES = ("pending", "running", "done", "failed", "dead", "cancelled")


def _check(column: str, values: tuple[str, ...]) -> CheckConstraint:
    quoted = ", ".join(f"'{v}'" for v in values)
    return CheckConstraint(f"{column} IN ({quoted})", name=f"ck_{column}_valid")


class Lead(Base):
    __tablename__ = "leads"

    email: Mapped[str] = mapped_column(CITEXT, unique=True, nullable=False)
    first_name: Mapped[str | None] = mapped_column(Text)
    last_name: Mapped[str | None] = mapped_column(Text)
    company: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    timezone: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="America/Los_Angeles"
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="active")
    enrichment: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    account_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("accounts.id"))

    __table_args__ = (_check("status", LEAD_STATUSES),)


class Mailbox(Base):
    __tablename__ = "mailboxes"

    address: Mapped[str] = mapped_column(CITEXT, unique=True, nullable=False)
    display_name: Mapped[str | None] = mapped_column(Text)
    sending_domain: Mapped[str] = mapped_column(Text, nullable=False)
    daily_cap: Mapped[int] = mapped_column(Integer, nullable=False, server_default="20")
    sent_today: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    cap_reset_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    health: Mapped[str] = mapped_column(Text, nullable=False, server_default="healthy")
    paused_reason: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (_check("health", MAILBOX_HEALTHS),)


class Sequence(Base):
    __tablename__ = "sequences"

    name: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="draft")

    __table_args__ = (_check("status", SEQUENCE_STATUSES),)


class SequenceStep(Base):
    __tablename__ = "sequence_steps"

    sequence_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sequences.id"), nullable=False
    )
    step_index: Mapped[int] = mapped_column(Integer, nullable=False)
    delay_hours: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    subject_template: Mapped[str] = mapped_column(Text, nullable=False)
    body_template: Mapped[str] = mapped_column(Text, nullable=False)
    personalize: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )

    __table_args__ = (UniqueConstraint("sequence_id", "step_index"),)


class StepVariant(Base):
    __tablename__ = "step_variants"

    step_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sequence_steps.id"), nullable=False
    )
    variant_index: Mapped[int] = mapped_column(Integer, nullable=False)
    subject_template: Mapped[str] = mapped_column(Text, nullable=False)
    body_template: Mapped[str] = mapped_column(Text, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))

    __table_args__ = (UniqueConstraint("step_id", "variant_index"),)


class Enrollment(Base):
    __tablename__ = "enrollments"

    lead_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("leads.id"), nullable=False)
    sequence_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sequences.id"), nullable=False
    )
    mailbox_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("mailboxes.id"), nullable=False
    )
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default="active")
    current_step: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_run_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    __table_args__ = (
        UniqueConstraint("lead_id", "sequence_id"),
        Index("ix_enrollments_state_next_run_at", "state", "next_run_at"),
        _check("state", ENROLLMENT_STATES),
    )


class Message(Base):
    __tablename__ = "messages"

    enrollment_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("enrollments.id"))
    lead_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("leads.id"), nullable=False)
    mailbox_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("mailboxes.id"), nullable=False
    )
    direction: Mapped[str] = mapped_column(Text, nullable=False)
    subject: Mapped[str | None] = mapped_column(Text)
    body: Mapped[str | None] = mapped_column(Text)
    provider_message_id: Mapped[str | None] = mapped_column(Text)
    smtp_message_id: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="queued")
    variant_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("step_variants.id"))
    sentiment: Mapped[str | None] = mapped_column(Text)  # inbound: positive|negative|neutral

    __table_args__ = (
        Index("ix_messages_smtp_message_id", "smtp_message_id"),
        Index("ix_messages_enrollment_id", "enrollment_id"),
        _check("direction", MESSAGE_DIRECTIONS),
        _check("status", MESSAGE_STATUSES),
    )


class Task(Base):
    __tablename__ = "tasks"

    task_type: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    run_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="5")
    last_error: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    locked_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    locked_by: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        Index("ix_tasks_status_run_at", "status", "run_at"),
        _check("status", TASK_STATUSES),
    )


class Suppression(Base):
    __tablename__ = "suppressions"

    email: Mapped[str] = mapped_column(CITEXT, unique=True, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str | None] = mapped_column(Text)


class Event(Base):
    __tablename__ = "events"

    entity_type: Mapped[str] = mapped_column(Text, nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )

    __table_args__ = (Index("ix_events_entity", "entity_type", "entity_id"),)


class Account(Base):
    __tablename__ = "accounts"

    domain: Mapped[str] = mapped_column(CITEXT, unique=True, nullable=False)
    name: Mapped[str | None] = mapped_column(Text)
    industry: Mapped[str | None] = mapped_column(Text)
    employee_band: Mapped[str | None] = mapped_column(Text)
    hq_country: Mapped[str | None] = mapped_column(Text)
    firmographics: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    fit_score: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="candidate")

    __table_args__ = (_check("status", ACCOUNT_STATUSES),)


class Icp(Base):
    __tablename__ = "icps"

    name: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    # industries, employee_bands, countries, target_titles, negative_titles
    filters: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    sequence_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sequences.id"), nullable=False)
    signal_weights: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    auto_enroll: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")  # DRY-RUN safety
    )
    daily_enroll_cap: Mapped[int] = mapped_column(Integer, nullable=False, server_default="10")
    enrolled_today: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    enroll_reset_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="active")

    __table_args__ = (_check("status", ICP_STATUSES),)


class Signal(Base):
    """Append-only. Timing is the whole game — freshness decays off event_at."""

    __tablename__ = "signals"

    account_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("accounts.id"))
    lead_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("leads.id"))
    signal_type: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    strength: Mapped[float] = mapped_column(Float, nullable=False, server_default="1.0")
    detected_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )
    event_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    dedup_key: Mapped[str] = mapped_column(Text, unique=True, nullable=False)

    __table_args__ = (
        Index("ix_signals_account_detected", "account_id", "detected_at"),
        Index("ix_signals_type_event", "signal_type", "event_at"),
        _check("signal_type", SIGNAL_TYPES),
    )


class SignalSourceConfig(Base):
    __tablename__ = "signal_sources"

    name: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    source_type: Mapped[str] = mapped_column(Text, nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    cursor: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    poll_interval_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="60"
    )


class ResearchRun(Base):
    __tablename__ = "research_runs"

    lead_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("leads.id"), nullable=False)
    sources: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    dossier: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    model: Mapped[str | None] = mapped_column(Text)
    token_cost: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class ReviewItem(Base):
    """DRY-RUN gate output: a proposed enrollment awaiting human approval."""

    __tablename__ = "review_items"

    lead_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("leads.id"), nullable=False)
    icp_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("icps.id"), nullable=False)
    signal_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("signals.id"))
    score: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    reason: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("lead_id", "icp_id"),
        _check("status", REVIEW_STATUSES),
    )
