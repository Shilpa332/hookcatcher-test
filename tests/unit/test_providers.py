"""Provider metadata: header names, lookup and secret resolution."""

from __future__ import annotations

from pydantic import SecretStr

from app.config import Settings
from app.services.providers import (
    GENERIC,
    GITHUB,
    PROVIDERS,
    get_provider,
    get_provider_secret,
)

VALID_TOKEN = "x" * 16


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "admin_token": VALID_TOKEN,
        "provider_secrets": {"github": "test-github-secret"},
    }
    values.update(overrides)
    return Settings(**values)


def test_github_provider_uses_expected_headers():
    assert GITHUB.signature_header == "X-Hub-Signature-256"
    assert GITHUB.delivery_id_header == "X-GitHub-Delivery"
    assert GITHUB.event_type_header == "X-GitHub-Event"
    assert GITHUB.secret_key == "github"


def test_generic_provider_uses_expected_headers():
    assert GENERIC.signature_header == "X-Signature-256"
    assert GENERIC.delivery_id_header == "X-Delivery-ID"
    assert GENERIC.event_type_header == "X-Event-Type"
    assert GENERIC.secret_key == "generic"


def test_providers_are_registered_by_name():
    assert PROVIDERS == {"github": GITHUB, "generic": GENERIC}


def test_get_provider_is_case_insensitive():
    assert get_provider("GitHub") is GITHUB
    assert get_provider("  generic  ") is GENERIC


def test_get_provider_returns_none_for_unknown_name():
    assert get_provider("stripe") is None
    assert get_provider("") is None


def test_get_provider_secret_returns_configured_secret():
    secret = get_provider_secret(make_settings(), GITHUB)

    assert secret is not None
    assert secret.get_secret_value() == "test-github-secret"


def test_get_provider_secret_returns_none_when_not_configured():
    settings = make_settings(provider_secrets={})

    assert get_provider_secret(settings, GITHUB) is None


def test_get_provider_secret_never_exposes_value_in_repr():
    secret = get_provider_secret(make_settings(), GITHUB)

    assert secret is not None
    assert isinstance(secret, SecretStr)
    assert "test-github-secret" not in repr(secret)
