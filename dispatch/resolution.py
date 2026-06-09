"""Entity resolution — the hard core of the sourcing layer.

Account -> the right human (title match + negative-title filter) -> a verified
email, reconciled across providers and signal payloads. Naive builds produce
garbage here, and garbage torches deliverability: the verification gate at the
end is load-bearing, not optional.
"""

import logging
import re
import unicodedata
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from dispatch.models import Account, Lead
from dispatch.providers.contacts import ContactProvider, ContactRecord
from dispatch.providers.verification import EmailVerifier, VerificationResult
from dispatch.transitions import record_event

logger = logging.getLogger(__name__)

# Seniority tokens that commonly appear as prefixes/suffixes and shouldn't
# block a match ("Senior VP of Sales" matches target "VP of Sales").
_FILLER = re.compile(r"\b(senior|sr|jr|junior|global|regional|interim|acting)\b\.?", re.I)
_NON_ALNUM = re.compile(r"[^a-z0-9 ]+")


def normalize_title(title: str | None) -> str:
    if not title:
        return ""
    text = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    text = text.lower()
    text = text.replace("&", " and ")
    text = _FILLER.sub(" ", text)
    text = _NON_ALNUM.sub(" ", text)
    # Canonicalize common abbreviations so "VP" == "Vice President".
    replacements = {
        "vice president": "vp",
        "v p": "vp",
        "chief executive officer": "ceo",
        "chief revenue officer": "cro",
        "chief marketing officer": "cmo",
        "chief technology officer": "cto",
        "head of": "head",
        "director of": "director",
        "vp of": "vp",
    }
    text = f" {' '.join(text.split())} "
    for long, short in replacements.items():
        text = text.replace(f" {long} ", f" {short} ")
    return " ".join(text.split())


def title_matches(title: str | None, patterns: list[str]) -> bool:
    """A pattern matches when all of its normalized tokens appear in the title."""
    normalized = normalize_title(title)
    if not normalized:
        return False
    title_tokens = set(normalized.split())
    for pattern in patterns:
        pattern_tokens = normalize_title(pattern).split()
        if pattern_tokens and all(token in title_tokens for token in pattern_tokens):
            return True
    return False


def filter_by_titles(
    contacts: list[ContactRecord],
    target_titles: list[str],
    negative_titles: list[str],
) -> list[ContactRecord]:
    """Negative titles veto first (an 'intern' is never a decision-maker, even
    if 'sales' matched); then require a target-title match."""
    kept = []
    for contact in contacts:
        if negative_titles and title_matches(contact.title, negative_titles):
            continue
        if not target_titles or title_matches(contact.title, target_titles):
            kept.append(contact)
    return kept


def _name_key(contact: ContactRecord) -> str:
    first = (contact.first_name or "").strip().lower()
    last = (contact.last_name or "").strip().lower()
    return f"{first} {last}".strip()


def reconcile(contacts: list[ContactRecord]) -> list[ContactRecord]:
    """Merge duplicate people reported by multiple providers.

    Identity precedence: same email (case-insensitive) > same full name.
    Merging fills gaps (an emailless record adopts the email of its duplicate)
    rather than discarding either side.
    """
    by_email: dict[str, ContactRecord] = {}
    by_name: dict[str, ContactRecord] = {}
    merged: list[ContactRecord] = []

    def merge_into(existing: ContactRecord, new: ContactRecord) -> None:
        existing.email = existing.email or new.email
        existing.first_name = existing.first_name or new.first_name
        existing.last_name = existing.last_name or new.last_name
        existing.title = existing.title or new.title
        existing.profile = {**new.profile, **existing.profile}

    for contact in contacts:
        email_key = contact.email.lower() if contact.email else None
        name_key = _name_key(contact)
        if email_key and email_key in by_email:
            merge_into(by_email[email_key], contact)
            continue
        if name_key and name_key in by_name:
            existing = by_name[name_key]
            merge_into(existing, contact)
            if existing.email:
                by_email.setdefault(existing.email.lower(), existing)
            continue
        merged.append(contact)
        if email_key:
            by_email[email_key] = contact
        if name_key:
            by_name[name_key] = contact
    return merged


@dataclass
class ResolvedContact:
    contact: ContactRecord
    verification: VerificationResult


def resolve_account_contacts(
    account_domain: str,
    target_titles: list[str],
    negative_titles: list[str],
    provider: ContactProvider,
    verifier: EmailVerifier,
) -> tuple[list[ResolvedContact], list[ContactRecord]]:
    """The full resolution pipeline for one account.

    Returns (verified decision-makers, rejected contacts). Only contacts whose
    email verifies as 'valid' pass — risky/unknown/invalid all fail closed.
    """
    raw = provider.find_contacts(account_domain)
    candidates = filter_by_titles(reconcile(raw), target_titles, negative_titles)

    verified: list[ResolvedContact] = []
    rejected: list[ContactRecord] = []
    for contact in candidates:
        if not contact.email:
            rejected.append(contact)
            continue
        result = verifier.verify(contact.email)
        if result.is_enrollable:
            verified.append(ResolvedContact(contact=contact, verification=result))
        else:
            logger.info(
                "verification gate rejected %s (%s): %s",
                contact.email, contact.title, result.status,
            )
            rejected.append(contact)
    return verified, rejected


def upsert_lead(session: Session, account: Account, resolved: ResolvedContact) -> tuple[Lead, bool]:
    """Create or update the lead for a verified contact.

    leads.email is citext-unique: a provider may return a person who already
    exists, so this links/updates instead of inserting blind. Returns
    (lead, created).
    """
    contact = resolved.contact
    lead = session.execute(
        select(Lead).where(Lead.email == contact.email)
    ).scalar_one_or_none()
    if lead is not None:
        lead.account_id = lead.account_id or account.id
        lead.title = lead.title or contact.title
        lead.company = lead.company or account.name
        return lead, False

    lead = Lead(
        email=contact.email,
        first_name=contact.first_name,
        last_name=contact.last_name,
        company=account.name or account.domain,
        title=contact.title,
        account_id=account.id,
        enrichment={
            "contact_profile": contact.profile,
            "contact_source": contact.source,
            "email_verification": resolved.verification.status,
        },
    )
    session.add(lead)
    session.flush()
    record_event(
        session, "lead", lead.id, "lead.resolved",
        {
            "email": contact.email,
            "title": contact.title,
            "account": account.domain,
            "verification": resolved.verification.status,
        },
    )
    return lead, True
