# HookCatcher

A reliable webhook receiver and tracker: accept inbound webhooks from third-party
providers, persist every delivery verbatim, and make them inspectable and replayable.

## Stack and dependency policy

Python 3.11 · FastAPI · uvicorn · SQLAlchemy 2.x (synchronous) · SQLite ·
pydantic-settings · pytest · httpx.

- **`requirements.txt` is the single source of truth for dependencies**, pinned to
  exact versions. Add a package only when the standard library and existing
  dependencies cannot do the job.
- **`pyproject.toml` is tooling configuration only** (pytest settings). It must never
  gain a `[project]` table or a dependency list. Two manifests always drift; there is
  exactly one here. To add a package: pin it in `requirements.txt`, install, run tests.
- Never install into the project without recording the pin. Never rely on an
  unpinned transitive dependency.

## Commands

```bash
cp .env.example .env          # then set HOOKCATCHER_ADMIN_TOKEN (>= 16 chars)
python -m pip install -r requirements.txt
uvicorn app.main:app --reload --workers 1
pytest tests/integration/test_webhooks.py -q
pytest tests/integration/test_worker_loop.py -q
pytest tests/integration/test_health.py -q
pytest tests/integration/test_events_api.py -q
pytest tests/integration/test_replay_repository.py -q
pytest tests/integration/test_recovery_repository.py -q
pytest tests/integration/test_recovery_service.py -q
pytest
pytest tests/unit/test_settings.py -q
python scripts/demo.py
docker compose config
docker compose up --build -d
```

The app **fails closed**: it will not start without `HOOKCATCHER_ADMIN_TOKEN`.
Never run with `--workers` greater than 1 (see Concurrency model).

## Objectives

1. Never lose a webhook. A provider that gets a 2xx can trust we stored it.
2. Accept fast, process separately. Ingest persists durably and returns `202`.
3. Every delivery is auditable: headers, body, source, timestamp, signature result.
4. Retries and duplicates are normal, not exceptional. Handle them by design.
5. Replays are possible without re-asking the provider, and are authenticated.

## Architecture principles

- **Async at the edge, sync in the core.** The event loop only handles ASGI concerns:
  reading/buffering the raw body, enforcing the size cap, and lifespan. Everything
  below `app/api/` is synchronous. Endpoints are `def`, so FastAPI runs them in its
  threadpool; blocking SQLAlchemy calls therefore never block the event loop. No
  `await` below the API/middleware layer.
- **Ack after durable write.** Verify signature → persist the raw delivery → commit →
  `202`. No business logic inside the request path.
- **Idempotency is a schema constraint, not an `if`.** Enforce it with a unique index
  and handle `IntegrityError` as "already received". A pre-check is a race.
- **Raw body is sacred.** Store the exact received bytes (BLOB). Signature
  verification and processing use those bytes, never a re-serialised model.
- **Config is one object.** `Settings` (pydantic-settings) is the only place env vars
  are read. Secrets are `SecretStr`. `.env` is gitignored; `.env.example` has
  placeholders only.
- **Single process, one worker thread.** A deliberate hackathon constraint, not an
  oversight. SQLite has one writer; recovery assumes no peer process. Do not share
  the database file with another process.
- **Layered, one direction.** `app/api/` → `app/services/` → `app/repositories/` +
  `app/models/`. Routers never query the database directly; services never import
  `Request`/`HTTPException`.
- **Explicit failure modes.** Retries use exponential backoff with full jitter and a
  capped attempt count; exhausted events become `DEAD`, never silently dropped.
- **No migrations.** Schema is created by `init_schema()` via `create_all()`. It creates
  missing tables but never alters existing ones; a schema change means deleting the
  local development SQLite file. Startup tolerates an unreachable database so
  `/healthz` can report it, matching M0.

## M2 webhook ingest

`POST /webhooks/{provider}` is the only write endpoint. It is synchronous (`def`); the
only async work is reading the body. Request flow:

1. `app/api/deps.py:read_raw_body` buffers the exact request bytes. It rejects a
   `Content-Length` over `HOOKCATCHER_MAX_BODY_BYTES` before reading, then counts
   streamed chunks so chunked bodies are capped too. Exceeding either limit returns
   `413`.
2. The route rejects a delivery ID that would not fit the stored key: at most 252
   characters, because `id:` plus the ID must fit `dedupe_key` (`String(255)`). This is
   a `400`.
3. `app/services/ingest.py:ingest_delivery` resolves the provider case-insensitively,
   loads its `SecretStr` from `HOOKCATCHER_PROVIDER_SECRETS`, and verifies HMAC-SHA256
   over the exact bytes with `hmac.compare_digest`.
4. Unknown provider, missing secret, missing/malformed/wrong signature: no write and
   one identical `401 {"detail":"unauthorized"}`.
5. Dedupe identity: `id:<delivery-id>` when present; otherwise
   `body:<sha256(raw)>` when `HOOKCATCHER_DEDUPE_FALLBACK=body_sha256`; otherwise no
   identity and `400`.
6. Insert and commit. `UNIQUE(provider, dedupe_key)` settles races; `IntegrityError`
   triggers one lookup of the existing row. A duplicate returns `202` with the original
   `event_id` and `duplicate: true`.
7. Success and duplicate both return `202` with `event_id`, `status`, `duplicate`.
   Nothing is parsed as JSON at ingest; invalid JSON is stored verbatim.

Provider headers:

