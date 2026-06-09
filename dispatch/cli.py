import logging
from datetime import timedelta

import typer
from sqlalchemy import func, select, text

from dispatch.config import get_settings
from dispatch.db import session_scope
from dispatch.models import (
    Enrollment,
    Event,
    Lead,
    Mailbox,
    Message,
    Sequence,
    SequenceStep,
    StepVariant,
    Task,
)
from dispatch.enrolling import EnrollmentBlocked, create_enrollment
from dispatch.mailboxes import pause_mailbox, resume_mailbox
from dispatch.queue import enqueue
from dispatch.scheduler import schedule_step
from dispatch.transitions import record_event

app = typer.Typer(help="Dispatch: self-built AI SDR")
sequence_app = typer.Typer(help="Manage sequences")
app.add_typer(sequence_app, name="sequence")
mailbox_app = typer.Typer(help="Manage the mailbox pool")
app.add_typer(mailbox_app, name="mailbox")
icp_app = typer.Typer(help="Ideal customer profiles (Phase 2 targeting)")
app.add_typer(icp_app, name="icp")
signal_app = typer.Typer(help="Buying signals")
app.add_typer(signal_app, name="signal")
review_app = typer.Typer(help="DRY-RUN review queue: approve/reject proposed enrollments")
app.add_typer(review_app, name="review")

CHECKPOINT1_SEQUENCE = "checkpoint-1"
CHECKPOINT1_SUBJECT = "this is dispatch checkpoint 1"
CHECKPOINT1_BODY = (
    "Hi {first_name},\n\n"
    "This is dispatch checkpoint 1: a real email sent by a Postgres-backed\n"
    "task queue through Amazon SES.\n\n"
    "- dispatch\n"
)


def _get_or_create_mailbox(session) -> Mailbox:
    settings = get_settings()
    mailbox = session.execute(
        select(Mailbox).where(Mailbox.address == settings.from_address)
    ).scalar_one_or_none()
    if mailbox is None:
        mailbox = Mailbox(
            address=settings.from_address,
            display_name=settings.from_display_name,
            sending_domain=settings.from_address.split("@", 1)[-1],
        )
        session.add(mailbox)
        session.flush()
        record_event(session, "mailbox", mailbox.id, "mailbox.created", {"address": mailbox.address})
    return mailbox


def _get_or_create_lead(session, email: str) -> Lead:
    lead = session.execute(select(Lead).where(Lead.email == email)).scalar_one_or_none()
    if lead is None:
        lead = Lead(email=email, first_name="Test", last_name="Lead")
        session.add(lead)
        session.flush()
        record_event(session, "lead", lead.id, "lead.created", {"email": email})
    return lead


@app.command()
def enroll_test_lead(
    email: str = typer.Option(..., help="Recipient address (must be SES-verified in sandbox)"),
    send_in: int = typer.Option(120, help="Seconds from now to send"),
) -> None:
    """Create a test lead + single-step sequence + enrollment, and enqueue the send."""
    with session_scope() as session:
        lead = _get_or_create_lead(session, email)
        mailbox = _get_or_create_mailbox(session)

        sequence = session.execute(
            select(Sequence).where(Sequence.name == CHECKPOINT1_SEQUENCE)
        ).scalar_one_or_none()
        if sequence is None:
            sequence = Sequence(name=CHECKPOINT1_SEQUENCE, status="active")
            session.add(sequence)
            session.flush()
            session.add(
                SequenceStep(
                    sequence_id=sequence.id,
                    step_index=0,
                    delay_hours=0,
                    subject_template=CHECKPOINT1_SUBJECT,
                    body_template=CHECKPOINT1_BODY,
                )
            )

        existing = session.execute(
            select(Enrollment).where(
                Enrollment.lead_id == lead.id, Enrollment.sequence_id == sequence.id
            )
        ).scalar_one_or_none()
        if existing is not None:
            typer.echo(f"enrollment already exists ({existing.id}, state={existing.state}); nothing to do")
            return

        now = session.execute(text("SELECT now()")).scalar_one()
        run_at = now + timedelta(seconds=send_in)
        enrollment = Enrollment(
            lead_id=lead.id,
            sequence_id=sequence.id,
            mailbox_id=mailbox.id,
            state="waiting",
            current_step=0,
            next_run_at=run_at,
        )
        session.add(enrollment)
        session.flush()
        record_event(
            session, "enrollment", enrollment.id, "enrollment.waiting",
            {"from": None, "to": "waiting", "lead": email},
        )

        task = enqueue(
            session,
            "send_email",
            {"enrollment_id": str(enrollment.id)},
            run_at,
            idempotency_key=f"send:{enrollment.id}:step:0",
        )
        typer.echo(f"lead       {lead.id}  {email}")
        typer.echo(f"mailbox    {mailbox.id}  {mailbox.address}")
        typer.echo(f"enrollment {enrollment.id}  state=waiting")
        typer.echo(f"task       {task.id}  run_at={run_at:%Y-%m-%d %H:%M:%S%z}")


