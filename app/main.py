"""FastAPI application factory and process lifespan.

This module wires the foundation: settings, database engine/session factory,
logging, the health check, the webhook router and the background worker. The
worker is started once the database schema is usable and stopped before the
engine is disposed.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.api.events import router as events_router
from app.api.webhooks import router as webhooks_router
from app.config import Settings, get_settings
from app.db import (
    build_engine,
    build_session_factory,
    enable_wal,
    get_session,
    init_schema,
)
from app.logging import configure_logging
from app.services.handlers import build_default_registry
from app.worker import Worker

logger = logging.getLogger(__name__)


def _worker_state(app: FastAPI) -> str:
    """Report the worker's real thread health, not merely its existence."""
    settings: Settings = app.state.settings
    if not settings.worker_enabled:
        return "disabled"

    worker: Worker | None = getattr(app.state, "worker", None)
    if worker is None:
        return "not_started"
    return "running" if worker.is_running else "stopped"


def _initialise_database(engine: Engine) -> bool:
    """Enable WAL and create missing tables; report whether the schema is usable.

    Failures are logged rather than raised so /healthz can report an unreachable
    database instead of the process exiting (M0 behaviour). The return value
    gates the worker: it must never start against an unusable schema.
    """
    try:
        enable_wal(engine)
    except SQLAlchemyError:
        logger.warning(
            "Could not enable SQLite WAL mode; the database may be "
            "unreachable. Health checks will report the failure.",
            exc_info=True,
        )

    try:
        init_schema(engine)
    except SQLAlchemyError:
        # Ingest treats a missing schema as a server error, never a 202.
        logger.warning(
            "Could not create the database schema; the database may be "
            "unreachable. Health checks will report the failure.",
            exc_info=True,
        )
        return False

    return True


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the application. Tests pass explicit settings for isolation."""
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level)
        engine = build_engine(settings.database_url)
        app.state.engine = engine
        session_factory: sessionmaker[Session] = build_session_factory(engine)
        app.state.session_factory = session_factory

        worker: Worker | None = None
        try:
            schema_ready = _initialise_database(engine)

            if settings.worker_enabled and schema_ready:
                # Claiming and processing both need a usable schema; starting
                # earlier would only produce a noisy failing loop.
                worker = Worker(session_factory, settings, build_default_registry())
                worker.start()
                app.state.worker = worker

            logger.info(
                "HookCatcher starting: database=%s worker=%s "
                "(single-process mode: one worker thread; do not share this "
                "SQLite file with another process)",
                settings.database_url,
                _worker_state(app),
            )
            yield
        finally:
            # Stop and join before disposing the engine so no worker query can
            # outlive the connections it uses. Runs on startup failure too, so
            # a half-started process never leaves a thread or engine behind.
            if worker is not None:
                worker.stop()
                app.state.worker = None
            engine.dispose()
            logger.info("HookCatcher stopped")

    app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = None
    app.state.session_factory = None
    app.state.worker = None

    app.include_router(webhooks_router)
    app.include_router(events_router)

    @app.get("/healthz", tags=["ops"])
    def healthz(
        request: Request,
        session: Session = Depends(get_session),
    ) -> JSONResponse:
        """Liveness/readiness probe: process up and database reachable."""
        worker = _worker_state(request.app)
        try:
            session.execute(text("SELECT 1"))
        except SQLAlchemyError:
            logger.exception("Health check failed: database unreachable")
            return JSONResponse(
                status_code=503,
                content={"status": "degraded", "db": "error", "worker": worker},
            )
        return JSONResponse(
            status_code=200,
            content={"status": "ok", "db": "ok", "worker": worker},
        )

    return app


app = create_app()
