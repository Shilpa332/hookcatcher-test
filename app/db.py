"""Database engine, session factory and SQLite configuration.

SQLAlchemy is used synchronously. Endpoints are declared with ``def`` so
FastAPI runs them in its worker threadpool; the background worker gets its own
thread. That keeps blocking database calls off the event loop without
introducing async database drivers.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from fastapi import Request
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.models import Base

CONNECTION_PRAGMAS = (
    "PRAGMA foreign_keys = ON",
    "PRAGMA synchronous = NORMAL",
    "PRAGMA busy_timeout = 5000",
)
"""Pragmas that must be applied to every connection.

``foreign_keys`` is off by default in SQLite; ``busy_timeout`` makes writer
contention wait briefly instead of failing immediately. ``journal_mode`` is
deliberately absent: WAL is a persistent database property, not a
per-connection setting (see :func:`enable_wal`).
"""

WAL_PRAGMA = "PRAGMA journal_mode = WAL"


def build_engine(database_url: str) -> Engine:
    """Create an engine with SQLite-specific connection settings.

    ``check_same_thread=False`` is required because connections are created in
    one worker thread and may be reused by another; SQLAlchemy's pool still
    guarantees a single connection is never used by two threads at once.

    WAL is not enabled here. It is a one-time database initialisation performed
    explicitly by :func:`enable_wal` during application startup.
    """
    is_sqlite = database_url.startswith("sqlite")
    connect_args: dict[str, Any] = (
        {"check_same_thread": False, "timeout": 5} if is_sqlite else {}
    )
    engine = create_engine(database_url, connect_args=connect_args)

    if is_sqlite:

        @event.listens_for(engine, "connect")
        def _apply_connection_pragmas(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            try:
                for pragma in CONNECTION_PRAGMAS:
                    cursor.execute(pragma)
            finally:
                cursor.close()

    return engine


def enable_wal(engine: Engine) -> None:
    """Enable SQLite WAL mode once for the database behind ``engine``.

    ``journal_mode`` is stored in the database file itself, so setting it on
    every new connection is redundant and repeatedly takes the exclusive lock.
    It is therefore initialised once, at startup.

    AUTOCOMMIT is used because SQLite refuses to change journal mode inside a
    transaction. A file-backed database is required: in-memory databases report
    ``memory`` and cannot use WAL, so failing loudly here is better than
    silently running with a weaker concurrency model.
    """
    with engine.connect().execution_options(
        isolation_level="AUTOCOMMIT"
    ) as connection:
        mode = connection.exec_driver_sql(WAL_PRAGMA).scalar()

    if str(mode).lower() != "wal":
        raise RuntimeError(
            "Could not enable SQLite WAL mode "
            f"(journal_mode={mode!r}); HookCatcher requires a file-backed "
            "SQLite database"
        )


def init_schema(engine: Engine) -> None:
    """Create any missing tables on the database behind ``engine``.

    ``create_all`` is idempotent: it inspects the catalog and only creates
    tables that do not exist. It never alters an existing table, which is why
    this project has no migrations yet; a schema change means deleting the
    local development database.
    """
    Base.metadata.create_all(engine)


def build_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a session factory bound to ``engine``.

    ``expire_on_commit=False`` keeps attributes usable after a commit so
    response payloads can be built without an extra reload.
    """
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_session(request: Request) -> Iterator[Session]:
    """FastAPI dependency: one session per request, always closed."""
    factory: sessionmaker[Session] | None = getattr(
        request.app.state, "session_factory", None
    )
    if factory is None:
        raise RuntimeError("database is not initialised; is the app lifespan running?")

    session = factory()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
