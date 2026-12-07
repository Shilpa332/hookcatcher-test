"""Run a deterministic, self-contained HookCatcher demonstration.

The script drives the real application: the real FastAPI routes, the real
HMAC-SHA256 webhook verification, the real replay endpoint, the real worker
iteration and the real repositories. Only two things are controlled:

* a file-backed temporary SQLite database, removed when the script exits;
* a fixed clock and a deterministic zero-jitter source, so retries are exact
  and the run never sleeps or depends on wall-clock ordering.

Four scenarios are printed as a numbered transcript. Every step is checked
with an assertion, so a regression makes the process exit non-zero.

Run it from the repository root:

    python scripts/demo.py
"""

from __future__ import annotations

import hashlib
import hmac
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

DEMO_ADMIN_TOKEN = "demo-admin-token-0123456789abcdef"
DEMO_GITHUB_SECRET = "demo-github-signing-secret"
LEASE_TIMEOUT_SECONDS = 60
STALE_LEASE_AGE_SECONDS = 2 * LEASE_TIMEOUT_SECONDS
RETRY_FAILURES = 1

# ``app.main`` builds a module-level application at import time and is
# fail-closed without an admin token. The path bootstrap and the environment
# default must therefore happen before the application imports below.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

os.environ.setdefault("HOOKCATCHER_ADMIN_TOKEN", DEMO_ADMIN_TOKEN)

# pylint: disable=wrong-import-position
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import (  # noqa: E402
    Attempt,
    AttemptOutcome,
    DedupeBasis,
    Event,
    EventStatus,
    utcnow,
)
from app.services.handlers import (  # noqa: E402
    Handler,
    HandlerContext,
    HandlerRegistry,
)
from app.services.processing import PermanentProcessingError  # noqa: E402
from app.worker.loop import run_once  # noqa: E402

SummaryRow = tuple[str, str]


class DemoClock:
    """A fixed clock the demonstration advances by hand.

    The application only ever reads the clock; nothing here consults real
    time, so retry timing is fully deterministic.
    """

    def __init__(self, now: datetime) -> None:
        self._now = now

    def __call__(self) -> datetime:
        return self._now

    @property
    def now(self) -> datetime:
        """The current fixed time, for seeding and assertions."""
        return self._now

    def advance_to(self, when: datetime) -> None:
        """Move forward to ``when``; never move backwards."""
        self._now = max(self._now, when)


def zero_jitter(_low: float, _high: float) -> float:
    """Deterministic jitter: no randomness at all, so every delay is zero.

    Production uses ``random.uniform`` for full jitter. A test or demo injects
    this function instead, which makes retry times exact.
    """
    return 0.0


def sign(body: bytes, secret: str) -> str:
    """Build the ``sha256=<hex>`` signature GitHub would send."""
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def admin_headers(settings: Settings) -> dict[str, str]:
    """Build the bearer header the real admin routes expect."""
    token = settings.admin_token.get_secret_value()
    return {"Authorization": f"Bearer {token}"}


def post_webhook(
    client: TestClient,
    settings: Settings,
    *,
    delivery_id: str,
    event_type: str,
    body: bytes,
):
    """Send one correctly signed GitHub delivery through the real route."""
    secret = settings.provider_secrets["github"].get_secret_value()
    return client.post(
        "/webhooks/github",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": event_type,
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": sign(body, secret),
        },
    )


def fetch_detail(client: TestClient, settings: Settings, event_id: int) -> dict:
    """Read one event through the real admin detail endpoint."""
    response = client.get(f"/events/{event_id}", headers=admin_headers(settings))
    assert response.status_code == 200, response.text
    return response.json()


def show_event(detail: dict) -> None:
    """Print the parts of an event a reader needs to follow the transcript."""
    retry = detail["next_attempt_at"] or "none"
    print(
        f"    event {detail['id']}: status={detail['status'].upper()} "
        f"cycle={detail['cycle']} attempt_count={detail['attempt_count']} "
        f"next_attempt_at={retry}"
    )
    for attempt in detail["attempts"]:
        error_type = attempt["error_type"] or "-"
        print(
            f"      attempt {attempt['attempt_number']} "
            f"(cycle {attempt['cycle']}): "
            f"{attempt['outcome'].upper()} error_type={error_type}"
        )


