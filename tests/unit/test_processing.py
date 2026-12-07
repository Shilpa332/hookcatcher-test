"""Processing: payload validation before dispatch and handler exception flow."""

from __future__ import annotations

import pytest

from app.repositories.claims import ClaimedEvent
from app.services.handlers import HandlerContext, HandlerRegistry, build_default_registry
from app.services.processing import PermanentProcessingError, parse_payload, process_event

PAYLOAD = b'{"action":"ping"}'
EVENT_ID = 42


def claim(
    payload: bytes = PAYLOAD,
    *,
    provider: str = "github",
    event_type: str | None = "ping",
) -> ClaimedEvent:
    return ClaimedEvent(
        event_id=EVENT_ID,
        attempt_id=7,
        attempt_number=1,
        cycle=1,
        provider=provider,
        event_type=event_type,
        payload=payload,
    )


def test_parse_payload_returns_the_object():
    assert parse_payload(PAYLOAD) == {"action": "ping"}


@pytest.mark.parametrize(
    "payload",
    [b"\xff\xfe", b'{"broken":', b"[]", b'"text"', b"42", b"null", b"true"],
    ids=["invalid-utf8", "invalid-json", "array", "string", "number", "null", "boolean"],
)
def test_parse_payload_rejects_payloads_that_are_not_objects(payload: bytes):
    with pytest.raises(PermanentProcessingError):
        parse_payload(payload)


def test_invalid_payload_is_rejected_before_handler_lookup():
    calls: list[HandlerContext] = []
    registry = HandlerRegistry()
    registry.register("github", "ping", calls.append)

    with pytest.raises(PermanentProcessingError):
        process_event(claim(b"not json"), registry)

    assert calls == []


def test_registered_handler_receives_context_and_parsed_payload():
    calls: list[HandlerContext] = []
    registry = HandlerRegistry()
    registry.register("github", "ping", calls.append)

    process_event(claim(), registry)

    assert len(calls) == 1
    received = calls[0]
    assert received.event_id == EVENT_ID
    assert received.provider == "github"
    assert received.event_type == "ping"
    assert received.payload == {"action": "ping"}
    assert not hasattr(received, "session")


def test_unknown_valid_event_type_completes_without_a_handler():
    calls: list[HandlerContext] = []
    registry = HandlerRegistry()
    registry.register("github", "ping", calls.append)

    process_event(claim(b'{"ref":"main"}', event_type="push"), registry)

    assert calls == []


def test_missing_event_type_completes_without_a_handler():
    calls: list[HandlerContext] = []
    registry = HandlerRegistry()
    registry.register("github", "ping", calls.append)

    process_event(claim(event_type=None), registry)

    assert calls == []


def test_handler_is_keyed_by_provider():
    calls: list[HandlerContext] = []
    registry = HandlerRegistry()
    registry.register("github", "ping", calls.append)

    process_event(claim(provider="generic"), registry)

    assert calls == []


def test_default_ping_handler_processes_github_and_generic_pings():
    registry = build_default_registry()

    process_event(claim(provider="github"), registry)
    process_event(claim(provider="generic"), registry)


def test_unexpected_handler_exception_propagates():
    def broken(context: HandlerContext) -> None:
        raise RuntimeError("handler exploded")

    registry = HandlerRegistry()
    registry.register("github", "ping", broken)

    with pytest.raises(RuntimeError, match="handler exploded"):
        process_event(claim(), registry)
