# Running HookCatcher with Docker

This guide runs HookCatcher as a single container built from the project's
`Dockerfile`, configured by `docker-compose.yml`, with the SQLite database on a
persistent Docker volume. It is intentionally one container and one application
worker: HookCatcher is designed as a single-process service (see
[Why one worker](#why-one-uvicorn-worker)).

## Prerequisites

- Docker Engine 24 or newer, or Docker Desktop.
- Docker Compose v2 (`docker compose`, not the old `docker-compose`).
- A copy of this repository.

Check what you have:

```bash
docker --version
docker compose version
docker info
```

`docker info` must succeed; it confirms the Docker daemon is running.

## 1. Create the environment file

The container is configured only through environment variables read by
`app/config.py`. Compose loads them from `.env` in the project root:

```bash
cp .env.example .env
```

Edit `.env` before starting anything.

### Values you must change

| Variable | What to do |
|---|---|
| `HOOKCATCHER_ADMIN_TOKEN` | Replace with a real random token (at least 16 characters). |
| `HOOKCATCHER_PROVIDER_SECRETS` | Replace with the real signing secret; keep the JSON shape. |

Generate a strong admin token with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

The application **fails closed**: it refuses to start if the admin token is
missing, shorter than 16 characters, or still contains an example marker such as
`replace-me`, `changeme` or `example`. The same placeholder check applies to
provider secrets, so the image will not start with the values from
`.env.example`.

The other variables have safe defaults and only need changing if you want
different behaviour:

- `HOOKCATCHER_LOG_LEVEL` (default `INFO`)
- `HOOKCATCHER_WORKER_ENABLED` (default `true`)
- `HOOKCATCHER_MAX_ATTEMPTS`, backoff settings, body size cap, and so on.

`HOOKCATCHER_DATABASE_URL` in `.env` is ignored when running through Compose:
`docker-compose.yml` overrides it to point at the mounted volume. Leave it as
is.

### Keep secrets out of the image

`.dockerignore` excludes `.env` and every `.env.*` file, so secrets are passed
to the running container at start time and never baked into the image. Do not
commit `.env` to Git; it is already in `.gitignore`.

## 2. Build and start

From the project root:

```bash
docker compose up --build -d
```

- `--build` rebuilds the image from the `Dockerfile` (first run, or after
  changing `requirements.txt` or application code).
- `-d` runs in the background.

To build and start as separate steps:

```bash
docker compose build
docker compose up -d
```

The application listens on <http://localhost:8000>. Webhooks arrive at
`POST /webhooks/github`; admin routes use the bearer token from `.env`.

Validate the Compose file without starting anything:

```bash
docker compose config
```

## 3. Check health and logs

Show container state, including the health check result:

```bash
docker compose ps
```

The `STATUS` column shows `Up ... (healthy)` once startup finishes. The health
check calls `/healthz` from inside the container every 30 seconds using Python's
standard library, because the slim image does not contain `curl`.

Check the endpoint directly:

```bash
curl http://localhost:8000/healthz
```

A healthy response looks like:

```json
{"status": "ok", "db": "ok", "worker": "running"}
```

Follow application logs:

```bash
docker compose logs -f hookcatcher
```

Show only the last 100 lines:

```bash
docker compose logs --tail 100 hookcatcher
```

Inspect the database location inside the running container:

```bash
docker compose exec hookcatcher ls -l /data
```

You should see `hookcatcher.db` (and, while the database is in use,
`hookcatcher.db-wal` and `hookcatcher.db-shm`).

## 4. Stop and restart

Stop the container but keep it (and its volume):

```bash
docker compose stop
```

Start it again:

```bash
docker compose start
```

Restart in place (keeps the container and database):

```bash
docker compose restart
```

For a full stop that removes the container and network:

```bash
docker compose down
```

## 5. How persistent SQLite storage works

`docker-compose.yml` defines a named volume:

```yaml
volumes:
  - hookcatcher-data:/data
```

and overrides the database URL to:

```text
sqlite:////data/hookcatcher.db
```

The four slashes mean "SQLite URL" plus the absolute path `/data/hookcatcher.db`.
Everything SQLite writes lives on the named volume:

- the database file `hookcatcher.db`;
- the WAL file `hookcatcher.db-wal`;
- the shared-memory file `hookcatcher.db-shm`.

Because the data is on a volume rather than inside the container's writable
layer, it survives `docker compose down`, `docker compose up`, image rebuilds and
container recreation. The Dockerfile creates `/data` owned by the unprivileged
`hookcatcher` user, so an empty volume is initialized with the correct
ownership.

The volume is not deleted unless you explicitly ask for it.

### Remove the container but keep the database

This is the safe default:

```bash
docker compose down
```

The container and network are gone; the `hookcatcher-data` volume and its
database remain. Starting the service again reuses them.

Do **not** run this unless you intend to erase every stored webhook:

```bash
docker compose down -v
```

`-v` deletes named volumes, including `hookcatcher-data`. There is no
migration or backup system: once the volume is removed, the database is gone.

List volumes if you want to confirm the data is still there:

```bash
docker volume ls | grep hookcatcher
```

## 6. Rebuild after a code change

The image contains a copy of `app/`, so changes to application code need a
rebuild:

```bash
docker compose up --build -d
```

If only `requirements.txt` changed, the same command is enough. The database
volume is preserved across rebuilds.

## Why one Uvicorn worker

The container always starts exactly one worker:

```text
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

This is deliberate, not a default left unexamined:

- **SQLite has a single writer.** Multiple processes would contend for it and
  turn normal writes into lock timeouts.
- **Stale-lease recovery assumes one process.** Each worker iteration recovers
  expired `PROCESSING` leases before claiming work. Recovery is guarded against
  in-process races, but there is no heartbeat or leader election between
  processes.
- **The worker thread is single.** HookCatcher is built around one background
  worker thread that claims one event at a time.

For the same reason, do not add Compose `deploy.replicas` or run
`docker compose up --scale hookcatcher=2`. Scaling out would require Postgres,
worker heartbeats and leader-elected recovery, which this project deliberately
does not implement.

## Troubleshooting

**Container exits immediately.** Check the logs:

```bash
docker compose logs hookcatcher
```

The most common cause is a missing or placeholder `HOOKCATCHER_ADMIN_TOKEN` or
provider secret. The settings validator names the offending field without
printing the secret.

**Health check stays `starting` or becomes `unhealthy`.** Call the endpoint from
the host (`curl http://localhost:8000/healthz`) and read the logs. A `503`
response means the database is unreachable; confirm the volume is mounted at
`/data` and that the process can write there.

**Port 8000 is already in use.** Change the host side of the port mapping in
`docker-compose.yml`, for example `"8080:8000"`, then recreate the container:

```bash
docker compose up -d
```

The application inside the container still listens on 8000.
