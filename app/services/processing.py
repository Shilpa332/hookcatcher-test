"""Payload parsing and handler dispatch for a claimed event.

The raw body is re-validated here, never trusted from ingest: decode UTF-8,
parse JSON, require a top-level object, and only then look up a handler. A
payload that fails those steps is a *permanent* failure -- the signature was
valid, so the bytes are what the provider sent, and retrying cannot change
them.

Handler exceptions are not caught. ``process_event`` either returns normally,
meaning processing succeeded, or raises: :class:`PermanentProcessingError` for
a deterministic payload defect, or the handler's own exception for an
execution failure. The caller decides the event's terminal state.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from app.repositories.claims import ClaimedEvent
from app.services.handlers import HandlerContext, HandlerRegistry

logger = logging.getLogger(__name__)


class PermanentProcessingError(Exception):
    """A deterministic payload failure that a retry cannot fix."""


def parse_payload(payload: bytes) -> dict[str, Any]:
    """Decode the raw body and require a JSON object.

    Raises:
        PermanentProcessingError: when the bytes are not UTF-8, not valid
            JSON, or decode to something other than an object. Messages are
            fixed strings and never include payload contents.
    """
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        raise PermanentProcessingError("payload is not valid UTF-8") from None

    try:
        parsed: Any = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        raise PermanentProcessingError("payload is not valid JSON") from None

    if not isinstance(parsed, dict):
        raise PermanentProcessingError("payload must be a JSON object")

    return parsed


def process_event(claim: ClaimedEvent, registry: HandlerRegistry) -> None:
    """Parse and dispatch one claimed event.

    Returns normally when the event is handled or has no registered handler, so
    unknown valid event types finish successfully. Raises
    :class:`PermanentProcessingError` for bad payloads and propagates any
    exception raised by the handler; the caller maps both to database state.
    """
    payload = parse_payload(claim.payload)

    if claim.event_type is None:
        # No event type header means there is nothing to dispatch to. The
        # payload itself was valid, so this is a successful no-op.
        return

    handler = registry.resolve(claim.provider, claim.event_type)
    if handler is None:
        logger.info(
            "No handler for provider=%s event_type=%s; completing event %s",
            claim.provider,
            claim.event_type,
            claim.event_id,
        )
        return

    handler(
        HandlerContext(
            event_id=claim.event_id,
            provider=claim.provider,
            event_type=claim.event_type,
            payload=payload,
        )
    )
