"""Framework-independent webhook ingestion.

The HTTP layer supplies the provider name, the exact raw body, headers, source
IP and a session. This module decides whether the delivery is authentic and
unambiguous, then persists it through the repository. It imports no web
framework and knows nothing about HTTP status codes; the route maps
:class:`IngestOutcome` to a response.

Security properties enforced here:

* unknown providers, missing secrets and bad signatures are rejected before
  any database write;
* the payload is stored as the exact received bytes and is never decoded,
  parsed or re-serialised;
* credential-bearing headers are redacted before storage;
* the body and secrets are never logged.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import DedupeBasis, Event, EventStatus
from app.repositories.events import create_event, get_event_by_dedupe_key
from app.services.dedupe import build_dedupe_identity
from app.services.providers import PROVIDERS, get_provider, get_provider_secret
from app.services.signature import verify_signature

logger = logging.getLogger(__name__)

REDACTED_HEADER_VALUE = "[REDACTED]"

_SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "cookie",
        "set-cookie",
        "proxy-authorization",
        "x-admin-token",
        "x-hub-signature",  # legacy GitHub SHA-1 header
    }
) | frozenset(provider.signature_header.lower() for provider in PROVIDERS.values())


class IngestOutcome(StrEnum):
    """What ingest decided. The HTTP layer maps these to responses."""

    CREATED = "created"
    DUPLICATE = "duplicate"
    UNKNOWN_PROVIDER = "unknown_provider"
    INVALID_SIGNATURE = "invalid_signature"
    MISSING_DEDUPE_IDENTITY = "missing_dedupe_identity"


@dataclass(frozen=True, slots=True)
class IngestResult:
    """Structured outcome for the HTTP layer.

    ``event_id`` is set for ``CREATED`` and ``DUPLICATE`` only. ``duplicate``
    is true only when the unique constraint reported an already-stored
    delivery. ``status`` is the persisted event's status.
    """

    outcome: IngestOutcome
    event_id: int | None = None
    duplicate: bool = False
    status: EventStatus | None = None


def sanitize_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Return lowercase header names with credential-bearing values redacted.

    Header names are case-insensitive, so lowercase keys make the stored audit
    record predictable. Sensitive values are replaced rather than removed, so
    the record still shows that the header was present without retaining the
    secret.
    """
    return {
        name.lower(): (
            REDACTED_HEADER_VALUE if name.lower() in _SENSITIVE_HEADERS else value
        )
        for name, value in headers.items()
    }


def ingest_delivery(
    *,
    provider_name: str,
    body: bytes,
    headers: Mapping[str, str],
    source_ip: str | None,
    session: Session,
    settings: Settings,
) -> IngestResult:
    """Verify and persist one webhook delivery.

    Failures return before any write, so a rejected delivery leaves no event
    row. A duplicate is discovered by the database's unique constraint; the
    existing event is returned instead of creating a second row.
    """
    provider = get_provider(provider_name)
    if provider is None:
        logger.warning("Rejected webhook for unknown provider %r", provider_name)
        return IngestResult(IngestOutcome.UNKNOWN_PROVIDER)

    secret = get_provider_secret(settings, provider)
    if secret is None:
        logger.warning(
            "Rejected webhook for provider %s: no signing secret configured",
            provider.name,
        )
        return IngestResult(IngestOutcome.INVALID_SIGNATURE)

    normalized_headers = {name.lower(): value for name, value in headers.items()}
    signature_value = normalized_headers.get(provider.signature_header.lower())
    if not verify_signature(secret, body, signature_value):
        logger.warning(
            "Rejected webhook for provider %s: signature verification failed",
            provider.name,
        )
        return IngestResult(IngestOutcome.INVALID_SIGNATURE)

    delivery_id = normalized_headers.get(provider.delivery_id_header.lower()) or None
    event_type = normalized_headers.get(provider.event_type_header.lower()) or None

    identity = build_dedupe_identity(delivery_id, body, settings.dedupe_fallback)
    if identity is None:
        logger.warning(
            "Rejected webhook for provider %s: no delivery ID and dedupe "
            "fallback is disabled",
            provider.name,
        )
        return IngestResult(IngestOutcome.MISSING_DEDUPE_IDENTITY)

    if identity.basis is DedupeBasis.BODY_SHA256:
        logger.warning(
            "Using body-hash dedupe fallback for provider %s; delivery "
            "identity may be ambiguous",
            provider.name,
        )

    event = Event(
        provider=provider.name,
        dedupe_key=identity.key,
        dedupe_basis=identity.basis,
        delivery_id=delivery_id,
        event_type=event_type,
        payload=body,
        payload_sha256=hashlib.sha256(body).hexdigest(),
        headers=sanitize_headers(headers),
        content_type=normalized_headers.get("content-type"),
        source_ip=source_ip,
        signature_valid=True,
    )

    try:
        created = create_event(session, event)
    except IntegrityError:
        # The repository already rolled back, so this lookup starts a fresh
        # transaction. Only an existing row makes this a duplicate; any other
        # integrity failure is re-raised unchanged.
        existing = get_event_by_dedupe_key(session, provider.name, identity.key)
        if existing is None:
            raise
        logger.info(
            "Duplicate webhook for provider %s: event_id=%s",
            provider.name,
            existing.id,
        )
        return IngestResult(
            outcome=IngestOutcome.DUPLICATE,
            event_id=existing.id,
            duplicate=True,
            status=existing.status,
        )

    logger.info(
        "Stored webhook for provider %s: event_id=%s",
        provider.name,
        created.id,
    )
    return IngestResult(
        outcome=IngestOutcome.CREATED,
        event_id=created.id,
        status=created.status,
    )
