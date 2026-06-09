"""Unsubscribe tokens and the suppression list (the CAN-SPAM requirement).

Tokens are hmac-signed lead ids so the unsubscribe link can't be forged or
enumerated. Suppression is checked at send time — a suppressed address never
gets another email no matter what state the enrollment machinery is in.
"""

import hashlib
import hmac
import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from dispatch.config import get_settings
from dispatch.models import Suppression


def make_unsubscribe_token(lead_id: uuid.UUID) -> str:
    payload = lead_id.hex
    sig = hmac.new(
        get_settings().secret_key.encode(), payload.encode(), hashlib.sha256
    ).hexdigest()[:32]
    return f"{payload}.{sig}"


def verify_unsubscribe_token(token: str) -> uuid.UUID | None:
    try:
        payload, sig = token.split(".", 1)
        lead_id = uuid.UUID(payload)
    except ValueError:
        return None
    expected = make_unsubscribe_token(lead_id).split(".", 1)[1]
    if not hmac.compare_digest(sig, expected):
        return None
    return lead_id


def unsubscribe_url(lead_id: uuid.UUID) -> str:
    base = get_settings().public_base_url.rstrip("/")
    return f"{base}/unsubscribe?token={make_unsubscribe_token(lead_id)}"


def suppress(session: Session, email: str, reason: str, source: str | None = None) -> None:
    session.execute(
        pg_insert(Suppression)
        .values(email=email, reason=reason, source=source)
        .on_conflict_do_nothing(index_elements=["email"])
    )


def is_suppressed(session: Session, email: str) -> bool:
    return (
        session.execute(
            select(Suppression.id).where(Suppression.email == email)
        ).scalar_one_or_none()
        is not None
    )
