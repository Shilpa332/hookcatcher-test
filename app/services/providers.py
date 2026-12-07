"""Provider-specific webhook header definitions.

The HTTP layer needs to know which header carries the signature, the delivery
ID and the event type for each supported provider. Keeping that knowledge in
one table prevents header names from leaking into routes and tests.

Secrets are never stored here. ``secret_key`` names the entry in
``Settings.provider_secrets``; the value stays a ``SecretStr`` until the
signature check needs its bytes.
"""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import SecretStr

from app.config import Settings


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    """Header names and secret lookup key for one webhook provider."""

    name: str
    signature_header: str
    delivery_id_header: str
    event_type_header: str
    secret_key: str


GITHUB = ProviderConfig(
    name="github",
    signature_header="X-Hub-Signature-256",
    delivery_id_header="X-GitHub-Delivery",
    event_type_header="X-GitHub-Event",
    secret_key="github",
)

GENERIC = ProviderConfig(
    name="generic",
    signature_header="X-Signature-256",
    delivery_id_header="X-Delivery-ID",
    event_type_header="X-Event-Type",
    secret_key="generic",
)

PROVIDERS: dict[str, ProviderConfig] = {
    provider.name: provider for provider in (GITHUB, GENERIC)
}


def get_provider(name: str) -> ProviderConfig | None:
    """Return the provider for a URL segment, or ``None`` if unsupported.

    Matching is case-insensitive because HTTP paths are treated leniently, but
    an unknown provider must still fail closed at the HTTP layer.
    """
    return PROVIDERS.get(name.strip().lower())


def get_provider_secret(settings: Settings, provider: ProviderConfig) -> SecretStr | None:
    """Return the configured signing secret, or ``None`` when it is absent.

    ``None`` means the delivery cannot be verified. Callers must reject it with
    the same response they use for a bad signature, so a missing secret never
    becomes an authentication bypass.
    """
    return settings.provider_secrets.get(provider.secret_key)
