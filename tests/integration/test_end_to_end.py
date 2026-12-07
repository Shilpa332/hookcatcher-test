"""End-to-end lifecycle tests across HTTP ingest, the worker and replay.

Every test here uses the real application routes, the real HMAC-SHA256
verification, the real worker iteration and the real repositories. Only time
and jitter are controlled, so the tests never sleep and never depend on
wall-clock ordering. Each scenario exercises a user-visible lifecycle:

* a valid delivery is stored and processed to ``DONE``;
* a transient handler failure is scheduled and retried to success;
* a permanent failure ends ``DEAD``, is replayed over HTTP and finishes in the
  new cycle;
* an expired processing lease is recovered before the next claim.
"""

from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.models import (
    Attempt,
    AttemptOutcome,
    DedupeBasis,
    Event,
    EventStatus,
    utcnow,
)
from app.services.handlers import (
    HandlerContext,
    HandlerRegistry,
    build_default_registry,
)
from app.services.processing import PermanentProcessingError
from app.services.retry import Uniform
from app.worker.loop import run_once

PAYLOAD = b'{"action":"ping"}'
PAYLOAD_SHA256 = hashlib.sha256(PAYLOAD).hexdigest()
NOW = datetime(2026, 1, 1, 12, 0, 0)


class FakeClock:
    """A manually advanced clock; tests never consult real time."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance_to(self, now: datetime) -> None:
        self.now = now


def choose_high(low: float, high: float) -> float:
    """Deterministic jitter: the upper bound, so delays are exact."""
    return high


def sign(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def admin_headers(settings: Settings) -> dict[str, str]:
    """Build the admin Authorization header from the configured test token."""
    token = settings.admin_token.get_secret_value()
    return {"Authorization": f"Bearer {token}"}


def post_delivery(
    client: TestClient,
    settings: Settings,
    *,
    delivery_id: str = "delivery-e2e",
    event_type: str = "ping",
    body: bytes = PAYLOAD,
):
    """Send one correctly signed GitHub delivery through the real route."""
    secret = settings.provider_secrets["github"].get_secret_value()
    return client.post(
        "/webhooks/github",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": event_type,
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": sign(body, secret),
        },
    )


def process(
    session_factory: sessionmaker[Session],
    registry: HandlerRegistry,
    settings: Settings,
    clock: FakeClock,
    *,
    uniform: Uniform = choose_high,
) -> bool:
    """Run exactly one worker iteration with a pinned clock and jitter."""
    return run_once(
        session_factory,
        registry,
        settings=settings,
        clock=clock,
        worker_id="worker-e2e",
        uniform=uniform,
    )


def attempts_for(session: Session, event_id: int) -> list[Attempt]:
    return list(
        session.scalars(
            select(Attempt)
            .where(Attempt.event_id == event_id)
            .order_by(Attempt.cycle, Attempt.attempt_number)
        )
    )


def transitions(attempts: list[Attempt]) -> list[tuple[int, int, AttemptOutcome]]:
    """The history in the form a reviewer reads: cycle, attempt, outcome."""
    return [(attempt.cycle, attempt.attempt_number, attempt.outcome) for attempt in attempts]


def store_stale_event(
    session: Session,
    *,
    attempt_count: int,
    claimed_at: datetime = NOW - timedelta(seconds=120),
) -> tuple[int, int]:
    """Store a ``PROCESSING`` event with an expired lease and its attempt.

    This models a worker that crashed mid-handler: the event is claimed and the
    attempt is still ``RUNNING``, but the lease is older than the timeout.
    """
    event = Event(
        provider="github",
        dedupe_key="id:stale-delivery",
        dedupe_basis=DedupeBasis.DELIVERY_ID,
        delivery_id="stale-delivery",
        event_type="ping",
        payload=PAYLOAD,
        payload_sha256=PAYLOAD_SHA256,
        headers={},
        signature_valid=True,
        status=EventStatus.PROCESSING,
        cycle=1,
        attempt_count=attempt_count,
        next_attempt_at=claimed_at,
        claimed_at=claimed_at,
        worker_id="worker-crashed",
    )
    session.add(event)
    session.commit()

    attempt = Attempt(
        event_id=event.id,
        cycle=1,
        attempt_number=attempt_count,
        outcome=AttemptOutcome.RUNNING,
        started_at=claimed_at,
        worker_id="worker-crashed",
    )
    session.add(attempt)
    session.commit()
    return event.id, attempt.id


def test_successful_delivery_is_stored_and_processed(
    client: TestClient,
    session: Session,
    session_factory: sessionmaker[Session],
    settings: Settings,
):
    """Scenario A: ingest stores the exact bytes, the worker completes them."""
    response = post_delivery(client, settings)

    assert response.status_code == 202
    event_id = response.json()["event_id"]
    stored = session.get(Event, event_id)
    assert stored is not None
    assert stored.status is EventStatus.RECEIVED
    assert stored.provider == "github"
    assert stored.payload == PAYLOAD
    assert stored.payload_sha256 == PAYLOAD_SHA256
    assert stored.signature_valid is True

    clock = FakeClock(utcnow())
    assert process(session_factory, build_default_registry(), settings, clock) is True

    with session_factory() as fresh:
        done = fresh.get(Event, event_id)
        assert done is not None
        assert done.status is EventStatus.DONE
        assert done.completed_at == clock.now
        assert done.claimed_at is None
        assert done.worker_id is None
        assert done.last_error is None
        assert done.attempt_count == 1
        assert transitions(attempts_for(fresh, event_id)) == [
            (1, 1, AttemptOutcome.SUCCESS)
        ]

    # The read API observes the same committed state.
    detail = client.get(f"/events/{event_id}", headers=admin_headers(settings))
    assert detail.status_code == 200
    assert detail.json()["status"] == "done"
    assert detail.json()["attempts"][0]["outcome"] == "success"


def test_transient_failure_is_retried_to_success(
    client: TestClient,
    session_factory: sessionmaker[Session],
    settings: Settings,
):
    """Scenario B: a failing handler is scheduled, then succeeds when due."""
    event_id = post_delivery(client, settings).json()["event_id"]
    calls = {"count": 0}

    def flaky(context: HandlerContext) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("transient failure")

    registry = HandlerRegistry()
    registry.register("github", "ping", flaky)
    clock = FakeClock(utcnow())

    assert process(session_factory, registry, settings, clock) is True

    with session_factory() as fresh:
        failed = fresh.get(Event, event_id)
        assert failed is not None
        assert failed.status is EventStatus.FAILED
        assert failed.completed_at is None
        assert failed.attempt_count == 1
        assert failed.last_error == "transient failure"
        # Attempt 1 uses the base delay; upper-bound jitter makes it exactly 2s.
        retry_at = clock.now + timedelta(seconds=2)
        assert failed.next_attempt_at == retry_at

    clock.advance_to(retry_at)
    assert process(session_factory, registry, settings, clock) is True

    with session_factory() as fresh:
        done = fresh.get(Event, event_id)
        assert done is not None
        assert done.status is EventStatus.DONE
        assert done.completed_at == retry_at
        assert done.attempt_count == 2
        assert done.last_error is None
        assert transitions(attempts_for(fresh, event_id)) == [
            (1, 1, AttemptOutcome.FAILED),
            (1, 2, AttemptOutcome.SUCCESS),
        ]


def test_permanent_failure_is_dead_and_replay_succeeds(
    client: TestClient,
    session_factory: sessionmaker[Session],
    settings: Settings,
):
    """Scenario C: a permanent failure is DEAD, replayable, then processed."""
    event_id = post_delivery(client, settings).json()["event_id"]

    def rejects(context: HandlerContext) -> None:
        raise PermanentProcessingError("unsupported payload")

    failing = HandlerRegistry()
    failing.register("github", "ping", rejects)
    clock = FakeClock(utcnow())

    assert process(session_factory, failing, settings, clock) is True

    with session_factory() as fresh:
        dead = fresh.get(Event, event_id)
        assert dead is not None
        assert dead.status is EventStatus.DEAD
        assert dead.completed_at == clock.now
        assert dead.next_attempt_at is None
        assert dead.attempt_count == 1
        assert dead.last_error == "unsupported payload"
        assert transitions(attempts_for(fresh, event_id)) == [
            (1, 1, AttemptOutcome.FAILED)
        ]

    replay = client.post(
        f"/events/{event_id}/replay",
        headers=admin_headers(settings),
    )
    assert replay.status_code == 202
    assert replay.json() == {"event_id": event_id, "status": "received", "cycle": 2}

    with session_factory() as fresh:
        replayed = fresh.get(Event, event_id)
        assert replayed is not None
        assert replayed.status is EventStatus.RECEIVED
        assert replayed.cycle == 2
        assert replayed.attempt_count == 0
        assert replayed.next_attempt_at is not None
        retry_at = replayed.next_attempt_at
        # Replay starts a new cycle without touching the old history.
        assert transitions(attempts_for(fresh, event_id)) == [
            (1, 1, AttemptOutcome.FAILED)
        ]

    clock.advance_to(retry_at)
    assert process(session_factory, build_default_registry(), settings, clock) is True

    with session_factory() as fresh:
        done = fresh.get(Event, event_id)
        assert done is not None
        assert done.status is EventStatus.DONE
        assert done.cycle == 2
        assert done.attempt_count == 1
        assert done.completed_at == clock.now
        assert transitions(attempts_for(fresh, event_id)) == [
            (1, 1, AttemptOutcome.FAILED),
            (2, 1, AttemptOutcome.SUCCESS),
        ]


def test_stale_lease_is_abandoned_and_retried(
    session: Session,
    session_factory: sessionmaker[Session],
    settings: Settings,
):
    """Scenario D: an expired lease is recovered, then claimed when due."""
    event_id, attempt_id = store_stale_event(session, attempt_count=1)
    clock = FakeClock(NOW)

    # Recovery works, but the retry is scheduled later, so nothing is claimed
    # in the same iteration.
    assert process(session_factory, build_default_registry(), settings, clock) is False

    with session_factory() as fresh:
        recovered = fresh.get(Event, event_id)
        assert recovered is not None
        assert recovered.status is EventStatus.FAILED
        assert recovered.claimed_at is None
        assert recovered.worker_id is None
        assert recovered.attempt_count == 1
        assert recovered.last_error == "processing lease expired before finalisation"
        retry_at = NOW + timedelta(seconds=2)
        assert recovered.next_attempt_at == retry_at

        abandoned = fresh.get(Attempt, attempt_id)
        assert abandoned is not None
        assert abandoned.outcome is AttemptOutcome.ABANDONED
        assert abandoned.error_type == "LeaseExpired"
        assert abandoned.finished_at == NOW

    clock.advance_to(retry_at)
    assert process(session_factory, build_default_registry(), settings, clock) is True

    with session_factory() as fresh:
        done = fresh.get(Event, event_id)
        assert done is not None
        assert done.status is EventStatus.DONE
        assert done.attempt_count == 2
        assert done.completed_at == retry_at
        assert transitions(attempts_for(fresh, event_id)) == [
            (1, 1, AttemptOutcome.ABANDONED),
            (1, 2, AttemptOutcome.SUCCESS),
        ]


def test_stale_lease_at_the_attempt_budget_becomes_dead(
    session: Session,
    session_factory: sessionmaker[Session],
    settings: Settings,
):
    """Scenario D: a lease that used the whole budget is terminal ``DEAD``."""
    event_id, attempt_id = store_stale_event(
        session,
        attempt_count=settings.max_attempts,
    )
    clock = FakeClock(NOW)

    assert process(session_factory, build_default_registry(), settings, clock) is False

    with session_factory() as fresh:
        dead = fresh.get(Event, event_id)
        assert dead is not None
        assert dead.status is EventStatus.DEAD
        assert dead.completed_at == NOW
        assert dead.next_attempt_at is None
        assert dead.attempt_count == settings.max_attempts

        abandoned = fresh.get(Attempt, attempt_id)
        assert abandoned is not None
        assert abandoned.outcome is AttemptOutcome.ABANDONED

    # DEAD is terminal: a later poll must not claim the event again.
    clock.advance_to(NOW + timedelta(minutes=5))
    assert process(session_factory, build_default_registry(), settings, clock) is False
