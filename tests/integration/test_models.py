"""Schema contract: defaults, constraints, relationships and persistence."""

from __future__ import annotations

import hashlib

import pytest
from sqlalchemy import Connection, func, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.db import init_schema
from app.models import Attempt, AttemptOutcome, DedupeBasis, Event, EventStatus

PAYLOAD = b'{"ref":"refs/heads/main","after":"abc123"}'
PAYLOAD_SHA256 = hashlib.sha256(PAYLOAD).hexdigest()


def make_event(**overrides: object) -> Event:
    """Build a valid Event; a test overrides only what it cares about."""
    values: dict[str, object] = {
        "provider": "github",
        "dedupe_key": "id:delivery-1",
        "dedupe_basis": DedupeBasis.DELIVERY_ID,
        "delivery_id": "delivery-1",
        "event_type": "push",
        "payload": PAYLOAD,
        "payload_sha256": PAYLOAD_SHA256,
        "headers": {"content-type": "application/json"},
        "signature_valid": True,
    }
    values.update(overrides)
    return Event(**values)


INSERT_EVENT_SQL = text(
    """
    INSERT INTO events (
        provider, dedupe_key, dedupe_basis, delivery_id, event_type, status,
        payload, payload_sha256, headers, content_type, source_ip,
        signature_valid, received_at, created_at, updated_at, attempt_count,
        cycle, next_attempt_at, claimed_at, worker_id, last_error, completed_at
    ) VALUES (
        :provider, :dedupe_key, :dedupe_basis, :delivery_id, :event_type,
        :status, :payload, :payload_sha256, :headers, :content_type,
        :source_ip, :signature_valid, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP,
        CURRENT_TIMESTAMP, :attempt_count, :cycle, NULL, NULL, NULL, NULL, NULL
    )
    """
)


def insert_raw_event(connection: Connection, **overrides: object) -> None:
    """Insert via SQL text so database CHECK constraints are exercised."""
    values: dict[str, object] = {
        "provider": "github",
        "dedupe_key": "id:raw",
        "dedupe_basis": "delivery_id",
        "delivery_id": "raw",
        "event_type": "push",
        "status": "received",
        "payload": b"{}",
        "payload_sha256": "a" * 64,
        "headers": "{}",
        "content_type": "application/json",
        "source_ip": "127.0.0.1",
        "signature_valid": 1,
        "attempt_count": 0,
        "cycle": 1,
    }
    values.update(overrides)
    connection.execute(INSERT_EVENT_SQL, values)


def test_schema_creation_is_idempotent(engine):
    init_schema(engine)
    init_schema(engine)

    assert {"events", "attempts"} <= set(inspect(engine).get_table_names())


def test_app_startup_creates_schema(client):
    table_names = set(inspect(client.app.state.engine).get_table_names())

    assert {"events", "attempts"} <= table_names


def test_event_defaults(session: Session):
    event = Event(
        provider="github",
        dedupe_key="id:defaults",
        dedupe_basis=DedupeBasis.DELIVERY_ID,
        payload=b"{}",
        payload_sha256=hashlib.sha256(b"{}").hexdigest(),
    )
    session.add(event)
    session.commit()
    session.refresh(event)

    assert event.status is EventStatus.RECEIVED
    assert event.attempt_count == 0
    assert event.cycle == 1
    assert event.signature_valid is False
    assert event.headers == {}
    assert event.next_attempt_at is not None


def test_event_timestamps_are_naive_utc(session: Session):
    event = make_event()
    session.add(event)
    session.commit()
    session.refresh(event)

    for value in (
        event.received_at,
        event.created_at,
        event.updated_at,
        event.next_attempt_at,
    ):
        assert value is not None
        assert value.tzinfo is None


def test_duplicate_provider_dedupe_key_is_rejected(session: Session):
    session.add(make_event())
    session.commit()

    session.add(make_event(payload=b"different bytes"))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_same_dedupe_key_allowed_for_different_providers(session: Session):
    session.add(make_event(provider="github"))
    session.add(make_event(provider="generic"))
    session.commit()

    assert session.scalar(select(func.count()).select_from(Event)) == 2


def test_invalid_event_status_is_rejected_by_database(engine):
    with engine.connect() as connection:
        with pytest.raises(IntegrityError):
            insert_raw_event(connection, status="bogus")


def test_invalid_dedupe_basis_is_rejected_by_database(engine):
    with engine.connect() as connection:
        with pytest.raises(IntegrityError):
            insert_raw_event(connection, dedupe_basis="bogus")


