import base64
import email
import email.policy
import json
import logging
import uuid

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, EmailStr
from sqlalchemy import func, select

from dispatch.db import session_scope
from dispatch.mailboxes import handle_delivery_failure, pick_mailbox
from dispatch.models import Enrollment, Lead, Mailbox, Sequence, SequenceStep
from dispatch.replies import InboundEmail, halt_enrollments_for_lead, ingest_inbound
from dispatch.scheduler import schedule_step
from dispatch.suppression import suppress, verify_unsubscribe_token
from dispatch.tasks.poll_replies import parse_email_message
from dispatch.transitions import record_event

logger = logging.getLogger(__name__)

app = FastAPI(title="dispatch")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


class LeadIn(BaseModel):
    email: EmailStr
    first_name: str | None = None
    last_name: str | None = None
    company: str | None = None
    title: str | None = None
    timezone: str = "America/Los_Angeles"


class LeadOut(BaseModel):
    id: uuid.UUID
    email: str
    status: str


@app.post("/leads", response_model=LeadOut, status_code=201)
def create_lead(body: LeadIn) -> LeadOut:
    with session_scope() as session:
        existing = session.execute(
            select(Lead).where(Lead.email == body.email)
        ).scalar_one_or_none()
        if existing is not None:
            raise HTTPException(409, f"lead {body.email} already exists")
        lead = Lead(**body.model_dump())
        session.add(lead)
        session.flush()
        record_event(session, "lead", lead.id, "lead.created", {"email": str(body.email)})
        return LeadOut(id=lead.id, email=lead.email, status=lead.status)


class SequenceIn(BaseModel):
    name: str


class SequenceOut(BaseModel):
    id: uuid.UUID
    name: str
    status: str


@app.post("/sequences", response_model=SequenceOut, status_code=201)
def create_sequence(body: SequenceIn) -> SequenceOut:
    with session_scope() as session:
        sequence = Sequence(name=body.name, status="active")
        session.add(sequence)
        session.flush()
        return SequenceOut(id=sequence.id, name=sequence.name, status=sequence.status)


class StepIn(BaseModel):
    delay_hours: int = 0
    subject_template: str
    body_template: str


class StepOut(BaseModel):
    id: uuid.UUID
    step_index: int


@app.post("/sequences/{sequence_id}/steps", response_model=StepOut, status_code=201)
def add_step(sequence_id: uuid.UUID, body: StepIn) -> StepOut:
    with session_scope() as session:
        if session.get(Sequence, sequence_id) is None:
            raise HTTPException(404, "sequence not found")
        next_index = session.execute(
            select(func.coalesce(func.max(SequenceStep.step_index) + 1, 0)).where(
                SequenceStep.sequence_id == sequence_id
            )
        ).scalar_one()
        step = SequenceStep(sequence_id=sequence_id, step_index=next_index, **body.model_dump())
        session.add(step)
        session.flush()
        return StepOut(id=step.id, step_index=step.step_index)


class EnrollmentIn(BaseModel):
    lead_id: uuid.UUID
    sequence_id: uuid.UUID


class EnrollmentOut(BaseModel):
    id: uuid.UUID
    state: str
    next_run_at: str | None


@app.post("/enrollments", response_model=EnrollmentOut, status_code=201)
def create_enrollment(body: EnrollmentIn) -> EnrollmentOut:
    with session_scope() as session:
        lead = session.get(Lead, body.lead_id)
        if lead is None:
            raise HTTPException(404, "lead not found")
        step0 = session.execute(
            select(SequenceStep).where(
                SequenceStep.sequence_id == body.sequence_id, SequenceStep.step_index == 0
            )
        ).scalar_one_or_none()
        if step0 is None:
            raise HTTPException(404, "sequence not found or has no steps")
        existing = session.execute(
            select(Enrollment).where(
                Enrollment.lead_id == body.lead_id,
                Enrollment.sequence_id == body.sequence_id,
            )
        ).scalar_one_or_none()
        if existing is not None:
            raise HTTPException(409, "lead already enrolled in this sequence")
        mailbox = pick_mailbox(session)
        if mailbox is None:
            raise HTTPException(409, "no healthy mailbox with available capacity")

        enrollment = Enrollment(
            lead_id=lead.id,
            sequence_id=body.sequence_id,
            mailbox_id=mailbox.id,
            state="waiting",
        )
        session.add(enrollment)
        session.flush()
        record_event(
            session, "enrollment", enrollment.id, "enrollment.waiting",
            {"from": None, "to": "waiting", "lead": lead.email},
        )
        run_at = schedule_step(session, enrollment, lead, step0)
        return EnrollmentOut(id=enrollment.id, state="waiting", next_run_at=run_at.isoformat())


