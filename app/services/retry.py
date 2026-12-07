"""Exponential backoff with full jitter for retry scheduling.

The delay is computed in two steps: grow exponentially from the configured
base, clamp it at ``backoff_cap_seconds``, then choose a random point between
zero and that capped delay. "Full jitter" spreads retries from concurrent
events instead of letting them all fire at the same instant; the expected wait
is half the capped delay.

Only the delay calculation lives here. Deciding *whether* an event may be
retried (the attempt budget) and persisting ``next_attempt_at`` happen in the
worker and claim repository, which call this function with their injected RNG.
"""

from __future__ import annotations

import random
from collections.abc import Callable

from app.config import Settings

Uniform = Callable[[float, float], float]
"""Returns a random float in the given inclusive range; injected in tests."""


def calculate_retry_delay(
    attempt_number: int,
    settings: Settings,
    *,
    uniform: Uniform = random.uniform,
) -> float:
    """Return the jittered delay, in seconds, before the next attempt.

    The exponential term is ``backoff_base_seconds * backoff_factor **
    (attempt_number - 1)``, clamped to ``backoff_cap_seconds``. Full jitter
    then selects uniformly between zero and that capped delay.

    Args:
        attempt_number: 1-based number of the attempt that just failed.
        settings: supplies the backoff base, factor and cap.
        uniform: random source for jitter. Tests inject a deterministic
            function; production uses ``random.uniform``.

    Raises:
        ValueError: if ``attempt_number`` is less than 1.
    """
    if attempt_number < 1:
        raise ValueError("attempt_number must be at least 1")

    try:
        exponential = settings.backoff_base_seconds * settings.backoff_factor ** (
            attempt_number - 1
        )
    except OverflowError:
        # A pathologically large attempt number overflows the float, but the
        # cap would win anyway, so scheduling should not fail.
        exponential = settings.backoff_cap_seconds

    capped = min(exponential, settings.backoff_cap_seconds)
    return uniform(0.0, capped)
