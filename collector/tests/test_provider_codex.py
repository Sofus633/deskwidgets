"""Offline unit tests for the Codex (OpenAI / ChatGPT) provider."""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import unittest
import urllib.parse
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
from agent_usage_collect.providers import (  # noqa: E402
    CollectorContext,
    get_provider,
)
from agent_usage_collect.providers import codex as codex_mod  # noqa: E402
from agent_usage_collect.tokens import TokenStore  # noqa: E402

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "codex"
FIXED_NOW = datetime(2026, 12, 14, 18, 30, 0, tzinfo=timezone.utc)


def _make_fake_jwt(payload: dict[str, Any]) -> str:
    """Build a synthetic unsigned JWT at runtime for offline unit tests."""
    header_b64 = (
        base64.urlsafe_b64encode(
            json.dumps({"alg": "none", "typ": "JWT"}).encode("utf-8")
        )
        .rstrip(b"=")
        .decode("ascii")
    )
    payload_b64 = (
        base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8"))
        .rstrip(b"=")
        .decode("ascii")
    )
    return f"{header_b64}.{payload_b64}.fake_sig"


class FakeHttpClient:
    """Deterministic offline HTTP client recording every request."""

    def __init__(self, responses: Optional[list[Any]] = None) -> None:
        self.responses: list[Any] = list(responses or [])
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
                "method": method.upper(),
                "url": url,
                "headers": dict(headers) if headers else {},
                "json_body": json_body,
                "form_body": dict(form_body) if form_body is not None else None,
                "timeout": timeout,
            }
        )
        if not self.responses:
            raise AssertionError(f"Unexpected HTTP call: {method} {url}")
        nxt = self.responses.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


class CodexProviderTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.home_dir = self.tmp_root / "home"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.config_dir = self.home_dir / ".config" / "agent-usage"
        self.state_dir = self.home_dir / ".local" / "state" / "agent-usage"
        self.env = {"AGENT_USAGE_DISABLE_KEYRING": "1"}
        self.token_store = TokenStore(self.config_dir, use_keyring=False, env=self.env)
        self.config = CollectorConfig(
            device="test-device",
            config_dir=self.config_dir,
            state_dir=self.state_dir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def make_ctx(
        self,
        http_client: Optional[FakeHttpClient] = None,
        now: datetime = FIXED_NOW,
    ) -> CollectorContext:
        return CollectorContext(
            config=self.config,
            token_store=self.token_store,
            http_client=http_client or FakeHttpClient(),  # type: ignore[arg-type]
            home_dir=self.home_dir,
            env=dict(self.env),
            now=now,
        )

    def read_fixture(self, name: str) -> str:
        return (FIXTURES_DIR / name).read_text(encoding="utf-8")

    def install_session_fixture(
        self,
        fixture_name: str,
        rel_path: str,
        mtime: Optional[float] = None,
    ) -> Path:
        dest = self.home_dir / ".codex" / "sessions" / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(self.read_fixture(fixture_name), encoding="utf-8")
        if mtime is not None:
            os.utime(dest, (mtime, mtime))
        return dest


class TestCodexRegistrationAndParsers(CodexProviderTestBase):
    def test_provider_registry_exports_codex(self) -> None:
        provider = get_provider("codex")
        self.assertIs(provider, codex_mod.PROVIDER)
        self.assertEqual(provider.name, "codex")
        self.assertTrue(provider.supports_login)

    def test_extract_account_id_from_id_and_access_jwt(self) -> None:
        id_jwt = _make_fake_jwt(
            {
                "sub": "user-fixture",
                "https://api.openai.com/auth": {
                    "chatgpt_account_id": "acct-from-id-token"
                },
            }
        )
        access_jwt = _make_fake_jwt(
            {
                "https://api.openai.com/auth": {
                    "chatgpt_account_id": "acct-from-access-token"
                }
            }
        )
        self.assertEqual(
            codex_mod.extract_account_id(id_token=id_jwt, access_token=access_jwt),
            "acct-from-id-token",
        )
        self.assertEqual(
            codex_mod.extract_account_id(id_token="not-a-jwt", access_token=access_jwt),
            "acct-from-access-token",
        )
        self.assertIsNone(codex_mod.extract_account_id(id_token="", access_token="bad"))


class TestCodexLiveAndRefresh(CodexProviderTestBase):
    def test_own_login_wham_ok_with_both_windows_plan_credits(self) -> None:
        self.token_store.set(
            "codex",
            {
                "access_token": "own-access-valid",
                "refresh_token": "own-refresh-valid",
                "account_id": "acct-own-123",
                "expires_at": int(FIXED_NOW.timestamp()) + 3600,
            },
        )
        http = FakeHttpClient(
            [HttpResponse(200, {}, self.read_fixture("wham_usage_ok.json"))]
        )
        ctx = self.make_ctx(http)

        result = codex_mod.PROVIDER.collect(ctx)

        self.assertEqual(result["provider"], "codex")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "own_login")
        self.assertEqual(result["plan"], "plus")
        self.assertEqual(
            result["credits"],
            {"has_credits": True, "unlimited": False, "balance": "12.50"},
        )
        self.assertIsNone(result["tokens_estimated"])
        self.assertIsNone(result["estimate_method"])
        self.assertEqual(
            result["windows"],
            [
                {
                    "label": "primary",
                    "used_percent": 27.5,
                    "window_minutes": 300,
                    "resets_at": "2026-12-14T21:00:00Z",
                },
                {
                    "label": "secondary",
                    "used_percent": 61.25,
                    "window_minutes": 10080,
                    "resets_at": "2026-12-17T18:30:00Z",
                },
            ],
        )
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(http.calls[0]["method"], "GET")
        self.assertEqual(http.calls[0]["url"], codex_mod.WHAM_URL)
        self.assertEqual(
            http.calls[0]["headers"]["Authorization"], "Bearer own-access-valid"
        )
        self.assertEqual(
            http.calls[0]["headers"]["ChatGPT-Account-Id"], "acct-own-123"
        )

    def test_own_login_wham_primary_only_secondary_null(self) -> None:
        self.token_store.set(
            "codex",
            {
                "access_token": "own-access-primary-only",
                "account_id": "acct-own-456",
                "expires_at": int(FIXED_NOW.timestamp()) + 3600,
            },
        )
        http = FakeHttpClient(
            [HttpResponse(200, {}, self.read_fixture("wham_usage_primary_only.json"))]
        )
        result = codex_mod.PROVIDER.collect(self.make_ctx(http))

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "own_login")
        self.assertEqual(result["plan"], "free")
        self.assertEqual(len(result["windows"]), 1)
        self.assertEqual(result["windows"][0]["label"], "primary")
        self.assertEqual(result["windows"][0]["used_percent"], 80.0)
        self.assertEqual(result["windows"][0]["window_minutes"], 300)

    def test_proactive_refresh_and_token_rotation_when_expired(self) -> None:
        self.token_store.set(
            "codex",
            {
                "access_token": "expired-access-token",
                "refresh_token": "old-refresh-token",
                "account_id": "acct-old",
                "expires_at": int(FIXED_NOW.timestamp()) - 10,
                "auth_method": "pkce",
            },
        )
        new_id_jwt = _make_fake_jwt(
            {
                "https://api.openai.com/auth": {
                    "chatgpt_account_id": "acct-rotated-999"
                }
            }
        )
        refresh_resp = HttpResponse(
            200,
            {},
            json.dumps(
                {
                    "access_token": "rotated-access-token",
                    "refresh_token": "rotated-refresh-token",
                    "id_token": new_id_jwt,
                    "expires_in": 7200,
                }
            ),
        )
        wham_resp = HttpResponse(200, {}, self.read_fixture("wham_usage_ok.json"))
        http = FakeHttpClient([refresh_resp, wham_resp])

        result = codex_mod.PROVIDER.collect(self.make_ctx(http))

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "own_login")
        self.assertEqual(len(http.calls), 2)

        # Verify refresh request uses JSON body with expected fields.
        refresh_call = http.calls[0]
        self.assertEqual(refresh_call["method"], "POST")
        self.assertEqual(refresh_call["url"], codex_mod.TOKEN_URL)
        self.assertIsNone(refresh_call["form_body"])
        self.assertEqual(
            refresh_call["json_body"],
            {
                "client_id": codex_mod.CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": "old-refresh-token",
                "scope": "openid profile email",
            },
        )

        # Verify wham call uses rotated token + rotated account_id.
        wham_call = http.calls[1]
        self.assertEqual(
            wham_call["headers"]["Authorization"], "Bearer rotated-access-token"
        )
        self.assertEqual(
            wham_call["headers"]["ChatGPT-Account-Id"], "acct-rotated-999"
        )

        # Verify persisted tokens were rotated in TokenStore.
        saved = self.token_store.get("codex")
        self.assertIsNotNone(saved)
        assert saved is not None
        self.assertEqual(saved["access_token"], "rotated-access-token")
        self.assertEqual(saved["refresh_token"], "rotated-refresh-token")
        self.assertEqual(saved["account_id"], "acct-rotated-999")
        self.assertEqual(saved["expires_at"], int(FIXED_NOW.timestamp()) + 7200)

    def test_reactive_refresh_on_401_then_retry_wham(self) -> None:
        self.token_store.set(
            "codex",
            {
                "access_token": "stale-access-token",
                "refresh_token": "valid-refresh-token",
                "account_id": "acct-stable",
                "expires_at": int(FIXED_NOW.timestamp()) + 3600,
            },
        )
        http = FakeHttpClient(
            [
                HttpResponse(401, {}, '{"detail":"token expired"}'),
                HttpResponse(
                    200,
                    {},
                    json.dumps(
                        {
                            "access_token": "fresh-access-token",
                            "refresh_token": "fresh-refresh-token",
                            "expires_in": 3600,
                        }
                    ),
                ),
                HttpResponse(200, {}, self.read_fixture("wham_usage_ok.json")),
            ]
        )

        result = codex_mod.PROVIDER.collect(self.make_ctx(http))

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "own_login")
        self.assertEqual(len(http.calls), 3)
        self.assertEqual(http.calls[0]["url"], codex_mod.WHAM_URL)
        self.assertEqual(http.calls[1]["url"], codex_mod.TOKEN_URL)
        self.assertEqual(http.calls[2]["url"], codex_mod.WHAM_URL)
        self.assertEqual(
            http.calls[2]["headers"]["Authorization"], "Bearer fresh-access-token"
        )
        saved = self.token_store.get("codex")
        assert saved is not None
        self.assertEqual(saved["refresh_token"], "fresh-refresh-token")
        self.assertEqual(saved["account_id"], "acct-stable")

    def test_403_on_own_login_does_not_refresh_and_returns_auth_expired(self) -> None:
        self.token_store.set(
            "codex",
            {
                "access_token": "forbidden-access-token",
                "refresh_token": "do-not-burn-refresh",
                "account_id": "acct-forbidden",
                "expires_at": int(FIXED_NOW.timestamp()) + 3600,
            },
        )
        http = FakeHttpClient([HttpResponse(403, {}, '{"detail":"forbidden"}')])

        result = codex_mod.PROVIDER.collect(self.make_ctx(http))

        self.assertEqual(result["status"], "auth_expired")
        self.assertEqual(result["source"], "own_login")
        self.assertEqual(len(http.calls), 1)


