"""Retry delays: exponential growth, capping, full jitter and input validation."""

from __future__ import annotations

import pytest

from app.config import Settings
from app.services.retry import calculate_retry_delay

TEST_ADMIN_TOKEN = "test-admin-token-0123456789abcdef"


def retry_settings(
    *,
    base: float = 2.0,
    factor: float = 2.0,
    cap: float = 120.0,
) -> Settings:
    """Settings with explicit backoff values, independent of the environment."""
    return Settings(
        _env_file=None,
        admin_token=TEST_ADMIN_TOKEN,
        backoff_base_seconds=base,
        backoff_factor=factor,
        backoff_cap_seconds=cap,
    )


def choose_low(low: float, high: float) -> float:
    """Deterministic stand-in for ``random.uniform``: the lower boundary."""
    return low


def choose_high(low: float, high: float) -> float:
    """Deterministic stand-in for ``random.uniform``: the upper boundary."""
    return high


def test_first_attempt_delay_is_the_base_delay():
    settings = retry_settings(base=3.0)

    assert calculate_retry_delay(1, settings, uniform=choose_high) == 3.0


def test_delays_grow_exponentially_with_each_attempt():
    settings = retry_settings(base=2.0, factor=2.0)

    delays = [
        calculate_retry_delay(attempt, settings, uniform=choose_high)
        for attempt in (1, 2, 3, 4)
    ]

    assert delays == [2.0, 4.0, 8.0, 16.0]


def test_delay_is_capped_at_the_configured_maximum():
    settings = retry_settings(base=2.0, factor=2.0, cap=10.0)

    assert calculate_retry_delay(10, settings, uniform=choose_high) == 10.0


def test_full_jitter_spans_zero_to_the_capped_delay():
    settings = retry_settings(base=2.0, factor=2.0, cap=10.0)

    assert calculate_retry_delay(4, settings, uniform=choose_low) == 0.0
    assert calculate_retry_delay(4, settings, uniform=choose_high) == 10.0


def test_jitter_is_asked_for_a_range_that_ends_at_the_capped_delay():
    settings = retry_settings(base=2.0, factor=2.0, cap=10.0)
    seen: list[tuple[float, float]] = []

    def recording(low: float, high: float) -> float:
        seen.append((low, high))
        return (low + high) / 2

    delay = calculate_retry_delay(4, settings, uniform=recording)

    assert seen == [(0.0, 10.0)]
    assert delay == 5.0


@pytest.mark.parametrize("attempt_number", [0, -1, -100])
def test_attempt_numbers_below_one_are_rejected(attempt_number: int):
    with pytest.raises(ValueError, match="attempt_number must be at least 1"):
        calculate_retry_delay(attempt_number, retry_settings())


def test_an_overflowing_exponent_still_returns_the_capped_delay():
    settings = retry_settings(base=2.0, factor=10.0, cap=30.0)

    assert calculate_retry_delay(10_000, settings, uniform=choose_high) == 30.0
