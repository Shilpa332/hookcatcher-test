"""Read services for events: ORM rows in, response schemas out.

The API layer never sees an ORM object. These functions are the one place that
decides how an ``Event`` becomes an ``EventSummary`` or ``EventDetail``, so the
fields withheld from clients and the payload decoding live here rather than in
a route.

Payload text is decoded with ``errors="replace"``: the stored bytes are
arbitrary provider input and may not be valid UTF-8, yet a response must always
serialise. ``payload_sha256`` remains the digest of the original bytes, so the
integrity check survives even when a byte sequence is not text.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import Attempt, Event, EventStatus
from app.repositories.events import get_event, list_events
from app.schemas.events import (
    AttemptRead,
    EventDetail,
    EventListResponse,
    EventSummary,
)


def _attempt_to_read(attempt: Attempt) -> AttemptRead:
    """Map one attempt row.

    The relationship is already ordered by ``(cycle, attempt_number)``, so
    mapping in iteration order preserves history.
    """
    return AttemptRead(
        id=attempt.id,
        cycle=attempt.cycle,
        attempt_number=attempt.attempt_number,
        outcome=attempt.outcome,
        started_at=attempt.started_at,
        finished_at=attempt.finished_at,
        worker_id=attempt.worker_id,
        error_type=attempt.error_type,
        error_message=attempt.error_message,
    )


def _event_to_summary(event: Event) -> EventSummary:
    """Map only the listing columns; payload and headers are never read."""
    return EventSummary(
        id=event.id,
        provider=event.provider,
        event_type=event.event_type,
        status=event.status,
        delivery_id=event.delivery_id,
        received_at=event.received_at,
        attempt_count=event.attempt_count,
        last_error=event.last_error,
        next_attempt_at=event.next_attempt_at,
        completed_at=event.completed_at,
    )


def list_event_page(
    session: Session,
    *,
    status: EventStatus | None = None,
    provider: str | None = None,
    event_type: str | None = None,
    delivery_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> EventListResponse:
    """Return one page of events plus the total number of matches.

    ``total`` comes from the repository's count over the same filters, so it is
    the number of pages' worth of matches, not the length of this page.
    """
    events, total = list_events(
        session,
        status=status,
        provider=provider,
        event_type=event_type,
        delivery_id=delivery_id,
        limit=limit,
        offset=offset,
    )
    return EventListResponse(
        items=[_event_to_summary(event) for event in events],
        total=total,
        limit=limit,
        offset=offset,
    )


def get_event_detail(session: Session, event_id: int) -> EventDetail | None:
    """Return the full detail view for one event, or ``None`` if it is absent.

    ``dedupe_key`` is intentionally not copied: it is internal bookkeeping, and
    ``dedupe_basis`` already explains why the delivery is considered unique.
    """
    event = get_event(session, event_id)
    if event is None:
        return None

    return EventDetail(
        id=event.id,
        provider=event.provider,
        event_type=event.event_type,
        dedupe_basis=event.dedupe_basis,
        delivery_id=event.delivery_id,
        status=event.status,
        attempt_count=event.attempt_count,
        cycle=event.cycle,
        next_attempt_at=event.next_attempt_at,
        claimed_at=event.claimed_at,
        worker_id=event.worker_id,
        last_error=event.last_error,
        completed_at=event.completed_at,
        payload=event.payload.decode("utf-8", errors="replace"),
        payload_sha256=event.payload_sha256,
        headers=event.headers,
        content_type=event.content_type,
        source_ip=event.source_ip,
        signature_valid=event.signature_valid,
        received_at=event.received_at,
        created_at=event.created_at,
        updated_at=event.updated_at,
        attempts=[_attempt_to_read(attempt) for attempt in event.attempts],
    )
