"""Event repository: commit, identity lookup, listing and detail reads."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Attempt, AttemptOutcome, DedupeBasis, Event, EventStatus
from app.repositories.events import (
    create_event,
    get_event,
    get_event_by_dedupe_key,
    list_events,
)

PAYLOAD = b'{"ref":"refs/heads/main"}'
PAYLOAD_SHA256 = hashlib.sha256(PAYLOAD).hexdigest()
BASE_TIME = datetime(2026, 1, 1, 12, 0, 0)


def make_event(**overrides: object) -> Event:
    values: dict[str, object] = {
        "provider": "github",
        "dedupe_key": "id:delivery-1",
        "dedupe_basis": DedupeBasis.DELIVERY_ID,
        "delivery_id": "delivery-1",
        "event_type": "push",
        "payload": PAYLOAD,
        "payload_sha256": PAYLOAD_SHA256,
        "headers": {},
        "signature_valid": True,
    }
    values.update(overrides)
    return Event(**values)


def store_event(session: Session, **overrides: object) -> Event:
    """Persist an event through the repository's write path."""
    return create_event(session, make_event(**overrides))


def test_create_event_persists_and_commits(session: Session, session_factory):
    event = create_event(session, make_event())

    assert event.id is not None
    with session_factory() as fresh_session:
        stored = fresh_session.get(Event, event.id)
        assert stored is not None
        assert stored.payload == PAYLOAD


def test_duplicate_provider_dedupe_key_raises_integrity_error(session: Session):
    first = create_event(session, make_event())

    with pytest.raises(IntegrityError):
        create_event(session, make_event(payload=b"different bytes"))

    # The repository rolled back, so the session is still usable and the first
    # row is untouched.
    stored = get_event_by_dedupe_key(session, "github", "id:delivery-1")
    assert stored is not None
    assert stored.id == first.id
    assert stored.payload == PAYLOAD


def test_different_providers_can_use_same_delivery_id(session: Session):
    github = create_event(session, make_event(provider="github"))
    generic = create_event(session, make_event(provider="generic"))

    assert github.id != generic.id
    assert session.scalar(select(func.count()).select_from(Event)) == 2


def test_get_event_by_dedupe_key_returns_existing_event(session: Session, session_factory):
    created = create_event(session, make_event())

    with session_factory() as fresh_session:
        found = get_event_by_dedupe_key(fresh_session, "github", "id:delivery-1")

    assert found is not None
    assert found.id == created.id
    assert found.dedupe_basis is DedupeBasis.DELIVERY_ID
    assert found.delivery_id == "delivery-1"


def test_get_event_by_dedupe_key_scopes_to_provider(session: Session):
    create_event(session, make_event(provider="github"))

    assert get_event_by_dedupe_key(session, "generic", "id:delivery-1") is None
    assert get_event_by_dedupe_key(session, "github", "id:missing") is None


def test_unrelated_integrity_error_is_not_swallowed(session: Session):
    bad = make_event(dedupe_key="id:bad", attempt_count=-1)

    with pytest.raises(IntegrityError):
        create_event(session, bad)

    assert get_event_by_dedupe_key(session, "github", "id:bad") is None


def test_list_events_returns_newest_first(session: Session):
    oldest = store_event(
        session,
        dedupe_key="id:1",
        delivery_id="delivery-1",
        received_at=BASE_TIME,
    )
    middle = store_event(
        session,
        dedupe_key="id:2",
        delivery_id="delivery-2",
        received_at=BASE_TIME + timedelta(seconds=1),
    )
    newest = store_event(
        session,
        dedupe_key="id:3",
        delivery_id="delivery-3",
        received_at=BASE_TIME + timedelta(seconds=2),
    )

    events, total = list_events(session)

    assert [event.id for event in events] == [newest.id, middle.id, oldest.id]
    assert total == 3


def test_list_events_orders_equal_timestamps_by_descending_id(session: Session):
    first = store_event(
        session,
        dedupe_key="id:1",
        delivery_id="delivery-1",
        received_at=BASE_TIME,
    )
    second = store_event(
        session,
        dedupe_key="id:2",
        delivery_id="delivery-2",
        received_at=BASE_TIME,
    )

    events, _ = list_events(session)

    assert [event.id for event in events] == [second.id, first.id]


def test_list_events_filters_by_status(session: Session):
    store_event(
        session,
        dedupe_key="id:received",
        delivery_id="delivery-received",
        status=EventStatus.RECEIVED,
    )
    done = store_event(
        session,
        dedupe_key="id:done",
        delivery_id="delivery-done",
        status=EventStatus.DONE,
    )
    store_event(
        session,
        dedupe_key="id:dead",
        delivery_id="delivery-dead",
        status=EventStatus.DEAD,
    )

    events, total = list_events(session, status=EventStatus.DONE)

    assert [event.id for event in events] == [done.id]
    assert total == 1


def test_list_events_filters_by_provider_case_insensitively(session: Session):
    github = store_event(
        session,
        provider="github",
        dedupe_key="id:github",
        delivery_id="delivery-github",
    )
    store_event(
        session,
        provider="generic",
        dedupe_key="id:generic",
        delivery_id="delivery-generic",
    )

    events, total = list_events(session, provider="GitHub")

    assert [event.id for event in events] == [github.id]
    assert total == 1


