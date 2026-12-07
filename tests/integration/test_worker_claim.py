"""Claim repository: atomic claim, attempt history and finalisation guards."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.models import Attempt, AttemptOutcome, DedupeBasis, Event, EventStatus
from app.repositories.claims import (
    ClaimedEvent,
    claim_next_event,
    finalize_handler_failure,
    finalize_permanent_failure,
    finalize_success,
)

NOW = datetime(2026, 1, 1, 12, 0, 0)
PAYLOAD = b'{"action":"ping"}'
PAYLOAD_SHA256 = hashlib.sha256(PAYLOAD).hexdigest()


def make_event(**overrides: object) -> Event:
    """Build a due, verified event; a test overrides only what it cares about."""
    values: dict[str, object] = {
        "provider": "github",
        "dedupe_key": "id:delivery-1",
        "dedupe_basis": DedupeBasis.DELIVERY_ID,
        "delivery_id": "delivery-1",
        "event_type": "ping",
        "payload": PAYLOAD,
        "payload_sha256": PAYLOAD_SHA256,
        "headers": {},
        "signature_valid": True,
        "next_attempt_at": NOW - timedelta(seconds=1),
    }
    values.update(overrides)
    return Event(**values)


def claim_one(session: Session) -> ClaimedEvent:
    """Store one due event and claim it, asserting the happy-path claim."""
    event = make_event()
    session.add(event)
    session.commit()

    claim = claim_next_event(session, now=NOW, worker_id="worker-1")
    assert claim is not None
    return claim


def attempt_count_for(session: Session, event_id: int) -> int:
    return (
        session.scalar(
            select(func.count()).select_from(Attempt).where(Attempt.event_id == event_id)
        )
        or 0
    )


def test_claim_marks_event_processing_and_creates_running_attempt(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = make_event()
    session.add(event)
    session.commit()

    claim = claim_next_event(session, now=NOW, worker_id="worker-1")

    assert claim is not None
    assert claim.event_id == event.id
    assert claim.provider == "github"
    assert claim.event_type == "ping"
    assert claim.payload == PAYLOAD
    assert claim.attempt_number == 1
    assert claim.cycle == 1

    with session_factory() as fresh:
        stored = fresh.get(Event, claim.event_id)
        assert stored is not None
        assert stored.status is EventStatus.PROCESSING
        assert stored.attempt_count == 1
        assert stored.claimed_at == NOW
        assert stored.worker_id == "worker-1"

        attempt = fresh.get(Attempt, claim.attempt_id)
        assert attempt is not None
        assert attempt.outcome is AttemptOutcome.RUNNING
        assert attempt.cycle == claim.cycle
        assert attempt.attempt_number == 1
        assert attempt.started_at == NOW
        assert attempt.finished_at is None
        assert attempt.worker_id == "worker-1"


def test_claim_returns_none_when_nothing_is_eligible(session: Session):
    assert claim_next_event(session, now=NOW, worker_id="worker-1") is None


def test_claim_skips_event_scheduled_for_the_future(session: Session):
    session.add(make_event(next_attempt_at=NOW + timedelta(seconds=1)))
    session.commit()

    assert claim_next_event(session, now=NOW, worker_id="worker-1") is None


def test_claim_skips_event_without_a_schedule(session: Session):
    session.add(make_event(next_attempt_at=None))
    session.commit()

    assert claim_next_event(session, now=NOW, worker_id="worker-1") is None


@pytest.mark.parametrize(
    "status",
    [
        EventStatus.PROCESSING,
        EventStatus.DONE,
        EventStatus.DEAD,
    ],
)
def test_claim_skips_events_that_are_not_claimable(session: Session, status: EventStatus):
    session.add(make_event(status=status))
    session.commit()

    assert claim_next_event(session, now=NOW, worker_id="worker-1") is None


def test_claim_takes_a_failed_event_whose_retry_is_due(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = make_event(
        status=EventStatus.FAILED,
        attempt_count=1,
        next_attempt_at=NOW - timedelta(seconds=1),
    )
    session.add(event)
    session.commit()

    claim = claim_next_event(session, now=NOW, worker_id="worker-1")

    assert claim is not None
    assert claim.event_id == event.id
    assert claim.attempt_number == 2

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.PROCESSING
        assert stored.attempt_count == 2

        attempts = list(
            fresh.scalars(select(Attempt).where(Attempt.event_id == event.id))
        )
        assert len(attempts) == 1
        assert attempts[0].attempt_number == 2
        assert attempts[0].outcome is AttemptOutcome.RUNNING


def test_claim_skips_a_failed_event_scheduled_for_the_future(session: Session):
    session.add(
        make_event(
            status=EventStatus.FAILED,
            attempt_count=1,
            next_attempt_at=NOW + timedelta(seconds=1),
        )
    )
    session.commit()

    assert claim_next_event(session, now=NOW, worker_id="worker-1") is None


def test_claim_skips_a_failed_event_without_a_schedule(session: Session):
    session.add(
        make_event(
            status=EventStatus.FAILED,
            attempt_count=1,
            next_attempt_at=None,
        )
    )
    session.commit()

    assert claim_next_event(session, now=NOW, worker_id="worker-1") is None


def test_claim_takes_the_oldest_due_event_first(session: Session):
    later = make_event(
        dedupe_key="id:later",
        delivery_id="later",
        next_attempt_at=NOW - timedelta(seconds=1),
    )
    earlier = make_event(
        dedupe_key="id:earlier",
        delivery_id="earlier",
        next_attempt_at=NOW - timedelta(seconds=5),
    )
    session.add_all([later, earlier])
    session.commit()

    claim = claim_next_event(session, now=NOW, worker_id="worker-1")

    assert claim is not None
    assert claim.event_id == earlier.id


def test_claim_rolls_back_when_attempt_insert_conflicts(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = make_event()
    session.add(event)
    session.commit()
    session.add(Attempt(event_id=event.id, cycle=1, attempt_number=1))
    session.commit()

    with pytest.raises(IntegrityError):
        claim_next_event(session, now=NOW, worker_id="worker-1")

    # The event claim was rolled back with the failed attempt insert: the event
    # is claimable again and no second attempt row exists.
    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.RECEIVED
        assert stored.attempt_count == 0
        assert stored.claimed_at is None
        assert stored.worker_id is None
        assert attempt_count_for(fresh, event.id) == 1


def test_finalize_success_marks_attempt_success_and_event_done(
    session: Session,
    session_factory: sessionmaker[Session],
):
    claim = claim_one(session)
    finished_at = NOW + timedelta(seconds=2)

    assert finalize_success(session, claim, now=finished_at) is True

    with session_factory() as fresh:
        event = fresh.get(Event, claim.event_id)
        attempt = fresh.get(Attempt, claim.attempt_id)
        assert event is not None
        assert attempt is not None
        assert event.status is EventStatus.DONE
        assert event.completed_at == finished_at
        assert event.claimed_at is None
        assert event.worker_id is None
        assert event.last_error is None
        assert attempt.outcome is AttemptOutcome.SUCCESS
        assert attempt.finished_at == finished_at
        assert attempt.error_type is None
        assert attempt.error_message is None


def test_finalize_permanent_failure_marks_attempt_failed_and_event_dead(
    session: Session,
    session_factory: sessionmaker[Session],
):
    claim = claim_one(session)
    finished_at = NOW + timedelta(seconds=1)

    assert (
        finalize_permanent_failure(
            session,
            claim,
            now=finished_at,
            error_type="PermanentProcessingError",
            error_message="payload is not valid JSON",
        )
        is True
    )

    with session_factory() as fresh:
        event = fresh.get(Event, claim.event_id)
        attempt = fresh.get(Attempt, claim.attempt_id)
        assert event is not None
        assert attempt is not None
        assert event.status is EventStatus.DEAD
        assert event.completed_at == finished_at
        assert event.claimed_at is None
        assert event.worker_id is None
        assert event.last_error == "payload is not valid JSON"
        assert event.attempt_count == 1
        assert attempt.outcome is AttemptOutcome.FAILED
        assert attempt.finished_at == finished_at
        assert attempt.error_type == "PermanentProcessingError"
        assert attempt.error_message == "payload is not valid JSON"


def test_finalize_handler_failure_schedules_a_retry_when_budget_remains(
    session: Session,
    session_factory: sessionmaker[Session],
):
    claim = claim_one(session)
    finished_at = NOW + timedelta(seconds=1)

    assert (
        finalize_handler_failure(
            session,
            claim,
            now=finished_at,
            max_attempts=3,
            retry_delay=4.0,
            error_type="RuntimeError",
            error_message="handler exploded",
        )
        is True
    )

    with session_factory() as fresh:
        event = fresh.get(Event, claim.event_id)
        attempt = fresh.get(Attempt, claim.attempt_id)
        assert event is not None
        assert attempt is not None
        assert event.status is EventStatus.FAILED
        assert event.completed_at is None
        assert event.next_attempt_at == finished_at + timedelta(seconds=4)
        assert event.claimed_at is None
        assert event.worker_id is None
        assert event.last_error == "handler exploded"
        assert attempt.outcome is AttemptOutcome.FAILED
        assert attempt.error_type == "RuntimeError"
        assert attempt.error_message == "handler exploded"


def test_finalize_handler_failure_marks_dead_when_the_budget_is_exhausted(
    session: Session,
    session_factory: sessionmaker[Session],
):
    claim = claim_one(session)
    finished_at = NOW + timedelta(seconds=1)

    assert (
        finalize_handler_failure(
            session,
            claim,
            now=finished_at,
            max_attempts=1,
            retry_delay=4.0,
            error_type="RuntimeError",
            error_message="handler exploded",
        )
        is True
    )

    with session_factory() as fresh:
        event = fresh.get(Event, claim.event_id)
        attempt = fresh.get(Attempt, claim.attempt_id)
        assert event is not None
        assert attempt is not None
        assert event.status is EventStatus.DEAD
        assert event.completed_at == finished_at
        assert event.next_attempt_at is None
        assert event.last_error == "handler exploded"
        assert attempt.outcome is AttemptOutcome.FAILED


def test_finalize_does_not_overwrite_an_already_finalized_attempt(
    session: Session,
    session_factory: sessionmaker[Session],
):
    claim = claim_one(session)
    assert finalize_success(session, claim, now=NOW) is True

    assert (
        finalize_permanent_failure(
            session,
            claim,
            now=NOW + timedelta(seconds=1),
            error_type="LateFailure",
            error_message="too late",
        )
        is False
    )

    with session_factory() as fresh:
        event = fresh.get(Event, claim.event_id)
        attempt = fresh.get(Attempt, claim.attempt_id)
        assert event is not None
        assert attempt is not None
        assert event.status is EventStatus.DONE
        assert event.last_error is None
        assert attempt.outcome is AttemptOutcome.SUCCESS
        assert attempt.error_type is None


def test_finalize_rolls_back_when_event_is_no_longer_processing(
    session: Session,
    session_factory: sessionmaker[Session],
):
    claim = claim_one(session)
    # Simulate an external transition that left the attempt RUNNING.
    session.execute(
        update(Event).where(Event.id == claim.event_id).values(status=EventStatus.DONE)
    )
    session.commit()

    assert finalize_success(session, claim, now=NOW) is False

    with session_factory() as fresh:
        attempt = fresh.get(Attempt, claim.attempt_id)
        assert attempt is not None
        assert attempt.outcome is AttemptOutcome.RUNNING
        assert attempt.finished_at is None
