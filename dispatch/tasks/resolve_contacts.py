"""resolve_contacts task: account + ICP -> verified decision-maker leads.

The entity-resolution core wired to the queue. Verified leads get a
research_prospect task; rejected contacts are only an event — they never
become leads, because the verification gate is what protects deliverability.
"""

import logging
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from dispatch.models import Account, Icp
from dispatch.providers.contacts import default_provider
from dispatch.providers.verification import default_verifier
from dispatch.queue import enqueue
from dispatch.resolution import resolve_account_contacts, upsert_lead
from dispatch.transitions import record_event

logger = logging.getLogger(__name__)


def handle_resolve_contacts(session: Session, payload: dict[str, Any]) -> None:
    account = session.get_one(Account, uuid.UUID(payload["account_id"]))
    icp = session.get_one(Icp, uuid.UUID(payload["icp_id"]))
    if icp.status != "active":
        logger.info("resolve_contacts skipped: ICP %s is %s", icp.name, icp.status)
        return

    provider = default_provider()
    # Signals create bare candidate accounts; fill firmographics so fit scoring
    # has data to work with (cached on the row — never re-paid for).
    if account.industry is None and account.employee_band is None:
        enriched = provider.enrich_account(account.domain)
        if enriched is not None:
            account.name = account.name or enriched.name
            account.industry = enriched.industry
            account.employee_band = enriched.employee_band
            account.hq_country = enriched.hq_country
            account.firmographics = {**enriched.firmographics, **account.firmographics}

    filters = icp.filters
    verified, rejected = resolve_account_contacts(
        account.domain,
        target_titles=filters.get("target_titles", []),
        negative_titles=filters.get("negative_titles", []),
        provider=provider,
        verifier=default_verifier(),
    )

    record_event(
        session, "account", account.id, "account.contacts_resolved",
        {
            "icp": icp.name,
            "verified": [c.contact.email for c in verified],
            "rejected": [
                {"email": c.email, "title": c.title} for c in rejected
            ],
        },
    )

    now = session.execute(text("SELECT now()")).scalar_one()
    for resolved in verified:
        lead, created = upsert_lead(session, account, resolved)
        enqueue(
            session,
            "research_prospect",
            {"lead_id": str(lead.id), "icp_id": str(icp.id)},
            now,
            idempotency_key=f"research:{lead.id}",
        )
    logger.info(
        "resolved %s for ICP %s: %d verified, %d rejected",
        account.domain, icp.name, len(verified), len(rejected),
    )
