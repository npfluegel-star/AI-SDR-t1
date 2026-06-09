"""Entity resolution: title matching, negative veto, reconciliation, verify gate."""

from dispatch.providers.contacts import ContactRecord, FixtureContactProvider, WaterfallContactProvider
from dispatch.providers.verification import MockVerifier
from dispatch.resolution import (
    filter_by_titles,
    normalize_title,
    reconcile,
    resolve_account_contacts,
    title_matches,
)


def test_normalize_title_canonicalizes():
    assert normalize_title("Senior Vice President of Sales") == "vp sales"
    assert normalize_title("VP, Sales & Marketing") == "vp sales and marketing"
    assert normalize_title("Chief Revenue Officer") == "cro"
    assert normalize_title(None) == ""


def test_title_matches_targets():
    assert title_matches("Senior VP of Sales", ["VP Sales"])
    assert title_matches("Vice President of Sales, EMEA", ["VP Sales"])
    assert title_matches("Head of Revenue Operations", ["Head Revenue"])
    assert not title_matches("VP of Engineering", ["VP Sales"])
    assert not title_matches(None, ["VP Sales"])


def test_negative_titles_veto_before_target_match():
    contacts = [
        ContactRecord(email="a@x.com", first_name="A", last_name="A", title="Sales Intern", source="t"),
        ContactRecord(email="b@x.com", first_name="B", last_name="B", title="VP Sales", source="t"),
    ]
    kept = filter_by_titles(contacts, target_titles=["Sales"], negative_titles=["Intern"])
    assert [c.email for c in kept] == ["b@x.com"]


def test_reconcile_merges_same_email_across_providers():
    contacts = [
        ContactRecord(email="dana@acme.io", first_name="Dana", last_name=None, title=None, source="a"),
        ContactRecord(email="DANA@ACME.IO", first_name=None, last_name="Velez", title="VP Sales", source="b"),
    ]
    merged = reconcile(contacts)
    assert len(merged) == 1
    assert merged[0].last_name == "Velez"
    assert merged[0].title == "VP Sales"


def test_reconcile_fills_missing_email_via_name_match():
    contacts = [
        ContactRecord(email=None, first_name="Riley", last_name="Otto", title="Head of RevOps", source="a"),
        ContactRecord(email="riley@acme.io", first_name="Riley", last_name="Otto", title=None, source="b"),
    ]
    merged = reconcile(contacts)
    assert len(merged) == 1
    assert merged[0].email == "riley@acme.io"
    assert merged[0].title == "Head of RevOps"


def test_verification_gate_fails_closed():
    provider = FixtureContactProvider(
        "t",
        contacts={
            "acme.io": [
                ContactRecord(email="valid@acme.io", first_name="V", last_name="V", title="VP Sales", source="t"),
                ContactRecord(email="risky@acme.io", first_name="R", last_name="R", title="VP Sales", source="t"),
                ContactRecord(email="unknown@acme.io", first_name="U", last_name="U", title="VP Sales", source="t"),
                ContactRecord(email=None, first_name="N", last_name="N", title="VP Sales", source="t"),
            ]
        },
    )
    verifier = MockVerifier({"valid@acme.io": "valid", "risky@acme.io": "risky"})
    verified, rejected = resolve_account_contacts(
        "acme.io", ["VP Sales"], [], provider, verifier
    )
    assert [r.contact.email for r in verified] == ["valid@acme.io"]
    assert len(rejected) == 3  # risky, unknown, and emailless all fail closed


def test_waterfall_falls_through_to_next_provider():
    empty = FixtureContactProvider("a", contacts={})
    full = FixtureContactProvider(
        "b",
        contacts={"acme.io": [ContactRecord(email="x@acme.io", first_name="X", last_name="X", title="CEO", source="b")]},
    )
    waterfall = WaterfallContactProvider([empty, full])
    assert [c.email for c in waterfall.find_contacts("acme.io")] == ["x@acme.io"]
