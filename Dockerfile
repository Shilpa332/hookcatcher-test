# HookCatcher container image.
#
# One image, one process, one Uvicorn worker. SQLite lives on a volume that
# docker-compose.yml mounts at /data; this file only makes that directory
# writable by the unprivileged user.

FROM python:3.11-slim

# Unbuffered output so `docker logs` shows application logs as they happen.
# No .pyc files: the application code is baked into the image and never edited
# in place.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install pinned dependencies first. Application edits then reuse this layer
# instead of reinstalling the whole environment.
COPY requirements.txt ./
RUN python -m pip install --requirement requirements.txt

# Run as a dedicated unprivileged user. The UID/GID are fixed so the ownership
# of a named volume seeded from this image is stable across rebuilds.
RUN groupadd --gid 10001 hookcatcher \
    && useradd --uid 10001 --gid hookcatcher \
        --home-dir /app --shell /usr/sbin/nologin hookcatcher

# Only the runtime package is copied; tests, scripts and documentation are not
# needed inside the image.
COPY --chown=hookcatcher:hookcatcher app ./app

# Create /data in the image so Docker can seed an empty named volume with the
# hookcatcher owner. SQLite needs to create the database, WAL and SHM files
# here at startup.
RUN mkdir -p /data && chown hookcatcher:hookcatcher /data

USER hookcatcher

EXPOSE 8000

# Exactly one worker: SQLite has a single writer and the in-process recovery
# assumes it is the only process touching the database.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
