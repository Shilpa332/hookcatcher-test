# HookCatcher

HookCatcher is a reliable webhook receiver and tracker. It accepts inbound
webhooks, verifies their signatures, stores every delivery exactly as received,
prevents duplicate ingestion, and processes events in the background with bounded
retries. Failed events are never silently dropped: anything that cannot be
processed ends in a terminal `DEAD` state that you can inspect and replay.

It is intentionally small and self-contained: one Python process, one background
worker thread, and one SQLite database file. That makes it a good project for
learning how durable ingestion, idempotency, retries and crash recovery fit
together without a queue or a distributed system.

## Features

- HMAC-SHA256 signature verification over the exact received bytes.
- Two providers: `github` and `generic`, with case-insensitive names.
- Durable `202 Accepted` only after the delivery is committed to SQLite.
- Exactly-once ingestion per delivery ID, enforced by a unique index.
- Fallback deduplication by SHA-256 body hash when no delivery ID is supplied.
- Raw body, headers, source IP, timestamps and signature result stored verbatim.
- Sensitive headers redacted before storage.
- One background worker that claims events atomically.
- Automatic retries with exponential backoff and full jitter.
- A capped attempt budget; exhausted events become terminal `DEAD`.
- Stale `PROCESSING` leases recovered automatically after a crash.
- Admin-only event listing, event detail with attempt history, and replay.
- Health endpoint that reports database and worker state.
- A deterministic demonstration script that exercises the whole lifecycle.
- A one-container Docker setup with a persistent database volume.

## Technology stack

| Component | Version / choice |
|---|---|
| Python | 3.11 |
| Web framework | FastAPI 0.165.1 |
| ASGI server | Uvicorn 0.55.0 |
| Database | SQLite (file-backed, WAL mode) |
| ORM | SQLAlchemy 2.1.10, synchronous |
| Configuration | pydantic-settings 2.16.4 |
| Tests | pytest 9.2.0, httpx 0.29.0 |

`requirements.txt` is the single source of truth for dependencies. `pyproject.toml`
contains only pytest configuration.

## How a request is processed

### Webhook ingestion

1. Uvicorn receives `POST /webhooks/{provider}`.
2. `read_raw_body` buffers the exact request bytes and enforces the body size cap
   while reading, including for chunked requests.
3. The provider is resolved case-insensitively and its signing secret is loaded.
4. The signature is verified with HMAC-SHA256 and `hmac.compare_digest` over the
   exact bytes. Nothing is parsed or re-serialised before this check.
5. A dedupe identity is derived: `id:<delivery-id>` when the provider sent a
   delivery ID, otherwise `body:<sha256>` when the fallback is enabled.
6. The event is inserted and committed. `UNIQUE(provider, dedupe_key)` settles
   concurrent duplicates; an `IntegrityError` means "already received".
7. The endpoint returns `202` with the event ID and whether it was a duplicate.

### Background processing

```
worker thread
  ├─ recover expired PROCESSING leases   (marks attempts ABANDONED)
  ├─ claim one due event atomically      (UPDATE ... RETURNING + RUNNING attempt)
  ├─ run the handler with no open transaction
  └─ record the outcome in a short transaction
```

A claim moves an event from `RECEIVED` (or a scheduled `FAILED`) to `PROCESSING`
and creates one `RUNNING` attempt row in the same transaction. Finalisation
updates that attempt only while it is still `RUNNING`, so recovered history is
never overwritten by a late worker.

### Read and replay

All `/events` routes are synchronous and admin-only. They read through a service
layer that maps database rows to narrower response schemas; internal fields such
as `dedupe_key` are never exposed.

## Project structure

