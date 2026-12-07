"""Replay repository: the guarded transition from ``DEAD`` to a new cycle."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models import Attempt, AttemptOutcome, DedupeBasis, Event, EventStatus
from app.repositories.claims import (
    ReplayOutcome,
    claim_next_event,
    replay_dead_event,
)

NOW = datetime(2026, 1, 1, 12, 0, 0)
REPLAY_AT = datetime(2026, 1, 1, 13, 0, 0)
CLAIMED_AT = NOW - timedelta(minutes=10)
COMPLETED_AT = NOW - timedelta(minutes=5)
PAYLOAD = b'{"action":"ping"}'
PAYLOAD_SHA256 = hashlib.sha256(PAYLOAD).hexdigest()


def make_dead_event(**overrides: object) -> Event:
    """Build a terminal event that carries every field replay must clear."""
    values: dict[str, object] = {
        "provider": "github",
        "dedupe_key": "id:delivery-1",
        "dedupe_basis": DedupeBasis.DELIVERY_ID,
        "delivery_id": "delivery-1",
        "event_type": "ping",
        "payload": PAYLOAD,
        "payload_sha256": PAYLOAD_SHA256,
        "headers": {"x-github-event": "ping"},
        "content_type": "application/json",
        "source_ip": "203.0.113.7",
        "signature_valid": True,
        "received_at": NOW,
        "status": EventStatus.DEAD,
        "cycle": 2,
        "attempt_count": 3,
        "next_attempt_at": None,
        "claimed_at": CLAIMED_AT,
        "worker_id": "worker-old",
        "last_error": "handler exploded",
        "completed_at": COMPLETED_AT,
    }
    values.update(overrides)
    return Event(**values)


def store_dead_event(session: Session, **overrides: object) -> Event:
    event = make_dead_event(**overrides)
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
        "outcome": AttemptOutcome.FAILED,
        "started_at": NOW,
        "finished_at": NOW,
        "worker_id": "worker-old",
        "error_type": "RuntimeError",
        "error_message": "handler exploded",
    }
    values.update(overrides)
    return Attempt(**values)


def test_replay_dead_event_returns_replayed(session: Session):
    event = store_dead_event(session)

    result = replay_dead_event(session, event.id, now=REPLAY_AT)

    assert result.outcome is ReplayOutcome.REPLAYED
    assert result.event_id == event.id
    assert result.cycle == 3


@pytest.mark.parametrize("cycle", [1, 2, 7])
def test_replay_increments_the_cycle_by_exactly_one(
    session: Session,
    session_factory: sessionmaker[Session],
    cycle: int,
):
    event = store_dead_event(session, cycle=cycle)

    replay_dead_event(session, event.id, now=REPLAY_AT)

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.cycle == cycle + 1


def test_replay_resets_attempt_count_to_zero(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_dead_event(session, attempt_count=4)

    replay_dead_event(session, event.id, now=REPLAY_AT)

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.attempt_count == 0


def test_replay_marks_the_event_received_and_immediately_claimable(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_dead_event(session)

    replay_dead_event(session, event.id, now=REPLAY_AT)

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.status is EventStatus.RECEIVED
        assert stored.next_attempt_at == REPLAY_AT

    claim = claim_next_event(session, now=REPLAY_AT, worker_id="worker-1")

    assert claim is not None
    assert claim.event_id == event.id
    assert claim.cycle == 3
    assert claim.attempt_number == 1


def test_replay_clears_lease_and_terminal_fields(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_dead_event(session)

    replay_dead_event(session, event.id, now=REPLAY_AT)

    with session_factory() as fresh:
        stored = fresh.get(Event, event.id)
        assert stored is not None
        assert stored.claimed_at is None
        assert stored.worker_id is None
        assert stored.last_error is None
        assert stored.completed_at is None
        assert stored.updated_at == REPLAY_AT


def test_replay_preserves_the_stored_event_data(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_dead_event(session)
    event_id = event.id
    preserved_fields = (
        "provider",
        "dedupe_key",
        "dedupe_basis",
        "delivery_id",
        "event_type",
        "payload",
        "payload_sha256",
        "headers",
        "content_type",
        "source_ip",
        "signature_valid",
        "received_at",
        "created_at",
    )
    with session_factory() as fresh:
        original = fresh.get(Event, event_id)
        assert original is not None
        before = {field: getattr(original, field) for field in preserved_fields}

    replay_dead_event(session, event_id, now=REPLAY_AT)

    with session_factory() as fresh:
        stored = fresh.get(Event, event_id)
        assert stored is not None
        after = {field: getattr(stored, field) for field in preserved_fields}

    assert after == before


def test_replay_preserves_attempt_history(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_dead_event(session)
    event_id = event.id
    session.add_all(
        [
            make_attempt(event_id, cycle=1, attempt_number=1, outcome=AttemptOutcome.SUCCESS),
            make_attempt(event_id, cycle=1, attempt_number=2),
            make_attempt(event_id, cycle=2, attempt_number=1),
        ]
    )
    session.commit()

    replay_dead_event(session, event_id, now=REPLAY_AT)

    with session_factory() as fresh:
        attempts = list(
            fresh.scalars(
                select(Attempt)
                .where(Attempt.event_id == event_id)
                .order_by(Attempt.cycle, Attempt.attempt_number)
            )
        )
        assert len(attempts) == 3
        assert [(attempt.cycle, attempt.attempt_number) for attempt in attempts] == [
            (1, 1),
            (1, 2),
            (2, 1),
        ]
        assert attempts[0].outcome is AttemptOutcome.SUCCESS
        assert attempts[1].outcome is AttemptOutcome.FAILED
        assert attempts[2].outcome is AttemptOutcome.FAILED
        assert attempts[1].error_type == "RuntimeError"


def test_replay_returns_not_found_for_an_unknown_event(
    session: Session,
    session_factory: sessionmaker[Session],
):
    result = replay_dead_event(session, 999_999, now=REPLAY_AT)

    assert result.outcome is ReplayOutcome.NOT_FOUND
    assert result.event_id == 999_999
    assert result.cycle is None

    with session_factory() as fresh:
        assert fresh.scalar(select(func.count()).select_from(Event)) == 0


@pytest.mark.parametrize(
    "status",
    [
        EventStatus.RECEIVED,
        EventStatus.PROCESSING,
        EventStatus.DONE,
        EventStatus.FAILED,
    ],
)
def test_replay_returns_not_dead_for_non_dead_events(
    session: Session,
    session_factory: sessionmaker[Session],
    status: EventStatus,
):
    event = store_dead_event(session, status=status)
    event_id = event.id
    with session_factory() as fresh:
        original = fresh.get(Event, event_id)
        assert original is not None
        before = (
            original.status,
            original.cycle,
            original.attempt_count,
            original.next_attempt_at,
            original.claimed_at,
            original.worker_id,
            original.last_error,
            original.completed_at,
        )

    result = replay_dead_event(session, event_id, now=REPLAY_AT)

    assert result.outcome is ReplayOutcome.NOT_DEAD
    assert result.cycle is None

    with session_factory() as fresh:
        stored = fresh.get(Event, event_id)
        assert stored is not None
        after = (
            stored.status,
            stored.cycle,
            stored.attempt_count,
            stored.next_attempt_at,
            stored.claimed_at,
            stored.worker_id,
            stored.last_error,
            stored.completed_at,
        )

    assert after == before


def test_second_replay_returns_not_dead(
    session: Session,
    session_factory: sessionmaker[Session],
):
    event = store_dead_event(session)
    event_id = event.id

    first = replay_dead_event(session, event_id, now=REPLAY_AT)
    second = replay_dead_event(session, event_id, now=REPLAY_AT + timedelta(seconds=1))

    assert first.outcome is ReplayOutcome.REPLAYED
    assert second.outcome is ReplayOutcome.NOT_DEAD
    assert second.cycle is None

    with session_factory() as fresh:
        stored = fresh.get(Event, event_id)
        assert stored is not None
        assert stored.status is EventStatus.RECEIVED
        assert stored.cycle == 3
        assert stored.attempt_count == 0