| Provider | Signature | Delivery ID | Event type |
|---|---|---|---|
| GitHub | `X-Hub-Signature-256` | `X-GitHub-Delivery` | `X-GitHub-Event` |
| generic | `X-Signature-256` | `X-Delivery-ID` | `X-Event-Type` |

Signature format is `sha256=<64 hex characters>`. The GitHub signing secret is the
`github` entry in `HOOKCATCHER_PROVIDER_SECRETS`, e.g.
`HOOKCATCHER_PROVIDER_SECRETS='{"github":"..."}'`; the generic provider uses `generic`.
`HOOKCATCHER_ADMIN_TOKEN` is still required at startup, but the webhook route does not
use it (M5 uses it for event reads and M6 replay does too).

HTTP contract:

| Status | Condition | Body |
|---|---|---|
| `202` | created or duplicate | `{"event_id": int, "status": "received", "duplicate": bool}` |
| `400` | no dedupe identity, or delivery ID too long | `{"detail": "bad request"}` |
| `401` | unknown provider, missing secret, invalid signature | `{"detail": "unauthorized"}` |
| `413` | body over `HOOKCATCHER_MAX_BODY_BYTES` | `{"detail": "payload too large"}` |

The body cap runs before provider/authentication checks, so an oversized request cannot
probe which providers exist. The `413` and overlong-ID `400` responses are deliberate
exceptions to "unknown provider looks like bad signature"; they describe malformed
requests, not authentication outcomes.

Stored data: `payload` is the exact bytes; `payload_sha256` is their digest; headers are
lowercased. Values of `authorization`, `cookie`, `set-cookie`, `proxy-authorization`,
`x-admin-token`, legacy `x-hub-signature`, and every provider signature header are
replaced with `[REDACTED]`. Bodies and secrets are never logged. `signature_valid` is
`true` only after a successful check.

M2 itself does not process events: at the end of that milestone every accepted event
stayed `RECEIVED`. M3 adds the worker that processes them (see below); retry, replay,
and event read APIs are still absent.

## M3 background worker

The worker lives in `app/worker/loop.py`. It is synchronous, owns exactly one daemon
thread, and is started by the FastAPI lifespan only after the database schema is
usable.

### Lifecycle

- `Worker(session_factory, settings, registry)` owns one `threading.Thread` (daemon,
  named `hookcatcher-worker`) and one `threading.Event` for shutdown. There is no
  thread pool and no second worker.
- `start()` raises `RuntimeError` if the thread is already running. `stop(timeout=5.0)`
  sets the event, joins with a timeout, and logs if a handler outlives it; the daemon
  flag ensures process exit is never blocked.
- `create_app()` stores the instance on `app.state.worker`. The lifespan starts it only
  when `HOOKCATCHER_WORKER_ENABLED` is true **and** `init_schema()` succeeded. If the
  schema is unusable, startup stays tolerant (so `/healthz` can report `503`) but no
  worker runs.
- Shutdown stops and joins the worker **before** `engine.dispose()`. The same `finally`
  also runs after a startup failure, so a half-started process leaves no thread or
  engine behind.
- `/healthz` reports actual thread liveness, not merely object existence:
  `disabled` (setting off), `running` (thread alive), `stopped` (worker object exists
  but its thread is dead), or `not_started` (no worker attached).

### run_once() processing flow

`run_once(session_factory, registry, *, settings, clock=utcnow, worker_id="worker-1",
uniform=random.uniform)` handles at most one event per call:

1. Session 1: `claim_next_event()` performs the atomic claim and commits; the session
   is closed.
2. `process_event()` executes with **no session and no open transaction**. Handlers
   receive plain values only.
3. Session 2: `finalize_success` / `finalize_permanent_failure` /
   `finalize_handler_failure` records the outcome and commits; the session is closed.
4. Returns `True` whenever an event was claimed (whatever its outcome), `False` when
   nothing was eligible.

Handler failures are recorded on the event and never re-raised, so one bad event cannot
stop the loop. Database errors propagate to the thread loop, which logs them, waits one
poll interval, and continues rather than hot-spinning. `Worker.run_once()` delegates to
the module function, so tests exercise one iteration without starting a thread.

### Atomic claim and attempt creation

Implemented in `app/repositories/claims.py`. `claim_next_event()` claims the oldest due
`RECEIVED` (or retryable `FAILED`) event with a guarded `UPDATE ... RETURNING`, increments
`attempt_count`, and inserts an attempt row with `outcome='RUNNING'` in the same
transaction. A commit therefore cannot produce a claim without an attempt row, or an
attempt row without a claim. See the invariant below for the full statement.

Finalisation is guarded by `UPDATE attempts ... WHERE id=:id AND outcome='RUNNING'`. If
zero rows match, the unit of work is rolled back and attempt history is left untouched.

### Handler registry and payload validation

- `app/services/handlers.py` maps `(provider, event_type)` to a handler. Provider lookup
  is case-insensitive; event type is exact.
- Handlers receive a frozen, slotted `HandlerContext` with `event_id`, `provider`,
  `event_type`, and the parsed `payload`. They never receive a SQLAlchemy session or ORM
  object.
- `build_default_registry()` registers no-op handlers for `("github", "ping")` and
  `("generic", "ping")`. Duplicate registration raises `ValueError`.
- `app/services/processing.py:parse_payload` validates in order: UTF-8 decode, JSON
  parse, require a top-level object. Any failure raises `PermanentProcessingError`
  **before** handler lookup. Invalid or non-object payloads never reach a handler.
