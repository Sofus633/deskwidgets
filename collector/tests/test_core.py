"""Unit tests for agent_usage_collect core library and CLI (strictly offline)."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import http.server
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from unittest import mock

COLLECTOR_DIR = Path(__file__).resolve().parent.parent
if str(COLLECTOR_DIR) not in sys.path:
    sys.path.insert(0, str(COLLECTOR_DIR))

from agent_usage_collect import __version__  # noqa: E402
from agent_usage_collect import cli  # noqa: E402
from agent_usage_collect.config import (  # noqa: E402
    DEFAULT_PROVIDERS,
    DEFAULT_WEBHOOK_URL,
    CollectorConfig,
    load_config,
    load_webhook_secret,
)
from agent_usage_collect.http_client import (  # noqa: E402
    HttpClient,
    HttpResponse,
    HttpTransportError,
)
from agent_usage_collect.normalizer import (  # noqa: E402
    VALID_SOURCES,
    VALID_STATUSES,
    build_provider_result,
    build_report,
    build_window,
    clamp_percent,
    normalize_reset_time,
    parse_timestamp_utc,
    utc_now_iso,
)
from agent_usage_collect.oauth import (  # noqa: E402
    decode_jwt_payload,
    generate_code_challenge,
    generate_code_verifier,
    generate_state,
    is_token_expired,
    parse_manual_callback_input,
    wait_for_oauth_callback,
)
from agent_usage_collect.providers import (  # noqa: E402
    CollectorContext,
    Provider,
    get_provider,
    list_provider_names,
)
from agent_usage_collect.redact import REDACTED, redact_secrets  # noqa: E402
from agent_usage_collect.tokens import TokenStore  # noqa: E402
from agent_usage_collect.webhook import send_report  # noqa: E402


class _MockServer(http.server.HTTPServer):
    allow_reuse_address = True

    def __init__(self, handler_cls: type[http.server.BaseHTTPRequestHandler]) -> None:
        self.received: list[dict[str, Any]] = []
        self.responses: list[tuple[int, str, str]] = []
        super().__init__(("127.0.0.1", 0), handler_cls)


class _MockHandler(http.server.BaseHTTPRequestHandler):
    server: _MockServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
        self.server.received.append(
            {
                "method": self.command,
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body,
            }
        )
        if self.server.responses:
            status, content_type, resp_body = self.server.responses.pop(0)
        else:
            status, content_type, resp_body = (200, "application/json", '{"ok": true}')
        encoded = resp_body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:  # noqa: N802
        self._handle()

    def do_POST(self) -> None:  # noqa: N802
        self._handle()


@contextlib.contextmanager
def run_mock_http_server(
    responses: Optional[list[tuple[int, str, str]]] = None,
):
    server = _MockServer(_MockHandler)
    if responses:
        server.responses = list(responses)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield f"http://{host}:{port}", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class TestConfig(unittest.TestCase):
    def test_defaults_and_env_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            cfg = load_config(home_dir=home, env={})
            self.assertEqual(cfg.config_dir, home / ".config" / "agent-usage")
            self.assertEqual(cfg.state_dir, home / ".local" / "state" / "agent-usage")
            self.assertEqual(cfg.webhook_url, DEFAULT_WEBHOOK_URL)
            self.assertEqual(cfg.interval_minutes, 30)
            self.assertEqual(cfg.providers, DEFAULT_PROVIDERS)
            self.assertEqual(cfg.device, socket.gethostname())

            xdg_env = {
                "XDG_CONFIG_HOME": str(Path(tmp) / "xdg-cfg"),
                "XDG_STATE_HOME": str(Path(tmp) / "xdg-state"),
            }
            cfg_xdg = load_config(home_dir=home, env=xdg_env)
            self.assertEqual(cfg_xdg.config_dir, Path(tmp) / "xdg-cfg" / "agent-usage")
            self.assertEqual(cfg_xdg.state_dir, Path(tmp) / "xdg-state" / "agent-usage")

            explicit_dir = Path(tmp) / "custom-cfg"
            explicit_state = Path(tmp) / "custom-state"
            explicit_dir.mkdir()
            (explicit_dir / "config.json").write_text(
                json.dumps(
                    {
                        "device": "from-file",
                        "webhook_url": "http://127.0.0.1:9999/from-file",
                        "interval_minutes": 15,
                        "providers": ["codex", "claude"],
                        "provider_options": {"agy": {"alias": True}},
                    }
                ),
                encoding="utf-8",
            )
            env_override = {
                "AGENT_USAGE_CONFIG_DIR": str(explicit_dir),
                "AGENT_USAGE_STATE_DIR": str(explicit_state),
                "AGENT_USAGE_WEBHOOK_URL": "http://127.0.0.1:9999/from-env",
            }
            cfg_file = load_config(home_dir=home, env=env_override)
            self.assertEqual(cfg_file.device, "from-file")
            self.assertEqual(cfg_file.webhook_url, "http://127.0.0.1:9999/from-env")
            self.assertEqual(cfg_file.interval_minutes, 15)
            self.assertEqual(cfg_file.providers, ("codex", "claude"))
            self.assertEqual(cfg_file.provider_options, {"agy": {"alias": True}})

            cfg_cli = load_config(
                cli_device="from-cli", home_dir=home, env=env_override
            )
            self.assertEqual(cfg_cli.device, "from-cli")

    def test_load_webhook_secret_env_file_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp)
            secret, warn = load_webhook_secret(cfg_dir, env={})
            self.assertIsNone(secret)
            self.assertIsNone(warn)

            dummy_env_secret = "  env-secret-123  "
            secret, warn = load_webhook_secret(
                cfg_dir, env={"AGENT_USAGE_WEBHOOK_SECRET": dummy_env_secret}
            )
            self.assertEqual(secret, "env-secret-123")
            self.assertIsNone(warn)

            secret_file = cfg_dir / "webhook_secret"
            secret_file.write_text("file-secret-xyz\n", encoding="utf-8")
            os.chmod(secret_file, 0o644)
            secret, warn = load_webhook_secret(cfg_dir, env={})
            self.assertEqual(secret, "file-secret-xyz")
            self.assertIsNotNone(warn)
            assert warn is not None
            self.assertIn("chmod 600", warn)
            self.assertNotIn("file-secret-xyz", warn)

            os.chmod(secret_file, 0o600)
            secret, warn = load_webhook_secret(cfg_dir, env={})
            self.assertEqual(secret, "file-secret-xyz")
            self.assertIsNone(warn)


class TestRedact(unittest.TestCase):
    def test_redacts_all_secret_patterns(self) -> None:
        # Construct synthetic secret-shaped strings at runtime so no secret-like
        # literals appear verbatim in tracked test files.
        fake_jwt = ".".join(
            (
                "eyJ" + "hbGciOiJIUzI1NiJ9",
                "eyJ" + "zdWIiOiJ1c2VyMTIzIn0",
                "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
            )
        )
        fake_bearer = "tok_" + "abc123"
        fake_anthropic = "sk-ant-" + "oat01-secretKey123"
        fake_google_access = "ya29" + ".a0AfH6SMB_google_token"
        fake_google_refresh = "1//" + "0gRefreshTokenGoogle"
        fake_google_secret = "GOCSPX" + "-fakeClientSecret99"
        fake_wh_field = "wh_" + "val"
        json_blob = json.dumps(
            {
                "access_token": "acc_val",
                "refresh_token": "ref_val",
                "id_token": "id_val",
                "client_secret": "cs_val",
                "webhook_secret": fake_wh_field,
            }
        )
        sample = (
            f"Authorization: Bearer {fake_bearer} "
            f"{fake_anthropic} "
            f"{fake_google_access} "
            f"{fake_google_refresh} "
            f"{fake_google_secret} "
            f"{fake_jwt} "
            f"{json_blob} "
            "custom-secret-value"
        )
        redacted = redact_secrets(sample, extra_secrets=("custom-secret-value", ""))
        for leaked in (
            fake_bearer,
            fake_anthropic,
            fake_google_access,
            fake_google_refresh,
            fake_google_secret,
            fake_jwt,
            "acc_val",
            "ref_val",
            "id_val",
            "cs_val",
            fake_wh_field,
            "custom-secret-value",
        ):
            self.assertNotIn(leaked, redacted)
        self.assertIn(f"Bearer {REDACTED}", redacted)


class TestTokenStore(unittest.TestCase):
    def test_file_store_crud_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "agent-usage"
            store = TokenStore(
                cfg_dir, env={"AGENT_USAGE_DISABLE_KEYRING": "1"}
            )
            self.assertEqual(store.backend_name, "file")
            self.assertIsNone(store.get("codex"))
            self.assertEqual(store.list_providers(), [])

            store.set("codex", {"access_token": "tok-1", "expires_at": 1700000000})
            store.set("claude", {"access_token": "tok-2"})

            self.assertEqual(store.list_providers(), ["claude", "codex"])
            loaded = store.get("codex")
            self.assertEqual(loaded, {"access_token": "tok-1", "expires_at": 1700000000})

            # Verify mutation isolation
            assert loaded is not None
            loaded["access_token"] = "mutated"
            self.assertEqual(store.get("codex")["access_token"], "tok-1")  # type: ignore[index]

            if os.name == "posix":
                dir_mode = stat.S_IMODE(cfg_dir.stat().st_mode)
                file_mode = stat.S_IMODE((cfg_dir / "tokens.json").stat().st_mode)
                self.assertEqual(dir_mode, 0o700)
                self.assertEqual(file_mode, 0o600)

            self.assertTrue(store.delete("codex"))
            self.assertFalse(store.delete("codex"))
            self.assertEqual(store.list_providers(), ["claude"])

    def test_keyring_runtime_failure_falls_back_to_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "agent-usage"
            with mock.patch("shutil.which", return_value="/usr/bin/secret-tool"):
                with mock.patch("sys.platform", "linux"):
                    store = TokenStore(
                        cfg_dir,
                        use_keyring=True,
                        env={"DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/fake"},
                    )
                    self.assertEqual(store.backend_name, "secret-tool")

                    failed = subprocess.CompletedProcess(
                        args=["secret-tool"], returncode=1, stdout="", stderr="locked"
                    )
                    with mock.patch("subprocess.run", return_value=failed):
                        store.set("codex", {"access_token": "tok-fallback"})

                    self.assertEqual(store.backend_name, "file")
                    self.assertEqual(
                        store.get("codex"), {"access_token": "tok-fallback"}
                    )


class TestHttpClient(unittest.TestCase):
    def test_requests_http_errors_and_redacted_transport_error(self) -> None:
        responses = [
            (200, "application/json", '{"hello": "world"}'),
            (401, "application/json", '{"error": "unauthorized"}'),
            (200, "text/plain", "form-ok"),
        ]
        with run_mock_http_server(responses) as (base_url, server):
            client = HttpClient()
            dummy_tok = "secret-tok-999"
            resp = client.request(
                "POST",
                f"{base_url}/api",
                headers={"Authorization": f"Bearer {dummy_tok}"},
                json_body={"a": 1},
            )
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.json(), {"hello": "world"})
            self.assertEqual(
                server.received[0]["headers"]["authorization"],
                f"Bearer {dummy_tok}",
            )
            self.assertEqual(json.loads(server.received[0]["body"]), {"a": 1})

            err_resp = client.request("GET", f"{base_url}/denied")
            self.assertEqual(err_resp.status, 401)
            self.assertEqual(err_resp.json(), {"error": "unauthorized"})

            form_resp = client.request(
                "POST",
                f"{base_url}/token",
                form_body={"grant_type": "refresh_token", "client_id": "abc"},
            )
            self.assertEqual(form_resp.status, 200)
            self.assertIn("grant_type=refresh_token", server.received[2]["body"])

        # Closed port should raise HttpTransportError without leaking auth header
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
        sock.close()

        client = HttpClient()
        dummy_bearer = "topsecret_bearer_token"
        with self.assertRaises(HttpTransportError) as ctx:
            client.request(
                "GET",
                f"http://127.0.0.1:{closed_port}/secret?access_token=should_redact",
                headers={"Authorization": f"Bearer {dummy_bearer}"},
                timeout=1.0,
            )
        err_text = str(ctx.exception)
        self.assertNotIn(dummy_bearer, err_text)
        self.assertNotIn("should_redact", err_text)


class TestOAuthHelpers(unittest.TestCase):
    def test_pkce_and_state(self) -> None:
        verifier = generate_code_verifier()
        self.assertTrue(43 <= len(verifier) <= 128)
        challenge = generate_code_challenge(verifier)
        expected = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        self.assertEqual(challenge, expected)
        self.assertTrue(len(generate_state()) >= 20)

    def test_decode_jwt_payload(self) -> None:
        header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
        payload_dict = {"sub": "user_1", "exp": 1900000000}
        payload = (
            base64.urlsafe_b64encode(json.dumps(payload_dict).encode())
            .rstrip(b"=")
            .decode()
        )
        jwt = f"{header}.{payload}.sig"
        self.assertEqual(decode_jwt_payload(jwt), payload_dict)
        self.assertEqual(decode_jwt_payload("not-a-jwt"), {})
        self.assertEqual(decode_jwt_payload("a.!!!.c"), {})

    def test_is_token_expired(self) -> None:
        now = datetime(2026, 12, 14, 18, 0, 0, tzinfo=timezone.utc)
        now_ts = int(now.timestamp())
        self.assertFalse(is_token_expired(None, now=now))
        self.assertTrue(is_token_expired("not-a-timestamp", now=now))
        self.assertTrue(is_token_expired(now_ts + 30, now=now, skew_seconds=60))
        self.assertFalse(is_token_expired(now_ts + 120, now=now, skew_seconds=60))
        self.assertTrue(
            is_token_expired((now_ts - 10) * 1000, now=now, skew_seconds=60)
        )
        self.assertFalse(
            is_token_expired("2026-12-14T19:00:00Z", now=now, skew_seconds=60)
        )

    def test_parse_manual_callback_input(self) -> None:
        self.assertEqual(
            parse_manual_callback_input(
                "http://localhost:1455/auth/callback?code=abc123&state=st456"
            ),
            ("abc123", "st456"),
        )
        self.assertEqual(
            parse_manual_callback_input("code_xyz#state_789"),
            ("code_xyz", "state_789"),
        )
        self.assertEqual(
            parse_manual_callback_input("bare_code_only"),
            ("bare_code_only", None),
        )
        self.assertEqual(parse_manual_callback_input("   "), (None, None))

    def test_wait_for_oauth_callback_loopback(self) -> None:
        port_holder: dict[str, int] = {}
        ready = threading.Event()

        def _on_ready(port: int) -> None:
            port_holder["port"] = port
            ready.set()

        def _client() -> None:
            ready.wait(timeout=2.0)
            p = port_holder["port"]
            # Send unrelated request first; server should ignore with 404.
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{p}/favicon.ico", timeout=2)
            except urllib.error.HTTPError as exc:
                exc.close()
            with urllib.request.urlopen(
                f"http://127.0.0.1:{p}/callback?code=mycode&state=mystate",
                timeout=2,
            ) as resp:
                self.assertEqual(resp.status, 200)
                body = resp.read().decode("utf-8")
                self.assertIn("Sign-in complete", body)

        t = threading.Thread(target=_client, daemon=True)
        t.start()
        code, state = wait_for_oauth_callback(
            "127.0.0.1",
            0,
            "/callback",
            "mystate",
            timeout=5.0,
            on_ready=_on_ready,
        )
        t.join(timeout=2)
        self.assertEqual((code, state), ("mycode", "mystate"))


class TestNormalizer(unittest.TestCase):
    def test_timestamps_and_windows_and_report(self) -> None:
        dt = datetime(2026, 12, 14, 18, 30, 0, tzinfo=timezone.utc)
        self.assertEqual(utc_now_iso(dt), "2026-12-14T18:30:00Z")
        self.assertEqual(
            normalize_reset_time(1797273000),
            datetime.fromtimestamp(1797273000, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
        )
        self.assertEqual(
            normalize_reset_time(1797273000 * 1000),
            normalize_reset_time(1797273000),
        )
        self.assertEqual(
            normalize_reset_time("1797273000"),
            normalize_reset_time(1797273000),
        )
        self.assertEqual(
            normalize_reset_time("2026-12-14T20:30:00.123456789+02:00"),
            "2026-12-14T18:30:00Z",
        )
        self.assertEqual(
            normalize_reset_time("2026-12-14T13:00:00-05:30"),
            "2026-12-14T18:30:00Z",
        )
        self.assertIsNone(parse_timestamp_utc("not-a-date"))

        self.assertEqual(clamp_percent(-5.5), 0.0)
        self.assertEqual(clamp_percent(142.3), 100.0)
        self.assertEqual(clamp_percent(12.3456), 12.35)

        win = build_window("five_hour", 12.345, 300, "2026-12-14T22:00:00Z")
        self.assertEqual(
            win,
            {
                "label": "five_hour",
                "used_percent": 12.35,
                "window_minutes": 300,
                "resets_at": "2026-12-14T22:00:00Z",
            },
        )

        res = build_provider_result(
            provider="claude",
            status="ok",
            source="own_login",
            windows=[win],
            tokens_estimated={"input": 100, "output": 50},
            estimate_method="local_logs",
            plan="pro",
        )
        self.assertEqual(res["provider"], "claude")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["source"], "own_login")
        self.assertEqual(res["tokens_estimated"], {"input": 100, "output": 50})
        self.assertEqual(res["estimate_method"], "local_logs")
        self.assertEqual(res["plan"], "pro")
        self.assertNotIn("buckets", res)

        minimal = build_provider_result("grok", "unsupported", note="No API")
        self.assertEqual(minimal["windows"], [])
        self.assertIsNone(minimal["tokens_estimated"])
        self.assertIsNone(minimal["estimate_method"])
        self.assertNotIn("source", minimal)

        with self.assertRaises(ValueError):
            build_provider_result("claude", "bad_status")
        with self.assertRaises(ValueError):
            build_provider_result("claude", "ok", source="bad_source")

        report = build_report("cachy-sofus", [res, minimal], generated_at=dt)
        self.assertEqual(report["device"], "cachy-sofus")
        self.assertEqual(report["generated_at"], "2026-12-14T18:30:00Z")
        self.assertEqual(len(report["providers"]), 2)
        self.assertIn("ok", VALID_STATUSES)
        self.assertIn("own_login", VALID_SOURCES)


class TestWebhook(unittest.TestCase):
    def test_missing_secret_does_not_call_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = send_report(
                {"device": "d", "generated_at": "2026-12-14T18:30:00Z", "providers": []},
                "http://127.0.0.1:1/unused",
                secret=None,
                state_dir=Path(tmp),
            )
            self.assertFalse(res.sent)
            self.assertTrue(res.missing_secret)
            self.assertFalse(res.saved_for_retry)
            self.assertIsNotNone(res.warning)

    def test_failure_saves_last_json_and_next_run_retries_previous(self) -> None:
        report1 = {
            "device": "box1",
            "generated_at": "2026-12-14T18:00:00Z",
            "providers": [],
        }
        report2 = {
            "device": "box1",
            "generated_at": "2026-12-14T18:30:00Z",
            "providers": [],
        }
        secret = "super-secret-webhook-val"

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            # First run fails with 500 -> saved to last.json
            with run_mock_http_server(
                [(500, "text/plain", f"bad gateway {secret}")]
            ) as (base_url, _server):
                r1 = send_report(report1, f"{base_url}/hook", secret, state_dir)
                self.assertFalse(r1.sent)
                self.assertEqual(r1.status_code, 500)
                self.assertTrue(r1.saved_for_retry)
                self.assertIsNotNone(r1.error)
                assert r1.error is not None
                self.assertNotIn(secret, r1.error)

            last_file = state_dir / "last.json"
            self.assertTrue(last_file.is_file())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(state_dir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(last_file.stat().st_mode), 0o600)

            # Second run succeeds -> retries report1 first, then sends report2, deletes last.json
            with run_mock_http_server(
                [
                    (200, "application/json", '{"ok":true}'),
                    (200, "application/json", '{"ok":true}'),
                ]
            ) as (base_url, server):
                r2 = send_report(report2, f"{base_url}/hook", secret, state_dir)
                self.assertTrue(r2.sent)
                self.assertEqual(r2.status_code, 200)
                self.assertTrue(r2.retried_previous)
                self.assertFalse(r2.saved_for_retry)
                self.assertFalse(last_file.exists())

                self.assertEqual(len(server.received), 2)
                self.assertEqual(
                    server.received[0]["headers"]["authorization"],
                    f"Bearer {secret}",
                )
                self.assertEqual(json.loads(server.received[0]["body"]), report1)
                self.assertEqual(json.loads(server.received[1]["body"]), report2)


class _FakeProvider(Provider):
    name = "codex"
    supports_login = True

    def collect(self, ctx: CollectorContext) -> dict[str, Any]:
        return build_provider_result(
            provider=self.name,
            status="ok",
            source="own_login",
            windows=[build_window("five_hour", 25.0, 300, "2026-12-14T22:00:00Z")],
        )

    def login(
        self,
        ctx: CollectorContext,
        *,
        device_auth: bool = False,
        manual: bool = False,
    ) -> dict[str, Any]:
        ctx.token_store.set(self.name, {"access_token": "tok-should-not-print"})
        return {
            "provider": self.name,
            "status": "ok",
            "device_auth": device_auth,
            "manual": manual,
            "access_token": "tok-should-not-print",
        }


class TestRegistryAndCLI(unittest.TestCase):
    def test_provider_registry(self) -> None:
        self.assertEqual(list_provider_names(), DEFAULT_PROVIDERS)
        with self.assertRaises(KeyError):
            get_provider("does_not_exist")

    def test_cli_commands_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fixed_now = datetime(2026, 12, 14, 18, 30, 0, tzinfo=timezone.utc)

            def make_ctx(
                cli_device: Optional[str] = None,
                extra_env: Optional[dict[str, str]] = None,
                webhook_url: Optional[str] = None,
            ) -> CollectorContext:
                env = {
                    "AGENT_USAGE_CONFIG_DIR": str(base / "cfg"),
                    "AGENT_USAGE_STATE_DIR": str(base / "state"),
                    "AGENT_USAGE_DISABLE_KEYRING": "1",
                }
                if extra_env:
                    env.update(extra_env)
                if webhook_url:
                    env["AGENT_USAGE_WEBHOOK_URL"] = webhook_url
                cfg = load_config(cli_device=cli_device, home_dir=base, env=env)
                cfg.providers = ("codex",)
                return CollectorContext(
                    config=cfg,
                    token_store=TokenStore(cfg.config_dir, env=env),
                    http_client=HttpClient(),
                    home_dir=base,
                    env=env,
                    now=fixed_now,
                )

            fake = _FakeProvider()

            # providers (list)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(["providers"], context_factory=make_ctx)
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out.getvalue())["providers"], list(DEFAULT_PROVIDERS))

            # --once --no-send
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(cli, "get_provider", return_value=fake):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = cli.main(
                        ["--once", "--no-send", "--device", "test-dev"],
                        context_factory=make_ctx,
                    )
            self.assertEqual(rc, 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["device"], "test-dev")
            self.assertEqual(report["generated_at"], "2026-12-14T18:30:00Z")
            self.assertEqual(report["providers"][0]["provider"], "codex")

            # --once with missing secret -> prints JSON + warning, exits 0
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(cli, "get_provider", return_value=fake):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = cli.main(
                        ["--once", "--device", "test-dev"],
                        context_factory=make_ctx,
                    )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out.getvalue())["device"], "test-dev")
            self.assertIn("warning:", err.getvalue())

            # --once with mock webhook server
            dummy_wh_secret = "wh-secret"
            with run_mock_http_server([(200, "application/json", '{"ok": true}')]) as (
                url,
                server,
            ):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(cli, "get_provider", return_value=fake):
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        rc = cli.main(
                            ["providers", "codex", "--device", "send-dev"],
                            context_factory=lambda d: make_ctx(
                                d,
                                extra_env={"AGENT_USAGE_WEBHOOK_SECRET": dummy_wh_secret},
                                webhook_url=f"{url}/ingest",
                            ),
                        )
                self.assertEqual(rc, 0)
                self.assertEqual(len(server.received), 1)
                self.assertEqual(
                    server.received[0]["headers"]["authorization"],
                    f"Bearer {dummy_wh_secret}",
                )

            # login strips sensitive fields
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(cli, "get_provider", return_value=fake):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = cli.main(
                        ["login", "codex", "--manual"], context_factory=make_ctx
                    )
            self.assertEqual(rc, 0)
            self.assertNotIn("tok-should-not-print", out.getvalue())
            self.assertTrue(json.loads(out.getvalue())["manual"])

            # status does not leak webhook secret
            dummy_status_secret = "never-leak-this"
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(cli, "get_provider", return_value=fake):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = cli.main(
                        ["status", "--device", "st-dev"],
                        context_factory=lambda d: make_ctx(
                            d,
                            extra_env={"AGENT_USAGE_WEBHOOK_SECRET": dummy_status_secret},
                        ),
                    )
            self.assertEqual(rc, 0)
            self.assertNotIn(dummy_status_secret, out.getvalue())
            st_data = json.loads(out.getvalue())
            self.assertTrue(st_data["webhook_secret_configured"])
            self.assertTrue(st_data["providers"][0]["own_login"])

            # logout deletes token
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(cli, "get_provider", return_value=fake):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = cli.main(["logout", "codex"], context_factory=make_ctx)
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out.getvalue())["logged_out"])

    def test_bin_wrapper_executable(self) -> None:
        bin_path = COLLECTOR_DIR / "bin" / "agent-usage-collect"
        self.assertTrue(os.access(bin_path, os.X_OK))
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": tmp,
                "AGENT_USAGE_DISABLE_KEYRING": "1",
            }
            proc = subprocess.run(
                [str(bin_path), "--version"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertIn(__version__, proc.stdout)

            proc2 = subprocess.run(
                [str(bin_path), "providers"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc2.returncode, 0)
            self.assertEqual(
                json.loads(proc2.stdout)["providers"], list(DEFAULT_PROVIDERS)
            )


if __name__ == "__main__":
    unittest.main()
