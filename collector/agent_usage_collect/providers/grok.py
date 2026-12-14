"""Grok provider stub (unsupported; consumer grok.com has no public quota API)."""

from __future__ import annotations

from typing import Any

from ..normalizer import build_provider_result
from .base import CollectorContext, Provider

GROK_UNSUPPORTED_NOTE = (
    "Consumer grok.com has no public quota API; Grok Bot usage is tracked separately."
)


class GrokProvider(Provider):
    """Stub provider for Grok reporting unsupported status."""

    name: str = "grok"
    supports_login: bool = False

    def collect(self, ctx: CollectorContext) -> dict[str, Any]:
        """Return an unsupported provider result without network or file access."""
        del ctx
        return build_provider_result(
            provider="grok",
            status="unsupported",
            windows=[],
            tokens_estimated=None,
            estimate_method=None,
            note=GROK_UNSUPPORTED_NOTE,
        )

    def login(
        self,
        ctx: CollectorContext,
        *,
        device_auth: bool = False,
        manual: bool = False,
    ) -> dict[str, Any]:
        """Raise NotImplementedError because Grok quota collection is unsupported."""
        del ctx, device_auth, manual
        raise NotImplementedError(
            "Grok quota collection is unsupported; consumer grok.com has no public quota API."
        )

    def auth_status(self, ctx: CollectorContext) -> dict[str, Any]:
        """Return non-secret unsupported status metadata for Grok."""
        del ctx
        return {
            "provider": "grok",
            "supports_login": False,
            "own_login": False,
            "status": "unsupported",
            "note": GROK_UNSUPPORTED_NOTE,
        }


PROVIDER = GrokProvider()

__all__ = ["GROK_UNSUPPORTED_NOTE", "GrokProvider", "PROVIDER"]
