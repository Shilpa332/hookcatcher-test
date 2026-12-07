"""Atomic event claiming, finalisation, replay and stale-lease recovery.

A claim takes one due ``RECEIVED`` event, or one ``FAILED`` event whose retry
is due, and writes the claim together with its ``RUNNING`` attempt row in a
single transaction. A crash therefore cannot leave a claimed event without
attempt history, nor an attempt without a claim.

Transaction ownership is explicit:

* :func:`claim_next_event` commits the claim before returning. The returned
  :class:`ClaimedEvent` is a plain snapshot, so a handler never holds an ORM
  object or an open transaction.
* Every ``finalize_*`` function writes one outcome and commits. If the attempt
  is no longer ``RUNNING`` they roll back and return ``False``: history must
  never be overwritten after an at-least-once execution.
* :func:`replay_dead_event` starts a new processing cycle for a terminal
  ``DEAD`` event. Its update is guarded on ``status='DEAD'``, so a second
  concurrent replay matches no row and changes nothing.
* :func:`recover_stale_events` recovers one expired lease at a time, each in
  its own short transaction, so a skipped or failed event cannot leave another
  half-recovered.

Retry scheduling lives in :func:`finalize_handler_failure`: it either returns
the event to ``FAILED`` with a future ``next_attempt_at`` or, once the attempt
budget is exhausted, makes it terminal ``DEAD``. The delay itself is computed
by the caller so this module stays independent of the service layer. The same
rule applies to stale-lease recovery: the caller supplies the retry time, so
this module never imports the retry maths.

Recovery is wired into the worker: every iteration calls
:func:`recover_stale_events` through :mod:`app.services.recovery` before claiming,
so a ``PROCESSING`` event whose worker died is rescheduled by the next iteration.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models import Attempt, AttemptOutcome, Event, EventStatus

logger = logging.getLogger(__name__)

_CLAIMABLE_STATUSES = (EventStatus.RECEIVED, EventStatus.FAILED)
"""A fresh event or a failed event whose retry has come due."""

LEASE_EXPIRED_ERROR_TYPE = "LeaseExpired"
"""Recorded on the attempt whose lease is presumed lost."""

LEASE_EXPIRED_MESSAGE = "processing lease expired before finalisation"
"""Recorded on both the abandoned attempt and the recovered event."""

RetryTimeFor = Callable[[int], datetime]
"""Returns the retry time for the claim number whose lease expired.

