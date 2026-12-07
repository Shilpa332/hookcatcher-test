"""Handler registry and the boundary between processing and handlers.

A handler is ordinary synchronous code that receives a :class:`HandlerContext`
and returns ``None``. The context carries only values: the event identity, the
provider, the event type and the already-parsed payload. It deliberately
carries no database session, because a handler must not hold a transaction
open -- SQLite has a single writer and a long transaction blocks ingest.

Handlers are keyed by ``(provider, event_type)``. An unknown key is not an
error: processing treats it as a valid event with nothing to do and completes
the event successfully. That keeps unknown event types from masking bad
payloads, which are rejected during parsing instead.

Handlers must be idempotent on ``event_id``. Execution is at-least-once: the
worker recovers stale leases (M6), so a handler that outlives its lease may be
invoked again for the same event.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

HandlerPayload = dict[str, Any]


@dataclass(frozen=True, slots=True)
class HandlerContext:
    """Everything a handler may use. Plain values only, no ORM or session."""

    event_id: int
    provider: str
    event_type: str
    payload: HandlerPayload


Handler = Callable[[HandlerContext], None]


class HandlerRegistry:
    """A ``(provider, event_type)`` to handler map, built once at startup.

    Registration is explicit so a missing or duplicate handler is a programming
    error surfaced at construction, not a silent no-op at runtime. Provider
    names are matched case-insensitively to mirror provider resolution at
    ingest. Event types are provider-defined and matched exactly.
    """

    def __init__(self) -> None:
        self._handlers: dict[tuple[str, str], Handler] = {}

    def register(self, provider: str, event_type: str, handler: Handler) -> None:
        """Register ``handler`` for one provider event type.

        Raises:
            ValueError: if the key is already registered. Two handlers for the
                same event would make dispatch depend on registration order.
        """
        key = (provider.strip().lower(), event_type)
        if key in self._handlers:
            raise ValueError(
                f"handler already registered for provider={key[0]!r} "
                f"event_type={key[1]!r}"
            )
        self._handlers[key] = handler

    def resolve(self, provider: str, event_type: str) -> Handler | None:
        """Return the handler for a key, or ``None`` when nothing is registered."""
        return self._handlers.get((provider.strip().lower(), event_type))


def _noop_ping(context: HandlerContext) -> None:
    """A ping has no side effects to perform; completing the event is the goal."""
    return None


def build_default_registry() -> HandlerRegistry:
    """Build the registry used by the worker.

    GitHub and generic both emit ``ping`` events on webhook setup. Handling
    them as no-ops demonstrates successful processing end to end without
    inventing business logic M3 does not have.
    """
    registry = HandlerRegistry()
    registry.register("github", "ping", _noop_ping)
    registry.register("generic", "ping", _noop_ping)
    return registry
