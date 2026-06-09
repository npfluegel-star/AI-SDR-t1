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


def generate_copy(lead: Lead, step: SequenceStep) -> EmailCopy:
    """Generate personalized subject/body. API errors propagate to the task
    layer, which retries with backoff."""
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
                    f"Subject instructions:\n{step.subject_template}\n\n"
                    f"Body instructions:\n{step.body_template}\n\n"
                    "Write the email."
                ),
            }
        ],
        output_format=EmailCopy,
    )
    return response.parsed_output
