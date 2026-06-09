"""discover_accounts: ICP -> firmographic-matching candidate accounts.

Rented data behind the provider waterfall, cached on the accounts table so
discovery is never re-paid for a known domain. Qualified accounts chain
straight into contact resolution.
"""

import logging
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from dispatch.models import Icp
from dispatch.providers.contacts import default_provider
from dispatch.queue import enqueue
from dispatch.scoring import fit_score
from dispatch.signals import upsert_account
from dispatch.transitions import record_event

logger = logging.getLogger(__name__)

QUALIFY_FIT_THRESHOLD = 0.5


def handle_discover_accounts(session: Session, payload: dict[str, Any]) -> None:
    icp = session.get_one(Icp, uuid.UUID(payload["icp_id"]))
    if icp.status != "active":
        logger.info("discover skipped: ICP %s is %s", icp.name, icp.status)
        return

    records = default_provider().discover_accounts(icp.filters)
    now = session.execute(text("SELECT now()")).scalar_one()
    qualified = 0
    for record in records:
        account = upsert_account(
            session,
            record.domain,
            name=record.name,
            industry=record.industry,
            employee_band=record.employee_band,
            hq_country=record.hq_country,
            firmographics=record.firmographics,
        )
        # Cached rows may predate firmographics — fill gaps, never overwrite.
        account.industry = account.industry or record.industry
        account.employee_band = account.employee_band or record.employee_band
        account.hq_country = account.hq_country or record.hq_country
        account.fit_score = fit_score(account, icp.filters)
        if account.fit_score >= QUALIFY_FIT_THRESHOLD and account.status == "candidate":
            account.status = "qualified"
            record_event(
                session, "account", account.id, "account.qualified",
                {"icp": icp.name, "fit": account.fit_score},
            )
        if account.status == "qualified":
            qualified += 1
            enqueue(
                session,
                "resolve_contacts",
                {"account_id": str(account.id), "icp_id": str(icp.id)},
                now,
                idempotency_key=f"resolve:{account.id}:{icp.id}",
            )
    logger.info(
        "discover for ICP %s: %d account(s) from providers, %d qualified",
        icp.name, len(records), qualified,
    )
