"""Scoring math: fit, freshness decay (the stale-signal guard), composite."""

from datetime import datetime, timedelta, timezone

from dispatch.models import Account, Icp, Signal
from dispatch.scoring import composite_score, fit_score, freshness_decay

NOW = datetime(2026, 6, 9, 12, 0, tzinfo=timezone.utc)


def _account(**kwargs) -> Account:
    return Account(domain="acme.io", **kwargs)


def test_freshness_fresh_signal_is_full_strength():
    assert freshness_decay("funding", NOW, NOW) == 1.0


def test_freshness_half_life():
    # funding half-life is 30 days
    value = freshness_decay("funding", NOW - timedelta(days=30), NOW)
    assert abs(value - 0.5) < 1e-9


def test_freshness_stale_signal_is_zero():
    # 90 days = 3 half-lives for funding -> hard zero, can never enroll anyone
    assert freshness_decay("funding", NOW - timedelta(days=90), NOW) == 0.0
    assert freshness_decay("funding", NOW - timedelta(days=365), NOW) == 0.0


def test_freshness_type_specific_half_life():
    ten_days_ago = NOW - timedelta(days=10)
    news = freshness_decay("news", ten_days_ago, NOW)      # half-life 14d
    funding = freshness_decay("funding", ten_days_ago, NOW)  # half-life 30d
    assert news < funding  # news decays faster


def test_fit_score_fraction_of_criteria():
    account = _account(industry="Robotics", employee_band="51-200", hq_country="US")
    filters = {"industries": ["robotics"], "employee_bands": ["51-200"], "countries": ["DE"]}
    assert fit_score(account, filters) == 2 / 3


def test_fit_score_missing_data_fails_closed():
    account = _account()  # no firmographics at all
    assert fit_score(account, {"industries": ["robotics"]}) == 0.0


def test_fit_score_no_criteria_fits_everything():
    assert fit_score(_account(), {}) == 1.0


def test_composite_multiplies_and_respects_weights():
    account = _account(industry="Robotics")
    icp = Icp(name="t", filters={"industries": ["robotics"]}, signal_weights={"funding": 0.5})
    signal = Signal(
        signal_type="funding", source="t", strength=1.0,
        event_at=NOW - timedelta(days=30), dedup_key="k",
    )
    scores = composite_score(account, icp, signal, NOW)
    assert scores["fit"] == 1.0
    assert scores["signal"] == 0.5   # weight applied
    assert abs(scores["freshness"] - 0.5) < 1e-6
    assert abs(scores["composite"] - 0.25) < 1e-4


def test_composite_zero_when_stale():
    account = _account(industry="Robotics")
    icp = Icp(name="t2", filters={"industries": ["robotics"]}, signal_weights={})
    signal = Signal(
        signal_type="funding", source="t", strength=1.0,
        event_at=NOW - timedelta(days=120), dedup_key="k2",
    )
    assert composite_score(account, icp, signal, NOW)["composite"] == 0.0