```text
hookcatcher/
├── app/
│   ├── main.py             # app factory, lifespan, /healthz
│   ├── config.py           # Settings (environment -> typed config)
│   ├── db.py               # engine, sessions, SQLite PRAGMAs, schema creation
│   ├── logging.py          # standard-library logging setup
│   ├── api/                # HTTP routes and dependencies
│   ├── models/             # Event, Attempt, enums
│   ├── schemas/            # Pydantic request/response models
│   ├── repositories/       # claim, replay, recovery and read queries
│   ├── services/           # ingest, signature, retry, replay, recovery, handlers
│   └── worker/             # the single background worker loop
├── scripts/demo.py         # deterministic lifecycle demonstration
├── tests/
│   ├── unit/               # pure logic (signatures, retries, settings, schemas)
│   └── integration/        # HTTP, database, worker and end-to-end tests
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── .env.example
├── requirements.txt
├── pyproject.toml          # pytest configuration only
├── README.md
├── DEMO.md
├── DOCKER.md
├── CLAUDE.md               # engineering rules and design notes
└── PROJECT_STATE.md        # milestone history and current state
```

## Run it locally

### Prerequisites

- Python 3.11
- `pip`
- A POSIX shell (the commands below use `source`)

### 1. Clone and enter the project

```bash
git clone <repository-url>
cd hookcatcher
```

### 2. Create a virtual environment

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
```

### 3. Install dependencies

```bash
python -m pip install -r requirements.txt
```

### 4. Create your configuration

```bash
cp .env.example .env
```

Edit `.env` and replace both placeholder secrets. The application **fails closed**:
it refuses to start if `HOOKCATCHER_ADMIN_TOKEN` is missing, shorter than 16
characters, or still looks like an example value. Provider secrets get the same
placeholder check, so the values shipped in `.env.example` cannot be used by
accident.

Generate a strong admin token:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Use the same command to generate a signing secret for each provider, or use the
secret already configured in your webhook provider. Only the keys `github` and
`generic` are accepted in `HOOKCATCHER_PROVIDER_SECRETS`, and an unknown key is a
startup error rather than a silently unverified provider.

A minimal working `.env` looks like this (use your own random values):

```bash
HOOKCATCHER_ADMIN_TOKEN=<output of the token command>
HOOKCATCHER_PROVIDER_SECRETS='{"github": "<your github signing secret>"}'
HOOKCATCHER_DATABASE_URL=sqlite:///./hookcatcher.db
```

Never commit `.env`; it is already in `.gitignore`.

### 5. Start the application

```bash
uvicorn app.main:app --reload --workers 1
```

The service listens on <http://127.0.0.1:8000>. On first startup it creates the
database file, enables WAL mode and creates the schema. Check that it is alive:

```bash
curl http://127.0.0.1:8000/healthz
```

Expected response:

```json
{"status": "ok", "db": "ok", "worker": "running"}
```

**Use exactly one worker.** SQLite has a single writer, and stale-lease recovery
assumes there is no peer process. Do not pass `--workers 2` or run a second copy
against the same database file.

The interactive API documentation is generated by FastAPI at
<http://127.0.0.1:8000/docs>.

## Run it with Docker

Docker runs the same application as one container with one Uvicorn worker and a
named volume for the SQLite database. It reads configuration from `.env`.

```bash
cp .env.example .env        # then edit the two secret values
docker compose up --build -d
docker compose ps
curl http://localhost:8000/healthz
```

Full prerequisites, volume management, rebuilds, logs and troubleshooting are in
[DOCKER.md](DOCKER.md). The short version: `docker compose down` keeps your
database; `docker compose down -v` deletes it.

## API

All examples assume `http://127.0.0.1:8000`. Replace placeholder values before
running them.

### Authentication

- Webhook ingestion authenticates the **provider** with an HMAC signature.
- Every `/events` route requires `Authorization: Bearer <HOOKCATCHER_ADMIN_TOKEN>`.
- Authentication failures return an identical `401 {"detail": "unauthorized"}`.
- If the server has no admin token configured, admin routes return
  `503 {"detail": "authentication not configured"}` instead of allowing access.

### GET /healthz