The caller owns backoff and jitter, so the repository never imports the retry
service. The callback receives ``attempt_count``, which the atomic claim makes
equal to the abandoned attempt's ``attempt_number``.
"""


@dataclass(frozen=True, slots=True)
class ClaimedEvent:
    """A plain snapshot of a claimed event, safe to pass to a handler.

    Only values a handler needs are copied. Keeping ORM instances out of the
    handler boundary prevents lazy loads or accidental database access from
    starting a transaction while the handler runs.
    """

    event_id: int
    attempt_id: int
    attempt_number: int
    cycle: int
    provider: str
    event_type: str | None
    payload: bytes


class ReplayOutcome(StrEnum):
    """What happened when a replay was attempted."""

    REPLAYED = "replayed"
    NOT_FOUND = "not_found"
    NOT_DEAD = "not_dead"


@dataclass(frozen=True, slots=True)
class ReplayResult:
    """A replay outcome and, when it succeeded, the new cycle number.

    ``cycle`` is ``None`` for the two failure outcomes: no new cycle exists.
    """

    outcome: ReplayOutcome
    event_id: int
    cycle: int | None = None


def claim_next_event(
    session: Session,
    *,
    now: datetime,
    worker_id: str,
) -> ClaimedEvent | None:
    """Claim the oldest due ``RECEIVED`` or retryable ``FAILED`` event.

    The SELECT chooses a candidate; the guarded UPDATE re-checks the status and
    the schedule and increments ``attempt_count`` atomically. Using the
    incremented value as the attempt number means the claim and its history row
    cannot disagree. If the guard matches no row, another claim won (or the
    event was rescheduled) and the caller should poll again.

    A ``FAILED`` event is eligible only when ``next_attempt_at`` is set and due.
    ``NULL`` means "not scheduled" and a future timestamp means "wait"; both are
    excluded by ``next_attempt_at <= now``. The UPDATE repeats that predicate,
    so an event rescheduled between the SELECT and the UPDATE is never claimed
    early.
    """
    candidate = session.scalars(
        select(Event)
        .where(
            Event.status.in_(_CLAIMABLE_STATUSES),
            Event.next_attempt_at <= now,
        )
        .order_by(Event.next_attempt_at, Event.id)
        .limit(1)
    ).first()
    if candidate is None:
        return None

    try:
        updated = session.execute(
            update(Event)
            .where(
                Event.id == candidate.id,
                Event.status.in_(_CLAIMABLE_STATUSES),
                Event.next_attempt_at <= now,
            )
            .values(
                status=EventStatus.PROCESSING,
                claimed_at=now,
                worker_id=worker_id,
                attempt_count=Event.attempt_count + 1,
                updated_at=now,
            )
            .returning(Event.attempt_count, Event.cycle)
            .execution_options(synchronize_session=False)
        ).one_or_none()

        if updated is None:
            # The candidate stopped being claimable between SELECT and UPDATE.
            session.rollback()
            return None

        attempt_number, cycle = updated
        attempt = Attempt(
            event_id=candidate.id,
            cycle=cycle,
            attempt_number=attempt_number,
            outcome=AttemptOutcome.RUNNING,
            started_at=now,
            worker_id=worker_id,
        )
        session.add(attempt)
        session.flush()

        claim = ClaimedEvent(
            event_id=candidate.id,
            attempt_id=attempt.id,
            attempt_number=attempt_number,
            cycle=cycle,
            provider=candidate.provider,
            event_type=candidate.event_type,
            payload=candidate.payload,
        )
        session.commit()
    except Exception:
        # The whole transaction -- event claim and attempt insert -- is undone,
        # so the event stays claimable and no phantom attempt exists.
        session.rollback()
        raise

    return claim


def replay_dead_event(session: Session, event_id: int, *, now: datetime) -> ReplayResult:
    """Start a new processing cycle for a terminal ``DEAD`` event.

    The guarded UPDATE checks both the id and ``status='DEAD'``, so only one
    caller can replay an event. It increments ``cycle`` and resets
    ``attempt_count``, which makes the attempt budget fresh and keeps the new
    cycle's attempt numbers unique alongside the preserved history. Setting
    ``next_attempt_at`` to ``now`` makes the event immediately claimable.

    Payload, dedupe identity and timestamps describing the original delivery
    are never touched, and no attempt row is modified or deleted.

    A zero-row update means either the event does not exist or it is no longer
    ``DEAD``. The follow-up SELECT only classifies that outcome; the guarded
    UPDATE remains the authority, so two concurrent replays cannot both win.
    """
    try:
        replayed_cycle = session.execute(
            update(Event)
            .where(
                Event.id == event_id,
                Event.status == EventStatus.DEAD,
            )
            .values(
                status=EventStatus.RECEIVED,
                cycle=Event.cycle + 1,
                attempt_count=0,
                next_attempt_at=now,
                claimed_at=None,
                worker_id=None,
                last_error=None,
                completed_at=None,
                updated_at=now,
            )
            .returning(Event.cycle)
            .execution_options(synchronize_session=False)
        ).scalar_one_or_none()

        if replayed_cycle is None:
            session.rollback()
        else:
            session.commit()
    except Exception:
        session.rollback()
        raise

    if replayed_cycle is not None:
        return ReplayResult(
            outcome=ReplayOutcome.REPLAYED,
            event_id=event_id,
            cycle=replayed_cycle,
        )

    exists = session.scalar(select(Event.id).where(Event.id == event_id))
    outcome = ReplayOutcome.NOT_DEAD if exists is not None else ReplayOutcome.NOT_FOUND
    return ReplayResult(outcome=outcome, event_id=event_id)


def recover_stale_events(
    session: Session,
    *,
    cutoff: datetime,
    recovery_at: datetime,
    max_attempts: int,
    retry_time_for: RetryTimeFor,
) -> int:
    """Recover every event whose processing lease expired before ``cutoff``.

    A stale event is ``PROCESSING`` with a non-``NULL`` ``claimed_at`` at or
    before ``cutoff``. The caller computes the cutoff (normally
    ``now - lease_timeout_seconds``) and supplies ``retry_time_for``, so this
    module never imports the retry maths.

    Each event is handled in its own transaction. Its ``RUNNING`` attempt
    becomes ``ABANDONED`` and the event becomes ``FAILED`` with the supplied
    retry time, or ``DEAD`` when ``attempt_count`` has reached
    ``max_attempts``. ``attempt_count`` is not incremented: the original claim
    already consumed that attempt. When no ``RUNNING`` attempt exists, the
    event is still recovered and a warning is logged; no attempt row is
    invented.

    Both updates are guarded. The event must still be ``PROCESSING`` and still
    at or before ``cutoff``, and the attempt must still be ``RUNNING``. If the
    event guard matches no row, the whole per-event transaction rolls back, so
    a concurrent finalisation or recovery is never overwritten.

    Returns:
        The number of events this call recovered.
    """
    candidate_ids = list(
        session.scalars(
            select(Event.id)
            .where(
                Event.status == EventStatus.PROCESSING,
                Event.claimed_at.is_not(None),
                Event.claimed_at <= cutoff,
            )
            .order_by(Event.claimed_at, Event.id)
        )
    )

    recovered = 0
    for event_id in candidate_ids:
        if _recover_one(
            session,
            event_id,
            cutoff=cutoff,
            recovery_at=recovery_at,
            max_attempts=max_attempts,
            retry_time_for=retry_time_for,
        ):
            recovered += 1
    return recovered


def _recover_one(
    session: Session,
    event_id: int,
    *,
    cutoff: datetime,
    recovery_at: datetime,
    max_attempts: int,
    retry_time_for: RetryTimeFor,
) -> bool:
    """Recover one candidate in a short transaction; ``False`` means skipped.

    The initial SELECT supplies ``attempt_count`` for the retry calculation,
    but it is not the authority: both updates below repeat the stale predicate,
    so an event that was finalised or recovered after the candidate sweep
    matches no row and is left alone.
    """
    try:
        attempt_count = session.scalars(
            select(Event.attempt_count).where(
                Event.id == event_id,
                Event.status == EventStatus.PROCESSING,
                Event.claimed_at.is_not(None),
                Event.claimed_at <= cutoff,
            )
        ).one_or_none()
        if attempt_count is None:
            session.rollback()
            return False

        attempt_id = session.scalars(
            select(Attempt.id).where(
                Attempt.event_id == event_id,
                Attempt.outcome == AttemptOutcome.RUNNING,
            )
        ).one_or_none()

        if attempt_id is None:
            logger.warning(
                "Stale event %s has no RUNNING attempt; recovering it without "
                "attempt history",
                event_id,
            )
        else:
            attempt_result = session.execute(
                update(Attempt)
                .where(
                    Attempt.id == attempt_id,
                    Attempt.outcome == AttemptOutcome.RUNNING,
                )
                .values(
                    outcome=AttemptOutcome.ABANDONED,
                    finished_at=recovery_at,
                    error_type=LEASE_EXPIRED_ERROR_TYPE,
                    error_message=LEASE_EXPIRED_MESSAGE,
                )
                .execution_options(synchronize_session=False)
            )
            if attempt_result.rowcount != 1:
                # The handler may have finalised the attempt between the
                # SELECT and this UPDATE. The event guard below decides; if the
                # event was finalised too, it will match no row and the whole
                # transaction rolls back.
                logger.warning(
                    "Attempt %s for stale event %s is no longer RUNNING; "
                    "recovering the event anyway",
                    attempt_id,
                    event_id,
                )

        exhausted = attempt_count >= max_attempts
        event_values: dict[str, object] = {
            "status": EventStatus.DEAD if exhausted else EventStatus.FAILED,
            "claimed_at": None,
            "worker_id": None,
            "last_error": LEASE_EXPIRED_MESSAGE,
            "updated_at": recovery_at,
            "completed_at": recovery_at if exhausted else None,
            "next_attempt_at": None if exhausted else retry_time_for(attempt_count),
        }

        event_result = session.execute(
            update(Event)
            .where(
                Event.id == event_id,
                Event.status == EventStatus.PROCESSING,
                Event.claimed_at.is_not(None),
                Event.claimed_at <= cutoff,
            )
            .values(**event_values)
            .execution_options(synchronize_session=False)
        )
        if event_result.rowcount != 1:
            logger.info("Event %s is no longer stale; skipping recovery", event_id)
            session.rollback()
            return False

        session.commit()
    except Exception:
        session.rollback()
        raise

    return True


def finalize_success(session: Session, claim: ClaimedEvent, *, now: datetime) -> bool:
    """Mark the attempt ``SUCCESS`` and the event ``DONE`` in one transaction."""
    return _finalize(
        session,
        claim,
        now=now,
        attempt_outcome=AttemptOutcome.SUCCESS,
        event_values={
            "status": EventStatus.DONE,
            "completed_at": now,
            "last_error": None,
            "next_attempt_at": None,
        },
    )


def finalize_permanent_failure(
    session: Session,
    claim: ClaimedEvent,
    *,
    now: datetime,
    error_type: str,
    error_message: str | None,
) -> bool:
    """Mark the attempt ``FAILED`` and the event ``DEAD`` in one transaction.

    Used for deterministic failures such as invalid JSON: a retry cannot
    succeed, so the event must not remain claimable. ``completed_at`` records
    the terminal moment and ``next_attempt_at`` is cleared, because a terminal
    event has no schedule. This path never computes or applies a retry delay.
    """
    return _finalize(
        session,
        claim,
        now=now,
        attempt_outcome=AttemptOutcome.FAILED,
        event_values={
            "status": EventStatus.DEAD,
            "completed_at": now,
            "last_error": error_message,
            "next_attempt_at": None,
        },
        error_type=error_type,
        error_message=error_message,
    )


def finalize_handler_failure(
    session: Session,
    claim: ClaimedEvent,
    *,
    now: datetime,
    max_attempts: int,
    retry_delay: float,
    error_type: str,
    error_message: str | None,
) -> bool:
    """Mark the attempt ``FAILED`` and reschedule the event, or exhaust it.

    ``claim.attempt_number`` is the ``attempt_count`` written by the atomic
    claim, so it is the authoritative position in the budget. When it has
    reached ``max_attempts`` the event becomes terminal ``DEAD`` with
    ``completed_at`` set. Otherwise the event returns to ``FAILED`` with
    ``next_attempt_at`` at ``now`` plus ``retry_delay``, which makes it
    claimable only once that moment arrives.

    ``retry_delay`` is supplied by the caller rather than calculated here so the
    repository does not depend on the service layer; the worker applies
    :func:`app.services.retry.calculate_retry_delay` with its injected RNG. It
    is ignored when the budget is exhausted.
    """
    if claim.attempt_number >= max_attempts:
        event_values: dict[str, object] = {
            "status": EventStatus.DEAD,
            "completed_at": now,
            "last_error": error_message,
            "next_attempt_at": None,
        }
    else:
        event_values = {
            "status": EventStatus.FAILED,
            "completed_at": None,
            "last_error": error_message,
            "next_attempt_at": now + timedelta(seconds=retry_delay),
        }

    return _finalize(
        session,
        claim,
        now=now,
        attempt_outcome=AttemptOutcome.FAILED,
        event_values=event_values,
        error_type=error_type,
        error_message=error_message,
    )


def _finalize(
    session: Session,
    claim: ClaimedEvent,
    *,
    now: datetime,
    attempt_outcome: AttemptOutcome,
    event_values: dict[str, object],
    error_type: str | None = None,
    error_message: str | None = None,
) -> bool:
    """Write the attempt outcome and the event transition atomically.

    The attempt update is the authoritative guard. If it matches zero rows the
    lease was already finalised (or recovered), so the event is left untouched:
    at-least-once execution means the first recorded outcome wins.
    """
    attempt_result = session.execute(
        update(Attempt)
        .where(
            Attempt.id == claim.attempt_id,
            Attempt.outcome == AttemptOutcome.RUNNING,
        )
        .values(
            outcome=attempt_outcome,
            finished_at=now,
            error_type=error_type,
            error_message=error_message,
        )
        .execution_options(synchronize_session=False)
    )
    if attempt_result.rowcount != 1:
        logger.warning(
            "Attempt %s is not RUNNING; leaving event %s history untouched",
            claim.attempt_id,
            claim.event_id,
        )
        session.rollback()
        return False

    event_result = session.execute(
        update(Event)
        .where(
            Event.id == claim.event_id,
            Event.status == EventStatus.PROCESSING,
        )
        .values(
            **{
                "claimed_at": None,
                "worker_id": None,
                "updated_at": now,
                **event_values,
            }
        )
        .execution_options(synchronize_session=False)
    )
    if event_result.rowcount != 1:
        logger.warning(
            "Event %s is no longer PROCESSING; rolling back finalisation",
            claim.event_id,
        )
        session.rollback()
        return False

    session.commit()
    return True