@mailbox_app.command("add")
def mailbox_add(
    address: str = typer.Option(...),
    display_name: str = typer.Option(None),
    daily_cap: int = typer.Option(20),
) -> None:
    """Add a mailbox to the sending pool."""
    with session_scope() as session:
        mailbox = Mailbox(
            address=address,
            display_name=display_name,
            sending_domain=address.split("@", 1)[-1],
            daily_cap=daily_cap,
        )
        session.add(mailbox)
        session.flush()
        record_event(session, "mailbox", mailbox.id, "mailbox.created", {"address": address})
        typer.echo(f"mailbox {mailbox.id}  {address} cap={daily_cap}/day")


@mailbox_app.command("list")
def mailbox_list() -> None:
    with session_scope() as session:
        mailboxes = session.execute(select(Mailbox).order_by(Mailbox.created_at)).scalars().all()
        _print_table(
            "mailboxes", ["id", "address", "health", "sent_today", "cap", "paused_reason"],
            [
                [str(m.id), str(m.address), m.health, str(m.sent_today), str(m.daily_cap),
                 m.paused_reason or ""]
                for m in mailboxes
            ],
        )


@mailbox_app.command("pause")
def mailbox_pause(address: str = typer.Option(...), reason: str = typer.Option("manual")) -> None:
    with session_scope() as session:
        mailbox = session.execute(select(Mailbox).where(Mailbox.address == address)).scalar_one()
        pause_mailbox(session, mailbox, reason)
        typer.echo(f"paused {address}")


@mailbox_app.command("resume")
def mailbox_resume(address: str = typer.Option(...)) -> None:
    with session_scope() as session:
        mailbox = session.execute(select(Mailbox).where(Mailbox.address == address)).scalar_one()
        resume_mailbox(session, mailbox)
        typer.echo(f"resumed {address}")


@sequence_app.command("create")
def sequence_create(name: str = typer.Option(...)) -> None:
    """Create an empty sequence in 'active' status."""
    with session_scope() as session:
        sequence = Sequence(name=name, status="active")
        session.add(sequence)
        session.flush()
        typer.echo(f"sequence {sequence.id}  {name}")


@sequence_app.command("add-step")
def sequence_add_step(
    sequence: str = typer.Option(..., help="Sequence name"),
    delay_hours: int = typer.Option(0, help="Delay after the previous step"),
    subject: str = typer.Option(...),
    body: str = typer.Option(...),
    personalize: bool = typer.Option(
        False, help="Treat subject/body as LLM instructions instead of literal templates"
    ),
) -> None:
    """Append a step to a sequence. Templates may use {first_name}, {company}, ..."""
    with session_scope() as session:
        seq = session.execute(select(Sequence).where(Sequence.name == sequence)).scalar_one()
        next_index = session.execute(
            select(func.coalesce(func.max(SequenceStep.step_index) + 1, 0)).where(
                SequenceStep.sequence_id == seq.id
            )
        ).scalar_one()
        step = SequenceStep(
            sequence_id=seq.id,
            step_index=next_index,
            delay_hours=delay_hours,
            subject_template=subject,
            body_template=body,
            personalize=personalize,
        )
        session.add(step)
        session.flush()
        typer.echo(f"step {step.id}  index={next_index} delay={delay_hours}h personalize={personalize}")


