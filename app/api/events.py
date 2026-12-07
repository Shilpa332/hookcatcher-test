"""Event endpoints: listing, detail and replay.

Every route is admin-only. The authentication dependency is attached to the
router rather than to each function, so a route added here later cannot
accidentally skip it. Routes stay synchronous and delegate every query and
mapping decision to the service layer.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.api.deps import require_admin_token
from app.db import get_session
from app.models import EventStatus, utcnow
from app.schemas.events import EventDetail, EventListResponse, ReplayResponse
from app.services.events import get_event_detail, list_event_page
from app.services.replay import EventNotDeadError, EventNotFoundError, replay_event

DEFAULT_LIMIT = 50
MAX_LIMIT = 100

router = APIRouter(
    prefix="/events",
    tags=["events"],
    dependencies=[Depends(require_admin_token)],
)


@router.get("", response_model=EventListResponse)
def list_events(
    status: EventStatus | None = None,
    provider: str | None = None,
    event_type: str | None = None,
    delivery_id: str | None = None,
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(0, ge=0),
    session: Session = Depends(get_session),
) -> EventListResponse:
    """List events newest first, with optional filters and pagination."""
    return list_event_page(
        session,
        status=status,
        provider=provider,
        event_type=event_type,
        delivery_id=delivery_id,
        limit=limit,
        offset=offset,
    )


@router.get("/{event_id}", response_model=EventDetail)
def get_event(
    event_id: int,
    session: Session = Depends(get_session),
) -> EventDetail:
    """Return one event with its attempt history, or ``404`` if unknown."""
    detail = get_event_detail(session, event_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="not found")
    return detail


@router.post("/{event_id}/replay", status_code=202, response_model=ReplayResponse)
def replay_dead_event(
    event_id: int,
    session: Session = Depends(get_session),
) -> ReplayResponse:
    """Replay one ``DEAD`` event as a new processing cycle.

    The service owns the decision; this route only maps its two refusals to the
    status codes a client can act on. ``404`` means the id is unknown, while
    ``409`` means the event exists but is not replayable in its current state.
    """
    try:
        return replay_event(session, event_id, now=utcnow())
    except EventNotFoundError:
        raise HTTPException(status_code=404, detail="not found") from None
    except EventNotDeadError:
        raise HTTPException(status_code=409, detail="event is not dead") from None
