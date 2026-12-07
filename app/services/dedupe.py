"""Deduplication identity for a webhook delivery.

The identity is the pair stored in ``events.dedupe_key`` and
``events.dedupe_basis``. It is computed from metadata and the exact raw body;
the body is never parsed or modified.

A provider delivery ID is the strongest identity. When it is absent, the body
hash is a best-effort fallback: it proves content equality, not event identity,
so two distinct events with identical bytes collapse into one. When the
fallback is disabled, no valid identity exists and ingest must reject the
delivery.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Literal

from app.models.enums import DedupeBasis

DedupeFallback = Literal["body_sha256", "none"]


@dataclass(frozen=True, slots=True)
class DedupeIdentity:
    """The namespaced deduplication key and why it was chosen."""

    key: str
    basis: DedupeBasis


def build_dedupe_identity(
    delivery_id: str | None,
    body: bytes,
    fallback: DedupeFallback,
) -> DedupeIdentity | None:
    """Return the identity for a delivery, or ``None`` when none is available.

    A non-empty delivery ID always wins, regardless of the fallback setting.
    ``None`` or an empty ID means the provider did not supply one; the body
    hash is then used only when ``fallback == "body_sha256"``. ``None`` is the
    signal that the HTTP layer must reject the delivery rather than invent an
    identity.
    """
    if delivery_id:
        return DedupeIdentity(
            key=f"id:{delivery_id}",
            basis=DedupeBasis.DELIVERY_ID,
        )

    if fallback == "body_sha256":
        digest = hashlib.sha256(body).hexdigest()
        return DedupeIdentity(
            key=f"body:{digest}",
            basis=DedupeBasis.BODY_SHA256,
        )

    return None
