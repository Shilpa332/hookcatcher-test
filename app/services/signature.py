"""HMAC-SHA256 verification over the exact bytes a provider sent.

The body is treated as opaque bytes. It is never decoded, parsed as JSON, or
re-serialised, because doing any of those would change the bytes the signature
covers and turn a valid delivery into a rejected one.

Signature headers use the form ``sha256=<64 hex characters>``. Every failure
mode -- missing header, wrong algorithm, bad length, non-hex digest, wrong
secret, modified body -- returns ``False`` without raising. The HTTP layer maps
all of them to one uniform ``401`` so an attacker learns nothing from the
difference.
"""

from __future__ import annotations

import hashlib
import hmac
import re

from pydantic import SecretStr

SIGNATURE_ALGORITHM = "sha256"

_HEX_DIGEST = re.compile(r"\A[0-9a-fA-F]{64}\Z")


def verify_signature(
    secret: SecretStr | None,
    body: bytes,
    header_value: str | None,
) -> bool:
    """Return ``True`` only for a well-formed, correct HMAC-SHA256 signature.

    ``secret`` is ``None`` when the provider has no configured signing secret;
    that is a configuration failure, not a valid signature, so it returns
    ``False``. ``body`` must be the exact received bytes.
    """
    if secret is None:
        return False

    provided_digest = _parse_signature_header(header_value)
    if provided_digest is None:
        return False

    secret_value = secret.get_secret_value()
    if not secret_value:
        return False

    expected_digest = hmac.new(
        secret_value.encode("utf-8"),
        body,
        hashlib.sha256,
    ).digest()

    return hmac.compare_digest(expected_digest, provided_digest)


def _parse_signature_header(value: str | None) -> bytes | None:
    """Parse ``sha256=<hex>`` into raw digest bytes, or ``None`` if malformed."""
    if not value:
        return None

    algorithm, separator, digest = value.partition("=")
    if not separator or algorithm.lower() != SIGNATURE_ALGORITHM:
        return None

    if _HEX_DIGEST.fullmatch(digest) is None:
        return None

    return bytes.fromhex(digest)