class TestCodexFallbacksAndLocalTokens(CodexProviderTestBase):
    def test_cli_file_fallback_read_only_and_never_refreshes(self) -> None:
        auth_path = self.home_dir / ".codex" / "auth.json"
        auth_path.parent.mkdir(parents=True, exist_ok=True)
        original_content = self.read_fixture("cli_auth_valid.json")
        auth_path.write_text(original_content, encoding="utf-8")

        http = FakeHttpClient(
            [HttpResponse(200, {}, self.read_fixture("wham_usage_ok.json"))]
        )
        result = codex_mod.PROVIDER.collect(self.make_ctx(http))

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "cli_file")
        self.assertEqual(len(result["windows"]), 2)
        self.assertEqual(
            http.calls[0]["headers"]["Authorization"],
            "Bearer fixture-cli-placeholder-value",
        )
        self.assertEqual(
            http.calls[0]["headers"]["ChatGPT-Account-Id"],
            "acct-fixture-placeholder-001",
        )
        self.assertEqual(auth_path.read_text(encoding="utf-8"), original_content)

        # On 401 with cli_file, must NOT refresh and must NOT modify auth.json.
        http_401 = FakeHttpClient([HttpResponse(401, {}, '{"error":"unauthorized"}')])
        res_401 = codex_mod.PROVIDER.collect(self.make_ctx(http_401))
        self.assertEqual(res_401["status"], "auth_expired")
        self.assertEqual(res_401["source"], "cli_file")
        self.assertEqual(len(http_401.calls), 1)
        self.assertEqual(auth_path.read_text(encoding="utf-8"), original_content)

    def test_sessions_fallback_selects_newest_file_and_skips_corrupt_lines(self) -> None:
        self.install_session_fixture(
            "session_old.jsonl", "2026/12/01/rollout-old.jsonl", mtime=1796140800
        )
        self.install_session_fixture(
            "session_recent.jsonl", "2026/12/13/rollout-recent.jsonl", mtime=1797153000
        )
        # Newest file has token usage only (no rate_limits) -> must fall through to recent!
        self.install_session_fixture(
            "session_last_usage_only.jsonl",
            "2026/12/14/rollout-no-limits.jsonl",
            mtime=1797240000,
        )

        result = codex_mod.PROVIDER.collect(self.make_ctx(FakeHttpClient()))

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "sessions_fallback")
        self.assertEqual(
            result["windows"],
            [
                {
                    "label": "primary",
                    "used_percent": 18.5,
                    "window_minutes": 300,
                    "resets_at": "2026-12-13T14:00:00Z",
                },
                {
                    "label": "secondary",
                    "used_percent": 35.0,
                    "window_minutes": 10080,
                    "resets_at": "2026-12-18T13:20:00Z",
                },
            ],
        )

    def test_live_failure_falls_back_to_sessions_when_present(self) -> None:
        self.token_store.set(
            "codex",
            {
                "access_token": "own-access-neterr",
                "account_id": "acct-neterr",
                "expires_at": int(FIXED_NOW.timestamp()) + 3600,
            },
        )
        self.install_session_fixture(
            "session_recent.jsonl", "2026/12/13/rollout-recent.jsonl", mtime=1797153000
        )
        http = FakeHttpClient([HttpTransportError("connection refused")])

        result = codex_mod.PROVIDER.collect(self.make_ctx(http))

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "sessions_fallback")
        self.assertIn("network_error", result.get("note", ""))
        self.assertEqual(len(result["windows"]), 2)

    def test_local_token_estimation_all_and_last_7_days_without_double_counting(
        self,
    ) -> None:
        self.install_session_fixture(
            "session_recent.jsonl", "2026/12/13/rollout-recent.jsonl", mtime=1797153000
        )
        self.install_session_fixture(
            "session_old.jsonl", "2026/12/01/rollout-old.jsonl", mtime=1796140800
        )
        self.install_session_fixture(
            "session_last_usage_only.jsonl",
            "2026/12/12/rollout-last-only.jsonl",
            mtime=1797087900,
        )

        result = codex_mod.PROVIDER.collect(self.make_ctx(FakeHttpClient()))

        self.assertEqual(result["estimate_method"], "codex_sessions_jsonl")
        self.assertEqual(
            result["tokens_estimated"],
            {
                "all": {
                    "total_tokens": 3200 + 5000 + 1250,
                    "input_tokens": 2600 + 4000 + 1000,
                    "output_tokens": 600 + 1000 + 250,
                },
                "last_7_days": {
                    "total_tokens": 3200 + 1250,
                    "input_tokens": 2600 + 1000,
                    "output_tokens": 600 + 250,
                },
            },
        )

    def test_local_token_estimation_empty_or_no_counts_returns_none(self) -> None:
        # Case 1: no sessions directory at all -> None
        res_empty = codex_mod.PROVIDER.collect(self.make_ctx(FakeHttpClient()))
        self.assertEqual(res_empty["status"], "not_configured")
        self.assertIsNone(res_empty["tokens_estimated"])
        self.assertIsNone(res_empty["estimate_method"])

        # Case 2: session file exists but has no numeric token counts -> None
        no_tok = self.home_dir / ".codex" / "sessions" / "2026" / "empty.jsonl"
        no_tok.parent.mkdir(parents=True, exist_ok=True)
        no_tok.write_text(
            '{"timestamp":"2026-12-14T10:00:00Z","type":"session_meta"}\n',
            encoding="utf-8",
        )
        res_no_tok = codex_mod.PROVIDER.collect(self.make_ctx(FakeHttpClient()))
        self.assertIsNone(res_no_tok["tokens_estimated"])
        self.assertIsNone(res_no_tok["estimate_method"])

    def test_local_token_estimation_cross_7_day_boundary_session(self) -> None:
        cross_file = self.home_dir / ".codex" / "sessions" / "2026" / "cross.jsonl"
        cross_file.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps(
                {
                    "timestamp": "2026-12-01T10:00:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 1000,
                                "output_tokens": 200,
                                "total_tokens": 1200,
                            }
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "timestamp": "2026-12-13T10:00:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 2500,
                                "output_tokens": 500,
                                "total_tokens": 3000,
                            }
                        },
                    },
                }
            ),
        ]
        cross_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

        result = codex_mod.PROVIDER.collect(self.make_ctx(FakeHttpClient()))
        self.assertEqual(
            result["tokens_estimated"],
            {
                "all": {
                    "total_tokens": 3000,
                    "input_tokens": 2500,
                    "output_tokens": 500,
                },
                "last_7_days": {
                    "total_tokens": 1800,
                    "input_tokens": 1500,
                    "output_tokens": 300,
                },
            },
        )


