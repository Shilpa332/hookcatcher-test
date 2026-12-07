# HookCatcher — Project State

## 1. Project Overview

HookCatcher is a reliable webhook receiver and tracker.

It receives webhook events, verifies signatures, stores events verbatim, prevents
duplicate ingestion, retries failed processing with bounded exponential backoff,
recovers abandoned processing leases, exposes admin-only event listing and detail
APIs (M5), and replays terminal `DEAD` events as new processing cycles (M6).

M7 completes the project as a runnable deliverable: hardened configuration
validation, end-to-end tests, a deterministic demonstration, a single-container
Docker deployment with persistent storage, and the full documentation set
(`README.md`, `DEMO.md`, `DOCKER.md`).

## 2. Technology Stack

- Python 3.11
- FastAPI
- SQLite
- SQLAlchemy 2.x (synchronous)
- Pydantic Settings
- Uvicorn
- Pytest
- HTTPX

Dependency source of truth: `requirements.txt`.

## 3. Architecture Decisions

- SQLite is used as the database.
- One application process and one worker thread.
- Async at the edge, sync in the core: only body reading is async; endpoints and
  database work are synchronous.
- Raw webhook bytes are preserved exactly and used for HMAC verification. M2 never
  parses or re-serialises the payload.
- GitHub delivery ID is the primary deduplication identifier.
- SHA-256 body hash is the fallback deduplication method.
- Idempotency is enforced by `UNIQUE(provider, dedupe_key)`, not a pre-insert check.
- Events are persisted before returning HTTP 202.
- Events are processed by one background worker thread implemented in M3.
- Failed events use bounded retries with exponential backoff and full jitter (M4).
- Event attempts are tracked in the database.
- Exactly-once execution is not guaranteed. Handlers must be idempotent for
  exactly-once effects.
- Event read APIs are admin-only, using one shared `require_admin_token` dependency
  (M5).
- Read responses are narrower than the ORM models; internal bookkeeping such as
  `dedupe_key` is never exposed (M5).
- Replay is admin-only and allowed only for `DEAD` events. It increments `cycle`,
  resets `attempt_count`, and preserves the original payload and attempt history (M6).
- Expired `PROCESSING` leases are recovered at the start of every worker iteration,
  using `lease_timeout_seconds` and the same jittered backoff as a handler failure (M6).
- Deployment is one Docker container with one Uvicorn worker and a named volume for
  the SQLite file. Configuration enters at runtime through `env_file`, never through
  the image (M7).
- Documentation treats the implementation as the source of truth and states the
  single-process, at-least-once and no-migration limitations explicitly (M7).

## 4. M2 — Webhook Ingestion

Status: Implementation complete; review pending.

### Request flow

`POST /webhooks/{provider}` is the only write endpoint.

1. `read_raw_body` in `app/api/deps.py` buffers the exact request bytes.
   `Content-Length` is checked first, then the actual streamed byte count. Exceeding
   `HOOKCATCHER_MAX_BODY_BYTES` returns `413`, including for chunked requests.
2. The route rejects a delivery ID longer than 252 characters. `id:` plus the ID must
   fit `dedupe_key` (`String(255)`), so this returns `400`.
3. `ingest_delivery` in `app/services/ingest.py` resolves the provider
   case-insensitively, loads its signing secret from
   `HOOKCATCHER_PROVIDER_SECRETS`, and verifies the signature over the exact bytes.
4. Unknown providers, missing secrets, and missing, malformed, or incorrect signatures
   all return the same `401` response and write nothing.
5. The dedupe identity is `id:<delivery-id>` when a delivery ID is present. Otherwise
   it is `body:<sha256(raw bytes)>` when `HOOKCATCHER_DEDUPE_FALLBACK=body_sha256`.
   If the fallback is `none` and no delivery ID exists, the request returns `400`.
6. The event is inserted and committed. The unique constraint settles concurrent
   duplicates; `IntegrityError` triggers a lookup of the existing row.
7. New and duplicate deliveries both return `202`. A duplicate reports the original
   event ID with `duplicate: true`.

The route is synchronous (`def`); FastAPI runs it in its threadpool. The request-scoped
SQLAlchemy session is supplied by the existing `get_session` dependency. Ingest is
framework-independent and contains no HTTP status logic.

### Endpoint and provider headers

`POST /webhooks/{provider}` accepts `github` and `generic` (case-insensitive).

| Provider | Signature header | Delivery ID header | Event type header |
|---|---|---|---|
| GitHub | `X-Hub-Signature-256` | `X-GitHub-Delivery` | `X-GitHub-Event` |
| generic | `X-Signature-256` | `X-Delivery-ID` | `X-Event-Type` |

Signature format: `sha256=<64 hex characters>`. Verification uses HMAC-SHA256 over the
exact raw body and `hmac.compare_digest`.

### Required configuration

```bash
HOOKCATCHER_ADMIN_TOKEN=replace-with-at-least-16-characters
HOOKCATCHER_PROVIDER_SECRETS='{"github": "replace-with-the-github-webhook-secret"}'
HOOKCATCHER_MAX_BODY_BYTES=1048576
HOOKCATCHER_DEDUPE_FALLBACK=body_sha256
```

