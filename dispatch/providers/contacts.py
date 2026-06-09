"""Contact-data providers (RENTED capability — Apollo / Hunter / PDL).

One `ContactProvider` interface; real implementations are thin API wrappers
added later. `WaterfallContactProvider` runs A->B->C so a miss in one provider
falls through to the next. `FixtureContactProvider` is the deterministic mock
used until a checkpoint specifically needs live data — no spend by default.
"""

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class AccountRecord:
    domain: str
    name: str | None = None
    industry: str | None = None
    employee_band: str | None = None
    hq_country: str | None = None
    firmographics: dict[str, Any] = field(default_factory=dict)


@dataclass
class ContactRecord:
    email: str | None
    first_name: str | None
    last_name: str | None
    title: str | None
    source: str
    profile: dict[str, Any] = field(default_factory=dict)


class ContactProvider(Protocol):
    name: str

    def discover_accounts(self, filters: dict[str, Any]) -> list[AccountRecord]:
        """Firmographic search: ICP filters -> candidate accounts."""
        ...

    def find_contacts(self, domain: str) -> list[ContactRecord]:
        """People at an account. Title filtering happens in resolution, not here."""
        ...

    def enrich_account(self, domain: str) -> AccountRecord | None:
        """Firmographics for one known domain (signals create bare accounts)."""
        ...


class WaterfallContactProvider:
    """A -> B -> C: query providers in order, accumulate until one yields results
    per capability. Discovery unions all providers; contact lookup stops at the
    first provider that returns people (cheapest-first ordering is the caller's
    job)."""

    name = "waterfall"

    def __init__(self, providers: list[ContactProvider]):
        self.providers = providers

    def discover_accounts(self, filters: dict[str, Any]) -> list[AccountRecord]:
        seen: dict[str, AccountRecord] = {}
        for provider in self.providers:
            for record in provider.discover_accounts(filters):
                seen.setdefault(record.domain.lower(), record)
        return list(seen.values())

    def find_contacts(self, domain: str) -> list[ContactRecord]:
        for provider in self.providers:
            contacts = provider.find_contacts(domain)
            if contacts:
                return contacts
        return []

    def enrich_account(self, domain: str) -> AccountRecord | None:
        for provider in self.providers:
            record = provider.enrich_account(domain)
            if record is not None:
                return record
        return None


class FixtureContactProvider:
    """Deterministic mock keyed by domain. Stands in for every paid provider."""

    def __init__(self, name: str = "fixture", accounts: list[AccountRecord] | None = None,
                 contacts: dict[str, list[ContactRecord]] | None = None):
        self.name = name
        self._accounts = accounts or []
        self._contacts = contacts or {}

    def discover_accounts(self, filters: dict[str, Any]) -> list[AccountRecord]:
        industries = {i.lower() for i in filters.get("industries", [])}
        bands = set(filters.get("employee_bands", []))
        results = []
        for account in self._accounts:
            if industries and (account.industry or "").lower() not in industries:
                continue
            if bands and account.employee_band not in bands:
                continue
            results.append(account)
        return results

    def find_contacts(self, domain: str) -> list[ContactRecord]:
        return list(self._contacts.get(domain.lower(), []))

    def enrich_account(self, domain: str) -> AccountRecord | None:
        for account in self._accounts:
            if account.domain.lower() == domain.lower():
                return account
        return None


# Default fixture data so the 2A dry run works out of the box.
DEFAULT_FIXTURE_ACCOUNTS = [
    AccountRecord(
        domain="acme.io", name="Acme Robotics", industry="Robotics",
        employee_band="51-200", hq_country="US",
        firmographics={"founded": 2019, "tech": ["python", "aws"]},
    ),
    AccountRecord(
        domain="globex.com", name="Globex", industry="Logistics",
        employee_band="201-500", hq_country="US",
    ),
]

DEFAULT_FIXTURE_CONTACTS = {
    "acme.io": [
        ContactRecord(
            email="dana.vp@acme.io", first_name="Dana", last_name="Velez",
            title="VP of Sales", source="fixture-a",
            profile={"linkedin": "in/danavelez", "tenure_months": 14},
        ),
        ContactRecord(
            email="sam.intern@acme.io", first_name="Sam", last_name="Ng",
            title="Sales Intern", source="fixture-a",
        ),
        ContactRecord(
            email=None, first_name="Riley", last_name="Otto",
            title="Head of Revenue Operations", source="fixture-a",
        ),
    ],
    "globex.com": [
        ContactRecord(
            email="vp.growth@globex.com", first_name="Lee", last_name="Park",
            title="VP Growth", source="fixture-a",
        ),
    ],
}


def default_provider() -> ContactProvider:
    """The provider stack. Swap fixture entries for real providers per checkpoint
    2D — call sites only know about this function."""
    return WaterfallContactProvider([
        FixtureContactProvider(
            "fixture-a", DEFAULT_FIXTURE_ACCOUNTS, DEFAULT_FIXTURE_CONTACTS
        ),
    ])
