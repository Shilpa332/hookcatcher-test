"""Handler registry: lookup rules, duplicate protection and default ping handlers."""

from __future__ import annotations

import pytest

from app.services.handlers import (
    HandlerContext,
    HandlerRegistry,
    build_default_registry,
)


def context(provider: str = "github", event_type: str = "ping") -> HandlerContext:
    return HandlerContext(
        event_id=1,
        provider=provider,
        event_type=event_type,
        payload={"action": "ping"},
    )


def test_default_registry_registers_ping_for_github_and_generic():
    registry = build_default_registry()

    assert registry.resolve("github", "ping") is not None
    assert registry.resolve("generic", "ping") is not None


def test_registry_matches_provider_case_insensitively():
    registry = build_default_registry()

    assert registry.resolve("GitHub", "ping") is not None


def test_registry_returns_none_for_an_unknown_key():
    registry = build_default_registry()

    assert registry.resolve("github", "push") is None
    assert registry.resolve("unknown", "ping") is None


def test_registry_rejects_duplicate_registration():
    registry = HandlerRegistry()
    registry.register("github", "ping", lambda ctx: None)

    with pytest.raises(ValueError, match="already registered"):
        registry.register("GitHub", "ping", lambda ctx: None)


def test_default_ping_handlers_are_noops():
    registry = build_default_registry()
    handler = registry.resolve("generic", "ping")

    assert handler is not None
    assert handler(context(provider="generic")) is None