class TestCodexLoginFlows(CodexProviderTestBase):
    def test_pkce_login_loopback_callback_mocked(self) -> None:
        id_jwt = _make_fake_jwt(
            {
                "https://api.openai.com/auth": {
                    "chatgpt_account_id": "acct-pkce-login-001"
                }
            }
        )
        http = FakeHttpClient(
            [
                HttpResponse(
                    200,
                    {},
                    json.dumps(
                        {
                            "access_token": "pkce-access-token",
                            "refresh_token": "pkce-refresh-token",
                            "id_token": id_jwt,
                            "expires_in": 3600,
                        }
                    ),
                )
            ]
        )
        opened_urls: list[str] = []
        outputs: list[str] = []

        def fake_wait(
            host: str,
            port: int,
            expected_path: str,
            expected_state: Optional[str],
            timeout: float = 180.0,
            *,
            on_ready: Any = None,
        ) -> tuple[str, Optional[str]]:
            self.assertEqual(host, "127.0.0.1")
            self.assertEqual(port, 1455)
            self.assertEqual(expected_path, "/auth/callback")
            self.assertIsNotNone(expected_state)
            if on_ready is not None:
                on_ready(port)
            return "pkce-auth-code-xyz", expected_state

        summary = codex_mod.PROVIDER.login(
            self.make_ctx(http),
            device_auth=False,
            manual=False,
            output_fn=outputs.append,
            open_browser_fn=opened_urls.append,
            callback_wait_fn=fake_wait,
        )

        # Verify authorize URL parameters.
        self.assertEqual(len(opened_urls), 1)
        parsed = urllib.parse.urlparse(opened_urls[0])
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "auth.openai.com")
        self.assertEqual(parsed.path, "/oauth/authorize")
        qs = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(qs["response_type"], ["code"])
        self.assertEqual(qs["client_id"], [codex_mod.CLIENT_ID])
        self.assertEqual(qs["redirect_uri"], ["http://localhost:1455/auth/callback"])
        self.assertEqual(qs["scope"], ["openid profile email offline_access"])
        self.assertEqual(qs["code_challenge_method"], ["S256"])
        self.assertEqual(qs["id_token_add_organizations"], ["true"])
        self.assertEqual(qs["codex_cli_simplified_flow"], ["true"])
        self.assertEqual(qs["originator"], ["codex_cli_rs"])
        self.assertTrue(qs["state"][0])

        # Verify token exchange request uses form-encoded body with valid PKCE verifier.
        self.assertEqual(len(http.calls), 1)
        exchange = http.calls[0]
        self.assertEqual(exchange["method"], "POST")
        self.assertEqual(exchange["url"], codex_mod.TOKEN_URL)
        self.assertIsNone(exchange["json_body"])
        form = exchange["form_body"]
        assert form is not None
        self.assertEqual(form["grant_type"], "authorization_code")
        self.assertEqual(form["code"], "pkce-auth-code-xyz")
        self.assertEqual(form["redirect_uri"], "http://localhost:1455/auth/callback")
        self.assertEqual(form["client_id"], codex_mod.CLIENT_ID)
        self.assertEqual(
            generate_code_challenge(form["code_verifier"]),
            qs["code_challenge"][0],
        )

        # Verify stored record and safe non-secret summary.
        saved = self.token_store.get("codex")
        assert saved is not None
        self.assertEqual(saved["access_token"], "pkce-access-token")
        self.assertEqual(saved["refresh_token"], "pkce-refresh-token")
        self.assertEqual(saved["account_id"], "acct-pkce-login-001")
        self.assertEqual(saved["auth_method"], "pkce")

        summary_json = json.dumps(summary)
        self.assertEqual(summary["status"], "ok")
        self.assertTrue(summary["account_id_present"])
        self.assertTrue(summary["has_refresh_token"])
        self.assertNotIn("pkce-access-token", summary_json)
        self.assertNotIn("pkce-refresh-token", summary_json)
        self.assertNotIn("acct-pkce-login-001", summary_json)

    def test_pkce_login_manual_paste_and_state_validation(self) -> None:
        outputs: list[str] = []
        access_jwt = _make_fake_jwt(
            {
                "https://api.openai.com/auth": {
                    "chatgpt_account_id": "acct-manual-002"
                }
            }
        )
        http = FakeHttpClient(
            [
                HttpResponse(
                    200,
                    {},
                    json.dumps(
                        {
                            "access_token": access_jwt,
                            "refresh_token": "manual-refresh",
                            "expires_in": 1800,
                        }
                    ),
                )
            ]
        )

        def fake_input(_prompt: str) -> str:
            auth_url = next(line for line in outputs if line.startswith("https://"))
            state = urllib.parse.parse_qs(urllib.parse.urlparse(auth_url).query)[
                "state"
            ][0]
            return f"http://localhost:1455/auth/callback?code=manual-code-123&state={state}"

        summary = codex_mod.PROVIDER.login(
            self.make_ctx(http),
            manual=True,
            input_fn=fake_input,
            output_fn=outputs.append,
        )
        self.assertEqual(summary["status"], "ok")
        saved = self.token_store.get("codex")
        assert saved is not None
        self.assertEqual(saved["account_id"], "acct-manual-002")

        # Mismatched state must raise ValueError.
        with self.assertRaises(ValueError):
            codex_mod.PROVIDER.login(
                self.make_ctx(FakeHttpClient()),
                manual=True,
                input_fn=lambda _p: "http://localhost:1455/auth/callback?code=c&state=wrong-state",
                output_fn=lambda _m: None,
            )

    def test_device_code_login_polls_and_exchanges(self) -> None:
        id_jwt = _make_fake_jwt(
            {
                "https://api.openai.com/auth": {
                    "chatgpt_account_id": "acct-device-003"
                }
            }
        )
        http = FakeHttpClient(
            [
                HttpResponse(
                    200,
                    {},
                    json.dumps(
                        {
                            "device_auth_id": "dev-auth-id-1",
                            "user_code": "ABCD-1234",
                            "interval": 2,
                            "expires_in": 300,
                        }
                    ),
                ),
                HttpResponse(404, {}, '{"error":"authorization_pending"}'),
                HttpResponse(403, {}, '{"error":"authorization_pending"}'),
                HttpResponse(
                    200,
                    {},
                    json.dumps(
                        {
                            "authorization_code": "dev-code-777",
                            "code_verifier": "dev-verifier-777",
                        }
                    ),
                ),
                HttpResponse(
                    200,
                    {},
                    json.dumps(
                        {
                            "access_token": "device-access-token",
                            "refresh_token": "device-refresh-token",
                            "id_token": id_jwt,
                            "expires_in": 3600,
                        }
                    ),
                ),
            ]
        )
        outputs: list[str] = []
        sleeps: list[float] = []

        summary = codex_mod.PROVIDER.login(
            self.make_ctx(http),
            device_auth=True,
            output_fn=outputs.append,
            sleep_fn=sleeps.append,
        )

        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["auth_method"], "device_auth")
        self.assertTrue(summary["account_id_present"])
        self.assertEqual(sleeps, [2.0, 2.0])
        joined_out = "\n".join(outputs)
        self.assertIn("https://auth.openai.com/codex/device", joined_out)
        self.assertIn("ABCD-1234", joined_out)

        # Verify sequence of HTTP calls.
        self.assertEqual(len(http.calls), 5)
        self.assertEqual(http.calls[0]["url"], codex_mod.DEVICE_USERCODE_URL)
        self.assertEqual(
            http.calls[0]["json_body"], {"client_id": codex_mod.CLIENT_ID}
        )
        self.assertEqual(http.calls[1]["url"], codex_mod.DEVICE_TOKEN_URL)
        self.assertEqual(
            http.calls[1]["json_body"],
            {"device_auth_id": "dev-auth-id-1", "user_code": "ABCD-1234"},
        )
        exchange_call = http.calls[4]
        self.assertEqual(exchange_call["url"], codex_mod.TOKEN_URL)
        self.assertEqual(
            exchange_call["form_body"],
            {
                "grant_type": "authorization_code",
                "code": "dev-code-777",
                "redirect_uri": "https://auth.openai.com/deviceauth/callback",
                "client_id": codex_mod.CLIENT_ID,
                "code_verifier": "dev-verifier-777",
            },
        )

        saved = self.token_store.get("codex")
        assert saved is not None
        self.assertEqual(saved["account_id"], "acct-device-003")
        self.assertEqual(saved["access_token"], "device-access-token")

    def test_device_code_login_timeout(self) -> None:
        http = FakeHttpClient(
            [
                HttpResponse(
                    200,
                    {},
                    json.dumps(
                        {
                            "device_auth_id": "dev-timeout",
                            "user_code": "TIME-OUT1",
                            "interval": 5,
                            "expires_in": 5,
                        }
                    ),
                ),
                HttpResponse(404, {}, "{}"),
                HttpResponse(404, {}, "{}"),
            ]
        )
        with self.assertRaises(TimeoutError):
            codex_mod.PROVIDER.login(
                self.make_ctx(http),
                device_auth=True,
                output_fn=lambda _m: None,
                sleep_fn=lambda _s: None,
            )


