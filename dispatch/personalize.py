"""Anthropic API personalization (checkpoint 4).

When a step has personalize=true, its subject/body templates are treated as
generation instructions rather than literal copy: lead and company context is
injected and Claude writes the email. The generated copy is stored on the
messages row before the SES call so what was sent is always on record.
"""

import json

import anthropic
from pydantic import BaseModel

from dispatch.config import get_settings
from dispatch.models import Lead, SequenceStep

SYSTEM_PROMPT = (
    "You write short, plain-text cold outreach emails for a sales development rep. "
    "Follow the writing instructions exactly. Be specific to the recipient's context, "
    "never use placeholder brackets, and keep the body under 120 words. "
    "Do not include a signature block or an unsubscribe line; those are appended separately."
)


class EmailCopy(BaseModel):
    subject: str
    body: str


def _lead_context(lead: Lead) -> str:
    return json.dumps(
        {
            "first_name": lead.first_name,
            "last_name": lead.last_name,
            "email": str(lead.email),
            "company": lead.company,
            "title": lead.title,
            "enrichment": lead.enrichment,
        },
        sort_keys=True,
    )


class ReplySentiment(BaseModel):
    sentiment: str  # positive | negative | neutral


def classify_reply_sentiment(reply_text: str) -> str:
    """Classify a reply as positive/negative/neutral for the feedback loop.

    Best-effort: any API failure falls back to 'neutral' — a reply must never
    fail to ingest because classification was unavailable.
    """
    settings = get_settings()
    if not settings.anthropic_api_key:
        return "neutral"
    try:
        client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
        response = client.messages.parse(
            model=settings.anthropic_model,
            max_tokens=64,
            system=(
                "Classify the sentiment of a reply to a cold sales email. "
                "'positive' means interest in continuing the conversation (a meeting, "
                "more info, a referral to the right person). 'negative' means a "
                "rejection or unsubscribe request. Anything else is 'neutral' "
                "(out-of-office, automated responses, ambiguous)."
            ),
            messages=[{"role": "user", "content": reply_text[:4000]}],
            output_format=ReplySentiment,
        )
        sentiment = response.parsed_output.sentiment.lower()
        return sentiment if sentiment in ("positive", "negative", "neutral") else "neutral"
    except Exception:
        return "neutral"


def generate_copy(
    lead: Lead,
    step: SequenceStep,
    subject_template: str | None = None,
    body_template: str | None = None,
) -> EmailCopy:
    """Generate personalized subject/body. API errors propagate to the task
    layer, which retries with backoff.

    Templates default to the step's own, but a selected variant's templates
    can be passed in instead (checkpoint 6).
    """
    settings = get_settings()
    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    response = client.messages.parse(
        model=settings.anthropic_model,
        max_tokens=1024,
        system=SYSTEM_PROMPT,
        messages=[
            {
                "role": "user",
                "content": (
                    f"Recipient context (JSON):\n{_lead_context(lead)}\n\n"
                    f"Subject instructions:\n{subject_template or step.subject_template}\n\n"
                    f"Body instructions:\n{body_template or step.body_template}\n\n"
                    "Write the email."
                ),
            }
        ],
        output_format=EmailCopy,
    )
    return response.parsed_output
