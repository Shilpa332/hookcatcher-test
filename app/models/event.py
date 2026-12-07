"""The Event model: one received webhook delivery, stored verbatim.

An Event is created by ingest (M2) and processed by the worker (M3+). It is
the durable unit of truth: the raw bytes, the deduplication identity and the
processing state all live on this row.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, utcnow
from app.models.enums import DedupeBasis, EventStatus, enum_values

if TYPE_CHECKING:
    from app.models.attempt import Attempt


class Event(Base):
    """A single webhook delivery and its processing state."""

    __tablename__ = "events"
    __table_args__ = (
        # The idempotency invariant: one provider delivery identity can only
        # be stored once. Ingest treats IntegrityError as "already received".
        UniqueConstraint(
            "provider",
            "dedupe_key",
            name="uq_events_provider_dedupe_key",
        ),
        CheckConstraint("attempt_count >= 0", name="attempt_count_non_negative"),
        CheckConstraint("cycle >= 1", name="cycle_positive"),
        # The worker's poll: status IN (...) AND next_attempt_at <= now.
        Index("ix_events_status_next_attempt_at", "status", "next_attempt_at"),
        # Listing/filtering by provider, newest first (M5).
        Index("ix_events_provider_received_at", "provider", "received_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    # Deduplication identity. ``dedupe_key`` is namespaced ("id:..." or
    # "body:...") so a delivery ID and a body hash can never collide.
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    dedupe_basis: Mapped[DedupeBasis] = mapped_column(
        Enum(
            DedupeBasis,
            native_enum=False,
            create_constraint=True,
            validate_strings=True,
            values_callable=enum_values,
            length=16,
            name="dedupe_basis",
        ),
        nullable=False,
    )
    delivery_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # What the payload claims to be. Unknown but valid types are a no-op.
    event_type: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # Processing state machine: received -> processing -> done | failed -> dead.
    status: Mapped[EventStatus] = mapped_column(
        Enum(
            EventStatus,
            native_enum=False,
            create_constraint=True,
            validate_strings=True,
            values_callable=enum_values,
            length=16,
            name="event_status",
        ),
        nullable=False,
        default=EventStatus.RECEIVED,
    )

    # The exact bytes received. Never re-serialise: HMAC verification and
    # handlers must see byte-for-byte what the provider sent.
    payload: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    headers: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False, default=dict)
    content_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # False by default: ingest must explicitly record a successful HMAC check.
    # Failing closed here means a forgotten verification can never look valid.
    signature_valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    received_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    # Claims used in the CURRENT cycle. Replay increments ``cycle`` and resets
    # this to zero, so max_attempts bounds each cycle independently.
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cycle: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    # Scheduling and lease state. ``next_attempt_at`` defaults to "now" so a
    # freshly received event is immediately claimable.
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, default=utcnow
    )
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    worker_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    attempts: Mapped[list["Attempt"]] = relationship(
        back_populates="event",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="(Attempt.cycle, Attempt.attempt_number)",
    )
