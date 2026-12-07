"""Event API: authentication, listing, detail and replay."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.main import create_app
from app.models import Attempt, AttemptOutcome, DedupeBasis, Event, EventStatus
from app.repositories.events import create_event
from app.services.handlers import build_default_registry
from app.worker.loop import run_once

PAYLOAD = b'{"ref":"refs/heads/main"}'
PAYLOAD_SHA256 = hashlib.sha256(PAYLOAD).hexdigest()
NOW = datetime(2026, 1, 1, 12, 0, 0)

# The detail route is exercised without a matching row on purpose: authentication
# is attached to the router, so a 401 must win over the eventual 404.
EVENT_ENDPOINTS = ("/events", "/events/1")

LIST_ONLY_ABSENT = frozenset(
    {"payload", "headers", "source_ip", "dedupe_key", "worker_id", "claimed_at"}
)

DETAIL_FIELDS = frozenset(
    {
        "id",
        "provider",
        "event_type",
        "dedupe_basis",
        "delivery_id",
        "status",
        "attempt_count",
        "cycle",
        "next_attempt_at",
        "claimed_at",
        "worker_id",
        "last_error",
        "completed_at",
        "payload",
        "payload_sha256",
        "headers",
        "content_type",
        "source_ip",
        "signature_valid",
        "received_at",
        "created_at",
        "updated_at",
        "attempts",
    }
)

ATTEMPT_FIELDS = frozenset(
    {
        "id",
        "cycle",
        "attempt_number",
        "outcome",
        "started_at",
        "finished_at",
        "worker_id",
        "error_type",
        "error_message",
    }
)


def auth_headers(settings: Settings) -> dict[str, str]:
    """Build the admin Authorization header from the configured test token."""
    token = settings.admin_token.get_secret_value()
    return {"Authorization": f"Bearer {token}"}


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
        "content_type": "application/json",
        "source_ip": "203.0.113.7",
        "signature_valid": True,
        "received_at": NOW,
    }
    values.update(overrides)
    return Event(**values)


def store_event(session: Session, **overrides: object) -> Event:
    """Persist one event through the repository's write path."""
    return create_event(session, make_event(**overrides))


def store_dead_event(session: Session, **overrides: object) -> Event:
    """Persist a terminal event that replay is allowed to restart."""
    values: dict[str, object] = {
        "status": EventStatus.DEAD,
        "cycle": 2,
        "attempt_count": 3,
        "completed_at": NOW,
        "last_error": "handler exploded",
        "next_attempt_at": None,
    }
    values.update(overrides)
    return store_event(session, **values)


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
        "outcome": AttemptOutcome.SUCCESS,
        "started_at": NOW,
        "finished_at": NOW,
        "worker_id": "worker-1",
    }
    values.update(overrides)
    return Attempt(**values)


@pytest.mark.parametrize("path", EVENT_ENDPOINTS)
def test_events_requires_an_authorization_header(client: TestClient, path: str):
    response = client.get(path)

    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("path", EVENT_ENDPOINTS)
def test_events_rejects_an_incorrect_bearer_token(client: TestClient, path: str):
    response = client.get(path, headers={"Authorization": "Bearer not-the-admin-token"})

    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}


@pytest.mark.parametrize("path", EVENT_ENDPOINTS)
def test_events_rejects_a_non_bearer_scheme(client: TestClient, path: str):
    response = client.get(path, headers={"Authorization": "Basic dXNlcjpwYXNz"})

    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}


def test_events_rejects_a_non_ascii_credential_without_raising(client: TestClient):
    """Non-ASCII header bytes must be a plain 401, never an exception.

    ``secrets.compare_digest`` needs bytes for non-ASCII input, so this proves
    the dependency encodes the credential before comparing instead of raising
    on a unicode/bytes mismatch.
    """
    response = client.get(
        "/events",
        headers={"Authorization": b"Bearer caf\xc3\xa9"},
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}


def test_list_events_allows_a_valid_bearer_token(client: TestClient, settings: Settings):
    response = client.get("/events", headers=auth_headers(settings))

    assert response.status_code == 200


