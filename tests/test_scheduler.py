"""Scheduling math: retry backoff (checkpoint 1)."""

from datetime import timedelta

from dispatch.scheduler import backoff_delay


def test_backoff_schedule():
    assert backoff_delay(1) == timedelta(minutes=2)
    assert backoff_delay(2) == timedelta(minutes=4)
    assert backoff_delay(3) == timedelta(minutes=8)
    assert backoff_delay(4) == timedelta(minutes=16)
    assert backoff_delay(5) == timedelta(minutes=32)