`HOOKCATCHER_ADMIN_TOKEN` is required for startup, but the webhook route does not use
it; M5 uses it for authenticated event reads and M6 replay does too. The GitHub signing
secret is the `github` entry in `HOOKCATCHER_PROVIDER_SECRETS`. Secrets stay in
`SecretStr` values and are never logged or returned.

### Deduplication

- Primary identity: `id:<delivery-id>`, with basis `delivery_id`.
- Fallback identity: `body:<sha256 of exact raw bytes>`, with basis `body_sha256`.
- Fallback is controlled by `HOOKCATCHER_DEDUPE_FALLBACK`: `body_sha256` (default) or
  `none`.
- `UNIQUE(provider, dedupe_key)` allows the same delivery ID for different providers
  and prevents a second row for the same provider and identity.
- A duplicate returns `202` with the existing event's `event_id`, status, and
  `duplicate: true`; no second event is stored.

Body-hash limitation: it proves content equality, not event identity. Distinct events
with byte-identical bodies collapse into one (false positive), and any byte change
between retries defeats it (false negative). It is a best-effort fallback, not a
substitute for a provider delivery ID.

### HTTP responses

| Status | Condition | Body |
|---|---|---|
| `202` | Created or duplicate | `event_id`, `status`, `duplicate` (see below) |
| `400` | No dedupe identity, or delivery ID too long | `{"detail": "bad request"}` |
| `401` | Unknown provider, missing secret, or invalid signature | `{"detail": "unauthorized"}` |
| `413` | Body exceeds `HOOKCATCHER_MAX_BODY_BYTES` | `{"detail": "payload too large"}` |

Accepted body: `{"event_id": int, "status": "received", "duplicate": bool}`.

The `401` body is identical for every authentication failure. The body cap is checked
before provider and signature handling, so oversized requests cannot probe which
providers are configured. In M2, every accepted event has status `received`.

### Raw body and header handling

- `payload` stores the exact received bytes; `payload_sha256` stores their SHA-256.
- Invalid JSON is stored verbatim; M2 does not parse JSON.
- `content_type`, `source_ip`, `event_type`, and `signature_valid=True` are recorded.
- Header names are lowercased.
- Values of `authorization`, `cookie`, `set-cookie`, `proxy-authorization`,
  `x-admin-token`, legacy `x-hub-signature`, `x-hub-signature-256`, and
  `x-signature-256` are replaced with `[REDACTED]` before storage.
- Request bodies and secrets are never logged.

### M2 limitations

- At the end of M2 there was no worker, event processing, retries, replay, recovery,
  or event read API. M3 adds processing; the rest remain future work.
- At the end of M2, accepted events remained `RECEIVED`; M3 now processes them.
- No JSON validation at ingest, by design for M2.
- No migrations: `init_schema()` creates missing tables but never alters existing ones.
- Single process only; SQLite has one writer and recovery assumes no peer process.
- Delivery-ID length is checked before signature verification, so an overlong ID with
  an invalid signature receives `400` rather than `401`.
- `event_type` and `source_ip` lengths are not validated at the HTTP boundary.

## 5. M3 — Background Worker

Status: Implementation complete; documentation finalized.

### Worker architecture and lifecycle

- `app/worker/loop.py` contains the synchronous loop, `run_once()`, and `Worker`.
- `Worker` owns exactly one daemon `threading.Thread` (named
  `hookcatcher-worker`) and one `threading.Event` used to stop it. There is no
  thread pool and no second worker.
- `start()` refuses to run twice (`RuntimeError`). `stop(timeout=5.0)` sets the
  stop event, joins with a timeout, and logs if a handler outlives it; the daemon
  flag means process exit is never blocked indefinitely.
- The FastAPI lifespan (`app/main.py`) builds the engine and session factory, then
  runs `init_schema()`. The worker starts only when
  `HOOKCATCHER_WORKER_ENABLED` is true and schema creation succeeded, and the
  instance is stored on `app.state.worker`.
- On shutdown the worker is stopped and joined **before** `engine.dispose()`. The
  lifespan's `finally` also covers startup failure, so no thread or engine is left
  behind.
- `/healthz` reports actual thread liveness: `disabled`, `running`, `stopped`
  (worker object present but thread dead), or `not_started` (no worker attached).

### run_once() processing flow

`run_once(session_factory, registry, *, settings, clock=utcnow, worker_id="worker-1",
uniform=random.uniform)` processes at most one event:

1. Open a short-lived session, call `claim_next_event()`, commit, and close.
2. Call `process_event()` with no session and no open transaction.
3. Open a second short-lived session and commit the outcome through
   `finalize_success()`, `finalize_permanent_failure()`, or
   `finalize_handler_failure()`.
4. Return `True` if an event was claimed (regardless of outcome), `False` if none
   was available.

Handler exceptions are recorded, not raised, so one bad event cannot stop the
loop. Database errors propagate to the thread loop, which logs them, waits one
poll interval, and continues.

### Atomic claim and attempt creation

Claiming is implemented in `app/repositories/claims.py`. `claim_next_event()`
selects the oldest due `RECEIVED` (or retryable `FAILED`) event and, in one
transaction:

- updates the event to `PROCESSING` with `claimed_at`, `worker_id`, and
  `attempt_count + 1`, guarded by the expected statuses;
