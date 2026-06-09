import uuid

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, EmailStr
from sqlalchemy import func, select

from dispatch.db import session_scope
from dispatch.models import Enrollment, Lead, Mailbox, Sequence, SequenceStep
from dispatch.scheduler import schedule_step
from dispatch.transitions import record_event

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
        mailbox = session.execute(select(Mailbox).limit(1)).scalar_one_or_none()
        if mailbox is None:
            raise HTTPException(409, "no mailbox configured")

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