- Unknown *valid* event types, and a missing event type, complete successfully without
  invoking a handler.

### M3 status transitions

| Outcome | Event status | Attempt outcome | Recorded detail |
|---|---|---|---|
| Handled, unknown valid type, or no type | `DONE` | `SUCCESS` | `completed_at` set, claim cleared |
| Invalid UTF-8/JSON or non-object JSON | `DEAD` | `FAILED` | `last_error` set, no retry |
| Handler raised `PermanentProcessingError` | `DEAD` | `FAILED` | deterministic payload defect |
| Any other handler exception | `FAILED` | `FAILED` | `last_error` set; M3 left no retry schedule |

The claim moves `RECEIVED → PROCESSING`; finalisation moves it to `DONE`, `FAILED`, or
`DEAD`. `DEAD` and `DONE` are terminal. M4 supersedes the last row: a transient
handler failure is now scheduled and re-claimed (see M4 below).

### Worker configuration and health

| Setting | Default | Meaning |
|---|---|---|
| `HOOKCATCHER_WORKER_ENABLED` | `true` | Start the worker thread in the lifespan |
| `HOOKCATCHER_WORKER_POLL_INTERVAL_SECONDS` | `1.0` | Wait between idle polls |
| `HOOKCATCHER_LEASE_TIMEOUT_SECONDS` | `60` | Stale-lease timeout; older claims are recovered |
| `HOOKCATCHER_MAX_ATTEMPTS` | `5` | Maximum claims per event before it becomes `DEAD` |

`/healthz` returns `{"status": ..., "db": ..., "worker": ...}` where `worker` is one of
the four states above. A worker that is enabled but not running never reports
`running`.

### M3 limitations

- **No automatic retries or backoff.** A handler failure ended `FAILED` with
  `next_attempt_at = NULL` and was not re-claimed. M4 adds scheduling (see below).
- **No replay API.** `DEAD` events remain stored and queryable, but cannot yet be
  replayed over HTTP. M6 adds replay (see below).
- **No stale `PROCESSING` recovery.** A crash while a handler is running leaves the
  event `PROCESSING` and its attempt `RUNNING` indefinitely. M3 implements no recovery;
  never describe the worker as crash-safe. M6 adds recovery (see below).
- **One process and one worker only.** Scaling out needs Postgres, heartbeats, and
  leader-elected recovery; all are out of scope.
- **No event read APIs at M3.** State lived in the database only; M5 adds the listing
  and detail endpoints (see M5 below).

### M3 tests (at M3 completion)

```bash
pytest tests/integration/test_worker_loop.py -q   # worker flow, 10 tests
pytest tests/integration/test_health.py -q        # lifecycle/health, 5 tests
pytest                                            # full suite, 174 passed
```

## M4 automatic retries

Retry scheduling lives in three places: `app/services/retry.py` (delay maths),
`app/repositories/claims.py` (persisting the schedule and claiming due events), and
`app/worker/loop.py` (wiring settings and the injected RNG into finalisation).

### Exponential backoff and full jitter

The wait before the next attempt is:

```
raw    = backoff_base_seconds * backoff_factor ** (attempt_number - 1)
capped = min(raw, backoff_cap_seconds)
delay  = uniform(0.0, capped)          # full jitter
```

`attempt_number` is 1-based and is the attempt that just failed. Full jitter selects
uniformly between zero and the capped delay, spreading retries from concurrent events
instead of letting them fire together; the expected wait is half the capped delay.
`random.uniform` is the production RNG, injected into `run_once()` and `Worker` so
tests pin it and never wait.

### Retry configuration

| Setting | Default | Meaning |
|---|---|---|
| `HOOKCATCHER_MAX_ATTEMPTS` | `5` | Maximum claims per event, then `DEAD` |
| `HOOKCATCHER_BACKOFF_BASE_SECONDS` | `2.0` | Cap for attempt 1; must be greater than zero |
| `HOOKCATCHER_BACKOFF_FACTOR` | `2.0` | Exponential growth factor; must be at least 1 |
| `HOOKCATCHER_BACKOFF_CAP_SECONDS` | `120.0` | Cap before jitter; must be > 0 |

A `backoff_factor` below 1 is rejected at startup: it would shrink the delay on each
attempt, retrying a failing dependency more often over time. A factor of 1 is a valid
constant delay.

### Transient failure handling

Any handler exception other than a `PermanentProcessingError` is transient. The worker
computes the delay and calls `finalize_handler_failure()`:

* attempt row: `FAILED`, with `finished_at`, `error_type`, and `error_message`;
* event: `FAILED`, `last_error` set, `completed_at = NULL`, and
  `next_attempt_at = now + delay`;
* if `attempt_number >= max_attempts`, the event is `DEAD` with `completed_at = now`
  and `next_attempt_at = NULL` instead.

The delay is computed only on this path.

### Permanent failure handling

Invalid UTF-8/JSON, non-object JSON, and a handler-raised `PermanentProcessingError`
are deterministic: the attempt is `FAILED` and the event is `DEAD` immediately, with
`completed_at` set and `next_attempt_at` cleared. No delay is computed, so a permanent
failure can never be scheduled for another attempt.

### max_attempts and attempt_count semantics

