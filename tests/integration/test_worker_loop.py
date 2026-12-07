"""Worker loop: claim in one session, dispatch outside, finalise in another."""

from __future__ import annotations

import hashlib
import threading
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.models import Attempt, AttemptOutcome, DedupeBasis, Event, EventStatus
from app.services.handlers import HandlerContext, HandlerRegistry, build_default_registry
from app.services.processing import PermanentProcessingError
from app.services.retry import Uniform
from app.worker.loop import Worker, run_once

NOW = datetime(2026, 1, 1, 12, 0, 0)
PAYLOAD = b'{"action":"ping"}'
TEST_ADMIN_TOKEN = "test-admin-token-0123456789abcdef"


def retry_settings(**overrides: object) -> Settings:
    """Settings with deterministic backoff, independent of the environment."""
    values: dict[str, object] = {
        "_env_file": None,
        "admin_token": TEST_ADMIN_TOKEN,
        "worker_enabled": False,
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


def choose_zero(low: float, high: float) -> float:
    """Deterministic jitter: zero delay, so a recovered event is due at once."""
    return 0.0


def make_event(payload: bytes = PAYLOAD, **overrides: object) -> Event:
    """Build a due, verified event; a test overrides only what it cares about."""
    values: dict[str, object] = {
        "provider": "github",
        "dedupe_key": "id:delivery-1",
        "dedupe_basis": DedupeBasis.DELIVERY_ID,
        "delivery_id": "delivery-1",
        "event_type": "ping",
        "payload": payload,
        "payload_sha256": hashlib.sha256(payload).hexdigest(),
        "headers": {},
        "signature_valid": True,
        "next_attempt_at": NOW - timedelta(seconds=1),
    }
    values.update(overrides)
    return Event(**values)


def store_event(
    session: Session,
    payload: bytes = PAYLOAD,
    **overrides: object,
) -> Event:
    event = make_event(payload, **overrides)
    session.add(event)
    session.commit()
    return event


def store_stale_event(session: Session, **overrides: object) -> Event:
    """Store a ``PROCESSING`` event whose lease expired more than 60s ago."""
    values: dict[str, object] = {
        "status": EventStatus.PROCESSING,
        "claimed_at": NOW - timedelta(seconds=61),
        "worker_id": "worker-crashed",
        "attempt_count": 1,
        "next_attempt_at": NOW - timedelta(seconds=120),
    }
    values.update(overrides)
    return store_event(session, **values)


def store_running_attempt(
    session: Session,
    event_id: int,
    *,
    attempt_number: int = 1,
    cycle: int = 1,
) -> Attempt:
    attempt = Attempt(
        event_id=event_id,
        cycle=cycle,
        attempt_number=attempt_number,
        outcome=AttemptOutcome.RUNNING,
        started_at=NOW - timedelta(seconds=90),
        worker_id="worker-crashed",
    )
    session.add(attempt)
    session.commit()
    return attempt


def run(
    session_factory: sessionmaker[Session],
    registry: HandlerRegistry | None = None,
    *,
    now: datetime = NOW,
    settings: Settings | None = None,
    uniform: Uniform = choose_high,
) -> bool:
    return run_once(
        session_factory,
        registry or build_default_registry(),
        settings=settings or retry_settings(),
        clock=lambda: now,
        worker_id="worker-test",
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


def test_run_once_marks_event_done_and_attempt_success(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_event(session)

    assert run(session_factory) is True

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.DONE
        assert stored.attempt_count == 1
        assert stored.completed_at == NOW
        assert stored.claimed_at is None
        assert stored.worker_id is None
        assert stored.last_error is None

        attempts = attempts_for(fresh, event.id)
        assert len(attempts) == 1
        attempt = attempts[0]
        assert attempt.outcome is AttemptOutcome.SUCCESS
        assert attempt.attempt_number == 1
        assert attempt.cycle == 1
        assert attempt.started_at == NOW
        assert attempt.finished_at == NOW
        assert attempt.worker_id == "worker-test"
        assert attempt.error_type is None
        assert attempt.error_message is None


def test_run_once_completes_an_unknown_event_type(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_event(
        session,
        b'{"ref":"main"}',
        event_type="push",
        dedupe_key="id:push-1",
        delivery_id="push-1",
    )

    assert run(session_factory) is True

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.DONE
        assert stored.completed_at == NOW
        assert stored.last_error is None

        attempt = attempts_for(fresh, event.id)[0]
        assert attempt.outcome is AttemptOutcome.SUCCESS
        assert attempt.error_type is None


def test_run_once_marks_invalid_json_dead(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_event(session, b'{"broken":')

    assert run(session_factory) is True

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.DEAD
        assert stored.completed_at == NOW
        assert stored.claimed_at is None
        assert stored.worker_id is None
        assert stored.last_error == "payload is not valid JSON"
        assert stored.attempt_count == 1
        assert stored.next_attempt_at is None

        attempt = attempts_for(fresh, event.id)[0]
        assert attempt.outcome is AttemptOutcome.FAILED
        assert attempt.finished_at == NOW
        assert attempt.error_type == "PermanentProcessingError"
        assert attempt.error_message == "payload is not valid JSON"


def test_run_once_marks_a_raising_handler_failed_and_schedules_a_retry(
    session: Session,
    session_factory: sessionmaker[Session],
):
    def broken(context: HandlerContext) -> None:
        raise RuntimeError("handler exploded")

    registry = HandlerRegistry()
    registry.register("github", "ping", broken)
    event = store_event(session)

    assert run(session_factory, registry) is True

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.FAILED
        assert stored.completed_at is None
        # Attempt 1, base 2s and factor 2 with jitter pinned high -> 2s.
        assert stored.next_attempt_at == NOW + timedelta(seconds=2)
        assert stored.claimed_at is None
        assert stored.worker_id is None
        assert stored.last_error == "handler exploded"
        assert stored.attempt_count == 1

        attempt = attempts_for(fresh, event.id)[0]
        assert attempt.outcome is AttemptOutcome.FAILED
        assert attempt.error_type == "RuntimeError"
        assert attempt.error_message == "handler exploded"


def test_run_once_does_not_claim_a_retry_before_it_is_due(
    session: Session,
    session_factory: sessionmaker[Session],
):
    def broken(context: HandlerContext) -> None:
        raise RuntimeError("handler exploded")

    registry = HandlerRegistry()
    registry.register("github", "ping", broken)
    event = store_event(session)

    assert run(session_factory, registry) is True
    assert run(session_factory, registry, now=NOW) is False

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.FAILED
        assert stored.attempt_count == 1
        assert len(attempts_for(fresh, event.id)) == 1


def test_run_once_retries_a_due_failed_event_and_marks_it_done(
    session: Session,
    session_factory: sessionmaker[Session],
):
    calls = {"count": 0}

    def flaky(context: HandlerContext) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("transient failure")

    registry = HandlerRegistry()
    registry.register("github", "ping", flaky)
    event = store_event(session)
    retry_at = NOW + timedelta(seconds=2)

    assert run(session_factory, registry) is True
    assert run(session_factory, registry, now=retry_at) is True

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.DONE
        assert stored.completed_at == retry_at
        assert stored.attempt_count == 2
        assert stored.last_error is None

        attempts = attempts_for(fresh, event.id)
        assert [(a.attempt_number, a.outcome) for a in attempts] == [
            (1, AttemptOutcome.FAILED),
            (2, AttemptOutcome.SUCCESS),
        ]
        assert attempts[1].started_at == retry_at


def test_run_once_marks_event_dead_when_the_attempt_budget_is_exhausted(
    session: Session,
    session_factory: sessionmaker[Session],
):
    def broken(context: HandlerContext) -> None:
        raise RuntimeError("always fails")

    registry = HandlerRegistry()
    registry.register("github", "ping", broken)
    settings = retry_settings(max_attempts=2)
    event = store_event(session)
    retry_at = NOW + timedelta(seconds=2)

    assert run(session_factory, registry, settings=settings) is True
    assert run(session_factory, registry, now=retry_at, settings=settings) is True
    # DEAD is terminal: even a later poll must not claim it again.
    assert run(session_factory, registry, now=retry_at + timedelta(minutes=5)) is False

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.DEAD
        assert stored.completed_at == retry_at
        assert stored.next_attempt_at is None
        assert stored.attempt_count == 2
        assert stored.last_error == "always fails"

        attempts = attempts_for(fresh, event.id)
        assert [(a.attempt_number, a.outcome) for a in attempts] == [
            (1, AttemptOutcome.FAILED),
            (2, AttemptOutcome.FAILED),
        ]


def test_run_once_marks_a_handler_permanent_error_dead(
    session: Session,
    session_factory: sessionmaker[Session],
):
    def rejects(context: HandlerContext) -> None:
        raise PermanentProcessingError("unsupported payload shape")

    registry = HandlerRegistry()
    registry.register("github", "ping", rejects)
    event = store_event(session)

    assert run(session_factory, registry) is True
    # A permanent failure must never be scheduled for another attempt.
    assert run(session_factory, registry, now=NOW + timedelta(minutes=5)) is False

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.DEAD
        assert stored.completed_at == NOW
        assert stored.next_attempt_at is None
        assert stored.attempt_count == 1
        assert stored.last_error == "unsupported payload shape"
        attempts = attempts_for(fresh, event.id)
        assert len(attempts) == 1
        assert attempts[0].outcome is AttemptOutcome.FAILED


def test_run_once_returns_false_when_nothing_is_eligible(session: Session, session_factory):
    assert run(session_factory) is False

    with session_factory() as fresh:
        assert fresh.scalar(select(Event)) is None
        assert fresh.scalar(select(Attempt)) is None


def test_run_once_claims_exactly_one_event_per_call(
    session: Session,
    session_factory: sessionmaker[Session],
):
    first = store_event(session)
    second = store_event(
        session,
        dedupe_key="id:delivery-2",
        delivery_id="delivery-2",
    )

    assert run(session_factory) is True
    assert run(session_factory) is True
    assert run(session_factory) is False

    with session_factory() as fresh:
        statuses = {
            event_id: fresh.get(Event, event_id).status
            for event_id in (first.id, second.id)
        }
        assert statuses == {first.id: EventStatus.DONE, second.id: EventStatus.DONE}


def test_handler_runs_after_the_claim_is_committed(
    session: Session,
    session_factory: sessionmaker[Session],
):
    """The handler must see PROCESSING/RUNNING through its own session.

    That is only possible if the claim transaction committed before dispatch
    and no transaction is held open around the handler.
    """
    event = store_event(session)
    observed: dict[str, object] = {}

    def inspecting(context: HandlerContext) -> None:
        with session_factory() as fresh:
            stored = fresh.get(Event, context.event_id)
            assert stored is not None
            observed["status"] = stored.status
            observed["claimed_at"] = stored.claimed_at
            observed["outcome"] = attempts_for(fresh, context.event_id)[0].outcome

    registry = HandlerRegistry()
    registry.register("github", "ping", inspecting)

    assert run(session_factory, registry) is True

    assert observed == {
        "status": EventStatus.PROCESSING,
        "claimed_at": NOW,
        "outcome": AttemptOutcome.RUNNING,
    }


def test_worker_start_stop_uses_one_thread(
    session_factory: sessionmaker[Session],
    settings: Settings,
):
    worker = Worker(
        session_factory,
        settings,
        build_default_registry(),
        clock=lambda: NOW,
    )
    assert worker.is_running is False

    worker.start()
    assert worker.is_running is True

    worker.stop(timeout=5.0)
    assert worker.is_running is False


def test_worker_start_twice_is_an_error(
    session_factory: sessionmaker[Session],
    settings: Settings,
):
    worker = Worker(
        session_factory,
        settings,
        build_default_registry(),
        clock=lambda: NOW,
    )
    worker.start()
    try:
        with pytest.raises(RuntimeError, match="already running"):
            worker.start()
    finally:
        worker.stop(timeout=5.0)


def test_worker_survives_a_failed_iteration_and_continues(
    session_factory: sessionmaker[Session],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
):
    """One raising iteration is logged, not fatal; the next iteration runs."""
    quick_settings = settings.model_copy(
        update={"worker_poll_interval_seconds": 0.001}
    )
    worker = Worker(
        session_factory,
        quick_settings,
        build_default_registry(),
        clock=lambda: NOW,
    )
    calls: list[int] = []
    saw_second_iteration = threading.Event()

    def flaky_run_once() -> bool:
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            raise RuntimeError("iteration failed")
        saw_second_iteration.set()
        return False

    monkeypatch.setattr(worker, "run_once", flaky_run_once)
    worker.start()
    try:
        assert saw_second_iteration.wait(5.0) is True
    finally:
        worker.stop(timeout=5.0)

    assert len(calls) >= 2
    assert worker.is_running is False


def test_run_once_recovers_a_stale_event_before_claiming(
    session: Session,
    session_factory: sessionmaker[Session],
):
    stale = store_stale_event(session)
    stale_attempt = store_running_attempt(session, stale.id)
    normal = store_event(
        session,
        dedupe_key="id:delivery-2",
        delivery_id="delivery-2",
    )

    assert run(session_factory) is True

    with session_factory() as fresh:
        recovered = fresh.get(Event, stale.id)
        assert recovered is not None
        assert recovered.status is EventStatus.FAILED
        assert recovered.next_attempt_at == NOW + timedelta(seconds=2)
        assert recovered.attempt_count == 1
        abandoned = fresh.get(Attempt, stale_attempt.id)
        assert abandoned is not None
        assert abandoned.outcome is AttemptOutcome.ABANDONED

        processed = fresh.get(Event, normal.id)
        assert processed is not None
        assert processed.status is EventStatus.DONE


def test_run_once_recovers_before_it_claims_the_same_event(
    session: Session,
    session_factory: sessionmaker[Session],
):
    stale = store_stale_event(session)
    store_running_attempt(session, stale.id)

    # Zero jitter makes the recovered retry due immediately, so the claim in
    # the same iteration can only succeed if recovery ran first.
    assert run(session_factory, uniform=choose_zero) is True

    with session_factory() as fresh:
        stored = fresh.get(Event, stale.id)
        assert stored is not None
        assert stored.status is EventStatus.DONE
        assert stored.attempt_count == 2
        attempts = attempts_for(fresh, stale.id)
        assert [(a.cycle, a.attempt_number, a.outcome) for a in attempts] == [
            (1, 1, AttemptOutcome.ABANDONED),
            (1, 2, AttemptOutcome.SUCCESS),
        ]


def test_recovered_event_is_not_claimed_before_its_retry_is_due(
    session: Session,
    session_factory: sessionmaker[Session],
):
    stale = store_stale_event(session)
    store_running_attempt(session, stale.id)

    assert run(session_factory) is False
    assert run(session_factory, now=NOW + timedelta(seconds=1)) is False

    with session_factory() as fresh:
        stored = fresh.get(Event, stale.id)
        assert stored is not None
        assert stored.status is EventStatus.FAILED
        assert stored.next_attempt_at == NOW + timedelta(seconds=2)
        assert stored.attempt_count == 1
        assert len(attempts_for(fresh, stale.id)) == 1


def test_recovered_event_is_claimed_when_its_retry_is_due(
    session: Session,
    session_factory: sessionmaker[Session],
):
    stale = store_stale_event(session)
    store_running_attempt(session, stale.id)
    retry_at = NOW + timedelta(seconds=2)

    assert run(session_factory) is False
    assert run(session_factory, now=retry_at) is True

    with session_factory() as fresh:
        stored = fresh.get(Event, stale.id)
        assert stored is not None
        assert stored.status is EventStatus.DONE
        assert stored.attempt_count == 2
        assert stored.completed_at == retry_at
        attempts = attempts_for(fresh, stale.id)
        assert [(a.cycle, a.attempt_number, a.outcome) for a in attempts] == [
            (1, 1, AttemptOutcome.ABANDONED),
            (1, 2, AttemptOutcome.SUCCESS),
        ]


def test_run_once_marks_a_recovered_event_at_max_attempts_dead(
    session: Session,
    session_factory: sessionmaker[Session],
):
    stale = store_stale_event(session, attempt_count=5)
    store_running_attempt(session, stale.id, attempt_number=5)

    assert run(session_factory, settings=retry_settings(max_attempts=5)) is False

    with session_factory() as fresh:
        stored = fresh.get(Event, stale.id)
        assert stored is not None
        assert stored.status is EventStatus.DEAD
        assert stored.completed_at == NOW
        assert stored.next_attempt_at is None
        assert stored.attempt_count == 5
        attempts = attempts_for(fresh, stale.id)
        assert [(a.attempt_number, a.outcome) for a in attempts] == [
            (5, AttemptOutcome.ABANDONED)
        ]


def test_run_once_leaves_a_fresh_processing_event_untouched(
    session: Session,
    session_factory: sessionmaker[Session],
):
    claimed_at = NOW - timedelta(seconds=30)
    event = store_stale_event(session, claimed_at=claimed_at)
    attempt = store_running_attempt(session, event.id)

    assert run(session_factory) is False

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.PROCESSING
        assert stored.claimed_at == claimed_at
        running = fresh.get(Attempt, attempt.id)
        assert running is not None
        assert running.outcome is AttemptOutcome.RUNNING


def test_worker_run_once_forwards_clock_and_uniform_to_recovery(
    session: Session,
    session_factory: sessionmaker[Session],
    settings: Settings,
):
    stale = store_stale_event(session)
    store_running_attempt(session, stale.id)
    worker = Worker(
        session_factory,
        settings,
        build_default_registry(),
        clock=lambda: NOW,
        uniform=choose_zero,
    )

    assert worker.run_once() is True

    with session_factory() as fresh:
        stored = fresh.get(Event, stale.id)
        assert stored is not None
        assert stored.status is EventStatus.DONE
        assert stored.attempt_count == 2
        assert stored.completed_at == NOW
