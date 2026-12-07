"""Stale-lease recovery service: turn expired processing leases into retries.

The repository knows *how* one expired lease is recovered; this module decides
*when* an event counts as expired and *when* it may run again. Both answers come
from configuration: ``lease_timeout_seconds`` sets the cutoff, and
:func:`app.services.retry.calculate_retry_delay` schedules the next attempt with
the same jittered backoff used for a handler failure.

Keeping the cutoff and the retry maths here leaves the repository a pure
persistence layer: it reads no settings and imports no retry code. The
per-event retry callback is supplied to the repository so each recovered event
gets its own jittered time instead of one shared delay.

Recovery assumes the documented single-process, single-worker deployment. The
worker thread calls this before claiming, so it can never run while a handler
is executing in this process.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.config import Settings
from app.repositories.claims import recover_stale_events
from app.services.retry import Uniform, calculate_retry_delay


def recover_expired_events(
    session: Session,
    *,
    now: datetime,
    settings: Settings,
    uniform: Uniform = random.uniform,
) -> int:
    """Recover every ``PROCESSING`` event whose lease expired before ``now``.

    An event is stale when its ``claimed_at`` is at or before
    ``now - lease_timeout_seconds``. Each stale event's ``RUNNING`` attempt
    becomes ``ABANDONED``; the event becomes ``FAILED`` with a jittered retry
    time, or ``DEAD`` when it has used ``max_attempts`` claims. Recovery never
    increments ``attempt_count``, because the original claim already consumed
    that attempt.

    Args:
        session: an open session; the repository commits per recovered event.
        now: naive UTC recovery time, shared with the worker's claim.
        settings: supplies the lease timeout, attempt budget and backoff.
        uniform: jitter source. The worker passes its injected RNG so tests
            stay deterministic.

    Returns:
        The number of events recovered.
    """
    cutoff = now - timedelta(seconds=settings.lease_timeout_seconds)

    def retry_time_for(attempt_number: int) -> datetime:
        """Schedule the next attempt exactly as a handler failure would."""
        delay = calculate_retry_delay(attempt_number, settings, uniform=uniform)
        return now + timedelta(seconds=delay)

    return recover_stale_events(
        session,
        cutoff=cutoff,
        recovery_at=now,
        max_attempts=settings.max_attempts,
        retry_time_for=retry_time_for,
    )