@sequence_app.command("add-variant")
def sequence_add_variant(
    sequence: str = typer.Option(..., help="Sequence name"),
    step_index: int = typer.Option(...),
    subject: str = typer.Option(...),
    body: str = typer.Option(...),
) -> None:
    """Add an A/B variant to a step; selection is epsilon-greedy on positive replies."""
    with session_scope() as session:
        seq = session.execute(select(Sequence).where(Sequence.name == sequence)).scalar_one()
        step = session.execute(
            select(SequenceStep).where(
                SequenceStep.sequence_id == seq.id, SequenceStep.step_index == step_index
            )
        ).scalar_one()
        next_variant = session.execute(
            select(func.coalesce(func.max(StepVariant.variant_index) + 1, 0)).where(
                StepVariant.step_id == step.id
            )
        ).scalar_one()
        variant = StepVariant(
            step_id=step.id,
            variant_index=next_variant,
            subject_template=subject,
            body_template=body,
        )
        session.add(variant)
        session.flush()
        typer.echo(f"variant {variant.id}  step={step_index} variant_index={next_variant}")


@app.command()
def stats() -> None:
    """Reply-rate stats per sequence/step/variant, and by lead company domain."""
    from dispatch.variants import variant_stats

    with session_scope() as session:
        rows: list[list[str]] = []
        sequences = session.execute(select(Sequence).order_by(Sequence.name)).scalars().all()
        for seq in sequences:
            steps = session.execute(
                select(SequenceStep)
                .where(SequenceStep.sequence_id == seq.id)
                .order_by(SequenceStep.step_index)
            ).scalars().all()
            for step in steps:
                variants = session.execute(
                    select(StepVariant).where(StepVariant.step_id == step.id)
                ).scalars().all()
                if variants:
                    for vs in variant_stats(session, variants):
                        rows.append([
                            seq.name, str(step.step_index), f"v{vs.variant.variant_index}",
                            str(vs.sends), str(vs.positive_replies), f"{vs.positive_rate:.0%}",
                        ])
                else:
                    sends = session.execute(
                        select(func.count())
                        .select_from(Message)
                        .join(Enrollment, Message.enrollment_id == Enrollment.id)
                        .where(
                            Enrollment.sequence_id == seq.id,
                            Message.direction == "outbound",
                            Message.status == "sent",
                        )
                    ).scalar_one()
                    rows.append([seq.name, str(step.step_index), "-", str(sends), "", ""])
        _print_table(
            "variant performance",
            ["sequence", "step", "variant", "sends", "positive", "rate"],
            rows,
        )

        segment_rows = session.execute(
            text(
                """
                SELECT split_part(l.email::text, '@', 2) AS domain,
                       count(*) FILTER (WHERE m.direction = 'outbound' AND m.status = 'sent') AS sends,
                       count(*) FILTER (WHERE m.direction = 'inbound') AS replies,
                       count(*) FILTER (WHERE m.direction = 'inbound' AND m.sentiment = 'positive') AS positive
                FROM messages m JOIN leads l ON l.id = m.lead_id
                GROUP BY 1 ORDER BY 2 DESC
                """
            )
        ).all()
        _print_table(
            "by segment (lead domain)",
            ["domain", "sends", "replies", "positive"],
            [[r[0], str(r[1]), str(r[2]), str(r[3])] for r in segment_rows],
        )


@app.command()
def enroll(
    email: str = typer.Option(...),
    sequence: str = typer.Option(..., help="Sequence name"),
) -> None:
    """Enroll a lead into a sequence; step 0 is scheduled into the send window."""
    with session_scope() as session:
        lead = _get_or_create_lead(session, email)
        _get_or_create_mailbox(session)  # ensure the pool is non-empty
        seq = session.execute(select(Sequence).where(Sequence.name == sequence)).scalar_one()
        try:
            result = create_enrollment(session, lead, seq.id)
        except EnrollmentBlocked as blocked:
            typer.echo(f"not enrolled: {blocked}")
            raise typer.Exit(1)
        if not result.created:
            typer.echo(
                f"enrollment already exists ({result.enrollment.id}, state={result.enrollment.state})"
            )
            return
        typer.echo(
            f"enrollment {result.enrollment.id}  first send at "
            f"{result.enrollment.next_run_at:%Y-%m-%d %H:%M %Z}"
        )


