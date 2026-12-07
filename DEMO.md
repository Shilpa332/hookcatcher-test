# HookCatcher demonstration

`scripts/demo.py` is a runnable tour of the complete HookCatcher lifecycle. It
uses the real application — the FastAPI routes, HMAC-SHA256 signature
verification, the admin API, the replay endpoint, the worker's `run_once()`
function and the repositories — against a temporary SQLite database. Nothing
about HookCatcher is re-implemented for the demo; only the clock and the
randomness source are replaced so the run is deterministic.

## What it proves

In one process, without a network or a running server, it shows that:

1. a correctly signed webhook is accepted, stored verbatim and processed;
2. a transient handler failure is recorded and retried to success;
3. a permanent failure becomes terminal `DEAD`, can be replayed over the real
   HTTP API, and the new cycle completes;
4. an event abandoned mid-processing is recovered, its lost attempt is marked
   `ABANDONED`, and it is retried to success.

If any expectation in the transcript is wrong, an assertion fails and the
script exits with a non-zero status.

## Prerequisites

- Python 3.11
- The project dependencies installed:
  `python -m pip install -r requirements.txt`
- No environment variables are required. The script supplies its own demo
  settings (admin token and GitHub signing secret), and they exist only in
  memory.

## Run it

From the repository root:

```bash
python scripts/demo.py
```

The script creates a temporary directory, builds a file-backed SQLite database
inside it, starts the FastAPI lifespan with the background worker **disabled**,
runs the four scenarios, prints a summary table, and deletes the temporary
directory on exit.

## The scenarios

### Scenario 1 — Successful webhook

A JSON body is signed with the demo GitHub secret and sent to
`POST /webhooks/github` through `TestClient`. The route verifies the signature
with the real HMAC code, stores the exact bytes and returns `202`. One call to
`run_once()` then claims the event, invokes a demonstration handler, and marks
the attempt `SUCCESS` and the event `DONE`.

**Final state:** `DONE`, one `SUCCESS` attempt.

### Scenario 2 — Transient failure and retry

The demonstration handler fails once and succeeds on its next call. The first
worker iteration records a `FAILED` attempt and schedules `next_attempt_at`
using exponential backoff. With zero jitter the delay is exactly `0.0`
seconds, so the retry is immediately due. The demo reads that due time from the
API, advances the fake clock to it, and runs the worker again.

**Final state:** `DONE`, with attempt history `FAILED → SUCCESS`.

### Scenario 3 — Permanent failure and replay

The demonstration handler raises the application's real
`PermanentProcessingError`. That is deterministic — retrying cannot help — so
the event becomes terminal `DEAD` with no retry time.

The demo then calls the real `POST /events/{id}/replay` endpoint with the
admin bearer token. The route returns `202`, increments the cycle from 1 to 2,
resets `attempt_count` to zero and makes the event immediately claimable. A
corrected registry is used for the replay, modelling a fixed deployment, and
the new cycle ends `DONE`.

**Final state:** `DONE` in cycle 2, with the original cycle-1 `FAILED` attempt
still visible next to the new `SUCCESS` attempt.

### Scenario 4 — Stale lease recovery

The demo seeds an event directly, imitating a worker that crashed while a
handler was running: status `PROCESSING`, `claimed_at` two lease timeouts in
the past, and a `RUNNING` attempt.

The real worker recovers the lease before claiming anything new. The old
attempt becomes `ABANDONED` with `error_type=LeaseExpired`, and the event is
rescheduled. Because the jitter is zero, the recovered retry is due at the same
instant, so the same worker iteration re-claims the event; the demonstration
handler fails once, leaving the event visibly `FAILED` with its retry time.
Advancing the clock and running the worker again completes the event.

**Final state:** `DONE`, with attempt history
`ABANDONED → FAILED → SUCCESS`.

## Expected summary

```
Demo status summary
------------------------------------------------------------------------
Scenario                                 Result  Final state
------------------------------------------------------------------------
1  Successful webhook                    PASS    DONE (attempt SUCCESS)
2  Transient failure and retry           PASS    DONE after retry
3  Permanent failure and replay          PASS    DEAD -> replayed -> DONE
4  Stale lease recovery                  PASS    FAILED (ABANDONED lease) -> DONE
------------------------------------------------------------------------
```

## Why fake time and deterministic jitter?

Production retries wait seconds or minutes: a two-second base delay grows by a
factor of two, and full jitter spreads retries randomly. A demonstration that
used real time would either sleep — slow and flaky — or never reach the retry.

The script instead injects:

- **a fixed clock** (`DemoClock`), which only moves when the demo calls
  `advance_to()`. The worker and recovery code already accept a `clock`
  argument, so no production code changes.
- **zero jitter** (`zero_jitter` always returns `0.0`), so each retry delay is
  exactly zero. `next_attempt_at` becomes an exact, checkable value instead of
  a random one.

Because zero jitter makes a recovered event immediately due, Scenario 4
recovers and retries in the same worker iteration. The demonstration handler
fails once there so the `FAILED` state and its retry schedule remain visible.

The application's behaviour is unchanged: in production the worker uses
`utcnow` and `random.uniform`.

## How this differs from a real GitHub delivery

A real delivery travels over the network and has a few properties this demo
does not reproduce:

| Real GitHub webhook | This demonstration |
|---|---|
| GitHub signs the body with the repository secret | The script signs the body with a demo secret |
| A GitHub App secret is configured in the environment | The secret lives only in memory |
| The request arrives over HTTPS | `TestClient` calls the ASGI app in-process |
| A separate worker process/thread polls the database | The script calls `run_once()` explicitly |
| Retry waits are real seconds to minutes | The clock is advanced by hand |
| Retries are spread by random jitter | Jitter is pinned to zero |
| The database is the long-lived development file | The database is temporary and deleted |

What is the same is the code path that matters: signature verification, raw
body storage, deduplication, claiming, handler dispatch, attempt history,
retry scheduling, the admin read API and replay.

## Notes for learners

- `TestClient` runs the ASGI application in-process and triggers the FastAPI
  lifespan, so the database schema exists before the first request. Using it as
  a context manager is what makes startup and shutdown run.
- The worker is deliberately disabled in the demo settings. Calling
  `run_once()` directly makes each processing step visible and removes
  timing races; in production the same function is called by one background
  thread.
- The demo handlers live in `scripts/demo.py`. They are registered on a
  `HandlerRegistry` passed to the worker, so production handlers in
  `app/services/handlers.py` are untouched.
- Every displayed state comes from the real `GET /events/{id}` response, not
  from assumptions about what the database should contain.
