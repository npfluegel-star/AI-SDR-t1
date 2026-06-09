"""Scoring: fit (firmographic/title) x signal strength x freshness decay.

A funding signal 90 days old is worthless — freshness is exponential decay on
the signal's *event* time with a per-type half-life, and anything past
MAX_HALF_LIVES half-lives contributes zero so stale signals can never enroll
anyone.
"""

from datetime import datetime
from typing import Any

from dispatch.models import Account, Icp, Signal

# Half-life in days per signal type: how fast "in-market" evaporates.
HALF_LIFE_DAYS: dict[str, float] = {
    "funding": 30.0,
    "job_change": 45.0,
    "hiring": 21.0,
    "tech_adopt": 60.0,
    "news": 14.0,
    "intent_licensed": 7.0,
    "web_visit": 3.0,
}
DEFAULT_HALF_LIFE_DAYS = 30.0
MAX_HALF_LIVES = 3.0  # past this, the signal is dead regardless of strength

DEFAULT_ENROLL_THRESHOLD = 0.35


def freshness_decay(signal_type: str, event_at: datetime, now: datetime) -> float:
    """0.5 ** (age / half_life), floored to 0 past MAX_HALF_LIVES half-lives."""
    half_life = HALF_LIFE_DAYS.get(signal_type, DEFAULT_HALF_LIFE_DAYS)
    age_days = max((now - event_at).total_seconds() / 86400.0, 0.0)
    if age_days >= half_life * MAX_HALF_LIVES:
        return 0.0
    return 0.5 ** (age_days / half_life)


def fit_score(account: Account, filters: dict[str, Any]) -> float:
    """Fraction of the ICP's firmographic criteria the account satisfies.

    Criteria with no data on the account count as misses (fail closed); an ICP
    with no firmographic criteria fits everything at 1.0.
    """
    checks: list[bool] = []
    industries = [i.lower() for i in filters.get("industries", [])]
    if industries:
        checks.append((account.industry or "").lower() in industries)
    bands = filters.get("employee_bands", [])
    if bands:
        checks.append(account.employee_band in bands)
    countries = [c.upper() for c in filters.get("countries", [])]
    if countries:
        checks.append((account.hq_country or "").upper() in countries)
    if not checks:
        return 1.0
    return sum(checks) / len(checks)


def signal_weight(icp: Icp, signal_type: str) -> float:
    return float(icp.signal_weights.get(signal_type, 1.0))


def composite_score(
    account: Account, icp: Icp, signal: Signal, now: datetime
) -> dict[str, float]:
    """fit x (strength x icp weight, capped at 1) x freshness."""
    fit = fit_score(account, icp.filters)
    strength = min(signal.strength * signal_weight(icp, signal.signal_type), 1.0)
    freshness = freshness_decay(signal.signal_type, signal.event_at, now)
    return {
        "fit": round(fit, 4),
        "signal": round(strength, 4),
        "freshness": round(freshness, 4),
        "composite": round(fit * strength * freshness, 4),
    }