@app.command()
def run_worker() -> None:
    """Run the worker poll loop (Ctrl-C to stop)."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from dispatch.worker import run_worker as _run

    _run()


def _print_table(title: str, headers: list[str], rows: list[list[str]]) -> None:
    typer.echo(f"\n== {title} ==")
    if not rows:
        typer.echo("(none)")
        return
    widths = [max(len(h), *(len(r[i]) for r in rows)) for i, h in enumerate(headers)]
    typer.echo("  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)))
    for row in rows:
        typer.echo("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))


def _short(value: object, n: int = 36) -> str:
    s = str(value) if value is not None else ""
    return s if len(s) <= n else s[: n - 1] + "…"


@app.command()
def status() -> None:
    """Print leads, enrollments, tasks, messages, and recent events."""
    with session_scope() as session:
        leads = session.execute(select(Lead).order_by(Lead.created_at)).scalars().all()
        _print_table(
            "leads", ["id", "email", "status"],
            [[str(l.id), str(l.email), l.status] for l in leads],
        )

        enrollments = session.execute(select(Enrollment).order_by(Enrollment.created_at)).scalars().all()
        _print_table(
            "enrollments", ["id", "state", "step", "next_run_at"],
            [
                [str(e.id), e.state, str(e.current_step),
                 f"{e.next_run_at:%Y-%m-%d %H:%M:%S}" if e.next_run_at else ""]
                for e in enrollments
            ],
        )

        tasks = session.execute(select(Task).order_by(Task.created_at)).scalars().all()
        _print_table(
            "tasks", ["id", "type", "status", "attempts", "run_at", "last_error"],
            [
                [str(t.id), t.task_type, t.status, f"{t.attempts}/{t.max_attempts}",
                 f"{t.run_at:%Y-%m-%d %H:%M:%S}", _short(t.last_error, 48)]
                for t in tasks
            ],
        )

        messages = session.execute(select(Message).order_by(Message.created_at)).scalars().all()
        _print_table(
            "messages", ["id", "dir", "status", "subject", "provider_message_id"],
            [
                [str(m.id), m.direction, m.status, _short(m.subject, 32), _short(m.provider_message_id, 40)]
                for m in messages
            ],
        )

        events = (
            session.execute(select(Event).order_by(Event.created_at.desc()).limit(20))
            .scalars().all()
        )
        _print_table(
            "recent events", ["at", "entity", "event", "data"],
            [
                [f"{ev.created_at:%H:%M:%S}", f"{ev.entity_type}:{_short(ev.entity_id, 8)}",
                 ev.event_type, _short(ev.data, 60)]
                for ev in events
            ],
        )


if __name__ == "__main__":
    app()


@icp_app.command("create")
def icp_create(
    name: str = typer.Option(...),
    sequence: str = typer.Option(..., help="Sequence qualified leads enroll into"),
    industries: str = typer.Option("", help="Comma-separated, e.g. 'Robotics,SaaS'"),
    employee_bands: str = typer.Option("", help="Comma-separated, e.g. '51-200,201-500'"),
    countries: str = typer.Option("", help="Comma-separated ISO codes, e.g. 'US,DE'"),
    target_titles: str = typer.Option("", help="Comma-separated, e.g. 'VP Sales,Head of Revenue'"),
    negative_titles: str = typer.Option("intern,assistant,student", help="Veto titles"),
) -> None:
    """Define an ICP. auto_enroll starts FALSE: everything goes to review."""
    from dispatch.models import Icp

    def _split(raw: str) -> list[str]:
        return [part.strip() for part in raw.split(",") if part.strip()]

    with session_scope() as session:
        seq = session.execute(select(Sequence).where(Sequence.name == sequence)).scalar_one()
        icp = Icp(
            name=name,
            sequence_id=seq.id,
            filters={
                "industries": _split(industries),
                "employee_bands": _split(employee_bands),
                "countries": _split(countries),
                "target_titles": _split(target_titles),
                "negative_titles": _split(negative_titles),
            },
        )
        session.add(icp)
        session.flush()
        record_event(session, "icp", icp.id, "icp.created", {"name": name})
        typer.echo(f"icp {icp.id}  {name} -> sequence '{sequence}' (auto_enroll=False)")


@icp_app.command("list")
def icp_list() -> None:
    from dispatch.models import Icp

    with session_scope() as session:
        icps = session.execute(select(Icp).order_by(Icp.created_at)).scalars().all()
        _print_table(
            "icps",
            ["id", "name", "status", "auto_enroll", "cap", "enrolled_today", "target_titles"],
            [
                [str(i.id), i.name, i.status, str(i.auto_enroll),
                 str(i.daily_enroll_cap), str(i.enrolled_today),
                 _short(", ".join(i.filters.get("target_titles", [])), 40)]
                for i in icps
            ],
        )


@signal_app.command("seed-test")
def signal_seed_test(
    domain: str = typer.Option(..., help="Account domain, e.g. acme.io"),
    signal_type: str = typer.Option("funding", "--type"),
    days_ago: int = typer.Option(0, help="Age of the underlying event (tests freshness decay)"),
    note: str = typer.Option("seeded test signal"),
) -> None:
    """Seed one signal by hand — the 2A dry-run driver."""
    from datetime import timedelta as _td

    from sqlalchemy import text as _text

    from dispatch.signals import SignalEvent, record_signal

    with session_scope() as session:
        now = session.execute(_text("SELECT now()")).scalar_one()
        event = SignalEvent(
            signal_type=signal_type,
            source="manual-seed",
            dedup_key=f"seed:{domain}:{signal_type}:{now:%Y%m%d%H%M%S}",
            event_at=now - _td(days=days_ago),
            domain=domain,
            payload={"note": note},
        )
        signal = record_signal(session, event)
        if signal is None:
            typer.echo("duplicate signal (dedup_key conflict) — nothing recorded")
            return
        typer.echo(f"signal {signal.id}  {signal_type} for {domain} (event {days_ago}d ago)")
        typer.echo("worker will now resolve contacts -> research -> score -> review queue")


@review_app.command("list")
def review_list() -> None:
    from dispatch.models import Icp, ReviewItem

    with session_scope() as session:
        rows = session.execute(
            select(ReviewItem, Lead, Icp)
            .join(Lead, ReviewItem.lead_id == Lead.id)
            .join(Icp, ReviewItem.icp_id == Icp.id)
            .where(ReviewItem.status == "pending")
            .order_by(ReviewItem.score.desc())
        ).all()
        _print_table(
            "pending review (DRY-RUN gate output)",
            ["id", "lead", "title", "icp", "score", "reason"],
            [
                [str(item.id), str(lead.email), _short(lead.title, 28), icp.name,
                 f"{item.score:.3f}", _short(item.reason, 44)]
                for item, lead, icp in rows
            ],
        )


@review_app.command("approve")
def review_approve(item_id: str = typer.Option(..., "--id")) -> None:
    """Human approval: same enroll path the autopilot uses."""
    import uuid as _uuid

    from sqlalchemy import text as _text

    from dispatch.models import Icp, ReviewItem, Signal

    with session_scope() as session:
        item = session.get_one(ReviewItem, _uuid.UUID(item_id))
        if item.status != "pending":
            typer.echo(f"review item is already {item.status}")
            raise typer.Exit(1)
        lead = session.get_one(Lead, item.lead_id)
        icp = session.get_one(Icp, item.icp_id)
        try:
            result = create_enrollment(session, lead, icp.sequence_id)
        except EnrollmentBlocked as blocked:
            typer.echo(f"cannot enroll: {blocked}")
            raise typer.Exit(1)
        item.status = "approved"
        if item.signal_id is not None:
            signal = session.get_one(Signal, item.signal_id)
            signal.consumed_at = session.execute(_text("SELECT now()")).scalar_one()
        record_event(
            session, "review_item", item.id, "review.approved",
            {"lead": str(lead.email), "enrollment_id": str(result.enrollment.id)},
        )
        typer.echo(f"approved -> enrollment {result.enrollment.id} ({'new' if result.created else 'existing'})")


@review_app.command("reject")
def review_reject(
    item_id: str = typer.Option(..., "--id"),
    reason: str = typer.Option("not a fit"),
) -> None:
    import uuid as _uuid

    from dispatch.models import ReviewItem

    with session_scope() as session:
        item = session.get_one(ReviewItem, _uuid.UUID(item_id))
        if item.status != "pending":
            typer.echo(f"review item is already {item.status}")
            raise typer.Exit(1)
        item.status = "rejected"
        item.reason = reason
        record_event(session, "review_item", item.id, "review.rejected", {"reason": reason})
        typer.echo("rejected")


@app.command("accounts")
def accounts_list() -> None:
    from dispatch.models import Account

    with session_scope() as session:
        accounts = session.execute(select(Account).order_by(Account.created_at)).scalars().all()
        _print_table(
            "accounts",
            ["id", "domain", "name", "industry", "band", "fit", "status"],
            [
                [str(a.id), str(a.domain), _short(a.name, 24), _short(a.industry, 16),
                 a.employee_band or "", f"{a.fit_score:.2f}" if a.fit_score is not None else "",
                 a.status]
                for a in accounts
            ],
        )


@icp_app.command("set-auto")
def icp_set_auto(
    name: str = typer.Option(...),
    on: bool = typer.Option(False, "--on/--off"),
) -> None:
    """Flip autonomous enrollment for one ICP (checkpoint 2C). Stays behind the
    per-ICP daily cap and the AUTOPILOT_ENABLED kill switch."""
    from dispatch.models import Icp

    with session_scope() as session:
        icp = session.execute(select(Icp).where(Icp.name == name)).scalar_one()
        icp.auto_enroll = on
        record_event(session, "icp", icp.id, "icp.auto_enroll_changed", {"auto_enroll": on})
        typer.echo(f"{name}: auto_enroll={on} (daily cap {icp.daily_enroll_cap})")


@icp_app.command("discover")
def icp_discover(name: str = typer.Option(...)) -> None:
    """Queue account discovery for an ICP (provider-backed, cached)."""
    from dispatch.models import Icp

    with session_scope() as session:
        icp = session.execute(select(Icp).where(Icp.name == name)).scalar_one()
        now = session.execute(text("SELECT now()")).scalar_one()
        task = enqueue(
            session, "discover_accounts", {"icp_id": str(icp.id)}, now,
            idempotency_key=f"discover:{icp.id}:{now:%Y%m%d%H%M}",
        )
        typer.echo(f"discovery queued (task {task.id})")


@app.command()
def autopilot(state: str = typer.Argument(..., help="'on' or 'off'")) -> None:
    """KILL SWITCH. 'off' disables auto_enroll on every ICP immediately;
    'on' re-enables nothing by itself (flip ICPs back individually)."""
    from dispatch.models import Icp

    if state not in ("on", "off"):
        typer.echo("state must be 'on' or 'off'")
        raise typer.Exit(1)
    with session_scope() as session:
        icps = session.execute(select(Icp)).scalars().all()
        if state == "off":
            for icp in icps:
                if icp.auto_enroll:
                    icp.auto_enroll = False
                    record_event(session, "icp", icp.id, "icp.auto_enroll_changed",
                                 {"auto_enroll": False, "via": "kill switch"})
            typer.echo(f"KILL SWITCH: auto_enroll forced off for {len(icps)} ICP(s).")
            typer.echo("(Belt and suspenders: also set AUTOPILOT_ENABLED=false in .env)")
        else:
            typer.echo("Autopilot is opt-in per ICP: use `dispatch icp set-auto --name X --on`.")
            typer.echo("Ensure AUTOPILOT_ENABLED is not set to false in the environment.")


source_app = typer.Typer(help="Signal source pollers")
app.add_typer(source_app, name="source")


@source_app.command("add")
def source_add(
    name: str = typer.Option(...),
    source_type: str = typer.Option(..., "--type", help="e.g. funding_rss"),
    feed_url: str = typer.Option("", help="For RSS-style sources"),
    poll_interval_minutes: int = typer.Option(60),
) -> None:
    """Register a poller; the worker seeds its chain on next start."""
    from dispatch.models import SignalSourceConfig
    from dispatch.signals import SOURCE_REGISTRY

    import dispatch.signal_sources  # noqa: F401 — ensure registry is populated

    if source_type not in SOURCE_REGISTRY:
        typer.echo(f"unknown source type '{source_type}'; available: {sorted(SOURCE_REGISTRY)}")
        raise typer.Exit(1)
    with session_scope() as session:
        source = SignalSourceConfig(
            name=name,
            source_type=source_type,
            config={"feed_url": feed_url} if feed_url else {},
            poll_interval_minutes=poll_interval_minutes,
        )
        session.add(source)
        session.flush()
        typer.echo(f"source {source.id}  {name} ({source_type}, every {poll_interval_minutes}m)")


@source_app.command("list")
def source_list() -> None:
    from dispatch.models import SignalSourceConfig

    with session_scope() as session:
        sources = session.execute(
            select(SignalSourceConfig).order_by(SignalSourceConfig.created_at)
        ).scalars().all()
        _print_table(
            "signal sources",
            ["id", "name", "type", "enabled", "interval", "cursor"],
            [
                [str(s.id), s.name, s.source_type, str(s.enabled),
                 f"{s.poll_interval_minutes}m", _short(s.cursor, 40)]
                for s in sources
            ],
        )
