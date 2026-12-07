"""Declarative base and the single source of naive-UTC timestamps."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}
"""Deterministic constraint names.

SQLite invents names for unnamed constraints. Stable names make failures
readable in logs and let tests assert on a specific constraint.
"""


def utcnow() -> datetime:
    """Return the current UTC time as a naive ``datetime``.

    SQLite has no timezone-aware type, and comparing aware with naive values
    raises ``TypeError``. Every timestamp in HookCatcher therefore comes from
    this one helper.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    """Base class for all ORM models."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)