Reports whether the process is up, the database is reachable, and the worker is
alive. Returns `200` when healthy and `503` when the database cannot be queried.

```bash
curl http://127.0.0.1:8000/healthz
```

```json
{"status": "ok", "db": "ok", "worker": "running"}
```

`worker` is one of:

| Value | Meaning |
|---|---|
| `running` | The worker thread is alive |
| `disabled` | `HOOKCATCHER_WORKER_ENABLED=false` |
| `stopped` | A worker object exists but its thread is dead |
| `not_started` | No worker was attached to the application |

### POST /webhooks/{provider}

Accepts one webhook delivery. `{provider}` is `github` or `generic`
(case-insensitive).

| Provider | Signature header | Delivery ID header | Event type header |
|---|---|---|---|
| `github` | `X-Hub-Signature-256` | `X-GitHub-Delivery` | `X-GitHub-Event` |
| `generic` | `X-Signature-256` | `X-Delivery-ID` | `X-Event-Type` |

The signature format is `sha256=<64 hex characters>`. Headers are only read from
the request; the signature is never accepted as a query parameter.

| Status | Condition | Body |
|---|---|---|
| `202` | Stored, or already stored | `{"event_id": 1, "status": "received", "duplicate": false}` |
| `400` | No dedupe identity, or delivery ID over 252 characters | `{"detail": "bad request"}` |
| `401` | Unknown provider, missing secret, or bad signature | `{"detail": "unauthorized"}` |
| `413` | Body over the configured cap | `{"detail": "payload too large"}` |

A duplicate delivery returns `202` with the original `event_id` and
`"duplicate": true`; no second row is created.

Example: send a signed GitHub-style delivery. `GITHUB_SECRET` must match the
`github` value in `HOOKCATCHER_PROVIDER_SECRETS`.

```bash
BODY='{"zen":"Keep it logically awesome."}'
SIGNATURE="sha256=$(printf '%s' "$BODY" \
  | openssl dgst -sha256 -hmac "$GITHUB_SECRET" | awk '{print $2}')"

curl -i -X POST http://127.0.0.1:8000/webhooks/github \
  -H "Content-Type: application/json" \
  -H "X-GitHub-Delivery: demo-delivery-1" \
  -H "X-GitHub-Event: ping" \
  -H "X-Hub-Signature-256: $SIGNATURE" \
  --data "$BODY"
```

The same request with a different `X-GitHub-Delivery` value stores a second
event. Repeating it unchanged returns the original event with `"duplicate": true`.

### GET /events

Returns a filtered, paginated listing, newest first. Requires the admin token.

| Query parameter | Type | Default | Notes |
|---|---|---|---|
| `status` | enum | none | `received`, `processing`, `done`, `failed`, `dead` |
| `provider` | string | none | Case-insensitive; surrounding whitespace stripped |
| `event_type` | string | none | Exact match |
| `delivery_id` | string | none | Exact match |
| `limit` | integer | `50` | Range `1`–`100` |
| `offset` | integer | `0` | Minimum `0` |

Filters combine with AND. Ordering is `received_at DESC, id DESC`, so the newest
event comes first and equal timestamps are broken deterministically by ID.
Invalid values return `422`.

```bash
ADMIN_TOKEN='<the HOOKCATCHER_ADMIN_TOKEN value from .env>'

curl -H "Authorization: Bearer $ADMIN_TOKEN" \
  "http://127.0.0.1:8000/events?status=dead&provider=github&limit=20&offset=0"
```

```json
{
  "items": [
    {
      "id": 12,
      "provider": "github",
      "event_type": "ping",
      "status": "dead",
      "delivery_id": "demo-delivery-1",
      "received_at": "2026-12-06T10:15:00",
      "attempt_count": 5,
      "last_error": "RuntimeError: upstream unavailable",
      "next_attempt_at": null,
      "completed_at": "2026-12-06T10:16:20"
    }
  ],
  "total": 1,
  "limit": 20,
  "offset": 0
}
```

