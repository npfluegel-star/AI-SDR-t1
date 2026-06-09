"""Research synthesis: a multi-source dossier per lead -> leads.enrichment.

The dossier is structured so the existing personalizer (which already injects
leads.enrichment into generation) can cite specifics instead of mail-merge.
When an Anthropic key is configured the sources are fused by the model;
otherwise a deterministic merge keeps the dry run runnable with zero spend.
"""

import json
import logging
from typing import Any

import anthropic
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from dispatch.config import get_settings
from dispatch.models import Account, Lead, ResearchRun, Signal
from dispatch.transitions import record_event

logger = logging.getLogger(__name__)

SYNTH_SYSTEM = (
    "You are a sales researcher. Fuse the provided sources into a factual dossier "
    "for cold outreach. Only include claims supported by the sources; never invent. "
    "talking_points must each cite which source they came from."
)


class Dossier(BaseModel):
    summary: str
    talking_points: list[str]
    recent_events: list[str]
    role_context: str


def gather_sources(session: Session, lead: Lead) -> dict[str, Any]:
    """Collect everything we know: firmographics, signals, contact profile."""
    sources: dict[str, Any] = {
        "contact": {
            "name": f"{lead.first_name or ''} {lead.last_name or ''}".strip(),
            "title": lead.title,
            "company": lead.company,
            "profile": lead.enrichment.get("contact_profile", {}),
        }
    }
    if lead.account_id:
        account = session.get(Account, lead.account_id)
        if account is not None:
            sources["account"] = {
                "domain": account.domain,
                "name": account.name,
                "industry": account.industry,
                "employee_band": account.employee_band,
                "firmographics": account.firmographics,
            }
        signals = session.execute(
            select(Signal)
            .where(Signal.account_id == lead.account_id)
            .order_by(Signal.event_at.desc())
            .limit(10)
        ).scalars().all()
        sources["signals"] = [
            {
                "type": s.signal_type,
                "source": s.source,
                "event_at": s.event_at.isoformat(),
                "payload": s.payload,
            }
            for s in signals
        ]
    return sources


def _deterministic_dossier(sources: dict[str, Any]) -> Dossier:
    """No-LLM fallback: structured merge so the dry run works without a key."""
    contact = sources.get("contact", {})
    account = sources.get("account", {})
    events = [
        f"{s['type']} via {s['source']} on {s['event_at'][:10]}: "
        + json.dumps(s["payload"], sort_keys=True)
        for s in sources.get("signals", [])
    ]
    points = []
    if account.get("industry"):
        points.append(f"{account.get('name')} operates in {account['industry']} (account record)")
    points.extend(f"Recent signal: {e}" for e in events[:3])
    return Dossier(
        summary=f"{contact.get('name')} is {contact.get('title')} at {account.get('name') or contact.get('company')}.",
        talking_points=points,
        recent_events=events,
        role_context=contact.get("title") or "",
    )


def synthesize_dossier(sources: dict[str, Any]) -> tuple[Dossier, str | None, int]:
    """Returns (dossier, model_used, token_cost)."""
    settings = get_settings()
    if not settings.anthropic_api_key:
        return _deterministic_dossier(sources), None, 0
    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    response = client.messages.parse(
        model=settings.anthropic_model,
        max_tokens=1024,
        system=SYNTH_SYSTEM,
        messages=[
            {
                "role": "user",
                "content": "Sources (JSON):\n" + json.dumps(sources, sort_keys=True, default=str),
            }
        ],
        output_format=Dossier,
    )
    tokens = response.usage.input_tokens + response.usage.output_tokens
    return response.parsed_output, settings.anthropic_model, tokens


def research_lead(session: Session, lead: Lead) -> ResearchRun:
    """Build and persist the dossier; merge it into leads.enrichment."""
    sources = gather_sources(session, lead)
    dossier, model, token_cost = synthesize_dossier(sources)

    run = ResearchRun(
        lead_id=lead.id,
        sources=sources,
        dossier=dossier.model_dump(),
        model=model,
        token_cost=token_cost,
    )
    session.add(run)
    # enrichment is JSONB: reassign (not mutate) so SQLAlchemy sees the change.
    lead.enrichment = {**lead.enrichment, "dossier": dossier.model_dump()}
    session.flush()
    record_event(
        session, "lead", lead.id, "lead.researched",
        {"run_id": str(run.id), "model": model or "deterministic", "token_cost": token_cost},
    )
    return run
