"""Scheduling math: retry backoff and lead-local send windows."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from dispatch.scheduler import backoff_delay, next_send_time

LA = ZoneInfo("America/Los_Angeles")
UTC = ZoneInfo("UTC")


def test_backoff_schedule():
    assert backoff_delay(1) == timedelta(minutes=2)
    assert backoff_delay(2) == timedelta(minutes=4)
    assert backoff_delay(3) == timedelta(minutes=8)
    assert backoff_delay(4) == timedelta(minutes=16)
    assert backoff_delay(5) == timedelta(minutes=32)


def test_inside_window_unchanged():
    # Wednesday 2026-06-10 11:30 LA
    t = datetime(2026, 6, 10, 11, 30, tzinfo=LA)
    assert next_send_time(t, "America/Los_Angeles") == t


def test_before_window_moves_to_9am():
    t = datetime(2026, 6, 10, 6, 15, tzinfo=LA)
    result = next_send_time(t, "America/Los_Angeles")
    assert result == datetime(2026, 6, 10, 9, 0, tzinfo=LA)


def test_after_window_moves_to_next_morning():
    t = datetime(2026, 6, 10, 18, 0, tzinfo=LA)
    result = next_send_time(t, "America/Los_Angeles")
    assert result == datetime(2026, 6, 11, 9, 0, tzinfo=LA)


def test_friday_evening_moves_to_monday():
    # Friday 2026-06-12 17:30 LA -> Monday 06-15 9:00
    t = datetime(2026, 6, 12, 17, 30, tzinfo=LA)
    result = next_send_time(t, "America/Los_Angeles")
    assert result == datetime(2026, 6, 15, 9, 0, tzinfo=LA)


def test_weekend_moves_to_monday():
    t = datetime(2026, 6, 13, 12, 0, tzinfo=LA)  # Saturday noon
    result = next_send_time(t, "America/Los_Angeles")
    assert result == datetime(2026, 6, 15, 9, 0, tzinfo=LA)
    sunday = datetime(2026, 6, 14, 12, 0, tzinfo=LA)
    assert next_send_time(sunday, "America/Los_Angeles") == result


def test_window_is_lead_local_not_utc():
    # 15:00 UTC on a Wednesday is 08:00 in LA -> clamps to 9am LA, not unchanged.
    t = datetime(2026, 6, 10, 15, 0, tzinfo=UTC)
    result = next_send_time(t, "America/Los_Angeles")
    assert result == datetime(2026, 6, 10, 9, 0, tzinfo=LA)
    # ...but the same instant is fine for a New York lead (11:00 local).
    assert next_send_time(t, "America/New_York") == t