def test_negative_attempt_count_is_rejected(session: Session):
    session.add(make_event(attempt_count=-1))

    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_attempt_requires_existing_event(session: Session):
    session.add(Attempt(event_id=999_999, cycle=1, attempt_number=1))

    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_deleting_event_cascades_to_attempts(session: Session):
    event = make_event()
    session.add(event)
    session.commit()
    session.add(Attempt(event_id=event.id, cycle=1, attempt_number=1))
    session.commit()

    session.delete(event)
    session.commit()

    assert session.scalar(select(func.count()).select_from(Attempt)) == 0


def test_attempt_number_is_unique_per_event_cycle(session: Session):
    event = make_event()
    session.add(event)
    session.commit()

    session.add(Attempt(event_id=event.id, cycle=1, attempt_number=1))
    session.add(Attempt(event_id=event.id, cycle=1, attempt_number=1))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_same_attempt_number_allowed_in_new_cycle(session: Session):
    event = make_event()
    session.add(event)
    session.commit()

    session.add(Attempt(event_id=event.id, cycle=1, attempt_number=1))
    session.add(Attempt(event_id=event.id, cycle=2, attempt_number=1))
    session.commit()

    assert session.scalar(select(func.count()).select_from(Attempt)) == 2


def test_payload_bytes_round_trip_exactly(session: Session):
    payload = b"\x00\xff\xfe binary \x80"
    event = make_event(
        payload=payload,
        payload_sha256=hashlib.sha256(payload).hexdigest(),
    )
    session.add(event)
    session.commit()
    session.expire_all()

    reloaded = session.get(Event, event.id)
    assert reloaded is not None
    assert reloaded.payload == payload


def test_headers_json_round_trip(session: Session):
    headers = {
        "content-type": "application/json",
        "x-github-event": "push",
    }
    event = make_event(headers=headers)
    session.add(event)
    session.commit()
    session.expire_all()

    reloaded = session.get(Event, event.id)
    assert reloaded is not None
    assert reloaded.headers == headers


def test_relationship_orders_attempts_by_cycle_then_number(session: Session):
    event = make_event()
    session.add(event)
    session.commit()
    for cycle, attempt_number in [(2, 1), (1, 2), (1, 1)]:
        session.add(
            Attempt(event_id=event.id, cycle=cycle, attempt_number=attempt_number)
        )
    session.commit()
    session.expire_all()

    loaded = session.scalar(
        select(Event)
        .options(selectinload(Event.attempts))
        .where(Event.id == event.id)
    )
    assert loaded is not None
    assert [(a.cycle, a.attempt_number) for a in loaded.attempts] == [
        (1, 1),
        (1, 2),
        (2, 1),
    ]


def test_expected_indexes_exist(engine):
    inspector = inspect(engine)
    event_indexes = {index["name"] for index in inspector.get_indexes("events")}
    attempt_indexes = {index["name"] for index in inspector.get_indexes("attempts")}

    assert "ix_events_status_next_attempt_at" in event_indexes
    assert "ix_events_provider_received_at" in event_indexes
    assert "ix_attempts_event_id_cycle" in attempt_indexes


@pytest.mark.parametrize("status", list(EventStatus))
def test_event_status_round_trips(session: Session, status: EventStatus):
    event = make_event(dedupe_key=f"id:{status.value}", status=status)
    session.add(event)
    session.commit()
    session.expire_all()

    reloaded = session.get(Event, event.id)
    assert reloaded is not None
    assert reloaded.status is status


def test_attempt_outcome_defaults_to_running(session: Session):
    event = make_event()
    session.add(event)
    session.commit()

    attempt = Attempt(event_id=event.id, cycle=1, attempt_number=1)
    session.add(attempt)
    session.commit()
    session.refresh(attempt)

    assert attempt.outcome is AttemptOutcome.RUNNING


@pytest.mark.parametrize("outcome", list(AttemptOutcome))
def test_attempt_outcome_round_trips(session: Session, outcome: AttemptOutcome):
    event = make_event(dedupe_key=f"id:{outcome.value}")
    session.add(event)
    session.commit()

    attempt = Attempt(
        event_id=event.id,
        cycle=1,
        attempt_number=1,
        outcome=outcome,
    )
    session.add(attempt)
    session.commit()
    session.expire_all()

    reloaded = session.get(Attempt, attempt.id)
    assert reloaded is not None
    assert reloaded.outcome is outcome
