"""Ingestion: authentication, persistence, dedupe and header redaction."""

from __future__ import annotations

import hashlib
import hmac
import logging

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.models import DedupeBasis, Event, EventStatus
from app.services.ingest import IngestOutcome, IngestResult, ingest_delivery


def github_secret(settings: Settings) -> str:
    return settings.provider_secrets["github"].get_secret_value()


def sign(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def github_headers(
    body: bytes,
    secret: str,
    *,
    delivery_id: str | None = "delivery-1",
    event_type: str | None = "pull_request",
) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "X-Hub-Signature-256": sign(body, secret),
    }
    if delivery_id is not None:
        headers["X-GitHub-Delivery"] = delivery_id
    if event_type is not None:
        headers["X-GitHub-Event"] = event_type
    return headers


def run_ingest(
    session: Session,
    settings: Settings,
    body: bytes,
    headers: dict[str, str],
    *,
    provider_name: str = "github",
    source_ip: str | None = "203.0.113.5",
) -> IngestResult:
    return ingest_delivery(
        provider_name=provider_name,
        body=body,
        headers=headers,
        source_ip=source_ip,
        session=session,
        settings=settings,
    )


def event_count(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(Event)) or 0


def test_ingest_stores_valid_delivery(
    session: Session,
    session_factory: sessionmaker[Session],
    settings: Settings,
):
    body = b'{"action":"opened","number":1}'
    headers = github_headers(body, github_secret(settings))

    result = run_ingest(session, settings, body, headers, provider_name="GitHub")

    assert result.outcome is IngestOutcome.CREATED
    assert result.event_id is not None
    assert result.duplicate is False
    assert result.status is EventStatus.RECEIVED

    with session_factory() as fresh_session:
        event = fresh_session.get(Event, result.event_id)
        assert event is not None
        assert event.provider == "github"
        assert event.dedupe_key == "id:delivery-1"
        assert event.dedupe_basis is DedupeBasis.DELIVERY_ID
        assert event.delivery_id == "delivery-1"
        assert event.event_type == "pull_request"
        assert event.payload == body
        assert event.payload_sha256 == hashlib.sha256(body).hexdigest()
        assert event.signature_valid is True
        assert event.source_ip == "203.0.113.5"
        assert event.content_type == "application/json"
        assert event.status is EventStatus.RECEIVED
        assert event.headers["x-github-delivery"] == "delivery-1"
        assert event.headers["content-type"] == "application/json"


def test_ingest_preserves_exact_payload_bytes(
    session: Session,
    session_factory: sessionmaker[Session],
    settings: Settings,
):
    body = b"\x00\xff\xfe binary \x80\n"
    headers = github_headers(body, github_secret(settings))

    result = run_ingest(session, settings, body, headers)

    assert result.outcome is IngestOutcome.CREATED
    with session_factory() as fresh_session:
        event = fresh_session.get(Event, result.event_id)
        assert event is not None
        assert event.payload == body
        assert event.payload_sha256 == hashlib.sha256(body).hexdigest()


def test_ingest_rejects_invalid_signature(session: Session, settings: Settings):
    body = b'{"a":1}'
    headers = github_headers(body, github_secret(settings))
    headers["X-Hub-Signature-256"] = "sha256=" + "0" * 64

    result = run_ingest(session, settings, body, headers)

    assert result.outcome is IngestOutcome.INVALID_SIGNATURE
    assert result.event_id is None
    assert event_count(session) == 0


def test_ingest_rejects_missing_signature_header(session: Session, settings: Settings):
    body = b'{"a":1}'
    headers = github_headers(body, github_secret(settings))
    del headers["X-Hub-Signature-256"]

    result = run_ingest(session, settings, body, headers)

    assert result.outcome is IngestOutcome.INVALID_SIGNATURE
    assert result.event_id is None
    assert event_count(session) == 0


def test_ingest_rejects_unknown_provider(session: Session, settings: Settings):
    result = run_ingest(session, settings, b"{}", {}, provider_name="stripe")

    assert result.outcome is IngestOutcome.UNKNOWN_PROVIDER
    assert result.event_id is None
    assert event_count(session) == 0


