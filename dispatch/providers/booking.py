"""Meeting booking (checkpoint 2F) — STUB behind an interface.

The real implementation is a Google Calendar (or Calendly-style) integration:
free/busy lookup -> propose slots -> confirm -> calendar invite. That needs
credentials and OAuth, so this ships as a mock that proposes deterministic
slots and records the proposal; the pipeline trigger (positive reply ->
propose_meeting task) is real.
"""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo


@dataclass
class MeetingProposal:
    slots: list[datetime]
    booking_note: str


class BookingProvider(Protocol):
    name: str

    def propose_slots(self, lead_timezone: str, after: datetime) -> MeetingProposal: ...


class MockBookingProvider:
    """Deterministic: 10am lead-local on the next three weekdays."""

    name = "mock-booking"

    def propose_slots(self, lead_timezone: str, after: datetime) -> MeetingProposal:
        tz = ZoneInfo(lead_timezone)
        local = after.astimezone(tz)
        slots: list[datetime] = []
        day = local.date() + timedelta(days=1)
        while len(slots) < 3:
            if day.weekday() < 5:
                slots.append(datetime.combine(day, time(10, 0), tzinfo=tz))
            day += timedelta(days=1)
        return MeetingProposal(
            slots=slots,
            booking_note="mock proposal — real calendar integration not wired",
        )


def default_booking_provider() -> BookingProvider:
    return MockBookingProvider()
