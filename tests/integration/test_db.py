"""Database wiring: per-connection pragmas and deliberate WAL initialisation."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app.db import (
    build_engine,
    build_session_factory,
    enable_wal,
    get_session,
)


def test_connection_pragmas_are_applied(settings):
    engine = build_engine(settings.database_url)
    try:
        with engine.connect() as connection:
            foreign_keys = connection.execute(text("PRAGMA foreign_keys")).scalar()
            busy_timeout = connection.execute(text("PRAGMA busy_timeout")).scalar()
            synchronous = connection.execute(text("PRAGMA synchronous")).scalar()
    finally:
        engine.dispose()

    assert foreign_keys == 1
    assert busy_timeout == 5000
    assert synchronous == 1  # NORMAL


def test_wal_is_not_enabled_by_building_the_engine(settings):
    engine = build_engine(settings.database_url)
    try:
        with engine.connect() as connection:
            mode = connection.execute(text("PRAGMA journal_mode")).scalar()
    finally:
        engine.dispose()

    assert str(mode).lower() != "wal"


def test_enable_wal_enables_wal_for_file_backed_database(settings):
    engine = build_engine(settings.database_url)
    try:
        enable_wal(engine)
        with engine.connect() as connection:
            mode = connection.execute(text("PRAGMA journal_mode")).scalar()
    finally:
        engine.dispose()

    assert str(mode).lower() == "wal"


def test_wal_persists_across_engine_instances(settings):
    first_engine = build_engine(settings.database_url)
    try:
        enable_wal(first_engine)
    finally:
        first_engine.dispose()

    # A brand-new engine has no memory of the first one; WAL must still be set
    # because it is stored in the database file.
    second_engine = build_engine(settings.database_url)
    try:
        with second_engine.connect() as connection:
            mode = connection.execute(text("PRAGMA journal_mode")).scalar()
    finally:
        second_engine.dispose()

    assert str(mode).lower() == "wal"


def test_enable_wal_rejects_in_memory_database():
    engine = build_engine("sqlite://")
    try:
        with pytest.raises(RuntimeError, match="file-backed"):
            enable_wal(engine)
    finally:
        engine.dispose()


def test_session_factory_executes_queries(settings):
    engine = build_engine(settings.database_url)
    factory = build_session_factory(engine)
    try:
        with factory() as session:
            assert session.execute(text("SELECT 1")).scalar() == 1
    finally:
        engine.dispose()


def test_get_session_rolls_back_and_closes_when_the_request_raises(
    session_factory,
    monkeypatch: pytest.MonkeyPatch,
):
    """A failing request must not leave a transaction or connection open."""
    session = session_factory()
    calls: list[str] = []
    original_rollback = session.rollback
    original_close = session.close

    def tracked_rollback() -> None:
        calls.append("rollback")
        original_rollback()

    def tracked_close() -> None:
        calls.append("close")
        original_close()

    monkeypatch.setattr(session, "rollback", tracked_rollback)
    monkeypatch.setattr(session, "close", tracked_close)

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(session_factory=lambda: session))
    )
    dependency = get_session(request)

    assert next(dependency) is session
    with pytest.raises(RuntimeError, match="boom"):
        dependency.throw(RuntimeError("boom"))

    assert calls == ["rollback", "close"]