- inserts an `Attempt` row with `outcome='RUNNING'`.

The transaction commits before any handler runs. Finalisation is guarded with
`UPDATE attempts ... WHERE id=:id AND outcome='RUNNING'`; if the attempt is no
longer running, the update matches nothing, the unit of work is rolled back, and
history is not overwritten.

### Handler registry and payload validation

- `app/services/handlers.py` keys handlers by `(provider, event_type)`. Provider
  matching is case-insensitive; event type matching is exact.
- Handlers receive a frozen `HandlerContext` containing `event_id`, `provider`,
  `event_type`, and the parsed payload. They never receive a database session or
  ORM model.
- `build_default_registry()` registers no-op handlers for `("github", "ping")`
  and `("generic", "ping")`.
- `app/services/processing.py:parse_payload` decodes UTF-8, parses JSON, and
  requires a top-level object, in that order. Any failure raises
  `PermanentProcessingError` before handler lookup.
- Unknown valid event types and a missing event type complete without calling a
  handler.

### Event and attempt status transitions

| Outcome | Event status | Attempt outcome |
|---|---|---|
| Handler succeeded, unknown type, or no type | `DONE` | `SUCCESS` |
| Invalid UTF-8/JSON or non-object JSON | `DEAD` | `FAILED` |
| Handler raised `PermanentProcessingError` | `DEAD` | `FAILED` |
| Any other handler exception | `FAILED` | `FAILED` |

The event begins `RECEIVED`, is claimed as `PROCESSING`, and ends `DONE`, `FAILED`,
or `DEAD`. In M3 a handler failure set `last_error` and left `next_attempt_at = NULL`,
so it was not re-claimed. M4 supersedes this with scheduled retries (section 6).
Finalisation never overwrites an attempt that is no longer `RUNNING`.

### Configuration and health reporting

| Setting | Default | Purpose |
|---|---|---|
| `HOOKCATCHER_WORKER_ENABLED` | `true` | Start the worker in the lifespan |
| `HOOKCATCHER_WORKER_POLL_INTERVAL_SECONDS` | `1.0` | Wait between idle polls |
| `HOOKCATCHER_LEASE_TIMEOUT_SECONDS` | `60` | Stale-lease timeout; used by M6 recovery |
| `HOOKCATCHER_MAX_ATTEMPTS` | `5` | Maximum claims before `DEAD` (M4) |

`/healthz` returns `worker` as `disabled`, `running`, `stopped`, or
`not_started`, based on the live thread rather than the presence of an object.
A database failure still returns `503`.

### Tests at M3 completion

```bash
pytest tests/integration/test_worker_loop.py -q   # 10 passed
pytest tests/integration/test_health.py -q        # 5 passed
pytest                                            # 174 passed, 2 warnings
```

Worker tests cover success, unknown event type, invalid JSON, a raising handler,
a handler-raised permanent error, an empty queue, one claim per call, and proof
that the claim commits before dispatch. Health tests cover disabled, running,
stopped, schema-failure startup, and shutdown cleanup.

### M3 limitations

- No automatic retries or backoff. A handler failure ended `FAILED` with no
  schedule; M4 adds it (section 6).
- No replay API. `DEAD` events are stored but cannot be replayed yet.
- No stale `PROCESSING` recovery. A crash during a handler leaves the event
  `PROCESSING` and the attempt `RUNNING` indefinitely. M6 implements recovery
  (section 8).
- Only one process and one worker thread are supported. SQLite has a single
  writer; recovery assumes no peer process.

## 6. M4 — Automatic Retries

Status: Implementation complete; all checks passing.

### Exponential backoff and full jitter

`app/services/retry.py:calculate_retry_delay()` computes the wait before the next
attempt:

```
raw    = backoff_base_seconds * backoff_factor ** (attempt_number - 1)
capped = min(raw, backoff_cap_seconds)
delay  = uniform(0.0, capped)
```

`attempt_number` is 1-based and is the attempt that just failed. Full jitter selects
uniformly between zero and the capped delay, spreading retries from concurrent events
and giving an expected wait of half the cap. The RNG is injected, so tests are
deterministic and never wait.

### Retry configuration

| Setting | Default | Meaning |
|---|---|---|
| `HOOKCATCHER_MAX_ATTEMPTS` | `5` | Maximum claims per event before `DEAD` |
| `HOOKCATCHER_BACKOFF_BASE_SECONDS` | `2.0` | Cap for attempt 1; must be > 0 |
| `HOOKCATCHER_BACKOFF_FACTOR` | `2.0` | Growth factor; must be >= 1 |
| `HOOKCATCHER_BACKOFF_CAP_SECONDS` | `120.0` | Cap before jitter; must be > 0 |

`backoff_factor < 1` is rejected at startup because it would shrink delays on later
attempts; `1.0` is a valid constant delay.

### Transient failure handling

Any handler exception other than `PermanentProcessingError` is transient:

- the attempt becomes `FAILED` with timing and error details;
- the event becomes `FAILED` with `last_error`, `completed_at = NULL`, and
  `next_attempt_at = now + delay`;
- when the failing attempt reaches `max_attempts`, the event becomes `DEAD` with
  `completed_at` set and no schedule instead.

