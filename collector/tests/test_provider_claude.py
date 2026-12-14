"""Offline unit tests for the Claude (Anthropic) usage provider."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

COLLECTOR_DIR = Path(__file__).resolve().parent.parent
if str(COLLECTOR_DIR) not in sys.path:
    sys.path.insert(0, str(COLLECTOR_DIR))

from agent_usage_collect.config import CollectorConfig  # noqa: E402
from agent_usage_collect.http_client import (  # noqa: E402
    HttpResponse,
    HttpTransportError,
)
from agent_usage_collect.oauth import generate_code_challenge  # noqa: E402
from agent_usage_collect.providers import CollectorContext, get_provider  # noqa: E402
from agent_usage_collect.providers.claude import (  # noqa: E402
    ANTHROPIC_BETA_HEADER,
    AUTHORIZE_URL,
    CLIENT_ID,
    DEFAULT_USER_AGENT,
    ESTIMATE_METHOD,
    MANUAL_REDIRECT_URI,
    PROVIDER,
    SCOPES,
    TOKEN_URL,
    USAGE_URL,
    ClaudeProvider,
    estimate_local_tokens,
    parse_usage_response,
)
from agent_usage_collect.tokens import TokenStore  # noqa: E402

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "claude"
FIXED_NOW = datetime(2026, 12, 14, 18, 30, 0, tzinfo=timezone.utc)


def _load_fixture_text(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


class _FakeHttpClient:
    """Offline mock HTTP client returning queued responses or exceptions."""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        headers: Optional[Mapping[str, str]] = None,
        json_body: Optional[Any] = None,
        form_body: Optional[Mapping[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> HttpResponse:
        self.requests.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers) if headers else {},
                "json_body": json_body,
                "form_body": dict(form_body) if form_body else None,
                "timeout": timeout,
            }
        )
        if not self._responses:
            raise AssertionError(f"Unexpected HTTP request: {method} {url}")
        nxt = self._responses.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


class ClaudeProviderTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home_dir = self.root / "home"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.config_dir = self.root / "config"
        self.state_dir = self.root / "state"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_ctx(
        self,
        responses: Optional[list[Any]] = None,
        *,
        env: Optional[dict[str, str]] = None,
        provider_options: Optional[dict[str, Any]] = None,
        now: datetime = FIXED_NOW,
    ) -> tuple[CollectorContext, _FakeHttpClient]:
        http = _FakeHttpClient(responses or [])
        cfg = CollectorConfig(
            device="test-device",
            config_dir=self.config_dir,
            state_dir=self.state_dir,
            provider_options=dict(provider_options or {}),
        )
        store = TokenStore(
            self.config_dir,
            use_keyring=False,
            env={"AGENT_USAGE_DISABLE_KEYRING": "1"},
        )
        ctx = CollectorContext(
            config=cfg,
            token_store=store,
            http_client=http,  # type: ignore[arg-type]
            home_dir=self.home_dir,
            env=dict(env or {}),
            now=now,
        )
        return ctx, http

    def _write_cli_credentials(
        self,
        content: str,
        claude_dir: Optional[Path] = None,
    ) -> Path:
        target_dir = claude_dir or (self.home_dir / ".claude")
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / ".credentials.json"
        path.write_text(content, encoding="utf-8")
        return path

    def test_registry_and_metadata(self) -> None:
        prov = get_provider("claude")
        self.assertIs(prov, PROVIDER)
        self.assertIsInstance(prov, ClaudeProvider)
        self.assertEqual(prov.name, "claude")
        self.assertTrue(prov.supports_login)

    def test_own_login_full_usage_parse_and_headers(self) -> None:
        ctx, http = self._make_ctx(
            [HttpResponse(200, {}, _load_fixture_text("usage_full.json"))],
            provider_options={"claude_user_agent": "claude-code/2.9.9"},
        )
        ctx.token_store.set(
            "claude",
            {
                "access_token": "fixture-claude-own-access-001",
                "refresh_token": "fixture-claude-own-refresh-001",
                "expires_at": "2026-12-15T00:00:00Z",
            },
        )

        result = PROVIDER.collect(ctx)

        self.assertEqual(result["provider"], "claude")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "own_login")
        self.assertIsNone(result["tokens_estimated"])
        self.assertIsNone(result["estimate_method"])

        self.assertEqual(
            result["windows"],
            [
                {
                    "label": "five_hour",
                    "used_percent": 12.5,
                    "window_minutes": 300,
                    "resets_at": "2026-12-14T22:00:00Z",
                },
                {
                    "label": "seven_day",
                    "used_percent": 40.5,
                    "window_minutes": 10080,
                    "resets_at": "2026-12-19T04:20:00Z",
                },
                {
                    "label": "seven_day_sonnet",
                    "used_percent": 18.25,
                    "window_minutes": 10080,
                    "resets_at": "2026-12-19T04:20:00Z",
                },
                {
                    "label": "seven_day_opus",
                    "used_percent": 5.0,
                    "window_minutes": 10080,
                    "resets_at": "2026-12-19T04:20:00Z",
                },
            ],
        )
        self.assertEqual(
            result["credits"],
            {
                "is_enabled": True,
                "used_credits": 1250.5,
                "monthly_limit": 5000.0,
                "utilization": 25.01,
                "currency": "USD",
            },
        )

        self.assertEqual(len(http.requests), 1)
        req = http.requests[0]
        self.assertEqual(req["method"], "GET")
        self.assertEqual(req["url"], USAGE_URL)
        self.assertEqual(
            req["headers"]["Authorization"],
            "Bearer fixture-claude-own-access-001",
        )
        self.assertEqual(req["headers"]["anthropic-beta"], ANTHROPIC_BETA_HEADER)
        self.assertEqual(req["headers"]["User-Agent"], "claude-code/2.9.9")
        self.assertEqual(req["headers"]["Accept"], "application/json")

    def test_usage_partial_and_empty_parse_cases(self) -> None:
        windows, credits, status = parse_usage_response(
            _load_fixture_text("usage_partial.json")
        )
        self.assertEqual(status, "ok")
        self.assertIsNone(credits)
        self.assertEqual(
            windows,
            [
                {
                    "label": "five_hour",
                    "used_percent": 33.33,
                    "window_minutes": 300,
                    "resets_at": "2026-12-14T23:00:00Z",
                },
                {
                    "label": "seven_day_oauth_apps",
                    "used_percent": 2.5,
                    "window_minutes": 10080,
                    "resets_at": "2026-12-20T00:00:00Z",
                },
            ],
        )

        empty_win, empty_cred, empty_status = parse_usage_response(
            _load_fixture_text("usage_empty_windows.json")
        )
        self.assertEqual(empty_status, "parse_error")
        self.assertIsNone(empty_win)
        self.assertIsNone(empty_cred)

        bad_win, _, bad_status = parse_usage_response(
            json.dumps({"five_hour": {"utilization": "not-a-number"}})
        )
        self.assertEqual(bad_status, "parse_error")
        self.assertIsNone(bad_win)

    def test_proactive_own_token_refresh_and_rotation(self) -> None:
        ctx, http = self._make_ctx(
            [
                HttpResponse(200, {}, _load_fixture_text("token_refresh_ok.json")),
                HttpResponse(200, {}, _load_fixture_text("usage_full.json")),
            ]
        )
        ctx.token_store.set(
            "claude",
            {
                "access_token": "fixture-claude-own-access-001",
                "refresh_token": "fixture-claude-own-refresh-001",
                "expires_at": "2026-12-14T18:00:00Z",  # expired before FIXED_NOW
            },
        )

        result = PROVIDER.collect(ctx)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "own_login")
        self.assertEqual(len(http.requests), 2)

        refresh_req = http.requests[0]
        self.assertEqual(refresh_req["method"], "POST")
        self.assertEqual(refresh_req["url"], TOKEN_URL)
        self.assertEqual(
            refresh_req["json_body"],
            {
                "grant_type": "refresh_token",
                "refresh_token": "fixture-claude-own-refresh-001",
                "client_id": CLIENT_ID,
            },
        )

        usage_req = http.requests[1]
        self.assertEqual(
            usage_req["headers"]["Authorization"],
            "Bearer fixture-claude-own-access-002",
        )
        self.assertEqual(usage_req["headers"]["User-Agent"], DEFAULT_USER_AGENT)

        saved = ctx.token_store.get("claude")
        self.assertIsNotNone(saved)
        assert saved is not None
        self.assertEqual(saved["access_token"], "fixture-claude-own-access-002")
        self.assertEqual(saved["refresh_token"], "fixture-claude-own-refresh-002")
        self.assertEqual(saved["expires_at"], "2026-12-15T02:30:00Z")

    def test_reactive_401_refresh_and_retry(self) -> None:
        ctx, http = self._make_ctx(
            [
                HttpResponse(401, {}, '{"error": {"type": "authentication_error"}}'),
                HttpResponse(200, {}, _load_fixture_text("token_refresh_ok.json")),
                HttpResponse(200, {}, _load_fixture_text("usage_partial.json")),
            ]
        )
        ctx.token_store.set(
            "claude",
            {
                "access_token": "fixture-claude-own-access-001",
                "refresh_token": "fixture-claude-own-refresh-001",
                "expires_at": "2026-12-15T00:00:00Z",
            },
        )

        result = PROVIDER.collect(ctx)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "own_login")
        self.assertEqual(len(http.requests), 3)
        self.assertEqual(http.requests[0]["url"], USAGE_URL)
        self.assertEqual(http.requests[1]["url"], TOKEN_URL)
        self.assertEqual(http.requests[2]["url"], USAGE_URL)
        self.assertEqual(
            http.requests[2]["headers"]["Authorization"],
            "Bearer fixture-claude-own-access-002",
        )

        saved = ctx.token_store.get("claude")
        assert saved is not None
        self.assertEqual(saved["refresh_token"], "fixture-claude-own-refresh-002")

    def test_own_token_refresh_rejected_returns_auth_expired(self) -> None:
        ctx, http = self._make_ctx(
            [
                HttpResponse(
                    400,
                    {},
                    '{"error": "invalid_grant", "error_description": "refresh token revoked"}',
                )
            ]
        )
        ctx.token_store.set(
            "claude",
            {
                "access_token": "fixture-claude-own-access-001",
                "refresh_token": "fixture-claude-own-refresh-001",
                "expires_at": "2026-12-14T18:00:00Z",
            },
        )

        result = PROVIDER.collect(ctx)
        self.assertEqual(result["status"], "auth_expired")
        self.assertEqual(result["source"], "own_login")
        self.assertIn("invalid_grant", result.get("note", ""))
        self.assertNotIn("fixture-claude-own-refresh-001", result.get("note", ""))
        self.assertEqual(len(http.requests), 1)

    def test_cli_credentials_fallback_valid_and_read_only(self) -> None:
        raw_creds = _load_fixture_text("credentials_valid.json")
        creds_path = self._write_cli_credentials(raw_creds)

        ctx, http = self._make_ctx(
            [HttpResponse(200, {}, _load_fixture_text("usage_full.json"))]
        )

        result = PROVIDER.collect(ctx)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "cli_file")
        self.assertEqual(result["plan"], "max")
        self.assertEqual(len(http.requests), 1)
        self.assertEqual(
            http.requests[0]["headers"]["Authorization"],
            "Bearer fixture-cli-claude-access-001",
        )
        self.assertEqual(creds_path.read_text(encoding="utf-8"), raw_creds)

    def test_cli_credentials_custom_config_dir_tilde_expansion(self) -> None:
        custom_dir = self.home_dir / "custom-claude"
        self._write_cli_credentials(
            json.dumps({"access_token": "fixture-top-level-access-001"}),
            claude_dir=custom_dir,
        )
        ctx, http = self._make_ctx(
            [HttpResponse(200, {}, _load_fixture_text("usage_partial.json"))],
            env={"CLAUDE_CONFIG_DIR": "~/custom-claude"},
        )

        result = PROVIDER.collect(ctx)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "cli_file")
        self.assertEqual(
            http.requests[0]["headers"]["Authorization"],
            "Bearer fixture-top-level-access-001",
        )

    def test_cli_credentials_expired_skips_http(self) -> None:
        raw_creds = _load_fixture_text("credentials_expired.json")
        creds_path = self._write_cli_credentials(raw_creds)
        ctx, http = self._make_ctx([])

        result = PROVIDER.collect(ctx)
        self.assertEqual(result["status"], "auth_expired")
        self.assertEqual(result["source"], "cli_file")
        self.assertEqual(result["plan"], "pro")
        self.assertEqual(len(http.requests), 0)
        self.assertEqual(creds_path.read_text(encoding="utf-8"), raw_creds)

    def test_cli_credentials_mcp_only_returns_not_configured(self) -> None:
        self._write_cli_credentials(_load_fixture_text("credentials_mcp_only.json"))
        ctx, http = self._make_ctx([])

        result = PROVIDER.collect(ctx)
        self.assertEqual(result["status"], "not_configured")
        self.assertNotIn("source", result)
        self.assertEqual(len(http.requests), 0)

    def test_cli_credentials_invalid_json_returns_parse_error(self) -> None:
        self._write_cli_credentials("{broken json")
        ctx, http = self._make_ctx([])

        result = PROVIDER.collect(ctx)
        self.assertEqual(result["status"], "parse_error")
        self.assertEqual(result["source"], "cli_file")
        self.assertEqual(len(http.requests), 0)

    def test_cli_file_401_never_refreshes_or_writes(self) -> None:
        raw_creds = _load_fixture_text("credentials_valid.json")
        creds_path = self._write_cli_credentials(raw_creds)
        ctx, http = self._make_ctx(
            [HttpResponse(401, {}, '{"error": {"type": "authentication_error"}}')]
        )

        result = PROVIDER.collect(ctx)
        self.assertEqual(result["status"], "auth_expired")
        self.assertEqual(result["source"], "cli_file")
        self.assertEqual(len(http.requests), 1)
        self.assertEqual(creds_path.read_text(encoding="utf-8"), raw_creds)
        self.assertIsNone(ctx.token_store.get("claude"))

    def test_http_401_403_429_and_transport_error_mapping(self) -> None:
        # 401 without refresh_token -> auth_expired
        ctx_401, _ = self._make_ctx([HttpResponse(401, {}, "")])
        ctx_401.token_store.set(
            "claude",
            {"access_token": "fixture-no-refresh-001", "expires_at": "2026-12-15T00:00:00Z"},
        )
        res_401 = PROVIDER.collect(ctx_401)
        self.assertEqual(res_401["status"], "auth_expired")

        # 429 -> network_error with short redacted note
        ctx_429, _ = self._make_ctx(
            [
                HttpResponse(
                    429,
                    {"Retry-After": "45"},
                    '{"error": {"type": "rate_limit_error", "message": "Too many requests"}}',
                )
            ]
        )
        ctx_429.token_store.set(
            "claude",
            {"access_token": "fixture-rate-limit-001", "expires_at": "2026-12-15T00:00:00Z"},
        )
        res_429 = PROVIDER.collect(ctx_429)
        self.assertEqual(res_429["status"], "network_error")
        self.assertIn("429", res_429["note"])
        self.assertIn("45", res_429["note"])
        self.assertNotIn("fixture-rate-limit-001", res_429["note"])

        # 403 -> network_error with redacted scope error note
        secret_tok = "fixture-secret-bearer-leak-check"
        ctx_403, _ = self._make_ctx(
            [
                HttpResponse(
                    403,
                    {},
                    json.dumps(
                        {
                            "error": {
                                "type": "permission_error",
                                "message": f"Missing scope for token {secret_tok}",
                            }
                        }
                    ),
                )
            ]
        )
        ctx_403.token_store.set(
            "claude",
            {"access_token": secret_tok, "expires_at": "2026-12-15T00:00:00Z"},
        )
        res_403 = PROVIDER.collect(ctx_403)
        self.assertEqual(res_403["status"], "network_error")
        self.assertIn("403", res_403["note"])
        self.assertIn("[REDACTED]", res_403["note"])
        self.assertNotIn(secret_tok, res_403["note"])

        # HttpTransportError -> network_error
        ctx_net, _ = self._make_ctx([HttpTransportError("DNS lookup failed")])
        ctx_net.token_store.set(
            "claude",
            {"access_token": "fixture-net-001", "expires_at": "2026-12-15T00:00:00Z"},
        )
        res_net = PROVIDER.collect(ctx_net)
        self.assertEqual(res_net["status"], "network_error")
        self.assertIn("DNS lookup failed", res_net["note"])

    def test_local_jsonl_token_estimation_dedup_and_7d_window(self) -> None:
        claude_dir = self.home_dir / ".claude"
        proj_dir = claude_dir / "projects" / "demo-project"
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / "session-1.jsonl").write_text(
            _load_fixture_text("project_session.jsonl"),
            encoding="utf-8",
        )

        # Also add a second file with an entry missing timestamp -> falls back to mtime
        fallback_file = claude_dir / "projects" / "nested" / "sub" / "session-2.jsonl"
        fallback_file.parent.mkdir(parents=True, exist_ok=True)
        fallback_file.write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "id": "msg_fixture_mtime",
                        "usage": {"input_tokens": 10, "output_tokens": 5},
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        recent_epoch = FIXED_NOW.timestamp() - 3600
        os.utime(fallback_file, (recent_epoch, recent_epoch))

        tokens_est, method = estimate_local_tokens(claude_dir, now=FIXED_NOW)
        self.assertEqual(method, ESTIMATE_METHOD)
        self.assertEqual(
            tokens_est,
            {
                "all": {
                    "total_tokens": 1945,
                    "input_tokens": 675,
                    "output_tokens": 500,
                    "cache_read_tokens": 620,
                    "cache_creation_tokens": 150,
                },
                "last_7_days": {
                    "total_tokens": 645,
                    "input_tokens": 175,
                    "output_tokens": 200,
                    "cache_read_tokens": 220,
                    "cache_creation_tokens": 50,
                },
            },
        )

        # Verify collect() attaches local token estimates even when not_configured
        ctx, _ = self._make_ctx([])
        res = PROVIDER.collect(ctx)
        self.assertEqual(res["status"], "not_configured")
        self.assertEqual(res["tokens_estimated"], tokens_est)
        self.assertEqual(res["estimate_method"], ESTIMATE_METHOD)

    def test_local_jsonl_empty_or_no_usage_returns_none(self) -> None:
        claude_dir = self.home_dir / ".claude"
        tokens_est, method = estimate_local_tokens(claude_dir, now=FIXED_NOW)
        self.assertIsNone(tokens_est)
        self.assertIsNone(method)

        proj_dir = claude_dir / "projects" / "empty-proj"
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / "no-usage.jsonl").write_text(
            '{"type": "user", "message": {"role": "user", "content": "hi"}}\n'
            "{malformed line\n",
            encoding="utf-8",
        )
        tokens_est2, method2 = estimate_local_tokens(claude_dir, now=FIXED_NOW)
        self.assertIsNone(tokens_est2)
        self.assertIsNone(method2)

    def test_manual_pkce_login_flow(self) -> None:
        ctx, http = self._make_ctx(
            [HttpResponse(200, {}, _load_fixture_text("token_exchange_ok.json"))]
        )
        printed: list[str] = []
        opened_urls: list[str] = []

        def _fake_input(_prompt: str) -> str:
            self.assertTrue(opened_urls)
            parsed = urllib.parse.urlparse(opened_urls[0])
            params = urllib.parse.parse_qs(parsed.query)
            state = params["state"][0]
            return f"fixture-manual-code-999#{state}"

        summary = PROVIDER.login(
            ctx,
            manual=True,
            input_fn=_fake_input,
            output_fn=printed.append,
            open_browser_fn=opened_urls.append,
        )

        self.assertEqual(len(opened_urls), 1)
        auth_url = opened_urls[0]
        self.assertTrue(auth_url.startswith(f"{AUTHORIZE_URL}?"))
        parsed_auth = urllib.parse.parse_qs(urllib.parse.urlparse(auth_url).query)
        self.assertEqual(parsed_auth["client_id"], [CLIENT_ID])
        self.assertEqual(parsed_auth["response_type"], ["code"])
        self.assertEqual(parsed_auth["redirect_uri"], [MANUAL_REDIRECT_URI])
        self.assertEqual(parsed_auth["scope"], [SCOPES])
        self.assertEqual(parsed_auth["code_challenge_method"], ["S256"])
        self.assertEqual(parsed_auth["code"], ["true"])

        self.assertEqual(len(http.requests), 1)
        token_req = http.requests[0]
        self.assertEqual(token_req["method"], "POST")
        self.assertEqual(token_req["url"], TOKEN_URL)
        body = token_req["json_body"]
        self.assertEqual(body["grant_type"], "authorization_code")
        self.assertEqual(body["code"], "fixture-manual-code-999")
        self.assertEqual(body["state"], parsed_auth["state"][0])
        self.assertEqual(body["client_id"], CLIENT_ID)
        self.assertEqual(body["redirect_uri"], MANUAL_REDIRECT_URI)
        self.assertEqual(
            generate_code_challenge(body["code_verifier"]),
            parsed_auth["code_challenge"][0],
        )

        self.assertEqual(summary["provider"], "claude")
        self.assertEqual(summary["status"], "ok")
        self.assertTrue(summary["authenticated"])
        self.assertTrue(summary["has_refresh_token"])
        self.assertEqual(summary["expires_at"], "2026-12-15T02:30:00Z")
        self.assertNotIn("access_token", summary)
        self.assertNotIn("refresh_token", summary)

        saved = ctx.token_store.get("claude")
        assert saved is not None
        self.assertEqual(saved["access_token"], "fixture-claude-own-access-001")
        self.assertEqual(saved["refresh_token"], "fixture-claude-own-refresh-001")
        self.assertEqual(saved["expires_at"], "2026-12-15T02:30:00Z")

    def test_device_auth_flag_uses_manual_copy_paste_flow(self) -> None:
        ctx, http = self._make_ctx(
            [HttpResponse(200, {}, _load_fixture_text("token_exchange_ok.json"))]
        )
        captured_url: list[str] = []

        def _fake_input(_prompt: str) -> str:
            parsed = urllib.parse.parse_qs(urllib.parse.urlparse(captured_url[0]).query)
            return f"fixture-device-code-123#{parsed['state'][0]}"

        PROVIDER.login(
            ctx,
            device_auth=True,
            input_fn=_fake_input,
            output_fn=lambda _m: None,
            open_browser_fn=captured_url.append,
        )

        parsed_auth = urllib.parse.parse_qs(urllib.parse.urlparse(captured_url[0]).query)
        self.assertEqual(parsed_auth["code"], ["true"])
        self.assertEqual(parsed_auth["redirect_uri"], [MANUAL_REDIRECT_URI])
        self.assertEqual(len(http.requests), 1)

    def test_manual_login_rejects_state_mismatch(self) -> None:
        ctx, http = self._make_ctx([])
        with self.assertRaises(ValueError):
            PROVIDER.login(
                ctx,
                manual=True,
                input_fn=lambda _p: "fixture-code#wrong-state-value",
                output_fn=lambda _m: None,
                open_browser_fn=lambda _u: None,
            )
        self.assertEqual(len(http.requests), 0)
        self.assertIsNone(ctx.token_store.get("claude"))

    def test_loopback_pkce_login_flow(self) -> None:
        ctx, http = self._make_ctx(
            [HttpResponse(200, {}, _load_fixture_text("token_exchange_ok.json"))]
        )
        captured_urls: list[str] = []

        def _simulate_browser(auth_url: str) -> None:
            captured_urls.append(auth_url)
            parsed = urllib.parse.parse_qs(urllib.parse.urlparse(auth_url).query)
            redirect_uri = parsed["redirect_uri"][0]
            state = parsed["state"][0]
            callback_url = (
                f"{redirect_uri}?"
                f"{urllib.parse.urlencode({'code': 'fixture-loopback-code', 'state': state})}"
            )
            # Connect to 127.0.0.1 directly for reliable offline loopback in containers.
            callback_url = callback_url.replace("http://localhost:", "http://127.0.0.1:", 1)

            def _hit_callback() -> None:
                with urllib.request.urlopen(callback_url, timeout=5) as resp:
                    resp.read()

            threading.Thread(target=_hit_callback, daemon=True).start()

        summary = PROVIDER.login(
            ctx,
            manual=False,
            device_auth=False,
            output_fn=lambda _m: None,
            open_browser_fn=_simulate_browser,
        )

        self.assertEqual(len(captured_urls), 1)
        parsed_auth = urllib.parse.parse_qs(urllib.parse.urlparse(captured_urls[0]).query)
        self.assertNotIn("code", parsed_auth)
        self.assertRegex(
            parsed_auth["redirect_uri"][0],
            r"^http://localhost:\d+/callback$",
        )

        self.assertEqual(len(http.requests), 1)
        body = http.requests[0]["json_body"]
        self.assertEqual(body["code"], "fixture-loopback-code")
        self.assertEqual(body["redirect_uri"], parsed_auth["redirect_uri"][0])
        self.assertEqual(
            generate_code_challenge(body["code_verifier"]),
            parsed_auth["code_challenge"][0],
        )
        self.assertTrue(summary["authenticated"])
        self.assertIsNotNone(ctx.token_store.get("claude"))

    def test_auth_status_non_secret_summary(self) -> None:
        ctx, _ = self._make_ctx([])
        st0 = PROVIDER.auth_status(ctx)
        self.assertEqual(
            st0,
            {
                "provider": "claude",
                "supports_login": True,
                "own_login": False,
                "cli_file_present": False,
                "logs_present": False,
                "backend": "file",
            },
        )

        self._write_cli_credentials(_load_fixture_text("credentials_valid.json"))
        proj_dir = self.home_dir / ".claude" / "projects" / "p1"
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / "s.jsonl").write_text("{}\n", encoding="utf-8")
        ctx.token_store.set(
            "claude",
            {
                "access_token": "fixture-secret-never-in-status",
                "refresh_token": "fixture-refresh-never-in-status",
            },
        )

        st1 = PROVIDER.auth_status(ctx)
        self.assertEqual(
            st1,
            {
                "provider": "claude",
                "supports_login": True,
                "own_login": True,
                "cli_file_present": True,
                "logs_present": True,
                "backend": "file",
            },
        )
        serialized = json.dumps(st1)
        self.assertNotIn("fixture-secret-never-in-status", serialized)
        self.assertNotIn("fixture-refresh-never-in-status", serialized)


if __name__ == "__main__":
    unittest.main()