Each atomic claim increments `attempt_count` and uses the incremented value as
`ClaimedEvent.attempt_number` and as the attempt row's number, so the budget is 1-based
and authoritative. `max_attempts` counts **claims**, not retries: with the default of
5, attempts 1–4 reschedule and attempt 5 ends `DEAD`. `attempt_count` is the lifetime
count for the cycle and is not reset between retries.

### FAILED scheduling and due-event claiming

`claim_next_event()` selects events matching:

```
status IN ('RECEIVED', 'FAILED') AND next_attempt_at <= now
```

ordered by `next_attempt_at, id`. A `FAILED` event is therefore claimable only when a
schedule exists and is due; `NULL` and future timestamps are both excluded. The guarded
`UPDATE` repeats both predicates, so an event finalised or rescheduled between the
`SELECT` and the `UPDATE` matches zero rows and the claim rolls back.

### Attempt history across retries

Every claim inserts exactly one `RUNNING` attempt row. A retry is a new claim with the
next attempt number, so a failing event accumulates one row per attempt, in order, with
no duplicate row for a single claim. Finalisation updates only a row that is still
`RUNNING`; history is never overwritten.

### M4 event and attempt status transitions

| Situation | Event status | Attempt outcome | Scheduling |
|---|---|---|---|
| Handler succeeded | `DONE` | `SUCCESS` | `next_attempt_at = NULL` |
| Invalid payload or permanent handler error | `DEAD` | `FAILED` | `next_attempt_at = NULL` |
| Transient failure, budget remains | `FAILED` | `FAILED` | `next_attempt_at = now + delay` |
| Transient failure, budget exhausted | `DEAD` | `FAILED` | `next_attempt_at = NULL` |
| Due retry claimed | `PROCESSING` | new `RUNNING` row | unchanged |

`DONE` and `DEAD` are terminal; only `FAILED` is re-claimed.

### Transaction boundaries

* The claim (`UPDATE ... RETURNING` plus the `INSERT` of the `RUNNING` attempt) commits
  before the handler runs.
* The handler executes with no session and no open transaction.
* Finalisation is one short transaction: the attempt update is guarded by
  `outcome='RUNNING'` and the event update by `status='PROCESSING'`. If either guard
  matches zero rows, the unit of work rolls back and history is left untouched.

### M4 tests and current results

```bash
pytest tests/unit/test_retry.py -q                 # delay maths and jitter
pytest tests/unit/test_settings.py -q              # configuration validation
pytest tests/integration/test_worker_claim.py -q   # claim, scheduling, history
pytest tests/integration/test_worker_loop.py -q    # end-to-end retries
pytest                                             # full suite, 195 passed
```

Covered cases: a first transient failure schedules a retry; a due `FAILED` event is
re-claimed; future-scheduled and unscheduled `FAILED` events are not; a successful
retry ends `DONE`; repeated failures end `DEAD` at `max_attempts`; attempt history is
correct across retries; permanent failures are never retried; `backoff_factor < 1` is
rejected; and the atomic-claim and worker-lifecycle tests still pass.

### M4 limitations

- **No replay API.** `DEAD` events are stored and queryable but cannot be replayed over
  HTTP. M6 adds it.
- **No stale `PROCESSING` recovery.** A crash during handler execution can leave the
  event `PROCESSING` and its attempt `RUNNING` indefinitely. M6 adds recovery.
- **One process and one worker only.** SQLite has a single writer; scaling out needs
  Postgres, heartbeats, and leader-elected recovery.
- **Full jitter can return zero.** A delay of `0.0` is valid, so the next poll may
  retry immediately. `max_attempts` still bounds the total.

## M5 event read APIs

Two admin-only read endpoints expose stored events. They change nothing: ingest and
processing behaviour is identical to M4.

| Route | Purpose |
|---|---|
| `GET /events` | Filtered, paginated listing, newest first |
| `GET /events/{event_id}` | One event with its full attempt history |

### Authentication

Both routes require `Authorization: Bearer <HOOKCATCHER_ADMIN_TOKEN>`, enforced by the
reusable `require_admin_token` dependency in `app/api/deps.py`. It is attached to the
router (`dependencies=[Depends(require_admin_token)]`), not to each function, so a
route added to the same router later cannot skip it. The replay endpoint planned for
M6 will reuse it.

- The scheme check is case-insensitive; the token comparison is constant-time
  (`secrets.compare_digest` over UTF-8 bytes).
- Missing header, wrong scheme, empty credential, or wrong token all return one
  identical `401 {"detail": "unauthorized"}` with `WWW-Authenticate: Bearer`.
- An unconfigured admin token returns `503 {"detail": "authentication not configured"}`.
  Startup already refuses to run without a token; this is a fail-closed guard, never a
  fallback to open access.
- Router dependencies resolve before path/query validation, so an unauthenticated
  request with invalid parameters gets `401`, not `422`.
- Neither the supplied nor the configured token is ever logged.

### GET /events

| Parameter | Type | Default | Notes |
|---|---|---|---|
| `status` | `EventStatus` | none | `received`/`processing`/`done`/`failed`/`dead`; else `422` |
| `provider` | string | none | Case-insensitive; surrounding whitespace stripped |
| `event_type` | string | none | Exact match |
| `delivery_id` | string | none | Exact match |
| `limit` | int | `50` | Range `1..100`; `0`, negatives, and values over 100 are `422` |
| `offset` | int | `0` | Minimum `0`; negative values are `422` |