The delay is computed only on this path.

### Permanent failure handling

Invalid UTF-8/JSON, non-object JSON, and a handler-raised `PermanentProcessingError`
are deterministic:

- the attempt becomes `FAILED`;
- the event becomes `DEAD` immediately, with `completed_at` set and
  `next_attempt_at = NULL`;
- no delay is computed, so permanent failures are never retried.

### max_attempts and attempt_count

Each atomic claim increments `attempt_count` and uses the incremented value as the
attempt number, so the budget is 1-based and authoritative. `max_attempts` counts
**claims**, not retries: with the default of 5, attempts 1–4 reschedule and attempt 5
ends `DEAD`. `attempt_count` is the lifetime count for the cycle and is not reset
between retries.

### Claiming due FAILED events

`claim_next_event()` claims events matching:

```
status IN ('RECEIVED', 'FAILED') AND next_attempt_at <= now
```

ordered by `next_attempt_at, id`. A `FAILED` event is therefore claimable only when a
schedule exists and is due; `NULL` and future timestamps are both excluded. The
guarded `UPDATE` repeats both predicates, so an event finalised or rescheduled between
the `SELECT` and the `UPDATE` matches zero rows and the claim rolls back.

### Attempt history across retries

Every claim inserts exactly one `RUNNING` attempt row. A retry is a new claim with the
next attempt number, so a failing event accumulates one row per attempt, in order, with
no duplicate row for a single claim. Finalisation updates only a row that is still
`RUNNING`; history is never overwritten.

### Event and attempt status transitions

| Situation | Event status | Attempt outcome | Scheduling |
|---|---|---|---|
| Handler succeeded | `DONE` | `SUCCESS` | `next_attempt_at = NULL` |
| Invalid payload or permanent handler error | `DEAD` | `FAILED` | `next_attempt_at = NULL` |
| Transient failure, budget remains | `FAILED` | `FAILED` | `next_attempt_at = now + delay` |
| Transient failure, budget exhausted | `DEAD` | `FAILED` | `next_attempt_at = NULL` |
| Due retry claimed | `PROCESSING` | new `RUNNING` row | unchanged |

`DONE` and `DEAD` are terminal; only `FAILED` is re-claimed.

### Transaction boundaries

- The claim (`UPDATE ... RETURNING` plus the `INSERT` of the `RUNNING` attempt)
  commits before dispatch.
- The handler runs with no session and no open transaction.
- Finalisation is one short transaction, guarded by `attempts.outcome='RUNNING'` and
  `events.status='PROCESSING'`; a zero-row guard rolls back the whole unit.

### Tests and current results

```bash
pytest tests/unit/test_retry.py -q                 # passed
pytest tests/unit/test_settings.py -q              # passed
pytest tests/integration/test_worker_claim.py -q   # passed
pytest tests/integration/test_worker_loop.py -q    # passed
pytest                                            # 195 passed, 2 warnings
```

New coverage: a first transient failure schedules a retry; due `FAILED` events are
claimed; future and unscheduled `FAILED` events are not; a successful retry ends
`DONE`; repeated failures end `DEAD` at `max_attempts`; attempt history is correct
across retries; permanent failures are never retried; `backoff_factor < 1` is
rejected; existing atomic-claim and worker-lifecycle tests still pass.

### M4 limitations

- No replay API. `DEAD` events are stored but cannot be replayed yet; M6 implements it
  (section 8).
- No stale `PROCESSING` recovery. A crash during handler execution can leave the event
  `PROCESSING` and the attempt `RUNNING` indefinitely; M6 implements recovery
  (section 8).
- Only one process and one worker thread are supported.
- Full jitter can produce a zero-second delay, so a retry may happen on the next poll.

## 7. M5 — Event Listing and Detail APIs

Status: Implementation complete; all checks passing.

### Endpoints

| Route | Purpose |
|---|---|
| `GET /events` | Filtered, paginated listing, newest first |
| `GET /events/{event_id}` | One event with its nested attempt history |

Both endpoints are read-only and admin-only.

### Authentication

Both routes require `Authorization: Bearer <HOOKCATCHER_ADMIN_TOKEN>`, enforced by the
reusable `require_admin_token` dependency in `app/api/deps.py` and attached at router
level. The scheme check is case-insensitive and the token comparison is constant-time.

| Status | Condition | Body |
|---|---|---|
| `401` | Missing header, wrong scheme, or wrong token | `{"detail": "unauthorized"}` |
| `503` | No admin token configured | `{"detail": "authentication not configured"}` |

Router dependencies run before parameter validation, so an unauthenticated request
with invalid query parameters still gets `401`. Tokens are never logged.

### Listing and pagination

Query parameters: `status`, `provider` (case-insensitive), `event_type`,
`delivery_id`, `limit` (default 50, range 1–100), and `offset` (default 0, minimum 0).
Filters combine with AND; invalid values return `422`.

Ordering is `received_at DESC, id DESC`, so the newest event is first and equal
timestamps are broken by descending ID.

Response: `{"items": [...], "total": int, "limit": int, "offset": int}`. `total` counts
every matching event, not the page size. No matches returns `items: []` and
`total: 0`.