`total` counts every matching event, not just the current page. The listing
deliberately omits payload, headers, source IP and internal claim fields.

### GET /events/{event_id}

Returns one event with its complete attempt history. Requires the admin token.
An unknown ID returns `404 {"detail": "not found"}`.

```bash
curl -H "Authorization: Bearer $ADMIN_TOKEN" \
  "http://127.0.0.1:8000/events/12"
```

The response contains:

- identity: `id`, `provider`, `event_type`, `dedupe_basis`, `delivery_id`;
- processing: `status`, `attempt_count`, `cycle`, `next_attempt_at`, `claimed_at`,
  `worker_id`, `last_error`, `completed_at`;
- payload: `payload` (decoded text), `payload_sha256`, `headers`, `content_type`,
  `source_ip`, `signature_valid`;
- timestamps: `received_at`, `created_at`, `updated_at`;
- `attempts`, ordered by `(cycle, attempt_number)`, each with `id`, `cycle`,
  `attempt_number`, `outcome`, `started_at`, `finished_at`, `worker_id`,
  `error_type`, and `error_message`.

`payload_sha256` is the SHA-256 of the exact stored bytes. `payload` is decoded
with replacement characters for invalid UTF-8, so it is readable but not a
byte-exact reconstruction; use the hash to verify integrity.

### POST /events/{event_id}/replay

Queues a terminal `DEAD` event as a new processing cycle. Requires the admin
token. The original payload and all earlier attempts are preserved.

```bash
curl -i -X POST -H "Authorization: Bearer $ADMIN_TOKEN" \
  "http://127.0.0.1:8000/events/12/replay"
```

| Status | Condition | Body |
|---|---|---|
| `202` | Event was `DEAD` and is queued again | `{"event_id":12,"status":"received","cycle":2}` |
| `401` | Missing header, wrong scheme, or wrong token | `{"detail": "unauthorized"}` |
| `404` | No event has this ID | `{"detail": "not found"}` |
| `409` | Event exists but is not `DEAD` | `{"detail": "event is not dead"}` |
| `503` | No admin token configured | `{"detail": "authentication not configured"}` |

A replay sets the event to `RECEIVED`, increments `cycle`, resets `attempt_count`
to zero and makes it immediately claimable. Only `DEAD` is replayable: replaying
an in-flight or finished event would duplicate or rewrite work.

## Configuration reference

All settings are read from environment variables prefixed with `HOOKCATCHER_`,
optionally via a `.env` file in the working directory. Variable names are
case-insensitive. Unknown environment variables are ignored.

| Variable | Default | Required | Purpose |
|---|---|---|---|
| `HOOKCATCHER_APP_NAME` | `HookCatcher` | No | FastAPI application title |
| `HOOKCATCHER_ADMIN_TOKEN` | none | **Yes** | Admin bearer token; **secret** |
| `HOOKCATCHER_PROVIDER_SECRETS` | `{}` | For webhooks | JSON object of signing **secrets** |
| `HOOKCATCHER_DATABASE_URL` | `sqlite:///./hookcatcher.db` | No | File-backed SQLite URL |
| `HOOKCATCHER_LOG_LEVEL` | `INFO` | No | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |
| `HOOKCATCHER_MAX_BODY_BYTES` | `1048576` | No | Request body cap (1 MiB) |
| `HOOKCATCHER_DEDUPE_FALLBACK` | `body_sha256` | No | `body_sha256` or `none` |
| `HOOKCATCHER_WORKER_ENABLED` | `true` | No | Start the background worker |
| `HOOKCATCHER_WORKER_POLL_INTERVAL_SECONDS` | `1.0` | No | Idle poll wait |
| `HOOKCATCHER_LEASE_TIMEOUT_SECONDS` | `60` | No | Stale-claim timeout |
| `HOOKCATCHER_MAX_ATTEMPTS` | `5` | No | Maximum claims per cycle |
| `HOOKCATCHER_BACKOFF_BASE_SECONDS` | `2.0` | No | Attempt-1 backoff cap |
| `HOOKCATCHER_BACKOFF_FACTOR` | `2.0` | No | Exponential growth factor |
| `HOOKCATCHER_BACKOFF_CAP_SECONDS` | `120.0` | No | Backoff cap before jitter |

