"""The Attempt model: one claim (and its outcome) for an Event.

The row is inserted in the same transaction as the claim that increments
``Event.attempt_count``. Its ``RUNNING`` state is what crash recovery looks
for when a worker dies mid-handler.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, utcnow
from app.models.enums import AttemptOutcome, enum_values

if TYPE_CHECKING:
    from app.models.event import Event


class Attempt(Base):
    """One processing attempt, including its terminal outcome."""

    __tablename__ = "attempts"
    __table_args__ = (
        # A claim is uniquely identified by (event, cycle, attempt number).
        UniqueConstraint(
            "event_id",
            "cycle",
            "attempt_number",
            name="uq_attempts_event_cycle_number",
        ),
        CheckConstraint("cycle >= 1", name="cycle_positive"),
        CheckConstraint("attempt_number >= 1", name="attempt_number_positive"),
        Index("ix_attempts_event_id_cycle", "event_id", "cycle"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[int] = mapped_column(
        ForeignKey("events.id", ondelete="CASCADE"),
        nullable=False,
    )
    cycle: Mapped[int] = mapped_column(Integer, nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[AttemptOutcome] = mapped_column(
        Enum(
            AttemptOutcome,
            native_enum=False,
            create_constraint=True,
            validate_strings=True,
            values_callable=enum_values,
            length=16,
            name="attempt_outcome",
        ),
        nullable=False,
        default=AttemptOutcome.RUNNING,
    )
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    worker_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    event: Mapped["Event"] = relationship(back_populates="attempts")