def show_attempt_history(detail: dict) -> None:
    """Print a one-line attempt history in processing order."""
    history = ", ".join(
        f"cycle {attempt['cycle']} attempt {attempt['attempt_number']}: "
        f"{attempt['outcome'].upper()}"
        for attempt in detail["attempts"]
    )
    print(f"    attempt history: {history}")


def parse_timestamp(value: str) -> datetime:
    """Parse the naive ISO timestamp the API returns."""
    return datetime.fromisoformat(value)


def handle_success(context: HandlerContext) -> None:
    """Demonstration handler for a delivery that processes normally."""
    print(f"    handler: processed event {context.event_id} successfully")


def handle_permanent_failure(context: HandlerContext) -> None:
    """Demonstration handler for a deterministic, unrecoverable failure."""
    raise PermanentProcessingError("demo: payload rejected permanently")


def make_flaky_handler(failures: int) -> Handler:
    """A handler that fails a fixed number of times, then succeeds.

    The counter lives in this closure, so two handlers built by two calls are
    independent. Nothing about the application changes.
    """
    remaining = {"count": failures}

    def handler(context: HandlerContext) -> None:
        if remaining["count"] > 0:
            remaining["count"] -= 1
            raise RuntimeError("demo: temporary handler failure")
        print(
            f"    handler: processed event {context.event_id} "
            f"after {failures} transient failure(s)"
        )

    return handler


def build_demo_registry(*, fatal_fixed: bool) -> HandlerRegistry:
    """Build the demonstration handler map.

    ``fatal_fixed`` models deploying a corrected handler before replaying a
    ``DEAD`` event: the same event type now succeeds instead of failing
    permanently.
    """
    registry = HandlerRegistry()
    registry.register("github", "demo-success", handle_success)
    registry.register("github", "demo-flaky", make_flaky_handler(RETRY_FAILURES))
    registry.register(
        "github",
        "demo-fatal",
        handle_success if fatal_fixed else handle_permanent_failure,
    )
    registry.register("github", "demo-stale", make_flaky_handler(RETRY_FAILURES))
    return registry


def run_worker(
    session_factory: sessionmaker[Session],
    registry: HandlerRegistry,
    settings: Settings,
    clock: DemoClock,
) -> bool:
    """Run exactly one real worker iteration with pinned time and jitter."""
    return run_once(
        session_factory,
        registry,
        settings=settings,
        clock=clock,
        worker_id="demo-worker",
        uniform=zero_jitter,
    )


def seed_stale_event(
    session_factory: sessionmaker[Session],
    clock: DemoClock,
) -> int:
    """Store an event as if a worker had crashed while handling it.

    The event is ``PROCESSING`` and its ``RUNNING`` attempt claims a lease that
    is older than the configured timeout. That is exactly the state recovery
    exists to repair.
    """
    claimed_at = clock.now - timedelta(seconds=STALE_LEASE_AGE_SECONDS)
    payload = b'{"action":"demo-stale"}'

    with session_factory() as session:
        event = Event(
            provider="github",
            dedupe_key="id:demo-stale-1",
            dedupe_basis=DedupeBasis.DELIVERY_ID,
            delivery_id="demo-stale-1",
            event_type="demo-stale",
            payload=payload,
            payload_sha256=hashlib.sha256(payload).hexdigest(),
            headers={},
            signature_valid=True,
            status=EventStatus.PROCESSING,
            cycle=1,
            attempt_count=1,
            next_attempt_at=claimed_at,
            claimed_at=claimed_at,
            worker_id="crashed-demo-worker",
        )
        session.add(event)
        session.commit()

        attempt = Attempt(
            event_id=event.id,
            cycle=1,
            attempt_number=1,
            outcome=AttemptOutcome.RUNNING,
            started_at=claimed_at,
            worker_id="crashed-demo-worker",
        )
        session.add(attempt)
        session.commit()
        return event.id