Filters combine with AND. Ordering is `received_at DESC, id DESC`: newest first, and the
descending ID breaks timestamp ties so paging order is deterministic.

Response envelope:

```json
{"items": [...], "total": 123, "limit": 50, "offset": 0}
```

`total` counts every event matching the filters, not just this page, so a client can
compute the remaining pages without a second request. No matches returns `items: []`
and `total: 0`, never `404`.

Each item is an `EventSummary` with exactly: `id`, `provider`, `event_type`, `status`,
`delivery_id`, `received_at`, `attempt_count`, `last_error`, `next_attempt_at`,
`completed_at`. The listing never includes `payload`, `headers`, `source_ip`,
`dedupe_key`, `worker_id`, or `claimed_at`: they are not needed to scan events and the
payload can be large.

### GET /events/{event_id}

Returns one `EventDetail`, or `404 {"detail": "not found"}` for an unknown ID. Fields:

- identity: `id`, `provider`, `event_type`, `dedupe_basis`, `delivery_id`;
- processing: `status`, `attempt_count`, `cycle`, `next_attempt_at`, `claimed_at`,
  `worker_id`, `last_error`, `completed_at`;
- payload: `payload` (text), `payload_sha256`, `headers`, `content_type`, `source_ip`,
  `signature_valid`;
- timestamps: `received_at`, `created_at`, `updated_at`;
- history: `attempts`.

`dedupe_key` is never exposed; `dedupe_basis` explains why the delivery was considered
unique without revealing the internal key. Each attempt contains `id`, `cycle`,
`attempt_number`, `outcome`, `started_at`, `finished_at`, `worker_id`, `error_type`,
and `error_message`, ordered by `(cycle, attempt_number)`.

### Payload decoding

`payload` is decoded with `errors="replace"`, so invalid UTF-8 becomes U+FFFD
replacement characters instead of failing serialisation. `payload_sha256` remains the
SHA-256 of the exact stored bytes, so integrity is still checkable; the decoded string
alone cannot reconstruct the original bytes.

### Layering

`app/api/events.py` (routes, query validation, `404`) →
`app/services/events.py` (ORM-to-schema mapping, payload decoding) →
`app/repositories/events.py` (`list_events`, `get_event`). Routers never query the
database; services never build HTTP responses. The detail query eager-loads attempts
(`selectinload`), so a response costs a fixed number of queries rather than one per
attempt.

### M5 tests

```bash
pytest tests/integration/test_event_repository.py -q   # repository queries
pytest tests/unit/test_event_schemas.py -q             # response schemas
pytest tests/integration/test_events_api.py -q         # 35 HTTP tests
pytest                                                 # 264 passed
```

The API tests cover `401`/`503` authentication, auth-before-validation, every listing
filter and their AND combination, newest-first and ID tie-break ordering, pagination
and `total`, invalid parameters, withheld fields, the full detail shape, attempt
ordering, invalid UTF-8 decoding, the original-byte hash, and `404`.

### M5 limitations

- **Offset pagination can shift.** Events arriving between requests move the window,
  so a client paging by offset can see an item twice or miss one. Cursor pagination
  would fix this; it is not implemented.
- **One shared admin token.** There is no user-level authorization or role system:
  anyone holding the token can read every event.
- **Decoded payloads are lossy.** Invalid bytes are replaced with U+FFFD; only
  `payload_sha256` ties a response back to the original bytes.
- **No standalone attempts endpoint.** Attempt history is nested in the event detail
  response only.

## M6 replay API and stale-lease recovery

M6 adds one write endpoint for replaying terminal events and closes the M3/M4 crash
gap by recovering abandoned processing leases inside the worker.

### POST /events/{event_id}/replay

| Status | Condition | Body |
|---|---|---|
| `202` | Event was `DEAD` and is now queued | `{"event_id":int,"status":"received","cycle":int}` |
| `401` | Missing header, wrong scheme, or wrong token | `{"detail": "unauthorized"}` |
| `404` | No event has this id | `{"detail": "not found"}` |
| `409` | Event exists but is not `DEAD` | `{"detail": "event is not dead"}` |
| `503` | No admin token configured | `{"detail": "authentication not configured"}` |

The route reuses the router-level `require_admin_token` dependency, so authentication
runs before path validation: an unauthenticated request with a non-integer id gets
`401`, not `422`. The route is synchronous and delegates to
`app/services/replay.py:replay_event`; the service raises `EventNotFoundError` and
`EventNotDeadError`, and only the router maps them to HTTP codes.

A replay starts a new processing cycle:

- `status` becomes `RECEIVED`, `cycle` increments by one, `attempt_count` resets to
  zero, and `next_attempt_at = now`, so the event is immediately claimable;
- `claimed_at`, `worker_id`, `last_error`, and `completed_at` are cleared;
- the original payload, hash, headers, dedupe identity, provider, and delivery
  timestamps are preserved;
- existing attempt rows are never modified or deleted, so history from every cycle
  remains visible.

Only `DEAD` is replayable. `RECEIVED` and `PROCESSING` would duplicate work already in
flight; `DONE` and `FAILED` would rewrite unfinished or finished history. The guarded
`UPDATE ... WHERE id=:id AND status='DEAD'` is the authority, so two concurrent
replays cannot both succeed; the loser receives `409`.

### Stale-lease recovery

`app/services/recovery.py:recover_expired_events(session, *, now, settings, uniform)`
computes:

```
cutoff = now - lease_timeout_seconds
```