Summary items contain `id`, `provider`, `event_type`, `status`, `delivery_id`,
`received_at`, `attempt_count`, `last_error`, `next_attempt_at`, and `completed_at`.
They never include `payload`, `headers`, `source_ip`, `dedupe_key`, `worker_id`, or
`claimed_at`.

### Detail response

`EventDetail` contains identity fields (`id`, `provider`, `event_type`,
`dedupe_basis`, `delivery_id`), processing fields (`status`, `attempt_count`, `cycle`,
`next_attempt_at`, `claimed_at`, `worker_id`, `last_error`, `completed_at`), payload
fields (`payload`, `payload_sha256`, `headers`, `content_type`, `source_ip`,
`signature_valid`), timestamps (`received_at`, `created_at`, `updated_at`), and
`attempts`. An unknown ID returns `404 {"detail": "not found"}`.

`dedupe_key` is never exposed. Each attempt contains `id`, `cycle`, `attempt_number`,
`outcome`, `started_at`, `finished_at`, `worker_id`, `error_type`, and
`error_message`, ordered by `(cycle, attempt_number)`.

`payload` is decoded with `errors="replace"`, so invalid UTF-8 becomes U+FFFD
replacement characters rather than failing the response. `payload_sha256` remains the
digest of the original raw bytes.

### Architecture

`app/api/events.py` (router) → `app/services/events.py` (mapping and decoding) →
`app/repositories/events.py` (queries). Attempts are eager-loaded, so a detail request
does not issue one query per attempt.

### New files

- `app/repositories/events.py` — `list_events`, `get_event`
- `app/schemas/events.py` — `EventSummary`, `EventListResponse`, `AttemptRead`,
  `EventDetail`
- `app/services/events.py` — `list_event_page`, `get_event_detail`
- `app/api/events.py` — both routes
- `app/api/deps.py` — `require_admin_token` (added for M5)
- `tests/integration/test_event_repository.py`
- `tests/unit/test_event_schemas.py`
- `tests/integration/test_events_api.py`

### Tests

```bash
pytest tests/integration/test_event_repository.py -q
pytest tests/unit/test_event_schemas.py -q
pytest tests/integration/test_events_api.py -q   # 35 passed
pytest                                            # 264 passed
```

The API tests cover authentication precedence, every filter and their AND combination,
ordering and the ID tie-breaker, pagination and `total`, invalid parameters, withheld
fields, the detail shape, attempt ordering, invalid UTF-8 decoding, the original-byte
hash, and `404`.

### M5 limitations

- Offset pagination can shift between requests when new events arrive; an item can
  appear twice or be missed while paging.
- Read APIs use the single admin token; there is no user-level authorization or role
  system.
- Invalid payload bytes are replaced with U+FFFD in detail responses. `payload_sha256`
  preserves the original hash, but the exact bytes cannot be reconstructed from the
  decoded string alone.
- There is no separate attempts endpoint; attempt history is nested in the event detail
  response.

## 8. M6 — Replay API and Stale-Processing Recovery

Status: Implementation complete; documentation finalized.

### Replay endpoint

| Route | Purpose |
|---|---|
| `POST /events/{event_id}/replay` | Restart a terminal `DEAD` event as a new cycle |

The route is admin-only and reuses the router-level `require_admin_token` dependency.
Authentication therefore runs before path validation: an unauthenticated request with a
non-integer id receives `401`, not `422`.

| Status | Condition | Body |
|---|---|---|
| `202` | Event was `DEAD`, now queued | `{"event_id":int,"status":"received","cycle":int}` |
| `401` | Missing header, wrong scheme, or wrong token | `{"detail": "unauthorized"}` |
| `404` | No event has this id | `{"detail": "not found"}` |
| `409` | Event exists but is not `DEAD` | `{"detail": "event is not dead"}` |
| `503` | No admin token configured | `{"detail": "authentication not configured"}` |

`app/api/events.py` maps the service's `EventNotFoundError` and `EventNotDeadError` to
`404` and `409`. `app/services/replay.py` raises domain errors and never imports a web
framework.

A successful replay:

- sets `status = RECEIVED`, increments `cycle` by one, resets `attempt_count` to zero,
  and sets `next_attempt_at = now`, so the event is immediately claimable;
- clears `claimed_at`, `worker_id`, `last_error`, and `completed_at`;
- preserves the original payload, hash, headers, dedupe identity, provider, and
  delivery timestamps;
- preserves every existing attempt row, so history from earlier cycles stays visible.

Only `DEAD` is replayable. `RECEIVED` and `PROCESSING` would duplicate work in flight;
`DONE` and `FAILED` would rewrite unfinished or finished history. The repository uses a
guarded `UPDATE ... WHERE id=:id AND status='DEAD'`, so two concurrent replays cannot
both succeed; the loser receives `409`.

### Stale-lease recovery

`app/services/recovery.py:recover_expired_events()` computes
`cutoff = now - lease_timeout_seconds`. An event is stale when it is `PROCESSING`,
`claimed_at` is not `NULL`, and `claimed_at <= cutoff`.

For each stale event, one short transaction:

1. marks the `RUNNING` attempt `ABANDONED` with `finished_at = now`,
   `error_type = 'LeaseExpired'`, and
   `error_message = "processing lease expired before finalisation"`;