def scenario_success(
    client: TestClient,
    settings: Settings,
    session_factory: sessionmaker[Session],
    clock: DemoClock,
) -> str:
    """Scenario 1: a signed delivery is stored, processed and read back."""
    print()
    print("Scenario 1 — Successful webhook")
    print("-" * 72)

    body = b'{"action":"demo-success"}'
    response = post_webhook(
        client,
        settings,
        delivery_id="demo-success-1",
        event_type="demo-success",
        body=body,
    )
    print(f"    POST /webhooks/github -> {response.status_code} {response.json()}")
    assert response.status_code == 202, response.text
    event_id = response.json()["event_id"]

    registry = build_demo_registry(fatal_fixed=False)
    assert run_worker(session_factory, registry, settings, clock) is True

    detail = fetch_detail(client, settings, event_id)
    show_event(detail)
    assert detail["status"] == "done"
    assert detail["attempts"][-1]["outcome"] == "success"
    return "DONE (attempt SUCCESS)"


def scenario_retry(
    client: TestClient,
    settings: Settings,
    session_factory: sessionmaker[Session],
    clock: DemoClock,
) -> str:
    """Scenario 2: a transient failure is scheduled, then succeeds."""
    print()
    print("Scenario 2 — Transient failure and retry")
    print("-" * 72)

    body = b'{"action":"demo-flaky"}'
    response = post_webhook(
        client,
        settings,
        delivery_id="demo-flaky-1",
        event_type="demo-flaky",
        body=body,
    )
    print(f"    POST /webhooks/github -> {response.status_code} {response.json()}")
    assert response.status_code == 202, response.text
    event_id = response.json()["event_id"]

    registry = build_demo_registry(fatal_fixed=False)
    assert run_worker(session_factory, registry, settings, clock) is True

    failed = fetch_detail(client, settings, event_id)
    show_event(failed)
    assert failed["status"] == "failed"
    assert failed["attempts"][-1]["outcome"] == "failed"

    retry_at = parse_timestamp(failed["next_attempt_at"])
    print(
        "    zero jitter means the retry delay is 0.0s, so the retry is "
        "immediately due:"
    )
    print(f"    advancing the demo clock to {retry_at}")
    clock.advance_to(retry_at)

    assert run_worker(session_factory, registry, settings, clock) is True

    done = fetch_detail(client, settings, event_id)
    show_event(done)
    show_attempt_history(done)
    assert done["status"] == "done"
    assert [attempt["outcome"] for attempt in done["attempts"]] == [
        "failed",
        "success",
    ]
    return "DONE after retry"


def scenario_replay(
    client: TestClient,
    settings: Settings,
    session_factory: sessionmaker[Session],
    clock: DemoClock,
) -> str:
    """Scenario 3: a permanent failure is DEAD, replayed and then succeeds."""
    print()
    print("Scenario 3 — Permanent failure and replay")
    print("-" * 72)

    body = b'{"action":"demo-fatal"}'
    response = post_webhook(
        client,
        settings,
        delivery_id="demo-fatal-1",
        event_type="demo-fatal",
        body=body,
    )
    print(f"    POST /webhooks/github -> {response.status_code} {response.json()}")
    assert response.status_code == 202, response.text
    event_id = response.json()["event_id"]

    registry = build_demo_registry(fatal_fixed=False)
    assert run_worker(session_factory, registry, settings, clock) is True

    dead = fetch_detail(client, settings, event_id)
    show_event(dead)
    assert dead["status"] == "dead"
    assert dead["next_attempt_at"] is None

    replay = client.post(
        f"/events/{event_id}/replay",
        headers=admin_headers(settings),
    )
    print(
        f"    POST /events/{event_id}/replay -> "
        f"{replay.status_code} {replay.json()}"
    )
    assert replay.status_code == 202, replay.text
    assert replay.json()["cycle"] == 2
    assert replay.json()["status"] == "received"

    replayed = fetch_detail(client, settings, event_id)
    show_event(replayed)
    assert replayed["status"] == "received"
    assert replayed["cycle"] == 2
    assert replayed["attempt_count"] == 0

    retry_at = parse_timestamp(replayed["next_attempt_at"])
    clock.advance_to(retry_at)
    fixed_registry = build_demo_registry(fatal_fixed=True)
    assert run_worker(session_factory, fixed_registry, settings, clock) is True

    done = fetch_detail(client, settings, event_id)
    show_event(done)
    show_attempt_history(done)
    assert done["status"] == "done"
    assert done["cycle"] == 2
    assert [attempt["outcome"] for attempt in done["attempts"]] == [
        "failed",
        "success",
    ]
    return "DEAD -> replayed -> DONE"


