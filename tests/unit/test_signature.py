"""HMAC-SHA256 signature verification over exact raw bytes."""

from __future__ import annotations

import hashlib
import hmac

import pytest
from pydantic import SecretStr

from app.services.signature import verify_signature

SECRET_VALUE = "test-github-secret"
SECRET = SecretStr(SECRET_VALUE)
BODY = b'{"action":"opened","number":1}'


def sign(body: bytes = BODY, secret: str = SECRET_VALUE) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def test_valid_signature_is_accepted():
    assert verify_signature(SECRET, BODY, sign()) is True


def test_modified_body_is_rejected():
    header = sign()

    assert verify_signature(SECRET, BODY + b" ", header) is False


def test_different_secret_is_rejected():
    assert verify_signature(SECRET, BODY, sign(secret="another-secret")) is False


def test_missing_signature_header_is_rejected():
    assert verify_signature(SECRET, BODY, None) is False


def test_empty_signature_header_is_rejected():
    assert verify_signature(SECRET, BODY, "") is False


@pytest.mark.parametrize(
    "header",
    [
        "deadbeef",  # no algorithm prefix
        "sha256=",  # empty digest
        "sha256=abc",  # too short
        "sha256=" + "a" * 63,  # one nibble short
        "sha256=" + "a" * 65,  # one nibble long
        "sha256=" + "z" * 64,  # not hexadecimal
        "sha1=" + "a" * 64,  # wrong algorithm
        "sha256 = " + "a" * 64,  # whitespace in algorithm
        "sha256= " + "a" * 64,  # whitespace in digest
        "sha256=" + "a" * 64 + "=",  # trailing separator
        "sha256=" + "a" * 64 + ",sha256=" + "a" * 64,  # multiple signatures
    ],
)
def test_malformed_signature_headers_are_rejected(header: str):
    assert verify_signature(SECRET, BODY, header) is False


def test_uppercase_hex_digest_is_accepted():
    header = sign().upper().replace("SHA256=", "sha256=")

    assert verify_signature(SECRET, BODY, header) is True


def test_uppercase_algorithm_is_accepted():
    header = "SHA256=" + sign().removeprefix("sha256=")

    assert verify_signature(SECRET, BODY, header) is True


def test_missing_secret_is_rejected():
    assert verify_signature(None, BODY, sign()) is False


def test_empty_secret_is_rejected():
    assert verify_signature(SecretStr(""), BODY, sign(secret="")) is False


def test_json_equivalent_but_different_bytes_is_rejected():
    original = b'{"b":1,"a":2}'
    reordered = b'{"a":2,"b":1}'

    assert verify_signature(SECRET, reordered, sign(original)) is False


def test_binary_body_is_verified_without_modification():
    body = b"\x00\xff\xfe binary \x80"

    assert verify_signature(SECRET, body, sign(body)) is True
    assert verify_signature(SECRET, body[:-1], sign(body)) is False


def test_empty_body_with_valid_signature_is_accepted():
    assert verify_signature(SECRET, b"", sign(b"")) is True