def test_get_event_allows_a_valid_bearer_token(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    event = store_event(session)

    response = client.get(f"/events/{event.id}", headers=auth_headers(settings))

    assert response.status_code == 200
    assert response.json()["id"] == event.id


@pytest.mark.parametrize("path", EVENT_ENDPOINTS)
def test_events_fail_closed_when_the_admin_token_is_unconfigured(
    settings: Settings,
    path: str,
):
    # Settings validation normally rejects a missing token at startup, so bypass
    # it deliberately to model a process whose configuration was assembled
    # incorrectly. The dependency must never fall back to unauthenticated access.
    unconfigured = settings.model_copy(update={"admin_token": None})

    with TestClient(create_app(unconfigured)) as unconfigured_client:
        response = unconfigured_client.get(path, headers=auth_headers(settings))

    assert response.status_code == 503
    assert response.json() == {"detail": "authentication not configured"}


def test_authentication_precedes_query_parameter_validation(client: TestClient):
    response = client.get("/events", params={"status": "bogus", "limit": 0})

    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}


def test_list_events_returns_the_response_envelope(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    event = store_event(session)

    response = client.get("/events", headers=auth_headers(settings))

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"items", "total", "limit", "offset"}
    assert body["total"] == 1
    assert body["limit"] == 50
    assert body["offset"] == 0
    assert [item["id"] for item in body["items"]] == [event.id]


