"""The background worker loop: claim one event, handle it, record the outcome.

Each call to :func:`run_once` uses short-lived sessions and no session at all
while a handler runs. Stale leases are recovered first, the claim (event
transition plus ``RUNNING`` attempt row) is committed before the handler runs,
and the outcome is committed afterwards in a separate session. A handler
therefore never holds a transaction open, which matters because SQLite has a
single writer: a long transaction would block ingest.

Failure handling from M4:

* :class:`PermanentProcessingError` (invalid UTF-8/JSON, non-object JSON) is
  deterministic and ends ``DEAD`` after one attempt; no delay is computed.
* Any other handler exception ends ``FAILED`` with ``next_attempt_at`` set to
  now plus a jittered exponential backoff, until ``max_attempts`` claims are
  used. The attempt that exhausts the budget ends ``DEAD``.

The backoff RNG is injected so tests never wait or depend on real randomness.

Crash recovery runs at the start of every iteration: an event left
``PROCESSING`` past ``lease_timeout_seconds`` has its attempt marked
``ABANDONED`` and is rescheduled, or made terminal ``DEAD`` when its budget is
spent, before the next claim. Because there is one worker thread, recovery
never runs alongside a handler in this process. It cannot make execution
exactly-once: a handler that outlives its lease may run again afterwards.

The thread is a single daemon thread, matching the single-process,
single-worker constraint. ``run_once`` is a plain module function so tests can
drive one iteration without starting a thread.
"""

from __future__ import annotations

import logging
import random
import threading
from collections.abc import Callable
from datetime import datetime

from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.models import utcnow
from app.repositories.claims import (
    ClaimedEvent,
    claim_next_event,
    finalize_handler_failure,
    finalize_permanent_failure,
    finalize_success,
)
from app.services.handlers import HandlerRegistry
from app.services.processing import PermanentProcessingError, process_event
from app.services.recovery import recover_expired_events
from app.services.retry import Uniform, calculate_retry_delay

logger = logging.getLogger(__name__)

DEFAULT_WORKER_ID = "worker-1"
"""Stable identifier recorded on claims; there is only one worker by design."""

Clock = Callable[[], datetime]
"""Returns naive UTC. Injected so tests control scheduling and timing."""


def run_once(
    session_factory: sessionmaker[Session],
    registry: HandlerRegistry,
    *,
    settings: Settings,
    clock: Clock = utcnow,
    worker_id: str = DEFAULT_WORKER_ID,
    uniform: Uniform = random.uniform,
) -> bool:
    """Process at most one due event.

    Returns ``True`` when an event was claimed (whether it ended ``DONE``,
    ``DEAD`` or ``FAILED``), and ``False`` when nothing was eligible. Failures
    are recorded on the event rather than raised, so one bad event cannot stop
    the loop; only database errors propagate.

    Before claiming, every expired processing lease is recovered, so an event
    abandoned by a crash is rescheduled (or made terminal) before new work is
    taken. Recovery uses the same clock value, ``settings`` and jitter source
    as the rest of the iteration.

    The claim is committed in its own session before the handler is invoked.
    The outcome is written in a second session afterwards, so the handler runs
    with no transaction open. ``settings`` supplies the attempt budget and the
    backoff parameters; ``uniform`` is the injected jitter source.
    """
    now = clock()

    with session_factory() as session:
        recovered = recover_expired_events(
            session,
            now=now,
            settings=settings,
            uniform=uniform,
        )
    if recovered:
        logger.info("Recovered %s stale event(s)", recovered)

    with session_factory() as session:
        claim = claim_next_event(session, now=now, worker_id=worker_id)

    if claim is None:
        return False

    logger.info(
        "Processing event %s attempt %s worker=%s",
        claim.event_id,
        claim.attempt_number,
        worker_id,
    )

    error: Exception | None = None
    try:
        process_event(claim, registry)
    except PermanentProcessingError as exc:
        error = exc
        logger.warning(
            "Event %s permanently failed: %s", claim.event_id, exc
        )
    except Exception as exc:  # noqa: BLE001 - recorded as the event outcome
        error = exc
        logger.error(
            "Handler failed for event %s (%s)",
            claim.event_id,
            type(exc).__name__,
            exc_info=True,
        )
    else:
        logger.info("Event %s processed", claim.event_id)

    _finalize(
        session_factory,
        claim,
        now=clock(),
        error=error,
        settings=settings,
        uniform=uniform,
    )
    return True