An event is stale when it is `PROCESSING`, `claimed_at` is not `NULL`, and
`claimed_at <= cutoff` (a claim exactly at the cutoff is stale). For each stale event,
one short transaction:

1. marks the `RUNNING` attempt `ABANDONED`, with `finished_at = now`,
   `error_type='LeaseExpired'`, and the message
   `"processing lease expired before finalisation"`;
2. sets the event to `FAILED` with `last_error` set and
   `next_attempt_at = now + calculate_retry_delay(attempt_count, ...)`, or to `DEAD`
   with `completed_at = now` and no schedule when
   `attempt_count >= max_attempts`;
3. clears `claimed_at` and `worker_id`.

Recovery never increments `attempt_count`: the original claim already consumed that
attempt. Previous attempt rows are preserved. When no `RUNNING` attempt exists
(defensive only), a warning is logged and the event is still recovered; no attempt row
is fabricated.

The repository takes `cutoff`, `recovery_at`, `max_attempts`, and a
`retry_time_for(attempt_count)` callback, so it imports neither settings nor retry
maths. The service supplies a per-event callback backed by
`calculate_retry_delay()`, giving each recovered event its own jittered delay. Both
updates repeat the stale predicate, so an event finalised or recovered concurrently
matches no row and is left alone.

### Execution flow inside run_once()

```
now = clock()                                  # one clock read per iteration
recover_expired_events(session 1, now, ...)    # commit, close
claim_next_event(session 2, now=now, ...)      # commit, close
process_event(claim)                           # no session, no transaction
finalize_* (session 3)                         # commit, close
```

Recovery runs first, on the existing worker thread, so it can never overlap a handler
in this process. Recovery and the claim share the same `now` value, so an event whose
retry is due immediately is claimed in the same iteration. A fresh lease is untouched.
A recovered event at `max_attempts` becomes `DEAD` and is not claimable, so `run_once`
returns `False` even though recovery did work.

### M6 tests and current results

```bash
pytest tests/integration/test_replay_repository.py -q    # 10 passed
pytest tests/integration/test_recovery_repository.py -q  # 15 passed
pytest tests/integration/test_recovery_service.py -q     # 5 passed
pytest tests/integration/test_events_api.py -q           # 38 passed (10 replay)
pytest tests/integration/test_worker_loop.py -q          # 20 passed (7 recovery)
pytest                                                   # 322 passed, 2 warnings
```

Replay coverage: cycle increment, attempt-count reset, lease/error clearing, preserved
payload and history, immediate claimability, unknown id `404`, non-dead `409`, a second
replay `409`, authentication precedence, and end-to-end processing of the new cycle.
Recovery coverage: cutoff boundary, `ABANDONED` metadata, supplied and per-event retry
times, no `attempt_count` increment, lease clearing, `DEAD` at the budget, missing
`RUNNING` attempt, idempotent second sweep, preserved history, recovery-before-claim,
same-cycle re-claim when due, and fresh leases untouched.

### M6 limitations

- **Execution is not exactly-once.** A handler that outlives `lease_timeout_seconds`
  can be recovered and invoked again; handlers must be idempotent on `event_id`.
- **Recovery adds a query per iteration.** Every `run_once` runs the stale-event
  `SELECT`, even when the queue is idle. It is cheap at this scale but would need
  batching or an index in a larger deployment.
- **Recovery assumes one process.** It is safe against in-process races through guarded
  updates, but there is no peer-process coordination, heartbeat, or leader election.
- **Replay is `DEAD`-only and has no confirmation step.** Anyone holding the admin
  token can queue a new cycle; there is no per-user audit or undo.
- **A recovered `FAILED` event waits for its retry time.** Recovery schedules the same
  jittered backoff as a handler failure, so a full-jitter roll of zero retries on the
  next poll.

## M7 security, testing, demo, deployment and documentation

M7 makes the project runnable and understandable end to end without changing the
application's behaviour, API contract, models or schema.

### Configuration hardening

- `Settings` rejects placeholder admin and provider secrets at startup
  (`replace-me`, `changeme`, `example`, case-insensitive) and requires an admin token of
  at least 16 characters.
- `hide_input_in_errors=True` keeps rejected secret values out of validation messages;
  errors name the field or provider key instead.
- `.env.example` documents every setting and ships only values the validator rejects,
  so copying it cannot silently produce a working but insecure deployment.
- The demo supplies its secrets in memory and never reads `.env`.

### Tests

`tests/integration/test_end_to_end.py` drives the real routes, HMAC verification, worker
iteration and repositories through four lifecycle scenarios: success, transient retry,
permanent failure plus HTTP replay, and stale-lease recovery. Only the clock and jitter
are injected, so the tests never sleep and never touch the network.
`tests/integration/test_demo_script.py` runs `scripts/demo.py` in a subprocess and checks
its user-visible transcript and exit status. The full suite is 346 passed, 2 warnings
(third-party FastAPI/Starlette deprecations).

### Demonstration

`scripts/demo.py` and `DEMO.md` provide a deterministic, network-free tour of the
lifecycle. The demo uses the real application code against a temporary SQLite file,
disables the background worker, and calls `run_once()` explicitly so each transition is
visible. Fake time and zero jitter make retry and recovery behaviour checkable; they do
not change production behaviour.

### Docker deployment

- `Dockerfile`: `python:3.11-slim`, pinned requirements, only `app/` copied, fixed
  unprivileged UID/GID 10001, `/data` owned by that user, port 8000, and the required
  single-worker command `uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1`.
