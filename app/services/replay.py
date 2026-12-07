"""Replay service: start a new processing cycle for a terminal ``DEAD`` event.

The repository owns the guarded database transition; this module turns its
outcome into something the API layer can use without touching repository result
types. A successful replay becomes a :class:`ReplayResponse`; the two refusals
become distinct domain exceptions, which the router maps to ``404`` and ``409``.

Keeping the refusals separate matters. "No such event" and "the event is not
dead" are different client mistakes, and collapsing them would make the API
lie about what happened. The module imports no web framework and raises no
``HTTPException``: HTTP status codes are a boundary concern.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from app.models import EventStatus
from app.repositories.claims import ReplayOutcome, replay_dead_event
from app.schemas.events import ReplayResponse


class EventNotFoundError(Exception):
    """The requested event id does not exist."""


class EventNotDeadError(Exception):
    """The event exists but is not ``DEAD``, so it cannot be replayed."""


def replay_event(session: Session, event_id: int, *, now: datetime) -> ReplayResponse:
    """Replay one ``DEAD`` event and return the new cycle for the client.

    ``now`` is supplied by the caller so the API and the worker share the same
    clock convention: a naive UTC value from :func:`app.models.utcnow`. The
    repository writes it as ``next_attempt_at``, which makes the event
    immediately claimable.

    Raises:
        EventNotFoundError: no event has this id.
        EventNotDeadError: the event exists but is ``RECEIVED``,
            ``PROCESSING``, ``DONE`` or ``FAILED``. Replaying it would either
            duplicate work already in flight or rewrite finished history.
    """
    result = replay_dead_event(session, event_id, now=now)

    if result.outcome is ReplayOutcome.NOT_FOUND:
        raise EventNotFoundError(f"event {event_id} does not exist")
    if result.outcome is ReplayOutcome.NOT_DEAD:
        raise EventNotDeadError(f"event {event_id} is not dead")

    if result.cycle is None:
        # The repository sets ``cycle`` whenever it reports REPLAYED. A missing
        # value means the two layers disagree: a bug, not a client outcome.
        raise RuntimeError("repository reported a replay without a cycle")

    return ReplayResponse(
        event_id=result.event_id,
        status=EventStatus.RECEIVED,
        cycle=result.cycle,
    )
