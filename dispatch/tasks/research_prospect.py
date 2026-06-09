"""research_prospect task: dossier -> leads.enrichment, then hand each
unconsumed account signal to score_and_gate. Runs before any first send."""

import logging
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from dispatch.models import Lead
from dispatch.queue import enqueue
from dispatch.research import research_lead
from dispatch.signals import unconsumed_signals

logger = logging.getLogger(__name__)


def handle_research_prospect(session: Session, payload: dict[str, Any]) -> None:
    lead = session.get_one(Lead, uuid.UUID(payload["lead_id"]))
    icp_id = payload["icp_id"]

    run = research_lead(session, lead)
    logger.info("researched %s (run %s, model=%s)", lead.email, run.id, run.model)

    if lead.account_id is None:
        return
    now = session.execute(text("SELECT now()")).scalar_one()
    for signal in unconsumed_signals(session, lead.account_id):
        enqueue(
            session,
            "score_and_gate",
            {"lead_id": str(lead.id), "icp_id": icp_id, "signal_id": str(signal.id)},
            now,
            idempotency_key=f"score:{lead.id}:{signal.id}",
        )