- `.dockerignore`: excludes `.git`, virtual environments, `.env`/`.env.*`, SQLite files
  and caches while keeping `app/` and `requirements.txt`.
- `docker-compose.yml`: one service, `.env` via `env_file`, database URL overridden to
  `sqlite:////data/hookcatcher.db`, named volume mounted at `/data`, a standard-library
  Python health check against `/healthz`, and `restart: unless-stopped`. No replicas and
  no scaling.
- `DOCKER.md`: prerequisites, required secret changes, build/start, health/logs,
  stop/restart, volume persistence and why one worker is mandatory.

### Documentation

`README.md` is the entry point: overview, features, stack, request flow, directory
structure, local setup, Docker usage, complete API reference, configuration table,
tests, demo, retry/recovery explanation, security measures and honest limitations.
`DEMO.md`, `DOCKER.md`, `CLAUDE.md` and `PROJECT_STATE.md` remain the deeper references.

## Processing guarantees (state these precisely)

Claiming is durable, so do not overstate execution:

| Property | Guaranteed? | Mechanism |
|---|---|---|
| Exactly-once **ingestion** per delivery ID | Yes | `UNIQUE(provider, dedupe_key)` |
| Never silently lost | Yes | terminal states `DONE` / `DEAD`, both queryable |
| At most `max_attempts` **claims** per cycle | Yes | atomic claim increments `attempt_count` |
| At most one handler in flight per event | Yes | single worker + atomic claim |
| Stale lease detected and rescheduled | Yes | recovery at the start of every iteration (M6) |
| **At-least-once handler invocation** | **No** | see crash note below |
| At-most-once handler invocation | No | crash after a side effect, before commit, repeats it |
| Exactly-once execution | No | impossible in general |
| Exactly-once **effects** | Only with idempotent handlers | handlers key on stable `event.id` |

Crash note: a crash before invocation consumes a claim; repeated crashes can reach
`DEAD` with zero executions. Recovery returns an abandoned lease to `FAILED` (or
`DEAD` when the budget is spent) without incrementing `attempt_count`.

Accurate wording: *durable, deduplicated receipt with bounded, fully tracked
processing attempts; execution is neither guaranteed nor unique; effects require
idempotent handlers.* Every `DEAD` event remains visible and replayable.

## Atomic claim invariant (applies from M3)

The event claim, the `attempt_count` increment, and the creation of the attempt-history
row happen **in one database transaction**:

```
BEGIN
  UPDATE events SET status='PROCESSING', claimed_at=:now, worker_id=:wid,
                    attempt_count = attempt_count + 1
  WHERE id = (...) AND status IN ('RECEIVED','FAILED') RETURNING ...
  INSERT INTO attempts (event_id, cycle, attempt_number, outcome='RUNNING',
                        started_at=:now, worker_id=:wid)
COMMIT
```

- The attempt row starts as `RUNNING`; after the handler it is updated to `SUCCESS` or
  `FAILED` (with timing and error) in a second short transaction, together with the
  event's next status.
- Because claim and attempt insertion are atomic, a crash can never produce a claimed
  event with no attempt row, nor an attempt row with no claim. If the transaction did
  not commit, the event is still claimable and no phantom attempt exists.
- **Crash recovery (implemented in M6):** a `PROCESSING` event whose lease
  (`claimed_at`) is older than `LEASE_TIMEOUT` is presumed crashed. Recovery finds
  its `RUNNING` attempt row, marks it `ABANDONED` with
  `error_type='LeaseExpired'`, then moves the event to `FAILED` with backoff, or
  `DEAD` if the budget is exhausted. If the row is missing (defensive only), a
  warning is logged and the event is recovered without inventing an attempt row.
- Finalisation is guarded by `UPDATE attempts ... WHERE id=:id AND outcome='RUNNING'`.
  If the lease was already recovered, this matches zero rows: log it and do not
  overwrite history. Side effects may then have happened twice — that is at-least-once
  reality, not something the database can hide.
- `LEASE_TIMEOUT` must exceed the slowest handler. A handler that outlives its lease
  can be recovered and run again by a later loop.

## Concurrency model

- Synchronous SQLAlchemy; session-per-request; `def` endpoints on FastAPI's threadpool.
- One dedicated worker thread started in the lifespan; `run_once()` is called directly
  by tests, so retry logic is testable without threads.
- SQLite per-connection PRAGMAs: `foreign_keys=ON`, `synchronous=NORMAL`,
  `busy_timeout=5000`. WAL is a persistent database property, not a per-connection
  setting, and is enabled once at startup by `enable_wal()`.
- Never hold a transaction across handler execution. Claim and commit, run the
  handler outside any transaction, then commit the result in a second short
  transaction. SQLite has a single writer; a long transaction blocks all ingest.
- One process and one worker only. Scaling out would require Postgres, worker
  heartbeats, and leader-elected recovery. Out of scope, documented as such.

## Deduplication

- Prefer the provider delivery identity: GitHub `X-GitHub-Delivery`; generic
  `X-Delivery-ID`. Key format `id:<delivery-id>`.
- Fallback when no delivery ID exists: `body:<sha256(raw)>`, controlled by
  `HOOKCATCHER_DEDUPE_FALLBACK` (`body_sha256` default, or `none` to reject).
