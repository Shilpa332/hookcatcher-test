"""Webhook ingest endpoint.

The endpoint stays synchronous and delegates all decisions to
:func:`app.services.ingest.ingest_delivery`. This module only owns HTTP
concerns: the route, the body cap dependency, request metadata, boundary
validation and the mapping from ingest outcomes to status codes.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.api.deps import get_app_settings, read_raw_body
from app.config import Settings
from app.db import get_session
from app.schemas.webhooks import WebhookAccepted
from app.services.ingest import IngestOutcome, ingest_delivery
from app.services.providers import get_provider

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

MAX_DEDUPE_KEY_LENGTH = 255
"""Matches ``Event.dedupe_key`` (``String(255)``); SQLite does not enforce it."""

DELIVERY_ID_PREFIX = "id:"
MAX_DELIVERY_ID_LENGTH = MAX_DEDUPE_KEY_LENGTH - len(DELIVERY_ID_PREFIX)


def _delivery_id_too_long(provider_name: str, headers: Mapping[str, str]) -> bool:
    """Check the delivery ID against the stored key and column limits.

    Unknown providers are left to ingest so they produce the uniform ``401``
    instead of a validation error.
    """
    provider = get_provider(provider_name)
    if provider is None:
        return False

    normalized = {name.lower(): value for name, value in headers.items()}
    delivery_id = normalized.get(provider.delivery_id_header.lower())
    if not delivery_id:
        return False

    return (
        len(delivery_id) > MAX_DELIVERY_ID_LENGTH
        or len(f"{DELIVERY_ID_PREFIX}{delivery_id}") > MAX_DEDUPE_KEY_LENGTH
    )


def _unauthorized() -> JSONResponse:
    """One identical response for unknown providers and bad signatures."""
    return JSONResponse(status_code=401, content={"detail": "unauthorized"})


def _bad_request() -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": "bad request"})


@router.post("/{provider}", status_code=202, response_model=WebhookAccepted)
def receive_webhook(
    provider: str,
    request: Request,
    body: bytes = Depends(read_raw_body),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_app_settings),
) -> WebhookAccepted | JSONResponse:
    """Receive, verify and durably store one webhook delivery."""
    if _delivery_id_too_long(provider, request.headers):
        return _bad_request()

    result = ingest_delivery(
        provider_name=provider,
        body=body,
        headers=request.headers,
        source_ip=request.client.host if request.client else None,
        session=session,
        settings=settings,
    )

    if result.outcome in (IngestOutcome.CREATED, IngestOutcome.DUPLICATE):
        if result.event_id is None or result.status is None:
            logger.error("Ingest returned an incomplete accepted result")
            raise HTTPException(status_code=500, detail="internal error")
        return WebhookAccepted(
            event_id=result.event_id,
            status=result.status,
            duplicate=result.duplicate,
        )

    if result.outcome in (
        IngestOutcome.UNKNOWN_PROVIDER,
        IngestOutcome.INVALID_SIGNATURE,
    ):
        return _unauthorized()

    if result.outcome is IngestOutcome.MISSING_DEDUPE_IDENTITY:
        return _bad_request()

    logger.error("Unexpected ingest outcome: %s", result.outcome)
    raise HTTPException(status_code=500, detail="internal error")