def test_list_events_returns_events_newest_first(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    oldest = store_event(
        session,
        dedupe_key="id:1",
        delivery_id="delivery-1",
        received_at=NOW,
    )
    middle = store_event(
        session,
        dedupe_key="id:2",
        delivery_id="delivery-2",
        received_at=NOW + timedelta(seconds=1),
    )
    newest = store_event(
        session,
        dedupe_key="id:3",
        delivery_id="delivery-3",
        received_at=NOW + timedelta(seconds=2),
    )

    body = client.get("/events", headers=auth_headers(settings)).json()

    assert [item["id"] for item in body["items"]] == [newest.id, middle.id, oldest.id]


def test_list_events_breaks_equal_timestamps_by_descending_id(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    first = store_event(session, dedupe_key="id:1", delivery_id="delivery-1")
    second = store_event(session, dedupe_key="id:2", delivery_id="delivery-2")

    body = client.get("/events", headers=auth_headers(settings)).json()

    assert [item["id"] for item in body["items"]] == [second.id, first.id]


def test_list_events_filters_by_status(
    client: TestClient,
    session: Session,
    settings: Settings,
):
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

    body = client.get(
        "/events",
        params={"status": "done"},
        headers=auth_headers(settings),
    ).json()

    assert [item["id"] for item in body["items"]] == [done.id]
    assert body["total"] == 1


def test_list_events_filters_by_provider_case_insensitively(
    client: TestClient,
    session: Session,
    settings: Settings,
):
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

    body = client.get(
        "/events",
        params={"provider": "GitHub"},
        headers=auth_headers(settings),
    ).json()

    assert [item["id"] for item in body["items"]] == [github.id]
    assert body["total"] == 1


def test_list_events_filters_by_event_type(
    client: TestClient,
    session: Session,
    settings: Settings,
):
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

    body = client.get(
        "/events",
        params={"event_type": "push"},
        headers=auth_headers(settings),
    ).json()

    assert [item["id"] for item in body["items"]] == [push.id]
    assert body["total"] == 1


def test_list_events_filters_by_delivery_id(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    target = store_event(session, dedupe_key="id:a", delivery_id="delivery-a")
    store_event(session, dedupe_key="id:b", delivery_id="delivery-b")

    body = client.get(
        "/events",
        params={"delivery_id": "delivery-a"},
        headers=auth_headers(settings),
    ).json()

    assert [item["id"] for item in body["items"]] == [target.id]
    assert body["total"] == 1


def test_list_events_combines_filters_with_and(
    client: TestClient,
    session: Session,
    settings: Settings,
):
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

    body = client.get(
        "/events",
        params={
            "status": "done",
            "provider": "github",
            "event_type": "push",
            "delivery_id": "delivery-a",
        },
        headers=auth_headers(settings),
    ).json()

    assert [item["id"] for item in body["items"]] == [target.id]
    assert body["total"] == 1


def test_list_events_applies_limit_and_offset(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    store_event(
        session,
        dedupe_key="id:1",
        delivery_id="delivery-1",
        received_at=NOW,
    )
    second = store_event(
        session,
        dedupe_key="id:2",
        delivery_id="delivery-2",
        received_at=NOW + timedelta(seconds=1),
    )
    store_event(
        session,
        dedupe_key="id:3",
        delivery_id="delivery-3",
        received_at=NOW + timedelta(seconds=2),
    )

    body = client.get(
        "/events",
        params={"limit": 1, "offset": 1},
        headers=auth_headers(settings),
    ).json()

    assert [item["id"] for item in body["items"]] == [second.id]
    assert body["limit"] == 1
    assert body["offset"] == 1
    assert body["total"] == 3


def test_list_events_total_counts_all_matches_before_pagination(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    for index in range(5):
        store_event(
            session,
            dedupe_key=f"id:{index}",
            delivery_id=f"delivery-{index}",
            received_at=NOW + timedelta(seconds=index),
        )

    body = client.get(
        "/events",
        params={"limit": 2},
        headers=auth_headers(settings),
    ).json()

    assert len(body["items"]) == 2
    assert body["total"] == 5


def test_list_events_returns_an_empty_page_when_nothing_matches(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    store_event(
        session,
        dedupe_key="id:received",
        delivery_id="delivery-received",
        status=EventStatus.RECEIVED,
    )

    body = client.get(
        "/events",
        params={"status": "dead"},
        headers=auth_headers(settings),
    ).json()

    assert body["items"] == []
    assert body["total"] == 0


@pytest.mark.parametrize(
    "params",
    [
        {"status": "bogus"},
        {"limit": 0},
        {"limit": 101},
        {"offset": -1},
    ],
)
def test_list_events_rejects_invalid_parameters(
    client: TestClient,
    settings: Settings,
    params: dict[str, object],
):
    response = client.get("/events", params=params, headers=auth_headers(settings))

    assert response.status_code == 422


def test_list_items_omit_detail_only_fields(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    store_event(session, claimed_at=NOW, worker_id="worker-1")

    item = client.get("/events", headers=auth_headers(settings)).json()["items"][0]

    assert LIST_ONLY_ABSENT.isdisjoint(item)


def test_get_event_returns_the_complete_detail(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    event = store_event(
        session,
        status=EventStatus.FAILED,
        attempt_count=1,
        next_attempt_at=NOW + timedelta(seconds=5),
        last_error="handler exploded",
        headers={"x-github-event": "push"},
    )
    session.add(
        make_attempt(
            event.id,
            cycle=1,
            attempt_number=1,
            outcome=AttemptOutcome.FAILED,
            finished_at=NOW + timedelta(seconds=1),
            error_type="RuntimeError",
            error_message="handler exploded",
        )
    )
    session.commit()

    response = client.get(f"/events/{event.id}", headers=auth_headers(settings))

    assert response.status_code == 200
    body = response.json()
    assert set(body) == DETAIL_FIELDS
    assert body["id"] == event.id
    assert body["provider"] == "github"
    assert body["event_type"] == "push"
    assert body["dedupe_basis"] == "delivery_id"
    assert body["delivery_id"] == "delivery-1"
    assert body["status"] == "failed"
    assert body["attempt_count"] == 1
    assert body["cycle"] == 1
    assert body["next_attempt_at"] == "2026-01-01T12:00:05"
    assert body["claimed_at"] is None
    assert body["worker_id"] is None
    assert body["last_error"] == "handler exploded"
    assert body["completed_at"] is None
    assert body["received_at"] == "2026-01-01T12:00:00"


def test_get_event_includes_payload_metadata(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    event = store_event(session, headers={"x-github-event": "push"})

    body = client.get(f"/events/{event.id}", headers=auth_headers(settings)).json()

    assert body["payload"] == PAYLOAD.decode("utf-8")
    assert body["payload_sha256"] == PAYLOAD_SHA256
    assert body["headers"] == {"x-github-event": "push"}
    assert body["content_type"] == "application/json"
    assert body["source_ip"] == "203.0.113.7"
    assert body["signature_valid"] is True


def test_get_event_does_not_expose_the_dedupe_key(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    event = store_event(session)

    body = client.get(f"/events/{event.id}", headers=auth_headers(settings)).json()

    assert "dedupe_key" not in body


def test_get_event_includes_attempt_history(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    event = store_event(session)
    session.add(make_attempt(event.id, cycle=1, attempt_number=1))
    session.commit()

    attempts = client.get(
        f"/events/{event.id}",
        headers=auth_headers(settings),
    ).json()["attempts"]

    assert len(attempts) == 1
    assert set(attempts[0]) == ATTEMPT_FIELDS
    assert attempts[0]["cycle"] == 1
    assert attempts[0]["attempt_number"] == 1
    assert attempts[0]["outcome"] == "success"
    assert attempts[0]["worker_id"] == "worker-1"


def test_get_event_orders_attempts_by_cycle_and_attempt_number(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    event = store_event(session)
    session.add_all(
        [
            make_attempt(
                event.id,
                cycle=2,
                attempt_number=1,
                outcome=AttemptOutcome.RUNNING,
                finished_at=None,
            ),
            make_attempt(
                event.id,
                cycle=1,
                attempt_number=2,
                outcome=AttemptOutcome.FAILED,
                error_type="RuntimeError",
            ),
            make_attempt(event.id, cycle=1, attempt_number=1),
        ]
    )
    session.commit()

    attempts = client.get(
        f"/events/{event.id}",
        headers=auth_headers(settings),
    ).json()["attempts"]

    assert [(attempt["cycle"], attempt["attempt_number"]) for attempt in attempts] == [
        (1, 1),
        (1, 2),
        (2, 1),
    ]


def test_get_event_replaces_invalid_utf8_bytes_in_the_payload(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    raw = b"caf\xe9"
    event = store_event(
        session,
        payload=raw,
        payload_sha256=hashlib.sha256(raw).hexdigest(),
    )

    body = client.get(f"/events/{event.id}", headers=auth_headers(settings)).json()

    assert body["payload"] == "caf�"


def test_get_event_payload_sha256_matches_the_original_bytes(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    raw = b"caf\xe9"
    digest = hashlib.sha256(raw).hexdigest()
    event = store_event(session, payload=raw, payload_sha256=digest)

    body = client.get(f"/events/{event.id}", headers=auth_headers(settings)).json()

    assert body["payload_sha256"] == digest
    # The digest describes the stored bytes, not the replacement-decoded text.
    assert body["payload_sha256"] != hashlib.sha256(
        body["payload"].encode("utf-8")
    ).hexdigest()


def test_get_event_returns_404_for_unknown_id(client: TestClient, settings: Settings):
    response = client.get("/events/999999", headers=auth_headers(settings))

    assert response.status_code == 404
    assert response.json() == {"detail": "not found"}


def test_replay_requires_an_authorization_header(
    client: TestClient,
    session: Session,
):
    event = store_dead_event(session)

    response = client.post(f"/events/{event.id}/replay")

    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}
    assert response.headers["www-authenticate"] == "Bearer"


def test_replay_rejects_an_incorrect_bearer_token(
    client: TestClient,
    session: Session,
):
    event = store_dead_event(session)

    response = client.post(
        f"/events/{event.id}/replay",
        headers={"Authorization": "Bearer not-the-admin-token"},
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}


def test_replay_rejects_a_non_bearer_scheme(
    client: TestClient,
    session: Session,
):
    event = store_dead_event(session)

    response = client.post(
        f"/events/{event.id}/replay",
        headers={"Authorization": "Basic dXNlcjpwYXNz"},
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}


def test_replay_authenticates_before_path_validation(client: TestClient):
    response = client.post("/events/not-an-int/replay")

    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}


def test_replay_rejects_a_non_integer_event_id(
    client: TestClient,
    settings: Settings,
):
    response = client.post(
        "/events/not-an-int/replay",
        headers=auth_headers(settings),
    )

    assert response.status_code == 422


def test_replay_returns_202_and_the_new_cycle(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    event = store_dead_event(session)

    response = client.post(
        f"/events/{event.id}/replay",
        headers=auth_headers(settings),
    )

    assert response.status_code == 202
    assert response.json() == {
        "event_id": event.id,
        "status": "received",
        "cycle": 3,
    }


def test_replay_returns_404_for_an_unknown_event(
    client: TestClient,
    settings: Settings,
):
    response = client.post(
        "/events/999999/replay",
        headers=auth_headers(settings),
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "not found"}


@pytest.mark.parametrize(
    "status",
    [
        EventStatus.RECEIVED,
        EventStatus.PROCESSING,
        EventStatus.DONE,
        EventStatus.FAILED,
    ],
)
def test_replay_returns_409_for_non_dead_events(
    client: TestClient,
    session: Session,
    settings: Settings,
    status: EventStatus,
):
    event = store_dead_event(session, status=status)

    response = client.post(
        f"/events/{event.id}/replay",
        headers=auth_headers(settings),
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "event is not dead"}

    body = client.get(f"/events/{event.id}", headers=auth_headers(settings)).json()
    assert body["status"] == status.value
    assert body["cycle"] == 2
    assert body["attempt_count"] == 3


def test_replay_detail_shows_the_new_cycle_and_preserved_history(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    event = store_dead_event(session)
    session.add_all(
        [
            make_attempt(
                event.id,
                cycle=1,
                attempt_number=1,
                outcome=AttemptOutcome.FAILED,
            ),
            make_attempt(
                event.id,
                cycle=1,
                attempt_number=2,
                outcome=AttemptOutcome.FAILED,
            ),
            make_attempt(
                event.id,
                cycle=2,
                attempt_number=1,
                outcome=AttemptOutcome.FAILED,
            ),
        ]
    )
    session.commit()

    response = client.post(
        f"/events/{event.id}/replay",
        headers=auth_headers(settings),
    )
    assert response.status_code == 202

    body = client.get(f"/events/{event.id}", headers=auth_headers(settings)).json()

    assert body["status"] == "received"
    assert body["cycle"] == 3
    assert body["attempt_count"] == 0
    assert body["completed_at"] is None
    assert body["last_error"] is None
    assert body["claimed_at"] is None
    assert body["worker_id"] is None
    assert body["next_attempt_at"] is not None
    assert [
        (attempt["cycle"], attempt["attempt_number"], attempt["outcome"])
        for attempt in body["attempts"]
    ] == [(1, 1, "failed"), (1, 2, "failed"), (2, 1, "failed")]


def test_replayed_event_is_claimed_and_processed_as_the_new_cycle(
    client: TestClient,
    session: Session,
    session_factory: sessionmaker[Session],
    settings: Settings,
):
    event = store_dead_event(session, event_type="ping")
    session.add(
        make_attempt(
            event.id,
            cycle=2,
            attempt_number=1,
            outcome=AttemptOutcome.FAILED,
        )
    )
    session.commit()

    response = client.post(
        f"/events/{event.id}/replay",
        headers=auth_headers(settings),
    )
    assert response.status_code == 202
    assert response.json()["cycle"] == 3

    assert run_once(session_factory, build_default_registry(), settings=settings) is True

    body = client.get(f"/events/{event.id}", headers=auth_headers(settings)).json()

    assert body["status"] == "done"
    assert body["attempt_count"] == 1
    assert [
        (attempt["cycle"], attempt["attempt_number"], attempt["outcome"])
        for attempt in body["attempts"]
    ] == [(2, 1, "failed"), (3, 1, "success")]
