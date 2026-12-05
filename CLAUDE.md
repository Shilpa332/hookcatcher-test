# HookCatcher

A reliable webhook receiver and tracker: accept inbound webhooks from third-party
providers, persist every delivery verbatim, and make them inspectable and replayable.

## Stack

Python 3.11 · FastAPI · uvicorn · SQLAlchemy 2.0 · pydantic-settings · pytest · httpx.
Dependencies are pinned in `requirements.txt`. Add a package only when it earns its place.

## Commands

```bash
python -m pip install -r requirements.txt   # install
uvicorn app.main:app --reload               # run dev server (once app/ exists)
pytest                                      # run tests
pytest -q tests/test_ingest.py::test_name   # run one test
```

## Objectives

1. Never lose a webhook. A provider that gets a 2xx must be able to trust we stored it.
2. Accept fast, process separately. Ingest does the minimum work to persist durably.
3. Every delivery is auditable: headers, body, source, timestamp, signature result.
4. Retries and duplicates are normal, not exceptional. Handle them by design.
5. Replays are possible without re-asking the provider.

## Architecture principles

- **Layered, one direction.** `app/api/` (routers, HTTP concerns) → `app/services/`
  (domain logic) → `app/models/` + `app/repositories/` (persistence). Routers never
  query the DB directly; services never import `Request`/`HTTPException`.
- **Ack after durable write.** Verify signature → persist the raw delivery → return
  `202`. Do not run business logic inside the request path. Anything slow belongs in a
  worker invoked after the row is committed.
- **Idempotency is a schema constraint, not an `if`.** Dedupe on provider event ID
  (and/or signature) with a unique index. Catch the integrity error and treat the
  retry as success — that makes concurrent duplicates safe.
- **Raw body is sacred.** Capture and store the exact bytes received. Signature
  verification and any later re-processing must use those bytes, never a re-serialized
  model.
- **Config is one object.** A single `Settings` (pydantic-settings) parsed from
  environment variables; no `os.getenv` scattered through the code. Provide
  `.env.example` with placeholders; `.env` is ignored by Git.
- **Synchronous SQLAlchemy by default.** Session-per-request via a FastAPI dependency;
  endpoints are `def` so FastAPI runs them in its threadpool. Keep SQL portable between
  SQLite (local) and Postgres (deployed). Do not add async DB/session machinery without
  a measured need.
- **Ports and adapters for outbound.** Provider signature schemes and outbound
  delivery targets live behind small interfaces so providers and transports are
  swappable and testable without network access.
- **Explicit failure modes.** Retries use exponential backoff with jitter and a capped
  attempt count; exhausted deliveries land in a dead-letter state, never dropped.
- **Observability built in.** Structured logs with a request/correlation ID and
  per-delivery IDs. Log outcomes, not secrets or full payloads.

## Coding standards

- Type hints on every function signature, including `-> None`. Use `X | None` (3.11).
- Public functions and non-obvious logic get a docstring explaining *why*, not *what*.
- Small, single-purpose functions; no function over ~50 lines without a reason.
- Follow PEP 8; 4-space indent; keep lines ≤ 100 chars. Group imports stdlib / third-party / local.
- No wildcard imports, no mutable default arguments, no bare `except:`.
- Raise specific exceptions. Map domain exceptions to HTTP status codes at the router
  boundary with exception handlers — services must not know about HTTP.
- Never return or log internal exception details in API responses; return a stable
  error shape with a correlation ID.
- Database access only through SQLAlchemy ORM/`select()`. No string-built SQL.
- Models: SQLAlchemy 2.0 style (`DeclarativeBase`, `Mapped[...]`, `mapped_column`).
- Timestamps stored timezone-aware in UTC.
- Keep `app/` free of test-only code; test helpers live under `tests/`.

## Security requirements

- **Verify signatures before anything else.** HMAC-SHA256 (or the provider's scheme)
  over the raw body, compared with `hmac.compare_digest`. Missing/invalid signature →
  reject, do not persist as trusted.
- **Never commit secrets.** All keys/secrets come from environment variables via
  `Settings`. `.env` is gitignored; commit only `.env.example` with dummy values.
- **Bound every input.** Enforce a configurable max body size and reject oversized
  requests with `413`. Set timeouts on all outbound calls.
- **Redact sensitive data in logs.** Never log `Authorization`, signature headers, or
  full payloads at INFO. No PII in error messages.
- **Protect outbound replay/delivery (SSRF).** User-supplied target URLs must be
  validated: http/https only, no redirects followed, resolve and block private,
  loopback, and link-local address ranges.
- **Abuse protection.** Rate-limit ingest per endpoint; treat unknown endpoints as a
  cheap, uniform failure so attackers cannot enumerate them.
- **Generic errors outward, detail inward.** Clients get minimal information; the
  server-side log gets the full context plus correlation ID.
- Keep dependencies pinned and reviewed; do not add a package that handles secrets,
  JSON, or HTTP when the stdlib or an existing dependency already does.

## Testing guidelines

- `pytest`; `tests/` mirrors `app/`. Shared fixtures in `tests/conftest.py`.
- Exercise the API through `httpx`/FastAPI's `TestClient` — test behaviour over the
  wire, not private helpers.
- Isolated database per test: create schema in a temp/in-memory DB, roll back or drop
  after each test. Tests must not touch the dev database.
- No real network. Stub outbound HTTP with `httpx.MockTransport`.
- No `sleep`. Inject time (a clock callable) so retry/backoff logic is deterministic.
- Required cases for ingest: valid signature; missing signature; tampered body;
  replayed/duplicate delivery is accepted but stored once; oversized payload (413);
  unknown endpoint; malformed JSON is still recorded verbatim.
- Required cases for retries: attempt counting, backoff progression, dead-letter after
  the cap, successful replay.
- Name tests `test_<behaviour>_<expected>`; one behaviour per test.
- A bug fix starts with a failing test that reproduces it.

## Planned layout (create as features are built)

```
app/
  main.py            # FastAPI app factory, router + exception-handler wiring
  config.py          # Settings
  db.py              # engine, session factory, get_session dependency
  models/            # SQLAlchemy models (endpoint, delivery, attempt)
  schemas/           # Pydantic request/response models
  api/               # routers: ingest, deliveries, replay
  services/          # signature verification, persistence, retry, delivery
  repositories/      # query helpers per aggregate
tests/
  conftest.py
```

## Current status

Project scaffolding only: `requirements.txt`, `.gitignore`, `CLAUDE.md`. No application
code yet — do not create `app/` entries until the ingest model is agreed.
