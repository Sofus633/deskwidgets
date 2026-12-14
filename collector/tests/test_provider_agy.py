"""Offline unit tests for the Google Antigravity / Gemini (agy) provider."""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional
from unittest import mock

COLLECTOR_DIR = Path(__file__).resolve().parent.parent
if str(COLLECTOR_DIR) not in sys.path:
    sys.path.insert(0, str(COLLECTOR_DIR))

from agent_usage_collect.config import CollectorConfig  # noqa: E402
from agent_usage_collect.http_client import HttpResponse, HttpTransportError  # noqa: E402
from agent_usage_collect.providers import CollectorContext, get_provider  # noqa: E402
from agent_usage_collect.providers import agy as agy_mod  # noqa: E402
from agent_usage_collect.tokens import TokenStore  # noqa: E402

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "agy"
FIXED_NOW = datetime(2026, 12, 14, 18, 30, 0, tzinfo=timezone.utc)


class _StubHttpClient:
    """Offline HTTP client stub recording requests and replaying queued responses."""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        headers: Optional[Mapping[str, str]] = None,
        json_body: Optional[Any] = None,
        form_body: Optional[Mapping[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> HttpResponse:
        self.calls.append(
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
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _load_fixture_text(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


class TestAgyProvider(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.home_dir = self.tmp_path / "home"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.config_dir = self.tmp_path / "config"
        self.state_dir = self.tmp_path / "state"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_ctx(
        self,
        responses: Optional[list[Any]] = None,
        *,
        env: Optional[dict[str, str]] = None,
        provider_options: Optional[dict[str, Any]] = None,
        now: datetime = FIXED_NOW,
    ) -> tuple[CollectorContext, _StubHttpClient]:
        stub_http = _StubHttpClient(responses or [])
        effective_env = {"AGENT_USAGE_DISABLE_KEYRING": "1"}
        if env:
            effective_env.update(env)
        cfg = CollectorConfig(
            device="test-device",
            config_dir=self.config_dir,
            state_dir=self.state_dir,
            provider_options=dict(provider_options or {}),
        )
        token_store = TokenStore(self.config_dir, use_keyring=False, env=effective_env)
        ctx = CollectorContext(
            config=cfg,
            token_store=token_store,
            http_client=stub_http,  # type: ignore[arg-type]
            home_dir=self.home_dir,
            env=effective_env,
            now=now,
        )
        return ctx, stub_http

    def _write_home_file(self, rel_path: str, content: str) -> Path:
        target = self.home_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    # ------------------------------------------------------------------
    # Registration and metadata
    # ------------------------------------------------------------------
    def test_provider_registry_and_metadata(self) -> None:
        provider = get_provider("agy")
        self.assertIs(provider, agy_mod.PROVIDER)
        self.assertEqual(provider.name, "agy")
        self.assertTrue(provider.supports_login)

    # ------------------------------------------------------------------
    # Quota parsing with and without Gemini 4 Neon
    # ------------------------------------------------------------------
    def test_collect_quota_with_gemini_4_neon(self) -> None:
        fixture = _load_fixture_text("quota_with_neon4.json")
        ctx, http = self._make_ctx([HttpResponse(200, {}, fixture)])
        ctx.token_store.set(
            "agy",
            {
                "access_token": "test-agy-access-token",
                "refresh_token": "test-agy-refresh-token",
                "expires_at": "2026-12-14T20:00:00Z",
            },
        )

        result = agy_mod.PROVIDER.collect(ctx)

        self.assertEqual(result["provider"], "agy")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "own_login")
        self.assertIsNone(result["tokens_estimated"])
        self.assertIsNone(result["estimate_method"])
        self.assertNotIn("note", result)

        # Verify request details
        self.assertEqual(len(http.calls), 1)
        req = http.calls[0]
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["url"], agy_mod.QUOTA_URL)
        self.assertEqual(req["json_body"], {})
        self.assertEqual(req["headers"]["Authorization"], "Bearer test-agy-access-token")
        self.assertEqual(req["headers"]["Content-Type"], "application/json")
        self.assertEqual(req["headers"]["User-Agent"], "antigravity-cli/0.292.0")

        # Verify all raw buckets preserved
        buckets = result["buckets"]
        self.assertEqual(len(buckets), 6)
        by_id = {b["model_id"]: b for b in buckets}

        neon = by_id["gemini-4-neon"]
        self.assertEqual(neon["alias"], "Gemini 4 Neon")
        self.assertEqual(neon["family"], "gemini")
        self.assertEqual(neon["token_type"], "REQUESTS")
        self.assertEqual(neon["remaining_fraction"], 0.625)
        self.assertEqual(neon["used_percent"], 37.5)
        self.assertEqual(neon["resets_at"], "2026-12-15T00:00:00Z")

        flash = by_id["gemini-2.5-flash"]
        self.assertIsNone(flash["alias"])
        self.assertEqual(flash["resets_at"], "2026-12-15T04:00:00Z")
        self.assertEqual(flash["used_percent"], 10.0)

        imagen = by_id["imagen-3"]
        self.assertEqual(imagen["family"], "other")
        self.assertIsNone(imagen["alias"])
        self.assertNotIn("token_type", imagen)
        self.assertEqual(imagen["used_percent"], 75.0)

        # Verify family windows are max-grouped and sorted by (family, resets_at)
        self.assertEqual(
            result["windows"],
            [
                {
                    "label": "claude/gpt",
                    "used_percent": 55.0,
                    "window_minutes": 0,
                    "resets_at": "2026-12-15T02:00:00Z",
                },
                {
                    "label": "gemini",
                    "used_percent": 37.5,
                    "window_minutes": 0,
                    "resets_at": "2026-12-15T00:00:00Z",
                },
                {
                    "label": "gemini",
                    "used_percent": 10.0,
                    "window_minutes": 0,
                    "resets_at": "2026-12-15T04:00:00Z",
                },
                {
                    "label": "other",
                    "used_percent": 75.0,
                    "window_minutes": 0,
                    "resets_at": "2026-12-16T00:00:00Z",
                },
            ],
        )

    def test_collect_quota_without_gemini_4_neon_does_not_invent_bucket(self) -> None:
        fixture = _load_fixture_text("quota_without_neon4.json")
        ctx, _http = self._make_ctx(
            [HttpResponse(200, {}, fixture)],
            provider_options={"agy_user_agent": "antigravity-cli/9.9.9"},
        )
        ctx.token_store.set(
            "agy",
            {
                "access_token": "test-agy-access-token",
                "expires_at": "2026-12-14T20:00:00Z",
            },
        )

        result = agy_mod.PROVIDER.collect(ctx)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["buckets"]), 2)
        self.assertTrue(all(b["alias"] is None for b in result["buckets"]))
        self.assertNotIn("gemini-4-neon", [b["model_id"] for b in result["buckets"]])
        self.assertIn("Gemini 4 Neon", result.get("note", ""))
        self.assertEqual(_http.calls[0]["headers"]["User-Agent"], "antigravity-cli/9.9.9")

    def test_model_alias_matching(self) -> None:
        self.assertEqual(agy_mod.model_alias("gemini-4-neon"), "Gemini 4 Neon")
        self.assertEqual(agy_mod.model_alias("gemini-4-neon-exp"), "Gemini 4 Neon")
        self.assertEqual(agy_mod.model_alias("Gemini-Neon-Preview"), "Gemini 4 Neon")
        self.assertIsNone(agy_mod.model_alias("gemini-2.5-pro"))
        self.assertIsNone(agy_mod.model_alias("neon-other-model"))

    def test_quota_parse_errors_and_empty_buckets(self) -> None:
        for bad_body in (
            "not json",
            "{}",
            '{"buckets": "invalid"}',
            '{"buckets": [{"modelId": "gemini-2.5-pro", "remainingFraction": true}]}',
            '{"buckets": [{"remainingFraction": 0.5}]}',
        ):
            ctx, _ = self._make_ctx([HttpResponse(200, {}, bad_body)])
            ctx.token_store.set(
                "agy",
                {"access_token": "tok", "expires_at": "2026-12-14T20:00:00Z"},
            )
            res = agy_mod.PROVIDER.collect(ctx)
            self.assertEqual(res["status"], "parse_error", f"Failed for body={bad_body!r}")

        # Empty buckets list is valid JSON -> ok with empty buckets/windows
        ctx_empty, _ = self._make_ctx([HttpResponse(200, {}, '{"buckets": []}')])
        ctx_empty.token_store.set(
            "agy",
            {"access_token": "tok", "expires_at": "2026-12-14T20:00:00Z"},
        )
        res_empty = agy_mod.PROVIDER.collect(ctx_empty)
        self.assertEqual(res_empty["status"], "ok")
        self.assertEqual(res_empty["buckets"], [])
        self.assertEqual(res_empty["windows"], [])

    def test_http_error_mapping(self) -> None:
        # 500 -> network_error
        ctx, _ = self._make_ctx([HttpResponse(500, {}, "server error")])
        ctx.token_store.set(
            "agy",
            {"access_token": "tok", "expires_at": "2026-12-14T20:00:00Z"},
        )
        res = agy_mod.PROVIDER.collect(ctx)
        self.assertEqual(res["status"], "network_error")

        # Transport error -> network_error
        ctx2, _ = self._make_ctx([HttpTransportError("connection refused")])
        ctx2.token_store.set(
            "agy",
            {"access_token": "tok", "expires_at": "2026-12-14T20:00:00Z"},
        )
        res2 = agy_mod.PROVIDER.collect(ctx2)
        self.assertEqual(res2["status"], "network_error")

        # 401 with no refresh token -> auth_expired
        ctx3, _ = self._make_ctx([HttpResponse(401, {}, "unauthorized")])
        ctx3.token_store.set(
            "agy",
            {"access_token": "tok", "expires_at": "2026-12-14T20:00:00Z"},
        )
        res3 = agy_mod.PROVIDER.collect(ctx3)
        self.assertEqual(res3["status"], "auth_expired")

    # ------------------------------------------------------------------
    # Own token refresh flow (own login ONLY)
    # ------------------------------------------------------------------
    def test_own_token_proactive_refresh_preserves_refresh_token(self) -> None:
        refresh_resp = json.dumps(
            {
                "access_token": "test-refreshed-access-token",
                "expires_in": 3600,
                "token_type": "Bearer",
            }
        )
        quota_resp = _load_fixture_text("quota_with_neon4.json")
        ctx, http = self._make_ctx(
            [
                HttpResponse(200, {}, refresh_resp),
                HttpResponse(200, {}, quota_resp),
            ]
        )
        ctx.token_store.set(
            "agy",
            {
                "access_token": "test-expired-access-token",
                "refresh_token": "test-kept-refresh-token",
                "expires_at": "2026-12-14T18:00:00Z",  # expired before FIXED_NOW
            },
        )

        result = agy_mod.PROVIDER.collect(ctx)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "own_login")
        self.assertEqual(len(http.calls), 2)

        refresh_call = http.calls[0]
        self.assertEqual(refresh_call["url"], agy_mod.TOKEN_URL)
        self.assertEqual(
            refresh_call["form_body"],
            {
                "grant_type": "refresh_token",
                "refresh_token": "test-kept-refresh-token",
                "client_id": agy_mod.CLIENT_ID,
            },
        )
        self.assertNotIn("client_secret", refresh_call["form_body"])

        quota_call = http.calls[1]
        self.assertEqual(
            quota_call["headers"]["Authorization"],
            "Bearer test-refreshed-access-token",
        )

        stored = ctx.token_store.get("agy")
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored["access_token"], "test-refreshed-access-token")
        self.assertEqual(stored["refresh_token"], "test-kept-refresh-token")
        self.assertEqual(stored["expires_at"], "2026-12-14T19:30:00Z")

    def test_own_token_refresh_on_401_retry_and_optional_client_secret(self) -> None:
        refresh_resp = json.dumps(
            {
                "access_token": "test-retry-access-token",
                "refresh_token": "test-rotated-refresh-token",
                "expires_in": 1800,
            }
        )
        quota_resp = _load_fixture_text("quota_without_neon4.json")
        ctx, http = self._make_ctx(
            [
                HttpResponse(401, {}, "expired"),
                HttpResponse(200, {}, refresh_resp),
                HttpResponse(200, {}, quota_resp),
            ],
            env={
                "AGENT_USAGE_AGY_CLIENT_ID": "custom-client-id.apps.googleusercontent.com",
                "AGENT_USAGE_AGY_CLIENT_SECRET": "test-optional-secret-value",
            },
        )
        ctx.token_store.set(
            "agy",
            {
                "access_token": "test-stale-access-token",
                "refresh_token": "test-old-refresh-token",
                "expires_at": "2026-12-14T20:00:00Z",  # appears valid locally
            },
        )

        result = agy_mod.PROVIDER.collect(ctx)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(http.calls), 3)
        self.assertEqual(
            http.calls[1]["form_body"]["client_id"],
            "custom-client-id.apps.googleusercontent.com",
        )
        self.assertEqual(
            http.calls[1]["form_body"]["client_secret"],
            "test-optional-secret-value",
        )
        self.assertEqual(
            http.calls[2]["headers"]["Authorization"],
            "Bearer test-retry-access-token",
        )
        stored = ctx.token_store.get("agy")
        assert stored is not None
        self.assertEqual(stored["refresh_token"], "test-rotated-refresh-token")

    def test_own_token_refresh_invalid_grant_returns_auth_expired(self) -> None:
        ctx, http = self._make_ctx(
            [HttpResponse(400, {}, '{"error": "invalid_grant", "error_description": "revoked"}')]
        )
        ctx.token_store.set(
            "agy",
            {
                "access_token": "test-expired-token",
                "refresh_token": "test-revoked-refresh",
                "expires_at": "2026-12-14T17:00:00Z",
            },
        )

        result = agy_mod.PROVIDER.collect(ctx)
        self.assertEqual(result["status"], "auth_expired")
        self.assertEqual(result["source"], "own_login")
        self.assertEqual(len(http.calls), 1)
        self.assertNotIn("test-revoked-refresh", result.get("note", ""))

    # ------------------------------------------------------------------
    # Read-only CLI file fallback
    # ------------------------------------------------------------------
    def test_cli_file_primary_nested_token_and_rfc3339_expiry(self) -> None:
        fixture = _load_fixture_text("quota_with_neon4.json")
        ctx, http = self._make_ctx([HttpResponse(200, {}, fixture)])
        cli_content = json.dumps(
            {
                "token": {
                    "access_token": "test-cli-nested-token",
                    "expiry": "2026-12-14T21:00:00Z",
                }
            }
        )
        cli_path = self._write_home_file(
            ".gemini/antigravity-cli/antigravity-oauth-token", cli_content
        )

        result = agy_mod.PROVIDER.collect(ctx)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "cli_file")
        self.assertEqual(
            http.calls[0]["headers"]["Authorization"],
            "Bearer test-cli-nested-token",
        )
        # File must remain strictly untouched (read-only)
        self.assertEqual(cli_path.read_text(encoding="utf-8"), cli_content)

    def test_cli_file_primary_corrupt_falls_back_to_secondary(self) -> None:
        fixture = _load_fixture_text("quota_without_neon4.json")
        ctx, http = self._make_ctx([HttpResponse(200, {}, fixture)])
        self._write_home_file(
            ".gemini/antigravity-cli/antigravity-oauth-token", "{corrupt json"
        )
        future_ms = int(datetime(2026, 12, 14, 20, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
        secondary_content = json.dumps(
            {
                "access_token": "test-secondary-cli-token",
                "expiry_date": future_ms,
                "refresh_token": "test-cli-refresh-must-not-be-used",
            }
        )
        sec_path = self._write_home_file(".gemini/oauth_creds.json", secondary_content)

        result = agy_mod.PROVIDER.collect(ctx)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "cli_file")
        self.assertEqual(
            http.calls[0]["headers"]["Authorization"],
            "Bearer test-secondary-cli-token",
        )
        self.assertEqual(sec_path.read_text(encoding="utf-8"), secondary_content)

    def test_cli_file_expired_does_not_refresh_or_call_api(self) -> None:
        ctx, http = self._make_ctx([])
        past_ms = int(datetime(2026, 12, 14, 18, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
        content = json.dumps(
            {
                "access_token": "test-expired-cli-token",
                "refresh_token": "test-cli-refresh-unused",
                "expiry_date": past_ms,
            }
        )
        path = self._write_home_file(".gemini/oauth_creds.json", content)

        result = agy_mod.PROVIDER.collect(ctx)

        self.assertEqual(result["status"], "auth_expired")
        self.assertEqual(result["source"], "cli_file")
        self.assertEqual(http.calls, [])
        self.assertEqual(path.read_text(encoding="utf-8"), content)

    def test_cli_file_401_never_refreshes_or_writes_file(self) -> None:
        ctx, http = self._make_ctx([HttpResponse(401, {}, "unauthorized")])
        future_ms = int(datetime(2026, 12, 14, 20, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
        content = json.dumps(
            {
                "access_token": "test-cli-token",
                "refresh_token": "test-cli-refresh-unused",
                "expiry_date": future_ms,
            }
        )
        path = self._write_home_file(".gemini/oauth_creds.json", content)

        result = agy_mod.PROVIDER.collect(ctx)

        self.assertEqual(result["status"], "auth_expired")
        self.assertEqual(result["source"], "cli_file")
        # Only the single quota call, zero token refresh calls
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(http.calls[0]["url"], agy_mod.QUOTA_URL)
        self.assertEqual(path.read_text(encoding="utf-8"), content)

    def test_cli_file_missing_and_corrupt_statuses(self) -> None:
        # Neither own login nor CLI files -> not_configured
        ctx, http = self._make_ctx([])
        res = agy_mod.PROVIDER.collect(ctx)
        self.assertEqual(res["status"], "not_configured")
        self.assertEqual(http.calls, [])

        # Corrupt primary and no secondary -> parse_error
        self._write_home_file(
            ".gemini/antigravity-cli/antigravity-oauth-token", '{"no_token": true}'
        )
        res2 = agy_mod.PROVIDER.collect(ctx)
        self.assertEqual(res2["status"], "parse_error")
        self.assertEqual(res2["source"], "cli_file")

    # ------------------------------------------------------------------
    # Local session token estimation
    # ------------------------------------------------------------------
    def test_local_token_estimation_empty_and_no_numeric_tokens_returns_none(self) -> None:
        tokens, method = agy_mod.estimate_local_tokens(self.home_dir, now=FIXED_NOW)
        self.assertIsNone(tokens)
        self.assertIsNone(method)

        # Session file with messages that have no numeric token fields -> still None
        self._write_home_file(
            ".gemini/tmp/proj-a/chats/session-empty.json",
            json.dumps({"messages": [{"type": "user", "content": "hi"}, {"tokens": {}}]}),
        )
        tokens2, method2 = agy_mod.estimate_local_tokens(self.home_dir, now=FIXED_NOW)
        self.assertIsNone(tokens2)
        self.assertIsNone(method2)

    def test_local_token_estimation_session_and_transcript_fixtures(self) -> None:
        self._write_home_file(
            ".gemini/tmp/project-hash/chats/session-2026-12-01.json",
            _load_fixture_text("session_chat.json"),
        )
        # First check session-*.json alone
        tokens, method = agy_mod.estimate_local_tokens(self.home_dir, now=FIXED_NOW)
        self.assertEqual(method, "agy_local_session_logs")
        self.assertEqual(
            tokens,
            {
                "all": {"total_tokens": 2300, "input_tokens": 1500, "output_tokens": 550},
                "last_7_days": {
                    "total_tokens": 900,
                    "input_tokens": 500,
                    "output_tokens": 300,
                },
            },
        )

        # Now also add Antigravity transcript.jsonl fixture
        self._write_home_file(
            ".gemini/antigravity/brain/conv-001/.system_generated/logs/transcript.jsonl",
            _load_fixture_text("transcript.jsonl"),
        )
        # Attach via collect() as well
        ctx, _ = self._make_ctx(
            [HttpResponse(200, {}, _load_fixture_text("quota_with_neon4.json"))]
        )
        ctx.token_store.set(
            "agy",
            {"access_token": "test-tok", "expires_at": "2026-12-14T20:00:00Z"},
        )
        result = agy_mod.PROVIDER.collect(ctx)

        self.assertEqual(result["estimate_method"], "agy_local_session_logs")
        self.assertEqual(
            result["tokens_estimated"],
            {
                # session (2300/1500/550) + transcript recent (520/400/120) + old (280/200/80)
                "all": {"total_tokens": 3100, "input_tokens": 2100, "output_tokens": 750},
                # session recent (900/500/300) + transcript recent (520/400/120)
                "last_7_days": {
                    "total_tokens": 1420,
                    "input_tokens": 900,
                    "output_tokens": 420,
                },
            },
        )

    # ------------------------------------------------------------------
    # Mocked PKCE login flow
    # ------------------------------------------------------------------
    def test_pkce_login_manual_flow(self) -> None:
        token_resp = json.dumps(
            {
                "access_token": "test-logged-in-access",
                "refresh_token": "test-logged-in-refresh",
                "expires_in": 3600,
                "token_type": "Bearer",
                "scope": " ".join(agy_mod.SCOPES),
            }
        )
        ctx, http = self._make_ctx([HttpResponse(200, {}, token_resp)])
        emitted: list[str] = []

        def fake_input(_prompt: str) -> str:
            auth_urls = [m for m in emitted if m.startswith(agy_mod.AUTHORIZE_URL)]
            self.assertEqual(len(auth_urls), 1)
            parsed = urllib.parse.urlparse(auth_urls[0])
            qs = urllib.parse.parse_qs(parsed.query)
            state = qs["state"][0]
            return f"{agy_mod.REDIRECT_URI}?code=test-auth-code-123&state={state}"

        summary = agy_mod.PROVIDER.login(
            ctx,
            manual=True,
            input_fn=fake_input,
            output_fn=emitted.append,
        )

        # Verify authorize URL parameters
        auth_url = [m for m in emitted if m.startswith(agy_mod.AUTHORIZE_URL)][0]
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(auth_url).query)
        self.assertEqual(qs["client_id"], [agy_mod.CLIENT_ID])
        self.assertEqual(qs["redirect_uri"], [agy_mod.REDIRECT_URI])
        self.assertEqual(qs["response_type"], ["code"])
        self.assertEqual(qs["access_type"], ["offline"])
        self.assertEqual(qs["prompt"], ["consent"])
        self.assertEqual(qs["code_challenge_method"], ["S256"])
        for required_scope in agy_mod.SCOPES:
            self.assertIn(required_scope, qs["scope"][0].split())

        # Verify PKCE code_verifier matches code_challenge
        self.assertEqual(len(http.calls), 1)
        form = http.calls[0]["form_body"]
        self.assertEqual(http.calls[0]["url"], agy_mod.TOKEN_URL)
        self.assertEqual(form["grant_type"], "authorization_code")
        self.assertEqual(form["code"], "test-auth-code-123")
        self.assertEqual(form["redirect_uri"], agy_mod.REDIRECT_URI)
        self.assertEqual(form["client_id"], agy_mod.CLIENT_ID)
        self.assertNotIn("client_secret", form)

        expected_challenge = (
            base64.urlsafe_b64encode(
                hashlib.sha256(form["code_verifier"].encode("ascii")).digest()
            )
            .rstrip(b"=")
            .decode("ascii")
        )
        self.assertEqual(qs["code_challenge"][0], expected_challenge)

        # Verify persisted token record and safe return summary
        stored = ctx.token_store.get("agy")
        assert stored is not None
        self.assertEqual(stored["access_token"], "test-logged-in-access")
        self.assertEqual(stored["refresh_token"], "test-logged-in-refresh")
        self.assertEqual(stored["expires_at"], "2026-12-14T19:30:00Z")

        self.assertEqual(summary["provider"], "agy")
        self.assertTrue(summary["logged_in"])
        self.assertTrue(summary["has_refresh_token"])
        self.assertNotIn("access_token", summary)
        self.assertNotIn("refresh_token", summary)

    def test_pkce_login_manual_state_mismatch_raises(self) -> None:
        ctx, http = self._make_ctx([])
        with self.assertRaises(ValueError):
            agy_mod.PROVIDER.login(
                ctx,
                manual=True,
                input_fn=lambda _p: f"{agy_mod.REDIRECT_URI}?code=abc&state=wrong-state",
                output_fn=lambda _m: None,
            )
        self.assertEqual(http.calls, [])

    def test_pkce_login_loopback_callback_and_browser_open(self) -> None:
        token_resp = json.dumps(
            {
                "access_token": "test-loopback-access",
                "refresh_token": "test-loopback-refresh",
                "expires_in": 3600,
            }
        )
        ctx, http = self._make_ctx([HttpResponse(200, {}, token_resp)])
        opened_urls: list[str] = []

        def fake_wait(
            host: str,
            port: int,
            expected_path: str,
            expected_state: Optional[str],
            timeout: float = 180.0,
            *,
            on_ready: Any = None,
        ) -> tuple[str, Optional[str]]:
            self.assertEqual(host, "localhost")
            self.assertEqual(port, 51121)
            self.assertEqual(expected_path, "/oauth-callback")
            self.assertTrue(expected_state)
            if on_ready is not None:
                on_ready(port)
            return "test-loopback-code", expected_state

        with mock.patch.object(agy_mod, "wait_for_oauth_callback", side_effect=fake_wait):
            summary = agy_mod.PROVIDER.login(
                ctx,
                manual=False,
                device_auth=False,
                output_fn=lambda _m: None,
                open_browser_fn=opened_urls.append,
            )

        self.assertTrue(summary["logged_in"])
        self.assertEqual(len(opened_urls), 1)
        self.assertTrue(opened_urls[0].startswith(agy_mod.AUTHORIZE_URL))
        self.assertEqual(http.calls[0]["form_body"]["code"], "test-loopback-code")

    def test_pkce_login_device_auth_uses_manual_fallback(self) -> None:
        token_resp = json.dumps(
            {"access_token": "test-device-fallback-access", "expires_in": 3600}
        )
        ctx, _http = self._make_ctx([HttpResponse(200, {}, token_resp)])
        emitted: list[str] = []

        summary = agy_mod.PROVIDER.login(
            ctx,
            device_auth=True,
            input_fn=lambda _p: "bare-auth-code-xyz",
            output_fn=emitted.append,
        )

        self.assertTrue(summary["logged_in"])
        self.assertFalse(summary["has_refresh_token"])
        self.assertTrue(any("manual" in line.lower() for line in emitted))

    # ------------------------------------------------------------------
    # auth_status
    # ------------------------------------------------------------------
    def test_auth_status_non_secret_summary(self) -> None:
        ctx, _ = self._make_ctx([])
        st0 = agy_mod.PROVIDER.auth_status(ctx)
        self.assertEqual(
            st0,
            {
                "provider": "agy",
                "supports_login": True,
                "own_login": False,
                "cli_file_present": False,
                "backend": "file",
            },
        )

        ctx.token_store.set("agy", {"access_token": "secret-tok-123"})
        self._write_home_file(".gemini/oauth_creds.json", '{"access_token": "cli-tok"}')
        st1 = agy_mod.PROVIDER.auth_status(ctx)
        self.assertTrue(st1["own_login"])
        self.assertTrue(st1["cli_file_present"])
        self.assertNotIn("secret-tok-123", json.dumps(st1))
        self.assertNotIn("cli-tok", json.dumps(st1))


if __name__ == "__main__":
    unittest.main()
