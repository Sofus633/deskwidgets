"""Base provider interface and execution context."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from ..config import CollectorConfig
from ..http_client import HttpClient
from ..tokens import TokenStore


@dataclass
class CollectorContext:
    """Shared runtime dependencies injected into provider implementations."""

    config: CollectorConfig
    token_store: TokenStore
    http_client: HttpClient
    home_dir: Path
    env: dict[str, str]
    now: Optional[datetime] = None


class Provider:
    """Abstract base class for usage providers."""

    name: str = ""
    supports_login: bool = False

    def collect(self, ctx: CollectorContext) -> dict[str, Any]:
        """Collect normalized usage data for this provider."""
        raise NotImplementedError

    def login(
        self,
        ctx: CollectorContext,
        *,
        device_auth: bool = False,
        manual: bool = False,
    ) -> dict[str, Any]:
        """Run interactive account sign-in and persist tokens in ``ctx.token_store``."""
        raise NotImplementedError(
            f"Provider '{self.name}' does not support interactive login."
        )

    def logout(self, ctx: CollectorContext) -> bool:
        """Remove collector-owned stored tokens for this provider."""
        return ctx.token_store.delete(self.name)

    def auth_status(self, ctx: CollectorContext) -> dict[str, Any]:
        """Return non-secret authentication status metadata for this provider."""
        token = ctx.token_store.get(self.name)
        return {
            "provider": self.name,
            "supports_login": self.supports_login,
            "own_login": token is not None,
            "backend": ctx.token_store.backend_name,
        }
