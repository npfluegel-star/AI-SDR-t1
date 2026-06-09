"""Test fixtures: a real local Postgres (dispatch_test), truncated per test.

All external I/O (boto3/SES, anthropic, imaplib) is mocked in tests — the
suite never sends real email.
"""

import os
import subprocess
import sys
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

TEST_DATABASE_URL = os.environ.get(
    "DATABASE_URL_TEST",
    "postgresql+psycopg://dispatch:dispatch@localhost:5432/dispatch_test",
)
os.environ["DATABASE_URL"] = TEST_DATABASE_URL


@pytest.fixture(scope="session")
def engine():
    subprocess.run(
        [sys.executable, "-m", "alembic", "-x", f"db_url={TEST_DATABASE_URL}", "upgrade", "head"],
        check=True,
        capture_output=True,
    )
    engine = create_engine(TEST_DATABASE_URL)
    # Point the app's cached engine/sessionmaker at the test database too.
    import dispatch.db as db_module

    db_module.get_engine.cache_clear()
    db_module.get_sessionmaker.cache_clear()
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def clean_db(engine):
    with engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE events, messages, step_variants, tasks, enrollments, review_items, research_runs, signals, signal_sources, icps, sequence_steps, "
                "sequences, mailboxes, leads, accounts, suppressions CASCADE"
            )
        )
    yield


@pytest.fixture
def session_factory(engine):
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def session(session_factory):
    s = session_factory()
    yield s
    s.rollback()
    s.close()


@pytest.fixture
def db_now(session):
    def _now():
        return session.execute(text("SELECT now()")).scalar_one()

    return _now


@pytest.fixture
def make_enrollment(session):
    """A lead + mailbox + 1-step sequence + waiting enrollment, ready to send."""
    from dispatch.models import Enrollment, Lead, Mailbox, Sequence, SequenceStep

    def _make(
        email: str = "lead@example.com",
        state: str = "waiting",
        steps: list[tuple[int, str, str]] | None = None,
    ) -> Enrollment:
        lead = Lead(email=email, first_name="Ada", company="Acme")
        mailbox = Mailbox(address=f"sender-{email}", sending_domain="dispatch-test.com")
        sequence = Sequence(name=f"seq-{email}", status="active")
        session.add_all([lead, mailbox, sequence])
        session.flush()
        for step_index, subject, body in steps or [(0, "subject {first_name}", "body {company}")]:
            session.add(
                SequenceStep(
                    sequence_id=sequence.id,
                    step_index=step_index,
                    delay_hours=24,
                    subject_template=subject,
                    body_template=body,
                )
            )
        enrollment = Enrollment(
            lead_id=lead.id,
            sequence_id=sequence.id,
            mailbox_id=mailbox.id,
            state=state,
        )
        session.add(enrollment)
        session.commit()
        return enrollment

    return _make