def scenario_stale_lease(
    client: TestClient,
    settings: Settings,
    session_factory: sessionmaker[Session],
    clock: DemoClock,
) -> str:
    """Scenario 4: an expired processing lease is recovered, then processed."""
    print()
    print("Scenario 4 — Stale lease recovery")
    print("-" * 72)

    event_id = seed_stale_event(session_factory, clock)
    seeded = fetch_detail(client, settings, event_id)
    print("    seeded an event left PROCESSING by a crashed worker:")
    show_event(seeded)
    assert seeded["status"] == "processing"
    assert seeded["attempts"][0]["outcome"] == "running"

    registry = build_demo_registry(fatal_fixed=False)
    assert run_worker(session_factory, registry, settings, clock) is True

    # Recovery runs before the claim. Zero jitter makes the recovered retry
    # immediately due, so the same iteration re-claims the event; the demo
    # handler then fails once, leaving the retry schedule visible.
    recovered = fetch_detail(client, settings, event_id)
    print(
        "    worker iteration 1 recovered the lease; zero jitter made the "
        "retry due at once,"
    )
    print("    so the event was re-claimed and the demo handler failed once:")
    show_event(recovered)
    assert recovered["attempts"][0]["outcome"] == "abandoned"
    assert recovered["status"] == "failed"
    assert recovered["next_attempt_at"] is not None

    retry_at = parse_timestamp(recovered["next_attempt_at"])
    print(f"    advancing the demo clock to the retry due time {retry_at}")
    clock.advance_to(retry_at)

    assert run_worker(session_factory, registry, settings, clock) is True

    done = fetch_detail(client, settings, event_id)
    show_event(done)
    show_attempt_history(done)
    assert done["status"] == "done"
    assert [attempt["outcome"] for attempt in done["attempts"]] == [
        "abandoned",
        "failed",
        "success",
    ]
    return "FAILED (ABANDONED lease) -> DONE"


def print_summary(rows: list[SummaryRow]) -> None:
    """Print the final pass/fail table for every scenario."""
    print()
    print("Demo status summary")
    print("-" * 72)
    print(f"{'Scenario':<41}{'Result':<8}Final state")
    print("-" * 72)
    for scenario, final_state in rows:
        print(f"{scenario:<41}{'PASS':<8}{final_state}")
    print("-" * 72)


def make_settings(database_url: str) -> Settings:
    """Build explicit demo settings; nothing is read from the environment."""
    return Settings(
        _env_file=None,
        admin_token=DEMO_ADMIN_TOKEN,
        database_url=database_url,
        provider_secrets={"github": DEMO_GITHUB_SECRET},
        worker_enabled=False,
        lease_timeout_seconds=LEASE_TIMEOUT_SECONDS,
        log_level="CRITICAL",
    )


def main() -> int:
    """Run all four scenarios against one temporary database."""
    # Start just ahead of real time so events ingested through the real route
    # (which stamps ``utcnow()``) are already due for the fixed demo clock.
    clock = DemoClock(utcnow() + timedelta(seconds=1))

    with tempfile.TemporaryDirectory(prefix="hookcatcher-demo-") as directory:
        database_url = f"sqlite:///{Path(directory) / 'demo.db'}"
        settings = make_settings(database_url)

        # The worker is disabled, so the app never starts a thread: the demo
        # calls ``run_once`` itself and controls every iteration.
        app = create_app(settings)
        with TestClient(app) as client:
            session_factory: sessionmaker[Session] = app.state.session_factory

            rows: list[SummaryRow] = []
            rows.append(
                ("1  Successful webhook", scenario_success(
                    client, settings, session_factory, clock
                ))
            )
            rows.append(
                ("2  Transient failure and retry", scenario_retry(
                    client, settings, session_factory, clock
                ))
            )
            rows.append(
                ("3  Permanent failure and replay", scenario_replay(
                    client, settings, session_factory, clock
                ))
            )
            rows.append(
                ("4  Stale lease recovery", scenario_stale_lease(
                    client, settings, session_factory, clock
                ))
            )

            print_summary(rows)

    print()
    print("Temporary database removed; demo finished successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