def test_ingest_rejects_missing_provider_secret(session: Session, settings: Settings):
    no_secret = settings.model_copy(update={"provider_secrets": {}})
    body = b'{"a":1}'
    headers = github_headers(body, "any-secret")

    result = run_ingest(session, no_secret, body, headers)

    assert result.outcome is IngestOutcome.INVALID_SIGNATURE
    assert result.event_id is None
    assert event_count(session) == 0


def test_ingest_rejects_missing_delivery_id_in_strict_mode(
    session: Session,
    settings: Settings,
):
    strict_settings = settings.model_copy(update={"dedupe_fallback": "none"})
    body = b'{"a":1}'
    headers = github_headers(
        body,
        github_secret(strict_settings),
        delivery_id=None,
    )

    result = run_ingest(session, strict_settings, body, headers)

    assert result.outcome is IngestOutcome.MISSING_DEDUPE_IDENTITY
    assert result.event_id is None
    assert event_count(session) == 0


def test_ingest_returns_duplicate_for_same_delivery_id(
    session: Session,
    session_factory: sessionmaker[Session],
    settings: Settings,
):
    first_body = b'{"first":true}'
    first = run_ingest(
        session,
        settings,
        first_body,
        github_headers(first_body, github_secret(settings)),
    )
    second_body = b'{"second":true}'
    second = run_ingest(
        session,
        settings,
        second_body,
        github_headers(second_body, github_secret(settings)),
    )

    assert first.outcome is IngestOutcome.CREATED
    assert first.event_id is not None
    assert second.outcome is IngestOutcome.DUPLICATE
    assert second.duplicate is True
    assert second.event_id == first.event_id
    assert second.status is EventStatus.RECEIVED
    assert event_count(session) == 1

    with session_factory() as fresh_session:
        event = fresh_session.get(Event, first.event_id)
        assert event is not None
        assert event.payload == first_body


def test_ingest_uses_body_hash_when_delivery_id_missing(
    session: Session,
    session_factory: sessionmaker[Session],
    settings: Settings,
):
    body = b'{"a":1}'
    headers = github_headers(body, github_secret(settings), delivery_id=None)

    result = run_ingest(session, settings, body, headers)

    assert result.outcome is IngestOutcome.CREATED
    with session_factory() as fresh_session:
        event = fresh_session.get(Event, result.event_id)
        assert event is not None
        assert event.delivery_id is None
        assert event.dedupe_key == "body:" + hashlib.sha256(body).hexdigest()
        assert event.dedupe_basis is DedupeBasis.BODY_SHA256


def test_ingest_redacts_sensitive_headers(
    session: Session,
    session_factory: sessionmaker[Session],
    settings: Settings,
):
    body = b'{"a":1}'
    headers = github_headers(body, github_secret(settings))
    headers.update(
        {
            "Authorization": "Bearer auth-secret",
            "Cookie": "session=cookie-secret",
            "Set-Cookie": "session=set-cookie-secret",
            "Proxy-Authorization": "Basic proxy-secret",
            "X-Admin-Token": "admin-token-secret",
        }
    )

    result = run_ingest(session, settings, body, headers)

    assert result.outcome is IngestOutcome.CREATED
    with session_factory() as fresh_session:
        event = fresh_session.get(Event, result.event_id)
        assert event is not None
        for name in (
            "authorization",
            "cookie",
            "set-cookie",
            "proxy-authorization",
            "x-admin-token",
            "x-hub-signature-256",
        ):
            assert event.headers[name] == "[REDACTED]"
        assert event.headers["x-github-delivery"] == "delivery-1"
        assert event.headers["x-github-event"] == "pull_request"
        assert event.headers["content-type"] == "application/json"

        stored = repr(event.headers)
        for value in (
            "auth-secret",
            "cookie-secret",
            "set-cookie-secret",
            "proxy-secret",
            "admin-token-secret",
            github_secret(settings),
        ):
            assert value not in stored


def test_ingest_does_not_log_body_or_secrets(
    session: Session,
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
):
    body = b'{"marker":"body-marker"}'
    headers = github_headers(body, github_secret(settings))
    headers["Authorization"] = "Bearer header-marker"

    with caplog.at_level(logging.DEBUG, logger="app.services.ingest"):
        result = run_ingest(session, settings, body, headers)

    assert result.outcome is IngestOutcome.CREATED
    assert "body-marker" not in caplog.text
    assert "header-marker" not in caplog.text
    assert github_secret(settings) not in caplog.text