Notes:

- `HOOKCATCHER_ADMIN_TOKEN` must be at least 16 characters and must not contain
  `replace-me`, `changeme` or `example` (case-insensitive).
- `HOOKCATCHER_PROVIDER_SECRETS` is a JSON object. Supported keys are `github`
  and `generic`; placeholder values are rejected. Without a provider entry, that
  provider's deliveries fail authentication with `401`.
- `HOOKCATCHER_DATABASE_URL` must be a file-backed SQLite URL using the built-in
  `pysqlite` driver. In-memory databases and other backends are rejected at
  startup. With Docker Compose it is overridden to `sqlite:////data/hookcatcher.db`.
- Numeric values that represent a count or a duration must be greater than zero;
  `HOOKCATCHER_BACKOFF_FACTOR` must be at least 1.
- Secrets are held as `SecretStr` values and are never logged or returned.

`HOOKCATCHER_MAX_BODY_BYTES` is checked before provider and signature handling,
so an oversized request cannot be used to discover which providers are configured.

## Retries and stale-event recovery

### Retry schedule

A handler exception other than `PermanentProcessingError` is treated as
transient. The wait before the next attempt is:

```text
raw    = backoff_base_seconds * backoff_factor ** (attempt_number - 1)
capped = min(raw, backoff_cap_seconds)
delay  = uniform(0.0, capped)        # full jitter
```

Full jitter spreads retries so that many failing events do not all retry at the
same instant. A delay of zero is possible, in which case the event is eligible on
the next poll. `max_attempts` counts **claims**, not retries: with the default of
5, attempts 1–4 reschedule and attempt 5 ends `DEAD`.

Invalid UTF-8, invalid JSON, non-object JSON and handler-raised
`PermanentProcessingError` are deterministic failures. They end `DEAD`
immediately, with no retry.

Event states:

```text
RECEIVED ──claim──> PROCESSING ──success──> DONE
                        │
                        ├── transient failure, budget left ──> FAILED
                        │                                        │
                        │                                        └── due ──> re-claim
                        └── permanent failure, or budget spent ──> DEAD
```

`DONE` and `DEAD` are terminal. Replay is the only way back from `DEAD`, and it
starts a new cycle with a fresh attempt budget.

### Stale-lease recovery

A worker crash while a handler is running can leave an event `PROCESSING`. At
the start of every worker iteration, HookCatcher looks for events that are
`PROCESSING` with a `claimed_at` older than `HOOKCATCHER_LEASE_TIMEOUT_SECONDS`
and, for each one:

1. marks the abandoned attempt `ABANDONED` with `error_type=LeaseExpired`;
2. sets the event to `FAILED` with a jittered retry time, or to `DEAD` if the
   attempt budget is already spent;
3. clears the claim fields.

Recovery does not increment `attempt_count`, because the original claim already
consumed that attempt. `LEASE_TIMEOUT_SECONDS` must be longer than your slowest
handler; a handler that outlives its lease can be recovered and invoked again.

## Security measures

- HMAC-SHA256 is verified over the exact raw bytes before anything is stored.
  There is no re-serialisation step that could change the signed content.
- All webhook authentication failures return one identical `401`, so an attacker
  cannot distinguish an unknown provider from a bad signature.
- Admin token comparison uses `secrets.compare_digest`, and the token is accepted
  only from the `Authorization` header, never from a query parameter.
- Startup fails closed without a valid admin token, and admin routes fail closed
  with `503` if the token is somehow absent at runtime.
