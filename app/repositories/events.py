"""Event persistence: insert-and-commit, identity lookup and read queries.

There is deliberately no SELECT-before-INSERT check. Two concurrent requests
can both observe "no row" and then both insert; only the database's
``UNIQUE(provider, dedupe_key)`` constraint can settle that race. The
repository therefore commits the insert and lets ``IntegrityError`` surface.

Transaction ownership: :func:`create_event` commits on success and rolls back
before re-raising on ``IntegrityError``, so the session is usable for the
duplicate lookup that follows. It never converts one integrity failure into
another kind of error; the caller must confirm which constraint failed.

The read queries are deliberately read-only: they never commit or roll back.
:func:`list_events` pages through event metadata without fetching payload
blobs or attempt history, and :func:`get_event` eagerly loads the attempts for
a single event.
"""

from __future__ import annotations

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer, selectinload

from app.models import Event, EventStatus


def create_event(session: Session, event: Event) -> Event:
    """Insert ``event`` and commit it.

    The returned object has its generated primary key populated. A delivery is
    only acknowledged after this call returns, which is what makes "persist
    before 202" true.
    """
    session.add(event)
    try:
        session.commit()
    except IntegrityError:
        # Leave the session clean so the caller can look up the row that won
        # the race. Re-raise unchanged: a CHECK failure must not be mistaken
        # for a duplicate.
        session.rollback()
        raise
    return event


def get_event_by_dedupe_key(
    session: Session,
    provider: str,
    dedupe_key: str,
) -> Event | None:
    """Return the event for ``(provider, dedupe_key)``, or ``None``.

    Read-only: it does not commit or roll back. ``one_or_none`` also surfaces a
    broken uniqueness invariant instead of silently returning an arbitrary row.
    """
    return session.scalars(
        select(Event).where(
            Event.provider == provider,
            Event.dedupe_key == dedupe_key,
        )
    ).one_or_none()


def list_events(
    session: Session,
    *,
    status: EventStatus | None = None,
    provider: str | None = None,
    event_type: str | None = None,
    delivery_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[Event], int]:
    """Return one page of events, newest first, plus the total match count.

    Every supplied filter is optional and the filters combine with ``AND``.
    ``provider`` is normalised before comparison: ingest stores the canonical
    lowercase provider name, so ``GitHub`` matches the stored ``github`` while
    the column stays a plain equality check and can use
    ``ix_events_provider_received_at``. ``event_type`` and ``delivery_id`` are
    exact matches.

    ``total`` is counted with the same predicates but without ``limit`` or
    ``offset``, so a caller can paginate without issuing a second query.

    The payload blob is deferred and attempts are not loaded: a listing only
    needs row metadata, and fetching either for every row would waste I/O.
    """
    conditions: list[ColumnElement[bool]] = []
    if status is not None:
        conditions.append(Event.status == status)
    if provider is not None:
        conditions.append(Event.provider == provider.strip().lower())
    if event_type is not None:
        conditions.append(Event.event_type == event_type)
    if delivery_id is not None:
        conditions.append(Event.delivery_id == delivery_id)

    statement = select(Event).options(defer(Event.payload))
    count_statement = select(func.count()).select_from(Event)
    if conditions:
        statement = statement.where(*conditions)
        count_statement = count_statement.where(*conditions)

    statement = (
        statement.order_by(Event.received_at.desc(), Event.id.desc())
        .limit(limit)
        .offset(offset)
    )

    events = list(session.scalars(statement).all())
    total = session.scalar(count_statement) or 0
    return events, total


def get_event(session: Session, event_id: int) -> Event | None:
    """Return one event with its attempt history eagerly loaded.

    ``selectinload`` fetches the attempts in a single additional query and
    applies the relationship's ``(cycle, attempt_number)`` ordering, instead of
    one lazy query per attempt (and an error if the session has closed).

    Read-only: it does not commit or roll back.
    """
    return session.scalars(
        select(Event)
        .where(Event.id == event_id)
        .options(selectinload(Event.attempts))
    ).one_or_none()
