"""HTTP dependencies: settings, admin authentication and capped body reading."""

from __future__ import annotations

import secrets

from fastapi import Depends, HTTPException, Request

from app.config import Settings

PAYLOAD_TOO_LARGE_DETAIL = "payload too large"
UNAUTHORIZED_DETAIL = "unauthorized"
AUTH_NOT_CONFIGURED_DETAIL = "authentication not configured"

_BEARER_SCHEME = "bearer"


def get_app_settings(request: Request) -> Settings:
    """Return the settings stored on the running app.

    Tests build an app with explicit settings, so the process-wide cached
    settings must not be used here.
    """
    settings = getattr(request.app.state, "settings", None)
    if settings is None:
        raise RuntimeError("application settings are not initialised")
    return settings


def _bearer_token(request: Request) -> str | None:
    """Extract the token from ``Authorization: Bearer <token>``.

    ``None`` covers a missing header, a different scheme, and an empty
    credential; all of them are authentication failures, not distinct cases.
    """
    header = request.headers.get("authorization")
    if header is None:
        return None

    parts = header.split()
    if len(parts) != 2:
        return None

    scheme, token = parts
    if scheme.lower() != _BEARER_SCHEME or not token:
        return None
    return token


def require_admin_token(
    request: Request,
    settings: Settings = Depends(get_app_settings),
) -> None:
    """Require the configured admin token as a bearer credential.

    Shared by every administrative endpoint (event reads now, replay in M6) so
    there is exactly one implementation of the check. The comparison is
    constant-time and byte-based: ``compare_digest`` needs ASCII for ``str``
    operands, and a non-ASCII credential must be rejected rather than raise.

    A missing configured token fails closed with ``503``. Startup already
    refuses to run without one, but this guard means a misconfigured process
    can never turn "no token" into "no authentication required". Neither the
    supplied nor the configured token is ever logged.
    """
    admin_token = getattr(settings, "admin_token", None)
    configured = admin_token.get_secret_value() if admin_token is not None else ""
    if not configured:
        raise HTTPException(
            status_code=503,
            detail=AUTH_NOT_CONFIGURED_DETAIL,
        )

    supplied = _bearer_token(request)
    if supplied is None or not secrets.compare_digest(
        supplied.encode("utf-8"),
        configured.encode("utf-8"),
    ):
        raise HTTPException(
            status_code=401,
            detail=UNAUTHORIZED_DETAIL,
            headers={"WWW-Authenticate": "Bearer"},
        )


async def read_raw_body(
    request: Request,
    settings: Settings = Depends(get_app_settings),
) -> bytes:
    """Buffer the exact request bytes, refusing bodies over the configured cap.

    ``Content-Length`` is checked first so an honest oversized request is
    rejected without reading it. The streamed byte count is authoritative:
    chunked requests have no length, and a dishonest header must not bypass the
    limit. The bytes are never decoded, parsed or re-serialised here.
    """
    declared_length = request.headers.get("content-length")
    if declared_length is not None:
        try:
            declared_bytes = int(declared_length)
        except ValueError:
            declared_bytes = None
        if declared_bytes is not None and declared_bytes > settings.max_body_bytes:
            raise HTTPException(
                status_code=413,
                detail=PAYLOAD_TOO_LARGE_DETAIL,
            )

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > settings.max_body_bytes:
            raise HTTPException(
                status_code=413,
                detail=PAYLOAD_TOO_LARGE_DETAIL,
            )

    return bytes(body)