class TestCodexErrorsAndAuthStatus(CodexProviderTestBase):
    def test_error_statuses_and_secret_redaction(self) -> None:
        secret_tok = "super-secret-codex-token-987654321"
        self.token_store.set(
            "codex",
            {
                "access_token": secret_tok,
                "account_id": "acct-err-test",
                "expires_at": int(FIXED_NOW.timestamp()) + 3600,
            },
        )

        # HTTP 500 -> network_error
        res_500 = codex_mod.PROVIDER.collect(
            self.make_ctx(FakeHttpClient([HttpResponse(500, {}, "internal error")]))
        )
        self.assertEqual(res_500["status"], "network_error")
        self.assertNotIn(secret_tok, json.dumps(res_500))

        # HttpTransportError -> network_error with redaction
        res_net = codex_mod.PROVIDER.collect(
            self.make_ctx(
                FakeHttpClient(
                    [HttpTransportError(f"failed with token {secret_tok}")]
                )
            )
        )
        self.assertEqual(res_net["status"], "network_error")
        self.assertNotIn(secret_tok, json.dumps(res_net))

        # Bad JSON -> parse_error
        res_bad_json = codex_mod.PROVIDER.collect(
            self.make_ctx(FakeHttpClient([HttpResponse(200, {}, "not-json{")]))
        )
        self.assertEqual(res_bad_json["status"], "parse_error")

        # Valid JSON missing windows -> parse_error
        res_no_win = codex_mod.PROVIDER.collect(
            self.make_ctx(
                FakeHttpClient(
                    [HttpResponse(200, {}, self.read_fixture("wham_usage_invalid.json"))]
                )
            )
        )
        self.assertEqual(res_no_win["status"], "parse_error")

    def test_auth_status_non_secret_summary(self) -> None:
        ctx = self.make_ctx()
        st_empty = codex_mod.PROVIDER.auth_status(ctx)
        self.assertEqual(
            st_empty,
            {
                "provider": "codex",
                "supports_login": True,
                "own_login": False,
                "cli_file_present": False,
                "sessions_present": False,
                "backend": "file",
            },
        )

        self.token_store.set(
            "codex",
            {
                "access_token": "secret-should-not-appear",
                "refresh_token": "secret-refresh-should-not-appear",
                "account_id": "acct-should-not-appear",
            },
        )
        auth_path = self.home_dir / ".codex" / "auth.json"
        auth_path.parent.mkdir(parents=True, exist_ok=True)
        auth_path.write_text(self.read_fixture("cli_auth_valid.json"), encoding="utf-8")
        self.install_session_fixture(
            "session_recent.jsonl", "2026/12/13/rollout.jsonl"
        )

        st_full = codex_mod.PROVIDER.auth_status(ctx)
        self.assertEqual(
            st_full,
            {
                "provider": "codex",
                "supports_login": True,
                "own_login": True,
                "cli_file_present": True,
                "sessions_present": True,
                "backend": "file",
            },
        )
        serialized = json.dumps(st_full)
        self.assertNotIn("secret-should-not-appear", serialized)
        self.assertNotIn("secret-refresh-should-not-appear", serialized)
        self.assertNotIn("acct-should-not-appear", serialized)


if __name__ == "__main__":
    unittest.main()