- The body cap is enforced while streaming, before authentication, and covers
  chunked bodies with no `Content-Length`.
- `authorization`, `cookie`, `set-cookie`, `proxy-authorization`, `x-admin-token`
  and signature headers are replaced with `[REDACTED]` before storage. Bodies and
  secrets are never logged.
- Secrets are typed as `SecretStr`; configuration errors name the field but never
  echo the value.
- Database access uses SQLAlchemy parameters, never string-built SQL.
- The Docker image runs as an unprivileged user with a fixed UID/GID, and
  `.dockerignore` keeps `.env` and local database files out of the image.

## Run the tests

```bash
pytest
```

The suite uses a temporary file-backed SQLite database per test, never your
development database. Tests do not sleep and do not use the network: the clock
and jitter source are injected where timing matters.

Useful subsets:

```bash
pytest tests/unit -q
pytest tests/integration/test_webhooks.py -q
pytest tests/integration/test_worker_loop.py -q
pytest tests/integration/test_events_api.py -q
pytest tests/integration/test_end_to_end.py -q
```

Current result: **346 passed, 2 warnings**. The two warnings come from
third-party deprecations inside FastAPI/Starlette and do not affect HookCatcher.

## Run the demonstration

`scripts/demo.py` walks through the complete lifecycle in one process, without a
network or a running server: successful ingestion, a transient retry, a permanent
failure followed by an HTTP replay, and stale-lease recovery. It uses the real
application code and a temporary database.

```bash
python scripts/demo.py
```

See [DEMO.md](DEMO.md) for what each scenario proves, how time and jitter are
made deterministic, and how the demo differs from a real GitHub delivery.

## Limitations and design decisions

These are deliberate boundaries, not hidden surprises.

- **Single process, single worker.** SQLite has one writer, and recovery assumes
  no peer process. Scaling out would require PostgreSQL, worker heartbeats and
  leader-elected recovery. Do not run two processes against the same database.
- **Execution is not exactly-once.** Ingestion is exactly-once per delivery ID,
  and processing has a bounded number of tracked attempts, but a crash after a
  handler side effect can cause that handler to run again. Handlers must be
  idempotent on `event_id` for exactly-once effects.
- **Handlers are intentionally minimal.** The default registry registers no-op
  handlers for `(github, ping)` and `(generic, ping)`. Any other valid event type
  completes as `DONE` without invoking a handler. Invalid payloads never reach a
  handler, even if the signature was valid.
- **No migrations.** The schema is created by `create_all()`, which adds missing
  tables but never alters existing ones. A schema change means deleting the
  development database file (or the Docker volume) and starting fresh.
- **Offset pagination can shift.** Events arriving between two requests move the
  window, so a client paging by offset may see an item twice or miss one.
- **One shared admin token.** There are no users, roles or per-event
  authorization; anyone with the token can read and replay everything.
- **Fallback deduplication is imperfect.** A body hash proves content equality,
  not event identity: two distinct events with identical bodies collapse into
  one, and any byte change between retries defeats it. Prefer a provider delivery
  ID.
- **Detail payloads are lossy for invalid UTF-8.** Bytes are decoded with
  replacement characters; `payload_sha256` still identifies the original bytes.
- **Replay is `DEAD`-only.** There is no confirmation step, audit trail or undo.
- **A recovered event waits for its retry time.** Recovery schedules the same
  jittered backoff as a handler failure.
- **No outbound calls.** HookCatcher does not call providers today. Any future
  handler that fetches a provider-supplied URL must block private and loopback
  addresses and must not follow redirects blindly.

## Further reading

- [DEMO.md](DEMO.md) — the deterministic lifecycle demonstration.
- [DOCKER.md](DOCKER.md) — build, run, logs, volumes and troubleshooting.
- [CLAUDE.md](CLAUDE.md) — engineering rules, invariants and design rationale.
- [PROJECT_STATE.md](PROJECT_STATE.md) — milestone history and current status.