2. sets the event to `FAILED` with `last_error` and
   `next_attempt_at = now + calculate_retry_delay(attempt_count, ...)`, or to `DEAD`
   with `completed_at = now` and no schedule when
   `attempt_count >= max_attempts`;
3. clears `claimed_at` and `worker_id`.

Recovery does not increment `attempt_count`, because the original claim already
consumed that attempt, and it preserves earlier attempt rows. If no `RUNNING` attempt
exists (defensive only), a warning is logged and the event is recovered without
fabricating history.

The repository accepts `cutoff`, `recovery_at`, `max_attempts`, and a
`retry_time_for(attempt_count)` callback, so it imports neither settings nor retry
maths. The service supplies a per-event callback backed by the existing
`calculate_retry_delay()`, so each event gets its own jittered schedule. Both updates
repeat the stale predicate; an event finalised or recovered concurrently matches no row
and is left alone.

### Execution flow

Every `run_once()` iteration now follows this order:

1. Read the clock once (`now = clock()`).
2. Recover stale events in a short session, then close it.
3. Claim the next due event in a second short session, using the same `now`.
4. Return `False` when nothing was claimable.
5. Otherwise run the handler with no session or transaction open, then finalise in a
   third short session.

Recovery runs on the existing worker thread before the claim, so it never overlaps a
handler in this process. Sharing `now` means an event whose retry is immediately due can
be claimed in the same iteration. A recovered event at `max_attempts` becomes `DEAD`
and is not claimable, so `run_once()` returns `False` even though recovery did work.

### Files added or extended

- `app/repositories/claims.py` — `recover_stale_events()` (M6 Step 3)
- `app/services/recovery.py` — `recover_expired_events()`
- `app/services/replay.py` — `replay_event()`, `EventNotFoundError`,
  `EventNotDeadError`
- `app/schemas/events.py` — `ReplayResponse`
- `app/api/events.py` — `POST /events/{event_id}/replay`
- `tests/integration/test_replay_repository.py`
- `tests/integration/test_recovery_repository.py`
- `tests/integration/test_recovery_service.py`
- Replay API tests added to `tests/integration/test_events_api.py`
- Recovery integration tests added to `tests/integration/test_worker_loop.py`

### Tests

```bash
pytest tests/integration/test_replay_repository.py -q    # 10 passed
pytest tests/integration/test_recovery_repository.py -q  # 15 passed
pytest tests/integration/test_recovery_service.py -q     # 5 passed
pytest tests/integration/test_events_api.py -q           # 38 passed (10 replay)
pytest tests/integration/test_worker_loop.py -q          # 20 passed (7 recovery)
pytest                                                   # 322 passed, 2 warnings
```

Replay coverage: cycle increment, attempt-count reset, lease and error clearing,
preserved payload and attempt history, immediate claimability, `404` for an unknown id,
`409` for non-dead events, `409` for a second replay, authentication precedence, and
end-to-end processing of the new cycle.

Recovery coverage: cutoff boundary, `ABANDONED` metadata, supplied and per-event retry
times, no `attempt_count` increment, lease clearing, `DEAD` at the attempt budget,
missing `RUNNING` attempt, idempotent second sweep, preserved history,
recovery-before-claim, same-cycle re-claim when due, and fresh leases left untouched.

### M6 limitations

- **Execution is not exactly-once.** A handler that outlives `lease_timeout_seconds`
  can be recovered and invoked again. Handlers must be idempotent on `event_id`.
- **Recovery adds one query per iteration.** Every `run_once()` runs the stale-event
  `SELECT`, even when the queue is idle. It is cheap at this scale but would need
  batching or an index in a larger deployment.
- **Recovery assumes one process.** Guarded updates prevent in-process races, but there
  is no peer-process coordination, heartbeat, or leader election.
- **Replay is `DEAD`-only and has no confirmation step.** Anyone holding the admin token
  can queue a new cycle; there is no per-user audit or undo.
- **A recovered `FAILED` event waits for its retry time.** Recovery schedules the same
  jittered backoff as a handler failure; a full-jitter roll of zero retries on the next
  poll.

## 9. M7 — Security, Testing, Demo, Deployment and Documentation

Status: Implementation complete; verification passed.

### Configuration hardening

- `Settings` rejects admin and provider secrets that still contain `replace-me`,
  `changeme` or `example` (case-insensitive), and requires an admin token of at
  least 16 characters.
- `hide_input_in_errors=True` prevents rejected secret values from appearing in
  validation messages. Errors name the field or provider key only.
- `.env.example` documents every setting and contains only values that the
  validator rejects, so copying it cannot silently produce an insecure deployment.
- Unsupported provider keys in `HOOKCATCHER_PROVIDER_SECRETS` are startup errors,
  so a typo cannot silently disable signature verification.
- The demo constructs its own settings in memory and never reads `.env`.

### Tests

- `tests/integration/test_end_to_end.py` exercises four user-visible lifecycle
  scenarios through the real routes, HMAC verification, worker iteration and
  repositories: success, transient retry, permanent failure plus HTTP replay, and
  stale-lease recovery. Only the clock and jitter are injected; there is no
  sleeping and no network access.
