"""Offline unit tests for the Grok provider stub."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

COLLECTOR_DIR = Path(__file__).resolve().parent.parent
if str(COLLECTOR_DIR) not in sys.path:
    sys.path.insert(0, str(COLLECTOR_DIR))

from agent_usage_collect import cli  # noqa: E402
from agent_usage_collect.config import CollectorConfig  # noqa: E402
from agent_usage_collect.http_client import HttpClient  # noqa: E402
from agent_usage_collect.providers import (  # noqa: E402
    CollectorContext,
    Provider,
    get_provider,
)
from agent_usage_collect.providers.grok import (  # noqa: E402
    GROK_UNSUPPORTED_NOTE,
    PROVIDER,
    GrokProvider,
)
from agent_usage_collect.tokens import TokenStore  # noqa: E402


class _ForbiddenHttpClient(HttpClient):
    """Test double that fails immediately if any network request is attempted."""

    def request(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        raise AssertionError("GrokProvider must not perform network requests")


class TestGrokProvider(unittest.TestCase):
    """Tests for GrokProvider metadata, collect, login, logout, and auth_status."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.config_dir = self.tmp_dir / "config"
        self.state_dir = self.tmp_dir / "state"
        self.env = {"AGENT_USAGE_DISABLE_KEYRING": "1"}
        self.config = CollectorConfig(
            device="test-device",
            providers=("grok",),
            config_dir=self.config_dir,
            state_dir=self.state_dir,
        )
        self.token_store = TokenStore(
            self.config_dir,
            use_keyring=False,
            env=self.env,
        )
        self.ctx = CollectorContext(
            config=self.config,
            token_store=self.token_store,
            http_client=_ForbiddenHttpClient(),
            home_dir=self.tmp_dir,
            env=self.env,
            now=datetime(2026, 12, 14, 18, 30, 0, tzinfo=timezone.utc),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_provider_exports_and_registry(self) -> None:
        self.assertIsInstance(PROVIDER, GrokProvider)
        self.assertIsInstance(PROVIDER, Provider)
        self.assertEqual(PROVIDER.name, "grok")
        self.assertFalse(PROVIDER.supports_login)
        self.assertIs(get_provider("grok"), PROVIDER)

    def test_collect_returns_unsupported_result(self) -> None:
        result = PROVIDER.collect(self.ctx)
        self.assertEqual(
            result,
            {
                "provider": "grok",
                "status": "unsupported",
                "windows": [],
                "tokens_estimated": None,
                "estimate_method": None,
                "note": GROK_UNSUPPORTED_NOTE,
            },
        )
        self.assertNotIn("source", result)
        serialized = json.loads(json.dumps(result))
        self.assertIsNone(serialized["tokens_estimated"])
        self.assertIsNone(serialized["estimate_method"])

    def test_login_raises_not_implemented_error(self) -> None:
        expected = (
            "Grok quota collection is unsupported; "
            "consumer grok.com has no public quota API."
        )
        with self.assertRaises(NotImplementedError) as ctx_default:
            PROVIDER.login(self.ctx)
        self.assertEqual(str(ctx_default.exception), expected)

        with self.assertRaises(NotImplementedError) as ctx_flags:
            PROVIDER.login(self.ctx, device_auth=True, manual=True)
        self.assertEqual(str(ctx_flags.exception), expected)

    def test_logout_without_and_with_stored_entry(self) -> None:
        self.assertFalse(PROVIDER.logout(self.ctx))

        self.token_store.set("grok", {"access_token": "dummy-sanitized-value"})
        self.assertIsNotNone(self.token_store.get("grok"))
        self.assertTrue(PROVIDER.logout(self.ctx))
        self.assertIsNone(self.token_store.get("grok"))
        self.assertFalse(PROVIDER.logout(self.ctx))

    def test_auth_status_returns_safe_summary(self) -> None:
        status = PROVIDER.auth_status(self.ctx)
        self.assertEqual(
            status,
            {
                "provider": "grok",
                "supports_login": False,
                "own_login": False,
                "status": "unsupported",
                "note": GROK_UNSUPPORTED_NOTE,
            },
        )

    def test_cli_integration_offline(self) -> None:
        def factory(device: Any = None) -> CollectorContext:
            if device:
                self.ctx.config.device = str(device)
            return self.ctx

        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = cli.main(["providers", "grok", "--no-send"], context_factory=factory)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr.getvalue(), "")
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["device"], "test-device")
        self.assertEqual(payload["generated_at"], "2026-12-14T18:30:00Z")
        self.assertEqual(len(payload["providers"]), 1)
        self.assertEqual(payload["providers"][0]["provider"], "grok")
        self.assertEqual(payload["providers"][0]["status"], "unsupported")
        self.assertEqual(payload["providers"][0]["note"], GROK_UNSUPPORTED_NOTE)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = cli.main(["login", "grok"], context_factory=factory)
        self.assertEqual(rc, 1)
        self.assertIn("does not support interactive login", stderr.getvalue())

        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = cli.main(["status"], context_factory=factory)
        self.assertEqual(rc, 0)
        status_payload = json.loads(stdout.getvalue())
        self.assertEqual(
            status_payload["providers"],
            [
                {
                    "provider": "grok",
                    "supports_login": False,
                    "own_login": False,
                    "status": "unsupported",
                    "note": GROK_UNSUPPORTED_NOTE,
                }
            ],
        )


if __name__ == "__main__":
    unittest.main()
