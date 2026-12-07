"""Deduplication identity: delivery ID first, exact-body hash fallback."""

from __future__ import annotations

import hashlib

from app.models.enums import DedupeBasis
from app.services.dedupe import build_dedupe_identity

BODY = b'{"ref":"refs/heads/main"}'


def test_delivery_id_takes_priority_over_body_hash():
    identity = build_dedupe_identity("delivery-1", b"different bytes", "body_sha256")

    assert identity is not None
    assert identity.key == "id:delivery-1"
    assert identity.basis is DedupeBasis.DELIVERY_ID


def test_body_sha256_fallback_uses_exact_bytes():
    identity = build_dedupe_identity(None, BODY, "body_sha256")

    assert identity is not None
    assert identity.key == "body:" + hashlib.sha256(BODY).hexdigest()
    assert identity.basis is DedupeBasis.BODY_SHA256


def test_strict_fallback_rejects_missing_delivery_id():
    assert build_dedupe_identity(None, BODY, "none") is None


def test_strict_fallback_accepts_delivery_id():
    identity = build_dedupe_identity("delivery-1", BODY, "none")

    assert identity is not None
    assert identity.key == "id:delivery-1"
    assert identity.basis is DedupeBasis.DELIVERY_ID


def test_empty_delivery_id_uses_body_hash_fallback():
    identity = build_dedupe_identity("", BODY, "body_sha256")

    assert identity is not None
    assert identity.basis is DedupeBasis.BODY_SHA256


def test_same_bytes_produce_same_body_hash_identity():
    first = build_dedupe_identity(None, BODY, "body_sha256")
    second = build_dedupe_identity(None, bytes(BODY), "body_sha256")

    assert first == second


def test_different_bytes_produce_different_body_hash_identity():
    first = build_dedupe_identity(None, b'{"a":1,"b":2}', "body_sha256")
    second = build_dedupe_identity(None, b'{"b":2,"a":1}', "body_sha256")

    assert first is not None
    assert second is not None
    assert first.key != second.key


def test_delivery_id_is_preserved_without_parsing():
    identity = build_dedupe_identity("Delivery/1", BODY, "body_sha256")

    assert identity is not None
    assert identity.key == "id:Delivery/1"
    assert identity.basis is DedupeBasis.DELIVERY_ID
