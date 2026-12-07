"""Webhook HTTP edge: body cap, authentication, status mapping and dedupe."""

from __future__ import annotations

import hashlib
import hmac

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.main import create_app
from app.models import Event


def sign(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def github_headers(
    body: bytes,
    settings: Settings,
    *,
    delivery_id: str | None = "delivery-1",
    signature: str | None = None,
) -> dict[str, str]:
    secret = settings.provider_secrets["github"].get_secret_value()
    headers = {
        "Content-Type": "application/json",
        "X-GitHub-Event": "push",
        "X-Hub-Signature-256": (
            signature if signature is not None else sign(body, secret)
        ),
    }
    if delivery_id is not None:
        headers["X-GitHub-Delivery"] = delivery_id
    return headers


def event_count(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(Event)) or 0


def test_webhook_accepts_valid_delivery(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    body = b'{"action":"opened"}'

    response = client.post(
        "/webhooks/GitHub",
        content=body,
        headers=github_headers(body, settings),
    )

    assert response.status_code == 202
    payload = response.json()
    assert isinstance(payload["event_id"], int)
    assert payload["status"] == "received"
    assert payload["duplicate"] is False

    event = session.get(Event, payload["event_id"])
    assert event is not None
    assert event.provider == "github"
    assert event.payload == body
    assert event.signature_valid is True


def test_webhook_returns_202_for_duplicate(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    first_body = b'{"first":true}'
    first = client.post(
        "/webhooks/github",
        content=first_body,
        headers=github_headers(first_body, settings),
    )
    second_body = b'{"second":true}'
    second = client.post(
        "/webhooks/github",
        content=second_body,
        headers=github_headers(second_body, settings),
    )

    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["duplicate"] is False
    assert second.json()["duplicate"] is True
    assert second.json()["event_id"] == first.json()["event_id"]
    assert event_count(session) == 1


def test_unknown_provider_and_invalid_signature_share_401(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    body = b'{"a":1}'
    bad_signature = "sha256=" + "0" * 64

    unknown = client.post(
        "/webhooks/stripe",
        content=body,
        headers={"X-Hub-Signature-256": bad_signature},
    )
    invalid = client.post(
        "/webhooks/github",
        content=body,
        headers=github_headers(body, settings, signature=bad_signature),
    )

    assert unknown.status_code == 401
    assert invalid.status_code == 401
    assert unknown.json() == invalid.json() == {"detail": "unauthorized"}
    assert event_count(session) == 0


def test_missing_signature_is_401(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    body = b'{"a":1}'
    headers = github_headers(body, settings)
    del headers["X-Hub-Signature-256"]

    response = client.post("/webhooks/github", content=body, headers=headers)

    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}
    assert event_count(session) == 0


def test_missing_delivery_id_in_strict_mode_is_400(
    settings: Settings,
    session: Session,
):
    strict_settings = settings.model_copy(update={"dedupe_fallback": "none"})
    body = b'{"a":1}'
    headers = github_headers(body, strict_settings, delivery_id=None)

    with TestClient(create_app(strict_settings)) as strict_client:
        response = strict_client.post(
            "/webhooks/github",
            content=body,
            headers=headers,
        )

    assert response.status_code == 400
    assert response.json() == {"detail": "bad request"}
    assert event_count(session) == 0


def test_overlong_delivery_id_is_400(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    body = b'{"a":1}'
    headers = github_headers(body, settings, delivery_id="x" * 253)

    response = client.post("/webhooks/github", content=body, headers=headers)

    assert response.status_code == 400
    assert response.json() == {"detail": "bad request"}
    assert event_count(session) == 0


def test_maximum_length_delivery_id_is_accepted(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    body = b'{"a":1}'
    headers = github_headers(body, settings, delivery_id="x" * 252)

    response = client.post("/webhooks/github", content=body, headers=headers)

    assert response.status_code == 202
    assert event_count(session) == 1


def test_body_over_cap_is_413(settings: Settings, session: Session):
    small_settings = settings.model_copy(update={"max_body_bytes": 10})
    body = b"x" * 11

    with TestClient(create_app(small_settings)) as small_client:
        response = small_client.post(
            "/webhooks/github",
            content=body,
            headers={"X-GitHub-Delivery": "delivery-1"},
        )

    assert response.status_code == 413
    assert event_count(session) == 0


def test_chunked_body_over_cap_is_413(settings: Settings, session: Session):
    small_settings = settings.model_copy(update={"max_body_bytes": 10})

    def chunks():
        yield b"0123456789"
        yield b"0123456789"

    with TestClient(create_app(small_settings)) as small_client:
        response = small_client.post(
            "/webhooks/github",
            content=chunks(),
            headers={"X-GitHub-Delivery": "delivery-1"},
        )

    assert response.status_code == 413
    assert event_count(session) == 0


def test_body_exactly_at_cap_is_accepted(settings: Settings, session: Session):
    small_settings = settings.model_copy(update={"max_body_bytes": 10})
    body = b"x" * 10

    with TestClient(create_app(small_settings)) as small_client:
        response = small_client.post(
            "/webhooks/github",
            content=body,
            headers=github_headers(body, small_settings),
        )

    assert response.status_code == 202
    assert event_count(session) == 1


def test_oversized_body_from_unknown_provider_is_413(
    settings: Settings,
    session: Session,
):
    """The body cap runs before provider resolution, so it wins over the 401.

    An unknown provider would otherwise receive the uniform ``401``; seeing
    ``413`` here proves the size check happens first.
    """
    small_settings = settings.model_copy(update={"max_body_bytes": 10})
    body = b"x" * 11

    with TestClient(create_app(small_settings)) as small_client:
        response = small_client.post("/webhooks/stripe", content=body)

    assert response.status_code == 413
    assert response.json() == {"detail": "payload too large"}
    assert event_count(session) == 0


def test_invalid_json_is_stored_without_parsing(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    body = b"this is not json"

    response = client.post(
        "/webhooks/github",
        content=body,
        headers=github_headers(body, settings),
    )

    assert response.status_code == 202
    event = session.get(Event, response.json()["event_id"])
    assert event is not None
    assert event.payload == body


def test_webhook_redacts_sensitive_headers(
    client: TestClient,
    session: Session,
    settings: Settings,
):
    body = b'{"a":1}'
    headers = github_headers(body, settings)
    headers["Authorization"] = "Bearer top-secret"

    response = client.post("/webhooks/github", content=body, headers=headers)

    assert response.status_code == 202
    event = session.get(Event, response.json()["event_id"])
    assert event is not None
    assert event.headers["authorization"] == "[REDACTED]"
    assert "top-secret" not in repr(event.headers)