- Record `dedupe_basis` (`delivery_id` / `body_sha256`) on every event so a duplicate
  decision is explainable. Log a warning whenever the fallback is used.
- **Body-hash limitation:** it proves content equality, not event identity. Two
  distinct events with byte-identical bodies are treated as one (false positive). It
  also gives no protection when a provider changes any byte between retries (false
  negative). It is a best-effort fallback, never a substitute for a delivery ID.

## Processing pipeline rules

- Parse the raw body as UTF-8, then JSON, then require a top-level object, **before**
  handler lookup. Never trust the ingest-time `payload_valid_json` flag; re-validate.
- Invalid JSON with a valid signature is deterministic (a truncation would fail the
  HMAC), so it is a **permanent** failure: one attempt, then `DEAD`.
- Unknown *valid* event types are a no-op and end `DONE`; they never mask bad payloads.
- Exception taxonomy: `PermanentProcessingError` → `DEAD` immediately, never retried.
  An unexpected `Exception` → `FAILED` with a scheduled `next_attempt_at`; the attempt
  that exhausts `max_attempts` → `DEAD`.
- Statuses: `RECEIVED → PROCESSING → DONE | FAILED | DEAD`. A scheduled `FAILED` event
  is re-claimed when due. Replay (M6) will be `DEAD` only and will increment `cycle`,
  so attempt history stays unique and visible.

## Coding standards

- Type hints on every signature, including `-> None`. Use `X | None` (3.11).
- Docstrings explain *why*; public functions and non-obvious logic get one.
- Small functions; no wildcard imports, mutable defaults, or bare `except:`.
- PEP 8, 4-space indent, lines ≤ 100 characters.
- **All datetimes are naive UTC**, produced by one helper. SQLite has no timezone
  type; mixing aware and naive values raises at comparison time.
- Raise specific exceptions; map them to HTTP only at the router boundary. Never leak
  tracebacks or internal detail to clients.
- Database access only through SQLAlchemy ORM/`select()`; no string-built SQL.
- Models: SQLAlchemy 2.x style (`DeclarativeBase`, `Mapped[...]`, `mapped_column`).
- `app/` contains no test-only code; helpers live under `tests/`.

## Security requirements

- Verify HMAC-SHA256 over the raw body with `hmac.compare_digest` before persisting.
- Secrets only from the environment; `SecretStr` everywhere; never log or return them.
- **Administrative endpoints require the admin token.** Event reads (M5) accept it as
  `Authorization: Bearer <HOOKCATCHER_ADMIN_TOKEN>`, compared in constant time; a
  missing or wrong credential produces an identical `401`. Header only, never a query
  parameter. The token is never logged. Replay (M6) will reuse the same dependency.
- Bound inputs: body cap (`MAX_BODY_BYTES`, default 1 MiB) enforced while reading,
  including chunked bodies; oversized → `413`.
- Redact `authorization`, `cookie`, signature headers, and the admin token from stored
  headers and logs. Never log full payloads at INFO.
- Generic errors outward, detail inward. Uniform failure for unknown providers.
- SSRF: no outbound calls today. Any future handler fetching a provider-supplied URL
  must block private/loopback ranges and follow no redirects.

## Testing guidelines

- `pytest`; `testpaths` and `pythonpath` are configured in `pyproject.toml`.
- One temporary SQLite **file** per test (`tmp_path`), never the dev database. A file
  is required because the worker runs in a thread and needs a shared database.
- Use `TestClient` as a context manager so the lifespan runs.
- `tests/conftest.py` sets a test admin token before importing `app.main`; tests that
  exercise fail-closed behaviour delete it explicitly.
- No `sleep` and no real network. Inject a clock/RNG for retry determinism.
- Required ingest cases: valid signature; missing/tampered signature; duplicate
  delivery stored once; oversized body `413`; unknown provider.
- Required processing cases: success; transient failure → retry; permanent invalid
  JSON → `DEAD` after one attempt; exhausted budget → `DEAD`; stale lease recovered;
  replay across cycles.
- Name tests `test_<behaviour>_<expected>`; one behaviour per test. A bug fix starts
  with a failing test.

## Planned layout

```
app/
  main.py            # app factory, lifespan, health
  config.py          # Settings (env -> typed config)
  db.py              # engine, session factory, PRAGMAs, get_session
  logging.py         # stdlib logging setup
  api/               # webhooks, events, deps, error handlers
  models/            # Event, Attempt, enums, Base
  schemas/           # Pydantic response/query models
  repositories/      # claim/transition/list queries
  services/          # signature, providers, ingest, backoff, handlers, replay, recovery
  worker/            # poll loop, crash recovery
tests/
  conftest.py
  unit/
  integration/
```

## Current status

**M7 complete, and M0–M7 are complete.** M7 delivered configuration hardening, end-to-end
and demo tests, the deterministic demonstration, the Docker image and Compose file, and
the final documentation set (`README.md`, `DEMO.md`, `DOCKER.md`). M6 remains complete
(replay API and stale-processing recovery); M5 remains complete (event listing and detail
APIs with shared admin authentication); M4 remains complete (automatic retries with
exponential backoff and full jitter, attempt budgeting, due-event claiming, and attempt
history); M3 and M0–M2 remain complete as documented above.

Full suite: **346 passed, 2 warnings**. Remaining limitations: execution is not
exactly-once, so handlers must be idempotent; recovery adds one stale-event query per
iteration; the system is single-process, single-worker; there is no migration system.
