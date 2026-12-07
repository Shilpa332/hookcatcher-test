"""Enumerations stored as short lowercase strings in SQLite."""

from __future__ import annotations

from enum import StrEnum


class EventStatus(StrEnum):
    """The event processing state machine."""

    RECEIVED = "received"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"
    DEAD = "dead"


class AttemptOutcome(StrEnum):
    """How a single attempt ended. RUNNING means it has not finished yet."""

    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    ABANDONED = "abandoned"


class DedupeBasis(StrEnum):
    """Why two deliveries are considered the same event."""

    DELIVERY_ID = "delivery_id"
    BODY_SHA256 = "body_sha256"


def enum_values(enum_cls: type[StrEnum]) -> list[str]:
    """Return the stored string values for a ``StrEnum`` class.

    SQLAlchemy stores enum *names* by default; using values keeps the database
    readable and stable even if a member is renamed later.
    """
    return [member.value for member in enum_cls]
