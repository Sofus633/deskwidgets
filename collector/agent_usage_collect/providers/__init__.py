"""Provider registry with lazy loading."""

from __future__ import annotations

import importlib

from ..config import DEFAULT_PROVIDERS
from .base import CollectorContext, Provider


def list_provider_names() -> tuple[str, ...]:
    """Return all supported provider names in canonical order."""
    return DEFAULT_PROVIDERS


def get_provider(name: str) -> Provider:
    """Lazily import ``agent_usage_collect.providers.<name>`` and return its ``PROVIDER``.

    Raises ``KeyError`` if the provider name is unknown or not yet implemented.
    """
    if name not in DEFAULT_PROVIDERS:
        raise KeyError(f"Unknown provider: {name}")

    module_name = f"{__name__}.{name}"
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name == module_name:
            raise KeyError(f"Provider '{name}' is not implemented yet") from None
        raise

    provider = getattr(module, "PROVIDER", None)
    if not isinstance(provider, Provider):
        raise KeyError(f"Provider module '{name}' does not export a Provider instance")
    return provider


__all__ = [
    "CollectorContext",
    "Provider",
    "get_provider",
    "list_provider_names",
]