- `tests/integration/test_demo_script.py` runs `scripts/demo.py` in a subprocess
  and checks its transcript and exit status.
- Full suite: 346 passed, 2 warnings (third-party FastAPI/Starlette deprecations).

### Demonstration

- `scripts/demo.py` walks through successful ingestion, transient retry,
  permanent failure with replay, and stale-lease recovery using the real
  application code and a temporary SQLite file.
- The background worker is disabled in the demo; `run_once()` is called
  explicitly, so every transition is visible and races are removed.
- `DEMO.md` documents what each scenario proves, the fake clock and zero jitter,
  and how the demo differs from a real provider delivery.

### Docker deployment

- `Dockerfile`: `python:3.11-slim`, pinned `requirements.txt`, only `app/` copied,
  fixed unprivileged UID/GID 10001, `/data` owned by that user, `EXPOSE 8000`, and
  exactly one worker: `uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1`.
- `.dockerignore` excludes `.git`, virtual environments, `.env`/`.env.*`, SQLite
  files and caches while retaining `app/` and `requirements.txt`.
- `docker-compose.yml` defines one service, reads `.env`, overrides
  `HOOKCATCHER_DATABASE_URL` to `sqlite:////data/hookcatcher.db`, mounts the named
  volume `hookcatcher-data` at `/data`, checks `/healthz` with the Python standard
  library, and uses `restart: unless-stopped`.
- `DOCKER.md` covers prerequisites, required secret changes, build/start,
  health/logs, stop/restart, volume persistence and the single-worker requirement.
- Verification: Compose configuration validated; image built; container started;
  health check reached `healthy`; `/healthz` returned `200` internally; effective
  database URL, non-root user, single process and `/data` SQLite files confirmed.
  Host access to the published port could not be exercised in the sandbox network,
  so health was verified through the container health check and from inside the
  container.

### Documentation

- `README.md`: overview, features, stack, request flow, directory structure, local
  setup, Docker usage, complete API reference with curl examples, configuration
  table, tests, demo, retry and recovery explanation, security measures and
  limitations.
- `DEMO.md`, `DOCKER.md`, `CLAUDE.md` and `PROJECT_STATE.md` remain the deeper
  references and were kept consistent with the implementation.

### M7 limitations

- The documented deployment remains single-process and single-worker; horizontal
  scaling is not supported and is not claimed.
- Documentation cannot certify runtime behaviour that the test suite does not
  exercise; claims in the README are limited to implemented, tested behaviour.
- Docker host-port connectivity was not verifiable in the local sandbox; the
  container health check, in-container endpoint and configuration were verified.

## 10. Milestone Progress

### M0 — Foundation

Status: Implementation completed; final review passed. Commit postponed.

Implemented:
- Project structure
- Application configuration
- SQLite database engine and session factory
- Logging configuration
- FastAPI application factory
- Health endpoint `/healthz`
- SQLite WAL initialization
- Database URL validation
- Environment configuration
- Git ignore rules

Last reported tests: 33 passed.

### M1 — Event and Attempt Models

Status: Implementation completed.

Implemented:
- `Event` model: raw payload, dedupe identity, status, claim and lease fields
- `Attempt` model: per-claim outcome history
- Enums: `EventStatus`, `AttemptOutcome`, `DedupeBasis`
- Unique, CHECK, foreign-key and index constraints
- `init_schema()` integrated with application startup
- Model, relationship, constraint and persistence tests

Last reported tests: 60 passed.

### M2 — Webhook Ingestion

Status: Implementation complete; review pending.

Implemented:
- Provider definitions for GitHub and generic webhooks
- HMAC-SHA256 signature verification over exact raw bytes
- Delivery-ID dedupe identity with body-hash fallback
- Event repository with insert-and-commit and duplicate lookup
- Framework-independent ingestion service
- `POST /webhooks/{provider}` with async capped body reading
- `202`, `400`, `401`, and `413` response mapping
- Sensitive-header redaction and exact-byte persistence
- Unit and integration tests

Last reported tests: 127 passed.

### M3 — Background Worker

Status: Implementation complete; documentation finalized.

Implemented:
- `Worker` and `run_once()` in `app/worker/loop.py`
- Atomic claim plus `RUNNING` attempt creation in one transaction
- Handler dispatch outside any database transaction
- Handler registry keyed by `(provider, event_type)`
- Payload validation before handler lookup
- Success, permanent-failure, and handler-failure finalisation
- Worker start/stop in the FastAPI lifespan, gated on schema readiness
- Thread-liveness worker state in `/healthz`
- Worker-loop and lifespan integration tests

Last reported tests: 174 passed.

### M4 — Automatic Retries

Status: Implementation complete; all checks passing.

Implemented:
- Exponential backoff with full jitter in `app/services/retry.py`
- Retry scheduling in `finalize_handler_failure()`
- Due-event claiming for `RECEIVED` and scheduled `FAILED` events
- Attempt budget enforced through `max_attempts` and `attempt_count`
- Immediate `DEAD` for permanent failures, with no schedule
- `backoff_factor >= 1` configuration validation
- Retry, claim, worker, and configuration tests

Last reported tests: 195 passed.

### M5 — Event Listing and Detail APIs

Status: Implementation complete; all checks passing.

