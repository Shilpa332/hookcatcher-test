"""Response models for the event read endpoints.

These schemas describe what a client may see; they are deliberately narrower
than the ORM models. Internal bookkeeping columns (``dedupe_key``,
``claimed_at`` on the summary) never appear, so an endpoint cannot leak them by
accident.

``EventDetail.payload`` is a ``str``, not ``bytes``: the stored payload is
arbitrary provider input and may not be valid UTF-8. A ``bytes`` field would
make JSON serialisation fail on such a delivery. The service layer is
responsible for decoding with ``errors="replace"``, while
``payload_sha256`` remains the digest of the exact original bytes.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from app.models import AttemptOutcome, DedupeBasis, EventStatus


class EventSummary(BaseModel):
    """One row in the event listing.

    Only list-friendly metadata: no payload, headers, source address,
    deduplication key, or lease fields, because a listing never needs them.
    """

    id: int
    provider: str
    event_type: str | None
    status: EventStatus
    delivery_id: str | None
    received_at: datetime
    attempt_count: int
    last_error: str | None
    next_attempt_at: datetime | None
    completed_at: datetime | None


class EventListResponse(BaseModel):
    """A page of events plus the pagination inputs that produced it.

    ``total`` counts every matching event, not just this page, so a client can
    compute how many pages remain without a second request.
    """

    items: list[EventSummary]
    total: int
    limit: int
    offset: int


class AttemptRead(BaseModel):
    """One processing attempt in an event's history."""

    id: int
    cycle: int
    attempt_number: int
    outcome: AttemptOutcome
    started_at: datetime
    finished_at: datetime | None
    worker_id: str | None
    error_type: str | None
    error_message: str | None


class ReplayResponse(BaseModel):
    """The result of a successful replay.

    A replay always returns the event to ``RECEIVED`` and starts a new cycle,
    so the client can tell the event was queued again without a second read.
    ``cycle`` is the new cycle number, not the one the event had while ``DEAD``.
    """

    event_id: int
    status: EventStatus
    cycle: int


class EventDetail(BaseModel):
    """Everything stored about one event except its internal dedupe key.

    The payload is already decoded to text by the service layer; the original
    byte digest is available as ``payload_sha256``. ``attempts`` is ordered by
    cycle and attempt number, matching the relationship's ordering.
    """

    # Identity
    id: int
    provider: str
    event_type: str | None
    dedupe_basis: DedupeBasis
    delivery_id: str | None

    # Processing
    status: EventStatus
    attempt_count: int
    cycle: int
    next_attempt_at: datetime | None
    claimed_at: datetime | None
    worker_id: str | None
    last_error: str | None
    completed_at: datetime | None

    # Payload
    payload: str
    payload_sha256: str
    headers: dict[str, str]
    content_type: str | None
    source_ip: str | None
    signature_valid: bool

    # Timestamps
    received_at: datetime
    created_at: datetime
    updated_at: datetime

    # History
    attempts: list[AttemptRead]