def _finalize(
    session_factory: sessionmaker[Session],
    claim: ClaimedEvent,
    *,
    now: datetime,
    error: Exception | None,
    settings: Settings,
    uniform: Uniform,
) -> None:
    """Write the outcome in its own short-lived session.

    ``error`` is ``None`` for success, a :class:`PermanentProcessingError` for a
    deterministic payload defect, and any other exception for a transient
    handler failure. Messages are stored on the event and attempt; payloads are
    not.

    A retry delay is computed only for the transient path, so a permanent
    failure can never be scheduled for another attempt.
    """
    with session_factory() as session:
        if error is None:
            finalize_success(session, claim, now=now)
            return

        error_type, error_message = _describe(error)
        if isinstance(error, PermanentProcessingError):
            finalize_permanent_failure(
                session,
                claim,
                now=now,
                error_type=error_type,
                error_message=error_message,
            )
            return

        retry_delay = calculate_retry_delay(
            claim.attempt_number,
            settings,
            uniform=uniform,
        )
        finalize_handler_failure(
            session,
            claim,
            now=now,
            max_attempts=settings.max_attempts,
            retry_delay=retry_delay,
            error_type=error_type,
            error_message=error_message,
        )


def _describe(error: Exception) -> tuple[str, str | None]:
    """Return what is stored on the attempt: bounded type name and message."""
    # ``Attempt.error_type`` is String(128); error messages are Text.
    return type(error).__name__[:128], str(error) or None


class Worker:
    """One daemon thread that calls :func:`run_once` on a poll interval.

    Start and stop are driven by a :class:`threading.Event`: setting it wakes
    the poll wait immediately, so shutdown does not wait out the interval.
    ``stop`` joins the thread with a timeout and logs if it does not finish,
    which can happen when a handler outlives the timeout.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        registry: HandlerRegistry,
        *,
        clock: Clock = utcnow,
        worker_id: str = DEFAULT_WORKER_ID,
        uniform: Uniform = random.uniform,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._poll_interval = settings.worker_poll_interval_seconds
        self._registry = registry
        self._clock = clock
        self._worker_id = worker_id
        self._uniform = uniform
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self) -> None:
        """Start the worker thread. Raises ``RuntimeError`` if already running."""
        if self.is_running:
            raise RuntimeError("worker is already running")

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="hookcatcher-worker",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Ask the thread to stop and wait up to ``timeout`` seconds for it.

        A handler already in flight is not interrupted; the thread exits after
        it returns. The timeout exists so shutdown never blocks indefinitely.
        """
        self._stop_event.set()
        thread = self._thread
        if thread is None:
            return

        thread.join(timeout)
        if thread.is_alive():
            logger.warning(
                "Worker thread did not stop within %.1f seconds; it will exit "
                "after the current handler returns",
                timeout,
            )

    def run_once(self) -> bool:
        """One polling iteration; see the module-level :func:`run_once`."""
        return run_once(
            self._session_factory,
            self._registry,
            settings=self._settings,
            clock=self._clock,
            worker_id=self._worker_id,
            uniform=self._uniform,
        )

    def _run(self) -> None:
        """Poll until stopped, waiting only when there was nothing to do."""
        logger.info(
            "Worker %s started (poll interval %.3fs)",
            self._worker_id,
            self._poll_interval,
        )
        try:
            while not self._stop_event.is_set():
                try:
                    processed = self.run_once()
                except Exception:  # noqa: BLE001 - one iteration must not kill the loop
                    logger.exception(
                        "Worker iteration failed; retrying in %.3fs",
                        self._poll_interval,
                    )
                    processed = False

                if not processed:
                    self._stop_event.wait(self._poll_interval)
        finally:
            logger.info("Worker %s stopped", self._worker_id)