@app.get("/unsubscribe", response_class=PlainTextResponse)
def unsubscribe(token: str) -> str:
    lead_id = verify_unsubscribe_token(token)
    if lead_id is None:
        raise HTTPException(400, "invalid unsubscribe token")
    with session_scope() as session:
        lead = session.get(Lead, lead_id)
        if lead is None:
            raise HTTPException(400, "invalid unsubscribe token")
        if lead.status != "unsubscribed":
            lead.status = "unsubscribed"
            suppress(session, lead.email, reason="unsubscribe_link", source="unsubscribe")
            record_event(session, "lead", lead.id, "lead.unsubscribed", {"email": lead.email})
            halt_enrollments_for_lead(session, lead.id, "unsubscribed", "unsubscribe link")
    return "You've been unsubscribed. You won't receive any more emails from us."


def _parse_sns_inbound(notification: dict) -> InboundEmail | None:
    """SES inbound -> SNS notifications carry the raw email (base64) in
    'content' when the receipt rule action is SNS; fall back to the parsed
    header summary in 'mail' otherwise."""
    content = notification.get("content")
    if content:
        raw = base64.b64decode(content)
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        return parse_email_message(msg)

    mail = notification.get("mail")
    if not mail:
        return None
    headers = {h["name"].lower(): h["value"] for h in mail.get("headers", [])}
    common = mail.get("commonHeaders", {})
    from_addresses = common.get("from") or [mail.get("source", "")]
    return InboundEmail(
        from_address=email.utils.parseaddr(from_addresses[0])[1],
        subject=common.get("subject"),
        body=None,
        message_id=headers.get("message-id") or common.get("messageId"),
        in_reply_to=headers.get("in-reply-to"),
        references=(headers.get("references") or "").split(),
    )


@app.post("/webhooks/ses-inbound")
async def ses_inbound(request: Request) -> dict[str, str]:
    envelope = json.loads(await request.body())
    msg_type = envelope.get("Type")

    if msg_type == "SubscriptionConfirmation":
        async with httpx.AsyncClient() as client:
            await client.get(envelope["SubscribeURL"])
        return {"status": "subscription confirmed"}

    if msg_type != "Notification":
        raise HTTPException(400, f"unsupported SNS message type: {msg_type}")

    notification = json.loads(envelope["Message"])
    inbound = _parse_sns_inbound(notification)
    if inbound is None:
        logger.warning("SNS notification without parsable mail content")
        return {"status": "ignored"}
    with session_scope() as session:
        message = ingest_inbound(session, inbound, source="sns")
    return {"status": "ingested" if message is not None else "unmatched"}


@app.post("/webhooks/ses-notifications")
async def ses_notifications(request: Request) -> dict[str, str]:
    """SES bounce/complaint notifications (SES -> SNS -> here)."""
    envelope = json.loads(await request.body())
    msg_type = envelope.get("Type")

    if msg_type == "SubscriptionConfirmation":
        async with httpx.AsyncClient() as client:
            await client.get(envelope["SubscribeURL"])
        return {"status": "subscription confirmed"}

    if msg_type != "Notification":
        raise HTTPException(400, f"unsupported SNS message type: {msg_type}")

    notification = json.loads(envelope["Message"])
    kind = notification.get("notificationType")
    if kind not in ("Bounce", "Complaint"):
        return {"status": "ignored"}

    with session_scope() as session:
        if kind == "Bounce":
            is_hard = notification.get("bounce", {}).get("bounceType") == "Permanent"
            recipients = [
                r["emailAddress"] for r in notification["bounce"]["bouncedRecipients"]
            ]
            handle_delivery_failure(
                session,
                mail=notification.get("mail", {}),
                recipients=recipients,
                kind="bounce" if is_hard else "soft_bounce",
            )
        else:
            recipients = [
                r["emailAddress"]
                for r in notification["complaint"]["complainedRecipients"]
            ]
            handle_delivery_failure(
                session, mail=notification.get("mail", {}), recipients=recipients, kind="complaint"
            )
    return {"status": "processed"}
