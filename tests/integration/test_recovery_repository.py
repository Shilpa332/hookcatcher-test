"""Stale-lease recovery: expired ``PROCESSING`` events become retryable or dead."""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models import Attempt, AttemptOutcome, DedupeBasis, Event, EventStatus
from app.repositories.claims import claim_next_event, recover_stale_events

NOW = datetime(2026, 1, 1, 12, 0, 0)
CUTOFF = NOW - timedelta(seconds=60)
STALE_CLAIMED_AT = CUTOFF - timedelta(seconds=1)
RECOVERY_AT = NOW
RETRY_AT = NOW + timedelta(seconds=8)
PAYLOAD = b'{"action":"ping"}'
PAYLOAD_SHA256 = hashlib.sha256(PAYLOAD).hexdigest()

LEASE_EXPIRED_ERROR_TYPE = "LeaseExpired"
LEASE_EXPIRED_MESSAGE = "processing lease expired before finalisation"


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


def store_event(session: Session, **overrides: object) -> Event:
    event = make_event(**overrides)
    session.add(event)
    session.commit()
    return event


def make_attempt(
    event_id: int,
    cycle: int,
    attempt_number: int,
    **overrides: object,
) -> Attempt:
    values: dict[str, object] = {
        "event_id": event_id,
        "cycle": cycle,
        "attempt_number": attempt_number,
        "outcome": AttemptOutcome.RUNNING,
        "started_at": NOW - timedelta(seconds=90),
        "finished_at": None,
        "worker_id": "worker-1",
    }
    values.update(overrides)
    return Attempt(**values)


def recover(
    session: Session,
    *,
    cutoff: datetime = CUTOFF,
    recovery_at: datetime = RECOVERY_AT,
    max_attempts: int = 5,
    retry_at: datetime = RETRY_AT,
) -> int:
    return recover_stale_events(
        session,
        cutoff=cutoff,
        recovery_at=recovery_at,
        max_attempts=max_attempts,
        retry_time_for=lambda attempt_number: retry_at,
    )


