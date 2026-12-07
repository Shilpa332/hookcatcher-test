"""Recovery service: cutoff, jittered retry scheduling and attempt budgeting."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.models import Attempt, AttemptOutcome, DedupeBasis, Event, EventStatus
from app.services.recovery import recover_expired_events
from app.services.retry import Uniform

NOW = datetime(2026, 1, 1, 12, 0, 0)
LEASE_SECONDS = 60
CUTOFF = NOW - timedelta(seconds=LEASE_SECONDS)
STALE_CLAIMED_AT = CUTOFF - timedelta(seconds=1)
PAYLOAD = b'{"action":"ping"}'
PAYLOAD_SHA256 = hashlib.sha256(PAYLOAD).hexdigest()
TEST_ADMIN_TOKEN = "test-admin-token-0123456789abcdef"


def recovery_settings(**overrides: object) -> Settings:
    """Settings with deterministic backoff, independent of the environment."""
    values: dict[str, object] = {
        "_env_file": None,
        "admin_token": TEST_ADMIN_TOKEN,
        "worker_enabled": False,
        "lease_timeout_seconds": LEASE_SECONDS,
        "max_attempts": 5,
        "backoff_base_seconds": 2.0,
        "backoff_factor": 2.0,
        "backoff_cap_seconds": 120.0,
    }
    values.update(overrides)
    return Settings(**values)


def choose_high(low: float, high: float) -> float:
    """Deterministic jitter: always the upper bound, so delays are exact."""
    return high


def make_event(**overrides: object) -> Event:
    """Build a stale ``PROCESSING`` event; a test overrides what it cares about."""
    values: dict[str, object] = {
        "provider": "github",
        "dedupe_key": "id:delivery-1",
        "dedupe_basis": DedupeBasis.DELIVERY_ID,
        "delivery_id": "delivery-1",
        "event_type": "ping",
        "payload": PAYLOAD,
        "payload_sha256": PAYLOAD_SHA256,
        "headers": {},
        "content_type": "application/json",
        "source_ip": "203.0.113.7",
        "signature_valid": True,
        "received_at": NOW,
        "status": EventStatus.PROCESSING,
        "cycle": 1,
        "attempt_count": 1,
        "next_attempt_at": NOW - timedelta(seconds=120),
        "claimed_at": STALE_CLAIMED_AT,
        "worker_id": "worker-1",
        "last_error": None,
        "completed_at": None,
    }
    values.update(overrides)
    return Event(**values)


def store_stale_event(
    session: Session,
    *,
    attempt_count: int = 1,
    **overrides: object,
) -> Event:
    """Persist a stale event together with the ``RUNNING`` attempt it owns."""
    values: dict[str, object] = {"attempt_count": attempt_count}
    values.update(overrides)
    event = make_event(**values)
    session.add(event)
    session.commit()
    session.add(
        Attempt(
            event_id=event.id,
            cycle=event.cycle,
            attempt_number=attempt_count,
            outcome=AttemptOutcome.RUNNING,
            started_at=NOW - timedelta(seconds=90),
            worker_id="worker-1",
        )
    )
    session.commit()
    return event


def recover(
    session: Session,
    *,
    settings: Settings | None = None,
    uniform: Uniform = choose_high,
) -> int:
    """Call the service with pinned jitter unless a test says otherwise."""
    return recover_expired_events(
        session,
        now=NOW,
        settings=settings or recovery_settings(),
        uniform=uniform,
    )


def test_cutoff_is_derived_from_now_and_the_lease_timeout(
    session: Session,
    session_factory: sessionmaker[Session],
):
    at_cutoff = store_stale_event(session, claimed_at=CUTOFF)
    still_leased = store_stale_event(
        session,
        claimed_at=CUTOFF + timedelta(seconds=1),
        dedupe_key="id:delivery-2",
        delivery_id="delivery-2",
    )

    assert recover(session) == 1

    with session_factory() as fresh:
        recovered = fresh.get(Event, at_cutoff.id)
        assert recovered is not None
        assert recovered.status is EventStatus.FAILED

        untouched = fresh.get(Event, still_leased.id)
        assert untouched is not None
        assert untouched.status is EventStatus.PROCESSING
        assert untouched.claimed_at == CUTOFF + timedelta(seconds=1)


def test_retry_time_uses_the_jittered_retry_algorithm(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_stale_event(session, attempt_count=2)

    assert recover(session) == 1

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.FAILED
        # Attempt 2: 2s * 2 ** 1 = 4s, pinned to the upper bound by the fake RNG.
        assert stored.next_attempt_at == NOW + timedelta(seconds=4)

        attempt = fresh.scalars(
            select(Attempt).where(Attempt.event_id == event.id)
        ).one()
        assert attempt.outcome is AttemptOutcome.ABANDONED
        assert attempt.finished_at == NOW


def test_each_recovered_event_gets_its_own_retry_time(
    session: Session,
    session_factory: sessionmaker[Session],
):
    first = store_stale_event(session, attempt_count=1)
    second = store_stale_event(
        session,
        attempt_count=2,
        dedupe_key="id:delivery-2",
        delivery_id="delivery-2",
    )

    assert recover(session) == 2

    with session_factory() as fresh:
        first_stored = fresh.get(Event, first.id)
        second_stored = fresh.get(Event, second.id)
        assert first_stored is not None
        assert second_stored is not None
        assert first_stored.next_attempt_at == NOW + timedelta(seconds=2)
        assert second_stored.next_attempt_at == NOW + timedelta(seconds=4)


def test_recovered_event_at_max_attempts_becomes_dead(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_stale_event(session, attempt_count=5)

    assert recover(session, settings=recovery_settings(max_attempts=5)) == 1

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.DEAD
        assert stored.completed_at == NOW
        assert stored.next_attempt_at is None
        assert stored.attempt_count == 5


def test_injected_uniform_controls_the_retry_delay(
    session: Session,
    session_factory: sessionmaker[Session],
):
    calls: list[tuple[float, float]] = []

    def choose_zero(low: float, high: float) -> float:
        calls.append((low, high))
        return 0.0

    event = store_stale_event(session, attempt_count=2)

    assert recover(session, uniform=choose_zero) == 1

    # Full jitter asks for a point in [0, capped delay] for the failed attempt.
    assert calls == [(0.0, 4.0)]
    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.next_attempt_at == NOW