def test_list_events_filters_by_event_type(session: Session):
    push = store_event(
        session,
        dedupe_key="id:push",
        delivery_id="delivery-push",
        event_type="push",
    )
    store_event(
        session,
        dedupe_key="id:ping",
        delivery_id="delivery-ping",
        event_type="ping",
    )

    events, total = list_events(session, event_type="push")

    assert [event.id for event in events] == [push.id]
    assert total == 1


def test_list_events_filters_by_delivery_id(session: Session):
    target = store_event(
        session,
        dedupe_key="id:a",
        delivery_id="delivery-a",
    )
    store_event(
        session,
        dedupe_key="id:b",
        delivery_id="delivery-b",
    )

    events, total = list_events(session, delivery_id="delivery-a")

    assert [event.id for event in events] == [target.id]
    assert total == 1


def test_list_events_combines_filters_with_and(session: Session):
    target = store_event(
        session,
        provider="github",
        dedupe_key="id:a",
        delivery_id="delivery-a",
        event_type="push",
        status=EventStatus.DONE,
    )
    # Each of these matches all but one predicate.
    store_event(
        session,
        provider="generic",
        dedupe_key="id:a",
        delivery_id="delivery-a",
        event_type="push",
        status=EventStatus.DONE,
    )
    store_event(
        session,
        provider="github",
        dedupe_key="id:b",
        delivery_id="delivery-b",
        event_type="push",
        status=EventStatus.DONE,
    )
    store_event(
        session,
        provider="github",
        dedupe_key="id:c",
        delivery_id="delivery-c",
        event_type="ping",
        status=EventStatus.DONE,
    )
    store_event(
        session,
        provider="github",
        dedupe_key="id:d",
        delivery_id="delivery-d",
        event_type="push",
        status=EventStatus.FAILED,
    )

    events, total = list_events(
        session,
        status=EventStatus.DONE,
        provider="github",
        event_type="push",
        delivery_id="delivery-a",
    )

    assert [event.id for event in events] == [target.id]
    assert total == 1


def test_list_events_applies_limit_and_offset(session: Session):
    store_event(
        session,
        dedupe_key="id:1",
        delivery_id="delivery-1",
        received_at=BASE_TIME,
    )
    second = store_event(
        session,
        dedupe_key="id:2",
        delivery_id="delivery-2",
        received_at=BASE_TIME + timedelta(seconds=1),
    )
    store_event(
        session,
        dedupe_key="id:3",
        delivery_id="delivery-3",
        received_at=BASE_TIME + timedelta(seconds=2),
    )

    events, total = list_events(session, limit=1, offset=1)

    assert [event.id for event in events] == [second.id]
    assert total == 3


def test_list_events_total_counts_all_matches_before_pagination(session: Session):
    for index in range(5):
        store_event(
            session,
            dedupe_key=f"id:{index}",
            delivery_id=f"delivery-{index}",
            received_at=BASE_TIME + timedelta(seconds=index),
        )

    events, total = list_events(session, limit=2)

    assert len(events) == 2
    assert total == 5


def test_list_events_returns_empty_page_when_nothing_matches(session: Session):
    store_event(
        session,
        dedupe_key="id:received",
        delivery_id="delivery-received",
        status=EventStatus.RECEIVED,
    )

    events, total = list_events(session, status=EventStatus.DEAD)

    assert events == []
    assert total == 0


def test_list_events_does_not_load_payload_or_attempt_history(
    session: Session,
    session_factory,
):
    event = store_event(
        session,
        dedupe_key="id:1",
        delivery_id="delivery-1",
    )
    session.add(
        Attempt(
            event_id=event.id,
            cycle=1,
            attempt_number=1,
            outcome=AttemptOutcome.SUCCESS,
            started_at=BASE_TIME,
            finished_at=BASE_TIME,
        )
    )
    session.commit()

    with session_factory() as fresh_session:
        events, _ = list_events(fresh_session)
        unloaded = inspect(events[0]).unloaded

    assert "payload" in unloaded
    assert "attempts" in unloaded


def test_get_event_returns_none_for_unknown_id(session: Session):
    assert get_event(session, 999_999) is None


def test_get_event_loads_attempts_in_cycle_and_attempt_order(
    session: Session,
    session_factory,
):
    event = store_event(
        session,
        dedupe_key="id:1",
        delivery_id="delivery-1",
    )
    session.add_all(
        [
            Attempt(
                event_id=event.id,
                cycle=2,
                attempt_number=1,
                outcome=AttemptOutcome.RUNNING,
                started_at=BASE_TIME,
            ),
            Attempt(
                event_id=event.id,
                cycle=1,
                attempt_number=2,
                outcome=AttemptOutcome.FAILED,
                started_at=BASE_TIME,
            ),
            Attempt(
                event_id=event.id,
                cycle=1,
                attempt_number=1,
                outcome=AttemptOutcome.SUCCESS,
                started_at=BASE_TIME,
                finished_at=BASE_TIME,
            ),
        ]
    )
    session.commit()

    with session_factory() as fresh_session:
        loaded = get_event(fresh_session, event.id)

    assert loaded is not None
    assert loaded.id == event.id
    # Accessing attempts after the session closed proves they were eager-loaded.
    assert [(attempt.cycle, attempt.attempt_number) for attempt in loaded.attempts] == [
        (1, 1),
        (1, 2),
        (2, 1),
    ]
