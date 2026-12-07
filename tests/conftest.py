"""Shared pytest fixtures.

The environment default below is set *before* importing ``app.main`` because
that module builds the module-level ASGI app, and construction is fail-closed:
it needs an admin token. Tests that exercise the failure path delete the
variable explicitly.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("HOOKCATCHER_ADMIN_TOKEN", "test-admin-token-0123456789abcdef")

from collections.abc import Iterator  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import Engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.config import Settings  # noqa: E402
from app.db import (  # noqa: E402
    build_engine,
    build_session_factory,
    enable_wal,
    init_schema,
)
from app.main import create_app  # noqa: E402

TEST_ADMIN_TOKEN = "test-admin-token-0123456789abcdef"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Isolated settings pointing at a per-test SQLite file."""
    return Settings(
        _env_file=None,
        admin_token=TEST_ADMIN_TOKEN,
        database_url=f"sqlite:///{tmp_path / 'hookcatcher-test.db'}",
        provider_secrets={"github": "test-github-secret"},
        worker_enabled=False,
    )


@pytest.fixture
def engine(settings: Settings) -> Iterator[Engine]:
    """A per-test file database with WAL and the full schema applied."""
    engine = build_engine(settings.database_url)
    enable_wal(engine)
    init_schema(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def session_factory(engine: Engine) -> sessionmaker[Session]:
    """A session factory bound to the per-test engine."""
    return build_session_factory(engine)


@pytest.fixture
def session(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """A session that is always closed, even when a test raises."""
    with session_factory() as session:
        yield session


@pytest.fixture
def app(settings: Settings):
    """A fresh application instance, not the module-level one."""
    return create_app(settings)


@pytest.fixture
def client(app):
    """TestClient context manager so the lifespan (engine setup) runs."""
    with TestClient(app) as test_client:
        yield test_client
