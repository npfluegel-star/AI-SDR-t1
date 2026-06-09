"""Email verification (RENTED capability — NeverBounce / ZeroBounce).

This is the load-bearing gate: an unverified email never becomes an enrollable
lead, because wrong/dead contacts torch deliverability and trip the mailbox
plane's auto-pause. The mock treats anything not in its table as 'unknown',
which the gate rejects — fail closed.
"""

from dataclasses import dataclass
from typing import Protocol

VALID = "valid"
INVALID = "invalid"
RISKY = "risky"
UNKNOWN = "unknown"


@dataclass
class VerificationResult:
    email: str
    status: str  # valid | invalid | risky | unknown
    detail: str | None = None

    @property
    def is_enrollable(self) -> bool:
        return self.status == VALID


class EmailVerifier(Protocol):
    name: str

    def verify(self, email: str) -> VerificationResult: ...


class MockVerifier:
    """Fixture verifier. Unlisted addresses are 'unknown' — rejected by the gate."""

    name = "mock-verifier"

    def __init__(self, table: dict[str, str] | None = None):
        self._table = {k.lower(): v for k, v in (table or {}).items()}

    def verify(self, email: str) -> VerificationResult:
        status = self._table.get(email.lower(), UNKNOWN)
        return VerificationResult(email=email, status=status)


DEFAULT_VERIFICATION_TABLE = {
    "dana.vp@acme.io": VALID,
    "sam.intern@acme.io": VALID,
    "vp.growth@globex.com": RISKY,  # exercises the gate in the dry run
}


def default_verifier() -> EmailVerifier:
    return MockVerifier(DEFAULT_VERIFICATION_TABLE)