Implemented:
- `GET /events` with status, provider, event type, and delivery ID filters
- Limit/offset pagination with the total match count
- Newest-first ordering with a descending-ID tie-breaker
- `GET /events/{event_id}` with nested attempt history
- `EventSummary`, `EventListResponse`, `AttemptRead`, and `EventDetail` schemas
- Read repository queries and a service mapping layer
- Shared admin Bearer-token authentication (`require_admin_token`)
- Repository, schema, and API integration tests

Last reported tests: 264 passed.

### M6 — Replay API and Stale-Processing Recovery

Status: Implementation complete; documentation finalized.

Implemented:
- `POST /events/{event_id}/replay`, admin-only, returning `202`, `404`, or `409`
- `ReplayResponse` schema with `event_id`, `status`, and the new `cycle`
- Guarded repository replay that increments `cycle`, resets `attempt_count`, and
  preserves payload and attempt history
- `recover_expired_events()` service computing the lease cutoff and per-event retry
  time from settings
- Repository-level stale-lease recovery: `ABANDONED` attempt, `FAILED` reschedule, or
  `DEAD` when the budget is exhausted, without incrementing `attempt_count`
- Recovery wired into `run_once()` before claiming, sharing the iteration clock
- Replay repository, recovery repository, recovery service, replay API, and worker
  integration tests

Last reported tests: 322 passed, 2 warnings.

### M7 — Security, Testing, Demo, Deployment and Documentation

Status: Implementation complete; verification passed.

Implemented:
- Placeholder-secret rejection and secret-safe validation errors in `Settings`
- End-to-end lifecycle tests across ingest, worker, replay and recovery
- Demo-script integration test
- Deterministic demonstration in `scripts/demo.py` and `DEMO.md`
- `Dockerfile`, `.dockerignore`, `docker-compose.yml` and `DOCKER.md`
- Final `README.md` covering setup, API, configuration, tests and limitations
- Updated `CLAUDE.md` and `PROJECT_STATE.md`

Last reported tests: 346 passed, 2 warnings.

## 11. Current Status

- M0 implementation is complete and passed final review.
- The M0 Git commit is postponed.
- M1 implementation is complete.
- M2 implementation is complete; review pending.
- M3 implementation is complete; documentation finalized.
- M4 implementation is complete; all checks passing.
- M5 implementation is complete; all checks passing.
- M6 implementation is complete; documentation finalized.
- M7 implementation is complete; verification passed.
- All milestones M0–M7 are complete.

## 12. How to Run and Test

```bash
git clone <repository-url>
cd hookcatcher
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env          # set HOOKCATCHER_ADMIN_TOKEN and provider secrets
uvicorn app.main:app --reload --workers 1
```

See `README.md` for the complete setup, API reference and configuration table.
With Docker:

```bash
cp .env.example .env          # set the two required secrets
docker compose up --build -d
curl http://localhost:8000/healthz
```

See `DOCKER.md` for volume management, logs, rebuilds and troubleshooting.

Webhook endpoint: `POST /webhooks/github` or `POST /webhooks/generic`.

Event read endpoints (admin Bearer token required):

```bash
curl -H "Authorization: Bearer $HOOKCATCHER_ADMIN_TOKEN" \
  "http://127.0.0.1:8000/events?status=dead&limit=20"
curl -H "Authorization: Bearer $HOOKCATCHER_ADMIN_TOKEN" \
  "http://127.0.0.1:8000/events/1"
```

Replay a terminal `DEAD` event (admin Bearer token required):

```bash
curl -X POST -H "Authorization: Bearer $HOOKCATCHER_ADMIN_TOKEN" \
  "http://127.0.0.1:8000/events/1/replay"
```

Worker settings (optional; defaults shown):

```bash
HOOKCATCHER_WORKER_ENABLED=true
HOOKCATCHER_WORKER_POLL_INTERVAL_SECONDS=1.0
HOOKCATCHER_LEASE_TIMEOUT_SECONDS=60
HOOKCATCHER_MAX_ATTEMPTS=5
HOOKCATCHER_BACKOFF_BASE_SECONDS=2.0
HOOKCATCHER_BACKOFF_FACTOR=2.0
HOOKCATCHER_BACKOFF_CAP_SECONDS=120.0
```

```bash
pytest tests/integration/test_webhooks.py -q
pytest tests/integration/test_worker_loop.py -q
pytest tests/integration/test_health.py -q
pytest tests/integration/test_event_repository.py -q
pytest tests/unit/test_event_schemas.py -q
pytest tests/integration/test_events_api.py -q
pytest tests/integration/test_replay_repository.py -q
pytest tests/integration/test_recovery_repository.py -q
pytest tests/integration/test_recovery_service.py -q
pytest tests/integration/test_end_to_end.py -q
pytest
```

Run the demonstration:

```bash
python scripts/demo.py
```

See `DEMO.md` for the scenarios and the expected summary.

Current full-suite result: 346 passed, 2 warnings.

## 13. Development Rules

- Work one milestone at a time.
- Explain important implementation decisions.
- Write tests for each feature.
- Run tests after changes.
- Inspect Git diffs before approving changes.
- Do not commit without approval.
- Do not introduce unnecessary dependencies.
- Never expose secrets from `.env`.