def test_stale_event_below_max_attempts_becomes_failed(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_event(session, attempt_count=2)
    session.add(make_attempt(event.id, cycle=1, attempt_number=2))
    session.commit()

    assert recover(session) == 1

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.FAILED
        assert stored.completed_at is None


def test_recovery_abandons_the_running_attempt_with_exact_metadata(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_event(session, attempt_count=2)
    attempt = make_attempt(event.id, cycle=1, attempt_number=2)
    session.add(attempt)
    session.commit()
    attempt_id = attempt.id
    started_at = attempt.started_at
    worker_id = attempt.worker_id

    assert recover(session) == 1

    with session_factory() as fresh:
        stored = fresh.get(Attempt, attempt_id)
        assert stored is not None
        assert stored.outcome is AttemptOutcome.ABANDONED
        assert stored.finished_at == RECOVERY_AT
        assert stored.error_type == LEASE_EXPIRED_ERROR_TYPE
        assert stored.error_message == LEASE_EXPIRED_MESSAGE
        assert stored.cycle == 1
        assert stored.attempt_number == 2
        assert stored.started_at == started_at
        assert stored.worker_id == worker_id


def test_recovery_sets_the_supplied_retry_time(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_event(session, attempt_count=2)
    session.add(make_attempt(event.id, cycle=1, attempt_number=2))
    session.commit()

    assert recover(session, retry_at=RETRY_AT) == 1

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.next_attempt_at == RETRY_AT


def test_recovery_does_not_increment_attempt_count(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_event(session, attempt_count=3)
    session.add(make_attempt(event.id, cycle=1, attempt_number=3))
    session.commit()

    assert recover(session) == 1

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.attempt_count == 3


def test_recovery_clears_the_lease_fields(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_event(session)
    session.add(make_attempt(event.id, cycle=1, attempt_number=1))
    session.commit()

    assert recover(session) == 1

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.claimed_at is None
        assert stored.worker_id is None
        assert stored.last_error == LEASE_EXPIRED_MESSAGE
        assert stored.updated_at == RECOVERY_AT


def test_stale_event_at_max_attempts_becomes_dead(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_event(session, attempt_count=5)
    session.add(make_attempt(event.id, cycle=1, attempt_number=5))
    session.commit()

    assert recover(session, max_attempts=5) == 1

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.DEAD


def test_dead_recovery_sets_completed_at_and_clears_next_attempt_at(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_event(session, attempt_count=5)
    session.add(make_attempt(event.id, cycle=1, attempt_number=5))
    session.commit()

    assert recover(session, max_attempts=5) == 1

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.completed_at == RECOVERY_AT
        assert stored.next_attempt_at is None


def test_fresh_processing_event_is_untouched(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_event(session, claimed_at=CUTOFF + timedelta(seconds=1))
    attempt = make_attempt(event.id, cycle=1, attempt_number=1)
    session.add(attempt)
    session.commit()

    assert recover(session) == 0

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.PROCESSING
        assert stored.claimed_at == CUTOFF + timedelta(seconds=1)
        stored_attempt = fresh.get(Attempt, attempt.id)
        assert stored_attempt is not None
        assert stored_attempt.outcome is AttemptOutcome.RUNNING


def test_event_exactly_at_the_cutoff_is_recovered(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_event(session, claimed_at=CUTOFF)
    session.add(make_attempt(event.id, cycle=1, attempt_number=1))
    session.commit()

    assert recover(session, cutoff=CUTOFF) == 1

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.FAILED


@pytest.mark.parametrize(
    "status",
    [
        EventStatus.RECEIVED,
        EventStatus.FAILED,
        EventStatus.DONE,
        EventStatus.DEAD,
    ],
)
def test_non_processing_events_are_untouched(
    session: Session,
    session_factory: sessionmaker[Session],
    status: EventStatus,
):
    event = store_event(session, status=status, claimed_at=STALE_CLAIMED_AT)

    assert recover(session) == 0

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is status
        assert stored.claimed_at == STALE_CLAIMED_AT
        assert stored.attempt_count == 1


def test_processing_event_without_claimed_at_is_untouched(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_event(session, claimed_at=None)
    attempt = make_attempt(event.id, cycle=1, attempt_number=1)
    session.add(attempt)
    session.commit()

    assert recover(session) == 0

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.PROCESSING
        assert stored.claimed_at is None
        stored_attempt = fresh.get(Attempt, attempt.id)
        assert stored_attempt is not None
        assert stored_attempt.outcome is AttemptOutcome.RUNNING


def test_missing_running_attempt_logs_and_still_recovers(
    session: Session,
    session_factory: sessionmaker[Session],
    caplog: pytest.LogCaptureFixture,
):
    event = store_event(session)

    with caplog.at_level(logging.WARNING, logger="app.repositories.claims"):
        assert recover(session) == 1

    assert any(
        str(event.id) in record.getMessage() and "no RUNNING attempt" in record.getMessage()
        for record in caplog.records
    )

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.FAILED
        assert fresh.scalar(select(func.count()).select_from(Attempt)) == 0


def test_second_sweep_is_a_no_op(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_event(session)
    attempt = make_attempt(event.id, cycle=1, attempt_number=1)
    session.add(attempt)
    session.commit()

    assert recover(session) == 1
    assert recover(session, recovery_at=RECOVERY_AT + timedelta(seconds=5)) == 0

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.FAILED
        stored_attempt = fresh.get(Attempt, attempt.id)
        assert stored_attempt is not None
        assert stored_attempt.outcome is AttemptOutcome.ABANDONED
        assert stored_attempt.finished_at == RECOVERY_AT


def test_recovery_preserves_previous_attempt_history(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_event(session, cycle=2, attempt_count=1)
    session.add_all(
        [
            make_attempt(
                event.id,
                cycle=1,
                attempt_number=1,
                outcome=AttemptOutcome.FAILED,
                finished_at=NOW - timedelta(seconds=300),
                error_type="RuntimeError",
                error_message="old failure",
            ),
            make_attempt(
                event.id,
                cycle=1,
                attempt_number=2,
                outcome=AttemptOutcome.FAILED,
                finished_at=NOW - timedelta(seconds=200),
                error_type="RuntimeError",
                error_message="old failure",
            ),
            make_attempt(event.id, cycle=2, attempt_number=1),
        ]
    )
    session.commit()

    assert recover(session) == 1

    with session_factory() as fresh:
        attempts = list(
            fresh.scalars(
                select(Attempt)
                .where(Attempt.event_id == event.id)
                .order_by(Attempt.cycle, Attempt.attempt_number)
            )
        )
        assert [(a.cycle, a.attempt_number, a.outcome) for a in attempts] == [
            (1, 1, AttemptOutcome.FAILED),
            (1, 2, AttemptOutcome.FAILED),
            (2, 1, AttemptOutcome.ABANDONED),
        ]
        assert attempts[0].error_message == "old failure"
        assert attempts[1].error_message == "old failure"


def test_recovered_failed_event_is_claimed_as_the_next_attempt_in_the_cycle(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_event(session, cycle=2, attempt_count=1)
    session.add(make_attempt(event.id, cycle=2, attempt_number=1))
    session.commit()

    assert recover(session, retry_at=RETRY_AT) == 1

    claim = claim_next_event(session, now=RETRY_AT, worker_id="worker-2")

    assert claim is not None
    assert claim.event_id == event.id
    assert claim.cycle == 2
    assert claim.attempt_number == 2

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.PROCESSING
        assert stored.attempt_count == 2
        attempts = list(
            fresh.scalars(
                select(Attempt)
                .where(Attempt.event_id == event.id)
                .order_by(Attempt.cycle, Attempt.attempt_number)
            )
        )
        assert [(a.cycle, a.attempt_number, a.outcome) for a in attempts] == [
            (2, 1, AttemptOutcome.ABANDONED),
            (2, 2, AttemptOutcome.RUNNING),
        ]
