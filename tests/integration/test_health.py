"""The health endpoint reflects real database reachability."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def test_healthz_reports_ok(client):
    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "db": "ok", "worker": "disabled"}


def test_healthz_reports_database_failure(tmp_path: Path):
    missing_parent = tmp_path / "does-not-exist" / "hookcatcher.db"
    settings = Settings(
        _env_file=None,
        admin_token="x" * 16,
        database_url=f"sqlite:///{missing_parent}",
        worker_enabled=False,
    )
    app = create_app(settings)

    with TestClient(app) as test_client:
        response = test_client.get("/healthz")

    assert response.status_code == 503
    assert response.json()["db"] == "error"
    assert response.json()["status"] == "degraded"


def test_worker_runs_when_enabled_and_stops_on_shutdown(tmp_path: Path):
    settings = Settings(
        _env_file=None,
        admin_token="x" * 16,
        database_url=f"sqlite:///{tmp_path / 'worker-test.db'}",
        worker_enabled=True,
        worker_poll_interval_seconds=0.05,
    )
    app = create_app(settings)

    with TestClient(app) as test_client:
        worker = app.state.worker
        assert worker is not None
        assert worker.is_running is True
        response = test_client.get("/healthz")
        assert response.json()["worker"] == "running"

    assert worker.is_running is False
    assert app.state.worker is None


def test_worker_reports_stopped_when_its_thread_is_not_alive(tmp_path: Path):
    settings = Settings(
        _env_file=None,
        admin_token="x" * 16,
        database_url=f"sqlite:///{tmp_path / 'worker-test.db'}",
        worker_enabled=True,
        worker_poll_interval_seconds=0.05,
    )
    app = create_app(settings)

    with TestClient(app) as test_client:
        assert app.state.worker is not None
        app.state.worker.stop()  # health must reflect liveness, not existence
        response = test_client.get("/healthz")

    assert response.json()["worker"] == "stopped"


def test_worker_does_not_start_when_schema_initialisation_fails(tmp_path: Path):
    missing_parent = tmp_path / "does-not-exist" / "hookcatcher.db"
    settings = Settings(
        _env_file=None,
        admin_token="x" * 16,
        database_url=f"sqlite:///{missing_parent}",
        worker_enabled=True,
    )
    app = create_app(settings)

    with TestClient(app) as test_client:
        assert app.state.worker is None
        response = test_client.get("/healthz")

    assert response.status_code == 503
    assert response.json()["worker"] == "not_started"
