"""Configuration contract: fail closed, never leak secrets."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import ADMIN_TOKEN_MIN_LENGTH, Settings

VALID_TOKEN = "x" * ADMIN_TOKEN_MIN_LENGTH


def make_settings(**overrides) -> Settings:
    values = {"admin_token": VALID_TOKEN}
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_admin_token_is_required(monkeypatch):
    monkeypatch.delenv("HOOKCATCHER_ADMIN_TOKEN", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_admin_token_must_meet_minimum_length(monkeypatch):
    monkeypatch.delenv("HOOKCATCHER_ADMIN_TOKEN", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, admin_token="short")


def test_admin_token_is_not_exposed_in_repr():
    settings = make_settings()
    assert VALID_TOKEN not in repr(settings)
    assert "**********" in repr(settings)


def test_provider_secrets_are_masked():
    settings = make_settings(provider_secrets={"github": "super-secret"})
    assert settings.provider_secrets["github"].get_secret_value() == "super-secret"
    assert "super-secret" not in repr(settings)


def test_provider_secrets_parse_from_json_env(monkeypatch):
    monkeypatch.setenv("HOOKCATCHER_PROVIDER_SECRETS", '{"github": "from-env"}')
    settings = Settings(_env_file=None, admin_token=VALID_TOKEN)
    assert settings.provider_secrets["github"].get_secret_value() == "from-env"


@pytest.mark.parametrize("marker", ["replace-me", "changeme", "example"])
def test_placeholder_admin_token_is_rejected(marker):
    with pytest.raises(ValidationError, match="HOOKCATCHER_ADMIN_TOKEN"):
        make_settings(admin_token=f"{marker}-{VALID_TOKEN}")


@pytest.mark.parametrize("marker", ["replace-me", "changeme", "example"])
def test_placeholder_provider_secret_is_rejected(marker):
    with pytest.raises(ValidationError, match="placeholder"):
        make_settings(provider_secrets={"github": f"{marker}-secret"})


def test_placeholder_detection_is_case_insensitive():
    with pytest.raises(ValidationError, match="placeholder"):
        make_settings(admin_token="RePlAcE-Me-" + VALID_TOKEN)
    with pytest.raises(ValidationError, match="placeholder"):
        make_settings(provider_secrets={"github": "ChAnGeMe-signing-secret"})


def test_unknown_provider_secret_key_is_rejected():
    with pytest.raises(ValidationError, match="gihub"):
        make_settings(provider_secrets={"gihub": "real-signing-secret"})


def test_valid_admin_token_is_accepted():
    settings = make_settings()
    assert settings.admin_token.get_secret_value() == VALID_TOKEN


def test_valid_github_and_generic_provider_secrets_are_accepted():
    settings = make_settings(
        provider_secrets={
            "github": "test-github-secret",
            "generic": "test-generic-secret",
        }
    )
    assert settings.provider_secrets["github"].get_secret_value() == "test-github-secret"
    assert settings.provider_secrets["generic"].get_secret_value() == "test-generic-secret"


def test_common_test_secret_values_are_not_treated_as_placeholders():
    """Short and ordinary test values must keep working."""
    settings = make_settings(provider_secrets={"github": "test-github-secret"})
    assert settings.provider_secrets["github"].get_secret_value() == "test-github-secret"
    assert make_settings().admin_token.get_secret_value() == "x" * ADMIN_TOKEN_MIN_LENGTH


def test_placeholder_admin_token_error_does_not_expose_the_value():
    secret = "example-do-not-leak-this-admin-token"
    with pytest.raises(ValidationError) as excinfo:
        make_settings(admin_token=secret)
    message = str(excinfo.value)
    assert secret not in message
    assert "do-not-leak" not in message


def test_placeholder_provider_secret_error_does_not_expose_the_value():
    secret = "example-do-not-leak-this-signing-secret"
    with pytest.raises(ValidationError) as excinfo:
        make_settings(provider_secrets={"github": secret})
    message = str(excinfo.value)
    assert secret not in message
    assert "do-not-leak" not in message


@pytest.mark.parametrize(
    "url",
    [
        "sqlite:///./hookcatcher.db",
        "sqlite+pysqlite:///./hookcatcher.db",
        "sqlite:////tmp/hookcatcher.db",
    ],
)
def test_database_url_accepts_supported_sqlite_urls(url):
    assert make_settings(database_url=url).database_url == url


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://user:pass@localhost/hookcatcher",
        "mysql+pymysql://user:pass@localhost/hookcatcher",
        "sqlite+aiosqlite:///./hookcatcher.db",
        "sqlite://localhost/hookcatcher.db",
        "sqlite://user:pass@localhost/hookcatcher.db",
        "sqlite://",
        "sqlite:///:memory:",
        "sqlite:///file:memdb1?mode=memory&cache=shared&uri=true",
        "not a url",
        "",
    ],
)
def test_database_url_rejects_unsupported_urls(url):
    with pytest.raises(ValidationError):
        make_settings(database_url=url)


def test_database_url_error_is_explicit_about_sqlite():
    with pytest.raises(ValidationError, match="SQLite"):
        make_settings(database_url="postgresql://user:pass@localhost/hookcatcher")


def test_database_url_error_is_explicit_about_malformed_urls():
    with pytest.raises(ValidationError, match="valid SQLAlchemy URL"):
        make_settings(database_url="not a url")


def test_dedupe_fallback_defaults_to_body_sha256():
    assert make_settings().dedupe_fallback == "body_sha256"


def test_dedupe_fallback_rejects_unknown_values():
    with pytest.raises(ValidationError):
        make_settings(dedupe_fallback="something-else")


def test_log_level_is_normalised():
    assert make_settings(log_level="debug").log_level == "DEBUG"


def test_non_positive_retry_values_are_rejected():
    with pytest.raises(ValidationError):
        make_settings(max_attempts=0)


@pytest.mark.parametrize("factor", [0, -1, 0.5, 0.99])
def test_backoff_factor_below_one_is_rejected(factor: float):
    with pytest.raises(ValidationError, match="at least 1"):
        make_settings(backoff_factor=factor)


def test_backoff_factor_of_one_is_accepted():
    assert make_settings(backoff_factor=1.0).backoff_factor == 1.0


def test_backoff_factor_above_one_is_accepted():
    assert make_settings(backoff_factor=2.5).backoff_factor == 2.5
