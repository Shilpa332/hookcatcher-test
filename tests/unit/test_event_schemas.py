"""Event response schemas: exposed fields, exclusions and JSON encoding."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime

import pytest

from app.models import AttemptOutcome, DedupeBasis, EventStatus
from app.schemas.events import (
    AttemptRead,
    EventDetail,
    EventListResponse,
    EventSummary,
)

RECEIVED_AT = datetime(2026, 1, 1, 12, 0, 0)
FINISHED_AT = datetime(2026, 1, 1, 12, 0, 5)
PAYLOAD = '{"ref":"refs/heads/main"}'
PAYLOAD_SHA256 = hashlib.sha256(PAYLOAD.encode("utf-8")).hexdigest()

SUMMARY_FIELDS = {
    "id",
    "provider",
    "event_type",
    "status",
    "delivery_id",
    "received_at",
    "attempt_count",
    "last_error",
    "next_attempt_at",
    "completed_at",
}
ATTEMPT_FIELDS = {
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
DETAIL_FIELDS = {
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


def make_summary(**overrides: object) -> EventSummary:
    """Build a valid summary; a test overrides only what it cares about."""
    values: dict[str, object] = {
        "id": 7,
        "provider": "github",
        "event_type": "push",
        "status": EventStatus.DONE,
        "delivery_id": "delivery-1",
        "received_at": RECEIVED_AT,
        "attempt_count": 1,
        "last_error": None,
        "next_attempt_at": None,
        "completed_at": FINISHED_AT,
    }
    values.update(overrides)
    return EventSummary(**values)


def make_attempt(**overrides: object) -> AttemptRead:
    """Build a valid attempt row for a detail response."""
    values: dict[str, object] = {
        "id": 3,
        "cycle": 1,
        "attempt_number": 1,
        "outcome": AttemptOutcome.SUCCESS,
        "started_at": RECEIVED_AT,
        "finished_at": FINISHED_AT,
        "worker_id": "worker-1",
        "error_type": None,
        "error_message": None,
    }
    values.update(overrides)
    return AttemptRead(**values)


def make_detail(**overrides: object) -> EventDetail:
    """Build a fully populated detail response."""
    values: dict[str, object] = {
        "id": 7,
        "provider": "github",
        "event_type": "push",
        "dedupe_basis": DedupeBasis.DELIVERY_ID,
        "delivery_id": "delivery-1",
        "status": EventStatus.DONE,
        "attempt_count": 1,
        "cycle": 1,
        "next_attempt_at": None,
        "claimed_at": RECEIVED_AT,
        "worker_id": "worker-1",
        "last_error": None,
        "completed_at": FINISHED_AT,
        "payload": PAYLOAD,
        "payload_sha256": PAYLOAD_SHA256,
        "headers": {"content-type": "application/json"},
        "content_type": "application/json",
        "source_ip": "127.0.0.1",
        "signature_valid": True,
        "received_at": RECEIVED_AT,
        "created_at": RECEIVED_AT,
        "updated_at": FINISHED_AT,
        "attempts": [make_attempt()],
    }
    values.update(overrides)
    return EventDetail(**values)


def test_event_summary_serialises_expected_fields():
    dumped = make_summary().model_dump(mode="json")

    assert dumped == {
        "id": 7,
        "provider": "github",
        "event_type": "push",
        "status": "done",
        "delivery_id": "delivery-1",
        "received_at": "2026-01-01T12:00:00",
        "attempt_count": 1,
        "last_error": None,
        "next_attempt_at": None,
        "completed_at": "2026-01-01T12:00:05",
    }


def test_event_summary_excludes_internal_fields():
    assert set(EventSummary.model_fields) == SUMMARY_FIELDS
    forbidden = {"payload", "headers", "source_ip", "dedupe_key", "worker_id", "claimed_at"}
    assert forbidden.isdisjoint(EventSummary.model_fields)


def test_event_list_response_serialises_envelope():
    summary = make_summary()
    response = EventListResponse(items=[summary], total=3, limit=1, offset=2)

    dumped = response.model_dump(mode="json")

    assert dumped == {
        "items": [summary.model_dump(mode="json")],
        "total": 3,
        "limit": 1,
        "offset": 2,
    }


def test_attempt_read_serialises_expected_fields():
    dumped = make_attempt().model_dump(mode="json")

    assert dumped == {
        "id": 3,
        "cycle": 1,
        "attempt_number": 1,
        "outcome": "success",
        "started_at": "2026-01-01T12:00:00",
        "finished_at": "2026-01-01T12:00:05",
        "worker_id": "worker-1",
        "error_type": None,
        "error_message": None,
    }
    assert set(AttemptRead.model_fields) == ATTEMPT_FIELDS


def test_event_detail_serialises_expected_fields():
    dumped = make_detail().model_dump(mode="json")

    assert dumped == {
        "id": 7,
        "provider": "github",
        "event_type": "push",
        "dedupe_basis": "delivery_id",
        "delivery_id": "delivery-1",
        "status": "done",
        "attempt_count": 1,
        "cycle": 1,
        "next_attempt_at": None,
        "claimed_at": "2026-01-01T12:00:00",
        "worker_id": "worker-1",
        "last_error": None,
        "completed_at": "2026-01-01T12:00:05",
        "payload": PAYLOAD,
        "payload_sha256": PAYLOAD_SHA256,
        "headers": {"content-type": "application/json"},
        "content_type": "application/json",
        "source_ip": "127.0.0.1",
        "signature_valid": True,
        "received_at": "2026-01-01T12:00:00",
        "created_at": "2026-01-01T12:00:00",
        "updated_at": "2026-01-01T12:00:05",
        "attempts": [make_attempt().model_dump(mode="json")],
    }


def test_event_detail_excludes_dedupe_key():
    assert set(EventDetail.model_fields) == DETAIL_FIELDS
    assert "dedupe_key" not in make_detail().model_dump()


@pytest.mark.parametrize("status", list(EventStatus))
def test_event_status_serialises_as_lowercase_string(status: EventStatus):
    dumped = make_summary(status=status).model_dump(mode="json")["status"]

    assert dumped == status.value
    assert dumped == dumped.lower()


@pytest.mark.parametrize("outcome", list(AttemptOutcome))
def test_attempt_outcome_serialises_as_lowercase_string(outcome: AttemptOutcome):
    dumped = make_attempt(outcome=outcome).model_dump(mode="json")["outcome"]

    assert dumped == outcome.value
    assert dumped == dumped.lower()


@pytest.mark.parametrize("basis", list(DedupeBasis))
def test_dedupe_basis_serialises_as_lowercase_string(basis: DedupeBasis):
    dumped = make_detail(dedupe_basis=basis).model_dump(mode="json")["dedupe_basis"]

    assert dumped == basis.value
    assert dumped == dumped.lower()


def test_datetimes_serialise_as_iso8601():
    dumped = make_detail().model_dump(mode="json")

    assert dumped["received_at"] == "2026-01-01T12:00:00"
    assert dumped["completed_at"] == "2026-01-01T12:00:05"


def test_payload_is_represented_as_a_string():
    raw = b"caf\xe9"  # Latin-1, deliberately not valid UTF-8
    decoded = raw.decode("utf-8", errors="replace")
    detail = make_detail(
        payload=decoded,
        payload_sha256=hashlib.sha256(raw).hexdigest(),
    )

    assert isinstance(detail.payload, str)
    # The documented decode path yields replacement characters rather than
    # failing, so the response is always JSON-serialisable.
    assert detail.payload == "caf�"
    dumped = json.loads(detail.model_dump_json())
    assert dumped["payload"] == "caf�"
    assert dumped["payload_sha256"] == hashlib.sha256(raw).hexdigest()


def test_missing_optional_values_serialise_as_null():
    summary = make_summary(
        event_type=None,
        delivery_id=None,
        last_error=None,
        next_attempt_at=None,
        completed_at=None,
    )
    attempt = make_attempt(
        finished_at=None,
        worker_id=None,
        error_type=None,
        error_message=None,
    )
    detail = make_detail(
        event_type=None,
        delivery_id=None,
        next_attempt_at=None,
        claimed_at=None,
        worker_id=None,
        last_error=None,
        completed_at=None,
        content_type=None,
        source_ip=None,
    )

    summary_dump = summary.model_dump(mode="json")
    attempt_dump = attempt.model_dump(mode="json")
    detail_dump = detail.model_dump(mode="json")

    for key in ("event_type", "delivery_id", "last_error", "next_attempt_at", "completed_at"):
        assert summary_dump[key] is None
    for key in ("finished_at", "worker_id", "error_type", "error_message"):
        assert attempt_dump[key] is None
    for key in (
        "event_type",
        "delivery_id",
        "next_attempt_at",
        "claimed_at",
        "worker_id",
        "last_error",
        "completed_at",
        "content_type",
        "source_ip",
    ):
        assert detail_dump[key] is None


def test_event_detail_serialises_nested_attempts():
    attempts = [
        make_attempt(id=1, cycle=1, attempt_number=1, outcome=AttemptOutcome.FAILED),
        make_attempt(id=2, cycle=1, attempt_number=2, outcome=AttemptOutcome.SUCCESS),
    ]

    dumped = make_detail(attempts=attempts).model_dump(mode="json")

    history = [
        (item["cycle"], item["attempt_number"], item["outcome"])
        for item in dumped["attempts"]
    ]
    assert history == [(1, 1, "failed"), (1, 2, "success")]
