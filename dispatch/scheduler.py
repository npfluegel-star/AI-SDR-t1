"""Scheduling math: retry backoff. Checkpoint 2 adds lead-local send windows."""

from datetime import timedelta

from dispatch.queue import BACKOFF_BASE_MINUTES


def backoff_delay(attempts: int) -> timedelta:
    """Delay before the next retry after `attempts` failed attempts."""
    return timedelta(minutes=BACKOFF_BASE_MINUTES**attempts)
