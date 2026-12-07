"""Typed application configuration loaded from the environment.

Every value comes from an environment variable prefixed with ``HOOKCATCHER_``
(optionally via a local ``.env`` file). The admin token is mandatory: if it is
missing the application refuses to start, so replay can never be left
unauthenticated by accident.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

ADMIN_TOKEN_MIN_LENGTH = 16
"""Shortest accepted admin token. Anything weaker is a configuration error."""

_PLACEHOLDER_MARKERS = ("replace-me", "changeme", "example")
"""Substrings that mark a value as an example rather than a real secret.

Matched case-insensitively against the secret value. The markers are narrow on
purpose: they catch the values shipped in ``.env.example`` without rejecting
short or unusual secrets that contain none of them.
"""

_SUPPORTED_PROVIDER_SECRET_KEYS = frozenset({"github", "generic"})
"""Provider names accepted as keys in ``HOOKCATCHER_PROVIDER_SECRETS``.

This mirrors the provider table in ``app.services.providers``. It is repeated
rather than imported because configuration must not depend on the service
layer; the set changes only when a new provider is added.
"""

_VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
_ALLOWED_SQLITE_DRIVERS = frozenset({"pysqlite"})
"""SQLAlchemy's built-in synchronous SQLite driver (the default for ``sqlite:``)."""


def _has_placeholder(value: str) -> bool:
    """Return ``True`` when ``value`` still looks like an example secret."""
    lowered = value.lower()
    return any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


class Settings(BaseSettings):
    """Application settings.

    The database URL must use SQLite's built-in pysqlite driver and point at a
    file: this project deliberately supports one file-backed SQLite database for
    the hackathon, and failing early is clearer than discovering the mismatch
    when WAL initialisation runs.
    """

    model_config = SettingsConfigDict(
        env_prefix="HOOKCATCHER_",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        # Pydantic otherwise embeds the rejected input in the error text. For
        # this model that input can be a secret, so errors must never include
        # values; the messages name the field instead.
        hide_input_in_errors=True,
    )

    app_name: str = "HookCatcher"
    log_level: str = "INFO"

    database_url: str = "sqlite:///./hookcatcher.db"

    admin_token: SecretStr
    provider_secrets: dict[str, SecretStr] = Field(default_factory=dict)

    max_body_bytes: int = 1_048_576
    dedupe_fallback: Literal["body_sha256", "none"] = "body_sha256"

    worker_enabled: bool = True
    worker_poll_interval_seconds: float = 1.0
    lease_timeout_seconds: int = 60

    max_attempts: int = 5
    backoff_base_seconds: float = 2.0
    backoff_factor: float = 2.0
    backoff_cap_seconds: float = 120.0

    @field_validator("admin_token")
    @classmethod
    def _validate_admin_token(cls, value: SecretStr) -> SecretStr:
        secret = value.get_secret_value()
        if len(secret) < ADMIN_TOKEN_MIN_LENGTH:
            raise ValueError(
                "HOOKCATCHER_ADMIN_TOKEN must be at least "
                f"{ADMIN_TOKEN_MIN_LENGTH} characters"
            )
        if _has_placeholder(secret):
            raise ValueError(
                "HOOKCATCHER_ADMIN_TOKEN still contains a placeholder value; "
                "replace it with a real random token"
            )
        return value

    @field_validator("provider_secrets")
    @classmethod
    def _validate_provider_secrets(
        cls, value: dict[str, SecretStr]
    ) -> dict[str, SecretStr]:
        """Reject unknown provider keys and example signing secrets.

        Provider secrets are looked up by exact key at ingest, so an unknown
        key would silently mean "no secret configured" and turn every delivery
        into an authentication failure. Failing at startup makes the typo
        visible. Error messages name the field and provider key but never
        include a secret value.
        """
        for key, secret in value.items():
            if key not in _SUPPORTED_PROVIDER_SECRET_KEYS:
                raise ValueError(
                    "HOOKCATCHER_PROVIDER_SECRETS contains unsupported provider "
                    f"{key!r}; supported providers are "
                    f"{sorted(_SUPPORTED_PROVIDER_SECRET_KEYS)}"
                )
            if _has_placeholder(secret.get_secret_value()):
                raise ValueError(
                    "HOOKCATCHER_PROVIDER_SECRETS contains a placeholder value "
                    f"for provider {key!r}; replace it with the real signing secret"
                )
        return value

    @field_validator("database_url")
    @classmethod
    def _validate_database_url(cls, value: str) -> str:
        """Accept only file-backed SQLite URLs using the pysqlite driver.

        ``make_url`` performs real SQLAlchemy URL parsing, so malformed strings
        fail here rather than much later when the first connection is opened.
        """
        try:
            url = make_url(value)
        except ArgumentError as exc:
            raise ValueError(
                "database_url is not a valid SQLAlchemy URL; "
                "expected something like sqlite:///./hookcatcher.db"
            ) from exc

        if url.get_backend_name() != "sqlite":
            raise ValueError(
                "database_url must use SQLite; "
                "HookCatcher does not support other database backends"
            )

        if url.get_driver_name() not in _ALLOWED_SQLITE_DRIVERS:
            raise ValueError(
                "database_url uses an unsupported SQLite driver; use the "
                "built-in pysqlite driver (sqlite:///... or sqlite+pysqlite:///...)"
            )

        if url.host or url.username or url.password:
            raise ValueError(
                "database_url must not include a host or credentials for SQLite"
            )

        database = url.database or ""
        if (
            not database
            or database == ":memory:"
            or database.startswith("file::memory:")
            or url.query.get("mode") == "memory"
        ):
            raise ValueError(
                "database_url must point to a file-backed SQLite database; "
                "in-memory databases are not supported because WAL requires a file"
            )

        return value

    @field_validator("log_level")
    @classmethod
    def _normalise_log_level(cls, value: str) -> str:
        level = value.upper()
        if level not in _VALID_LOG_LEVELS:
            raise ValueError(f"log_level must be one of {sorted(_VALID_LOG_LEVELS)}")
        return level

    @field_validator("max_body_bytes", "lease_timeout_seconds", "max_attempts")
    @classmethod
    def _positive_int(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("must be greater than zero")
        return value

    @field_validator(
        "worker_poll_interval_seconds",
        "backoff_base_seconds",
        "backoff_cap_seconds",
    )
    @classmethod
    def _positive_float(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("must be greater than zero")
        return value

    @field_validator("backoff_factor")
    @classmethod
    def _validate_backoff_factor(cls, value: float) -> float:
        """Require growth or a constant delay, never decay.

        A factor below 1 shrinks the delay on every attempt, which is the
        opposite of backoff: a failing dependency would be retried more often
        as attempts pile up. A factor of 1 is a valid constant delay.
        """
        # ``not value >= 1.0`` also rejects NaN, which comparisons let through.
        if not value >= 1.0:
            raise ValueError("must be at least 1")
        return value


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings, built once from the environment."""
    return Settings()
