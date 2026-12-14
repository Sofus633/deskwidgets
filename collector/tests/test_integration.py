"""Offline end-to-end integration tests for agent_usage_collect and install.sh."""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

COLLECTOR_DIR = Path(__file__).resolve().parent.parent
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
if str(COLLECTOR_DIR) not in sys.path:
    sys.path.insert(0, str(COLLECTOR_DIR))

from agent_usage_collect import cli  # noqa: E402
from agent_usage_collect.config import DEFAULT_PROVIDERS, load_config  # noqa: E402
from agent_usage_collect.http_client import HttpClient, HttpResponse  # noqa: E402
from agent_usage_collect.providers import CollectorContext  # noqa: E402
from agent_usage_collect.providers import agy as agy_provider  # noqa: E402
from agent_usage_collect.providers import claude as claude_provider  # noqa: E402
from agent_usage_collect.providers import codex as codex_provider  # noqa: E402
from agent_usage_collect.tokens import TokenStore  # noqa: E402

_ISO_UTC_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

# Construct synthetic secret-shaped strings at runtime so no secret-like
# literals appear verbatim in tracked test files.
_FAKE_SECRETS = {
    "codex_access": "fake-codex-access-token-integration-001",
    "codex_refresh": "fake-codex-refresh-token-integration-002",
    "claude_access": "sk-ant-" + "oat01-fake-claude-access-integration-003",
    "claude_refresh": "sk-ant-" + "ort01-fake-claude-refresh-integration-004",
    "agy_access": "ya29" + ".fake-agy-access-token-integration-005",
    "agy_refresh": "1//" + "fake-agy-refresh-token-integration-006",
    "webhook": "fake-webhook-secret-integration-007",
}


class _MockWebhookServer(http.server.HTTPServer):
    allow_reuse_address = True

    def __init__(self, handler_cls: type[http.server.BaseHTTPRequestHandler]) -> None:
        self.received: list[dict[str, Any]] = []
        self.responses: list[tuple[int, str, str]] = []
        super().__init__(("127.0.0.1", 0), handler_cls)


class _MockWebhookHandler(http.server.BaseHTTPRequestHandler):
    server: _MockWebhookServer  # type: ignore[assignment]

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

    def do_POST(self) -> None:  # noqa: N802
        self._handle()

    def do_GET(self) -> None:  # noqa: N802
        self._handle()


@contextlib.contextmanager
def run_mock_webhook_server(
    responses: Optional[list[tuple[int, str, str]]] = None,
):
    server = _MockWebhookServer(_MockWebhookHandler)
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


class _RoutingTestHttpClient(HttpClient):
    """Offline HTTP client: serves fixtures for provider APIs, allows 127.0.0.1 only."""

    def __init__(self, fixture_routes: Mapping[tuple[str, str], HttpResponse]) -> None:
        super().__init__()
        self._routes = dict(fixture_routes)
        self.provider_calls: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        headers: Optional[Mapping[str, str]] = None,
        json_body: Optional[Any] = None,
        form_body: Optional[Mapping[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> HttpResponse:
        key = (method.upper(), url)
        if key in self._routes:
            self.provider_calls.append(
                {
                    "method": method.upper(),
                    "url": url,
                    "headers": {k.lower(): v for k, v in (headers or {}).items()},
                    "json_body": json_body,
                    "form_body": form_body,
                }
            )
            return self._routes[key]

        parsed = urllib.parse.urlparse(url)
        if parsed.scheme == "http" and parsed.hostname == "127.0.0.1":
            return super().request(
                method,
                url,
                headers=headers,
                json_body=json_body,
                form_body=form_body,
                timeout=timeout,
            )

        raise AssertionError(
            f"Blocked unexpected external HTTP call in offline test: {method} {url}"
        )


def _default_fixture_routes() -> dict[tuple[str, str], HttpResponse]:
    codex_body = (FIXTURES_DIR / "codex" / "wham_usage_ok.json").read_text(
        encoding="utf-8"
    )
    claude_body = (FIXTURES_DIR / "claude" / "usage_full.json").read_text(
        encoding="utf-8"
    )
    agy_body = (FIXTURES_DIR / "agy" / "quota_with_neon4.json").read_text(
        encoding="utf-8"
    )
    return {
        ("GET", codex_provider.WHAM_URL): HttpResponse(
            status=200,
            headers={"Content-Type": "application/json"},
            body=codex_body,
        ),
        ("GET", claude_provider.USAGE_URL): HttpResponse(
            status=200,
            headers={"Content-Type": "application/json"},
            body=claude_body,
        ),
        ("POST", agy_provider.QUOTA_URL): HttpResponse(
            status=200,
            headers={"Content-Type": "application/json"},
            body=agy_body,
        ),
    }


def _make_isolated_env(
    base_dir: Path,
    *,
    extra: Optional[Mapping[str, str]] = None,
    prepend_path: Optional[Path] = None,
) -> dict[str, str]:
    home_dir = base_dir / "home"
    xdg_config = base_dir / "xdg_config"
    xdg_state = base_dir / "xdg_state"
    xdg_data = base_dir / "xdg_data"
    for directory in (home_dir, xdg_config, xdg_state, xdg_data):
        directory.mkdir(parents=True, exist_ok=True)

    base_path = os.environ.get("PATH", "/usr/bin:/bin")
    effective_path = f"{prepend_path}:{base_path}" if prepend_path else base_path

    env: dict[str, str] = {
        "PATH": effective_path,
        "HOME": str(home_dir),
        "XDG_CONFIG_HOME": str(xdg_config),
        "XDG_STATE_HOME": str(xdg_state),
        "XDG_DATA_HOME": str(xdg_data),
        "AGENT_USAGE_DISABLE_KEYRING": "1",
    }
    if extra:
        env.update(extra)
    return env


def _seed_own_logins(token_store: TokenStore, now: datetime) -> None:
    future_epoch = int(now.timestamp()) + 7200
    future_iso = "2026-12-14T22:30:00Z"
    token_store.set(
        "codex",
        {
            "access_token": _FAKE_SECRETS["codex_access"],
            "refresh_token": _FAKE_SECRETS["codex_refresh"],
            "account_id": "acct_fixture_integration_001",
            "expires_at": future_epoch,
        },
    )
    token_store.set(
        "claude",
        {
            "access_token": _FAKE_SECRETS["claude_access"],
            "refresh_token": _FAKE_SECRETS["claude_refresh"],
            "expires_at": future_iso,
        },
    )
    token_store.set(
        "agy",
        {
            "access_token": _FAKE_SECRETS["agy_access"],
            "refresh_token": _FAKE_SECRETS["agy_refresh"],
            "expires_at": future_iso,
        },
    )


def _stage_local_logs(home_dir: Path, xdg_data: Path) -> None:
    codex_sessions = home_dir / ".codex" / "sessions" / "2026" / "12"
    codex_sessions.mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        FIXTURES_DIR / "codex" / "session_recent.jsonl",
        codex_sessions / "session_recent.jsonl",
    )
    shutil.copy2(
        FIXTURES_DIR / "codex" / "session_old.jsonl",
        codex_sessions / "session_old.jsonl",
    )

    claude_projects = home_dir / ".claude" / "projects" / "demo-project"
    claude_projects.mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        FIXTURES_DIR / "claude" / "project_session.jsonl",
        claude_projects / "project_session.jsonl",
    )

    agy_chats = home_dir / ".gemini" / "tmp" / "demo-workspace" / "chats"
    agy_chats.mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        FIXTURES_DIR / "agy" / "session_chat.json",
        agy_chats / "session-001.json",
    )
    agy_brain = (
        home_dir
        / ".gemini"
        / "antigravity"
        / "brain"
        / "demo-conv"
        / ".system_generated"
        / "logs"
    )
    agy_brain.mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        FIXTURES_DIR / "agy" / "transcript.jsonl",
        agy_brain / "transcript.jsonl",
    )

    opencode_storage = xdg_data / "opencode" / "storage"
    shutil.copytree(FIXTURES_DIR / "opencode" / "storage", opencode_storage)


def _create_scheduler_stubs(stub_dir: Path) -> None:
    """Create stub binaries so installer tests never touch host schedulers."""
    stub_dir.mkdir(parents=True, exist_ok=True)
    for tool_name in ("crontab", "systemctl", "termux-job-scheduler", "termux-info"):
        script = stub_dir / tool_name
        script.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        os.chmod(script, 0o755)


class TestEndToEndCollection(unittest.TestCase):
    def _assert_no_secrets_leaked(self, *texts: str) -> None:
        combined = "\n".join(texts)
        for label, secret_val in _FAKE_SECRETS.items():
            self.assertNotIn(
                secret_val,
                combined,
                msg=f"Secret '{label}' leaked into output",
            )

    def test_five_provider_collection_with_local_logs_and_no_secret_leaks(self) -> None:
        fixed_now = datetime(2026, 12, 14, 18, 30, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = _make_isolated_env(
                base,
                extra={"AGENT_USAGE_WEBHOOK_SECRET": _FAKE_SECRETS["webhook"]},
            )
            home_dir = Path(env["HOME"])
            xdg_data = Path(env["XDG_DATA_HOME"])
            _stage_local_logs(home_dir, xdg_data)

            http_client = _RoutingTestHttpClient(_default_fixture_routes())

            def context_factory(cli_device: Optional[str]) -> CollectorContext:
                cfg = load_config(cli_device=cli_device, home_dir=home_dir, env=env)
                store = TokenStore(cfg.config_dir, env=env)
                _seed_own_logins(store, fixed_now)
                return CollectorContext(
                    config=cfg,
                    token_store=store,
                    http_client=http_client,
                    home_dir=home_dir,
                    env=env,
                    now=fixed_now,
                )

            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(
                    ["--once", "--no-send", "--device", "cachy-sofus"],
                    context_factory=context_factory,
                )

            self.assertEqual(rc, 0, msg=f"stderr was: {err.getvalue()}")
            self._assert_no_secrets_leaked(out.getvalue(), err.getvalue())

            report = json.loads(out.getvalue())
            self.assertEqual(set(report.keys()), {"device", "generated_at", "providers"})
            self.assertEqual(report["device"], "cachy-sofus")
            self.assertRegex(report["generated_at"], _ISO_UTC_Z_RE)
            self.assertEqual(report["generated_at"], "2026-12-14T18:30:00Z")

            providers = report["providers"]
            self.assertEqual(
                [p["provider"] for p in providers],
                list(DEFAULT_PROVIDERS),
            )
            by_name = {p["provider"]: p for p in providers}

            # Every provider must expose tokens_estimated and estimate_method.
            for name, item in by_name.items():
                self.assertIn("tokens_estimated", item, msg=f"missing on {name}")
                self.assertIn("estimate_method", item, msg=f"missing on {name}")
                for win in item["windows"]:
                    if win["resets_at"] is not None:
                        self.assertRegex(win["resets_at"], _ISO_UTC_Z_RE)

            # Codex
            codex_res = by_name["codex"]
            self.assertEqual(codex_res["status"], "ok")
            self.assertEqual(codex_res["source"], "own_login")
            self.assertEqual(codex_res["plan"], "plus")
            self.assertEqual(len(codex_res["windows"]), 2)
            self.assertIsInstance(codex_res["tokens_estimated"], dict)
            self.assertEqual(codex_res["estimate_method"], codex_provider.ESTIMATE_METHOD)
            self.assertGreater(codex_res["tokens_estimated"]["all"]["total_tokens"], 0)
            self.assertGreater(
                codex_res["tokens_estimated"]["last_7_days"]["total_tokens"], 0
            )

            # Claude
            claude_res = by_name["claude"]
            self.assertEqual(claude_res["status"], "ok")
            self.assertEqual(claude_res["source"], "own_login")
            claude_labels = [w["label"] for w in claude_res["windows"]]
            self.assertIn("five_hour", claude_labels)
            self.assertIn("seven_day", claude_labels)
            self.assertIsInstance(claude_res["tokens_estimated"], dict)
            self.assertEqual(
                claude_res["estimate_method"], claude_provider.ESTIMATE_METHOD
            )
            self.assertGreater(claude_res["tokens_estimated"]["all"]["total_tokens"], 0)
            self.assertGreater(
                claude_res["tokens_estimated"]["last_7_days"]["total_tokens"], 0
            )

            # Antigravity / Google: keeps all raw buckets including Gemini 4 Neon alias
            agy_res = by_name["agy"]
            self.assertEqual(agy_res["status"], "ok")
            self.assertEqual(agy_res["source"], "own_login")
            self.assertIn("buckets", agy_res)
            self.assertEqual(len(agy_res["buckets"]), 6)
            buckets_by_id = {b["model_id"]: b for b in agy_res["buckets"]}
            self.assertIn("gemini-4-neon", buckets_by_id)
            neon = buckets_by_id["gemini-4-neon"]
            self.assertEqual(neon["alias"], "Gemini 4 Neon")
            self.assertEqual(neon["remaining_fraction"], 0.625)
            self.assertEqual(neon["used_percent"], 37.5)
            self.assertEqual(neon["resets_at"], "2026-12-15T00:00:00Z")
            self.assertIsInstance(agy_res["tokens_estimated"], dict)
            self.assertEqual(agy_res["estimate_method"], agy_provider.ESTIMATE_METHOD)
            self.assertGreater(agy_res["tokens_estimated"]["all"]["total_tokens"], 0)
            self.assertGreater(
                agy_res["tokens_estimated"]["last_7_days"]["total_tokens"], 0
            )

            # OpenCode
            opencode_res = by_name["opencode"]
            self.assertEqual(opencode_res["status"], "ok")
            self.assertEqual(opencode_res["source"], "local_storage")
            self.assertEqual(opencode_res["windows"], [])
            self.assertIn("totals", opencode_res)
            self.assertGreater(opencode_res["totals"]["all"]["total_tokens"], 0)
            self.assertIsInstance(opencode_res["tokens_estimated"], dict)
            self.assertEqual(opencode_res["estimate_method"], "opencode_json_storage")
            self.assertGreater(
                opencode_res["tokens_estimated"]["all"]["total_tokens"], 0
            )

            # Grok
            grok_res = by_name["grok"]
            self.assertEqual(grok_res["status"], "unsupported")
            self.assertEqual(grok_res["windows"], [])
            self.assertIsNone(grok_res["tokens_estimated"])
            self.assertIsNone(grok_res["estimate_method"])
            self.assertTrue(grok_res.get("note"))

            # Verify expected fixture API calls happened offline
            called_urls = {c["url"] for c in http_client.provider_calls}
            self.assertEqual(
                called_urls,
                {
                    codex_provider.WHAM_URL,
                    claude_provider.USAGE_URL,
                    agy_provider.QUOTA_URL,
                },
            )

    def test_five_provider_collection_without_local_logs_has_none_estimates(self) -> None:
        fixed_now = datetime(2026, 12, 14, 18, 30, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = _make_isolated_env(base)
            home_dir = Path(env["HOME"])
            http_client = _RoutingTestHttpClient(_default_fixture_routes())

            def context_factory(cli_device: Optional[str]) -> CollectorContext:
                cfg = load_config(cli_device=cli_device, home_dir=home_dir, env=env)
                store = TokenStore(cfg.config_dir, env=env)
                _seed_own_logins(store, fixed_now)
                return CollectorContext(
                    config=cfg,
                    token_store=store,
                    http_client=http_client,
                    home_dir=home_dir,
                    env=env,
                    now=fixed_now,
                )

            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(
                    ["--once", "--no-send", "--device", "cachy-sofus"],
                    context_factory=context_factory,
                )

            self.assertEqual(rc, 0)
            self._assert_no_secrets_leaked(out.getvalue(), err.getvalue())
            report = json.loads(out.getvalue())
            by_name = {p["provider"]: p for p in report["providers"]}

            for name in ("codex", "claude", "agy"):
                self.assertEqual(by_name[name]["status"], "ok")
                self.assertIsNone(by_name[name]["tokens_estimated"])
                self.assertIsNone(by_name[name]["estimate_method"])

            self.assertEqual(by_name["opencode"]["status"], "not_configured")
            self.assertIsNone(by_name["opencode"]["tokens_estimated"])
            self.assertIsNone(by_name["opencode"]["estimate_method"])

            self.assertEqual(by_name["grok"]["status"], "unsupported")
            self.assertIsNone(by_name["grok"]["tokens_estimated"])
            self.assertIsNone(by_name["grok"]["estimate_method"])


class TestWebhookEndToEnd(unittest.TestCase):
    def _build_factory(
        self,
        base: Path,
        *,
        now: datetime,
        extra_env: Optional[Mapping[str, str]] = None,
    ):
        env = _make_isolated_env(base, extra=extra_env)
        home_dir = Path(env["HOME"])
        http_client = _RoutingTestHttpClient(_default_fixture_routes())

        def context_factory(cli_device: Optional[str]) -> CollectorContext:
            cfg = load_config(cli_device=cli_device, home_dir=home_dir, env=env)
            store = TokenStore(cfg.config_dir, env=env)
            _seed_own_logins(store, now)
            return CollectorContext(
                config=cfg,
                token_store=store,
                http_client=http_client,
                home_dir=home_dir,
                env=env,
                now=now,
            )

        return env, context_factory

    def test_once_posts_report_to_local_mock_webhook_server(self) -> None:
        fixed_now = datetime(2026, 12, 14, 18, 30, 0, tzinfo=timezone.utc)
        fake_secret = _FAKE_SECRETS["webhook"]

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env_init = _make_isolated_env(base)
            _stage_local_logs(Path(env_init["HOME"]), Path(env_init["XDG_DATA_HOME"]))

            with run_mock_webhook_server(
                [(200, "application/json", '{"accepted": true}')]
            ) as (base_url, server):
                _, factory = self._build_factory(
                    base,
                    now=fixed_now,
                    extra_env={
                        "AGENT_USAGE_WEBHOOK_URL": f"{base_url}/automations/webhook/test",
                        "AGENT_USAGE_WEBHOOK_SECRET": fake_secret,
                    },
                )
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = cli.main(
                        ["--once", "--device", "cachy-sofus"],
                        context_factory=factory,
                    )

            self.assertEqual(rc, 0, msg=f"stderr: {err.getvalue()}")
            stdout_text = out.getvalue()
            stderr_text = err.getvalue()
            for secret_val in _FAKE_SECRETS.values():
                self.assertNotIn(secret_val, stdout_text)
                self.assertNotIn(secret_val, stderr_text)

            printed_report = json.loads(stdout_text)
            self.assertEqual(len(server.received), 1)
            req = server.received[0]
            self.assertEqual(req["method"], "POST")
            self.assertEqual(req["path"], "/automations/webhook/test")
            self.assertEqual(
                req["headers"].get("authorization"),
                f"Bearer {fake_secret}",
            )
            self.assertEqual(
                req["headers"].get("content-type"),
                "application/json",
            )
            posted_report = json.loads(req["body"])
            self.assertEqual(posted_report, printed_report)
            self.assertEqual(posted_report["device"], "cachy-sofus")
            self.assertEqual(
                [p["provider"] for p in posted_report["providers"]],
                list(DEFAULT_PROVIDERS),
            )

    def test_once_missing_secret_prints_json_warns_and_does_not_call_webhook(
        self,
    ) -> None:
        fixed_now = datetime(2026, 12, 14, 18, 30, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with run_mock_webhook_server() as (base_url, server):
                _, factory = self._build_factory(
                    base,
                    now=fixed_now,
                    extra_env={
                        "AGENT_USAGE_WEBHOOK_URL": f"{base_url}/automations/webhook/test",
                    },
                )
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = cli.main(
                        ["--once", "--device", "cachy-sofus"],
                        context_factory=factory,
                    )

            self.assertEqual(rc, 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["device"], "cachy-sofus")
            self.assertEqual(len(report["providers"]), len(DEFAULT_PROVIDERS))
            self.assertIn("warning:", err.getvalue().lower())
            self.assertEqual(server.received, [])

    def test_once_http_500_saves_last_json_0600_and_retries_then_clears_on_200(
        self,
    ) -> None:
        t1 = datetime(2026, 12, 14, 18, 0, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 14, 18, 30, 0, tzinfo=timezone.utc)
        fake_secret = _FAKE_SECRETS["webhook"]

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            responses = [
                (500, "text/plain", f"internal server error {fake_secret}"),
                (200, "application/json", '{"retried": true}'),
                (200, "application/json", '{"current": true}'),
            ]
            with run_mock_webhook_server(responses) as (base_url, server):
                webhook_env = {
                    "AGENT_USAGE_WEBHOOK_URL": f"{base_url}/hook",
                    "AGENT_USAGE_WEBHOOK_SECRET": fake_secret,
                }
                env1, factory1 = self._build_factory(base, now=t1, extra_env=webhook_env)
                state_dir = Path(env1["XDG_STATE_HOME"]) / "agent-usage"
                last_path = state_dir / "last.json"

                # Run 1: HTTP 500 -> saves last.json (0600), exits non-zero, no secret leak
                out1, err1 = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out1), contextlib.redirect_stderr(err1):
                    rc1 = cli.main(
                        ["--once", "--device", "cachy-sofus"],
                        context_factory=factory1,
                    )

                self.assertEqual(rc1, 1)
                report1 = json.loads(out1.getvalue())
                self.assertEqual(report1["generated_at"], "2026-12-14T18:00:00Z")
                self.assertIn("500", err1.getvalue())
                self.assertNotIn(fake_secret, out1.getvalue())
                self.assertNotIn(fake_secret, err1.getvalue())
                self.assertTrue(last_path.is_file())
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(state_dir.stat().st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(last_path.stat().st_mode), 0o600)
                self.assertEqual(
                    json.loads(last_path.read_text(encoding="utf-8")), report1
                )

                # Run 2: retries report1, sends report2, clears last.json on 200
                _, factory2 = self._build_factory(base, now=t2, extra_env=webhook_env)
                out2, err2 = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
                    rc2 = cli.main(
                        ["--once", "--device", "cachy-sofus"],
                        context_factory=factory2,
                    )

                self.assertEqual(rc2, 0, msg=f"stderr: {err2.getvalue()}")
                report2 = json.loads(out2.getvalue())
                self.assertEqual(report2["generated_at"], "2026-12-14T18:30:00Z")
                self.assertFalse(last_path.exists())
                self.assertNotIn(fake_secret, out2.getvalue())
                self.assertNotIn(fake_secret, err2.getvalue())

            self.assertEqual(len(server.received), 3)
            for req in server.received:
                self.assertEqual(req["method"], "POST")
                self.assertEqual(
                    req["headers"].get("authorization"),
                    f"Bearer {fake_secret}",
                )
                self.assertEqual(
                    req["headers"].get("content-type"),
                    "application/json",
                )
            self.assertEqual(json.loads(server.received[0]["body"]), report1)
            self.assertEqual(json.loads(server.received[1]["body"]), report1)
            self.assertEqual(json.loads(server.received[2]["body"]), report2)


class TestSubprocessCLISmoke(unittest.TestCase):
    def test_bin_once_no_send_in_clean_temp_home(self) -> None:
        bin_path = COLLECTOR_DIR / "bin" / "agent-usage-collect"
        self.assertTrue(bin_path.is_file())
        self.assertTrue(os.access(bin_path, os.X_OK))

        with tempfile.TemporaryDirectory() as tmp:
            env = _make_isolated_env(Path(tmp))
            proc = subprocess.run(
                [str(bin_path), "--once", "--no-send", "--device", "smoke-box"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )

        self.assertEqual(proc.returncode, 0, msg=f"stderr: {proc.stderr}")
        self.assertEqual(proc.stderr.strip(), "")
        report = json.loads(proc.stdout)
        self.assertEqual(report["device"], "smoke-box")
        self.assertRegex(report["generated_at"], _ISO_UTC_Z_RE)
        self.assertEqual(
            [p["provider"] for p in report["providers"]],
            list(DEFAULT_PROVIDERS),
        )
        by_name = {p["provider"]: p for p in report["providers"]}

        for name in ("codex", "claude", "agy", "opencode"):
            self.assertEqual(by_name[name]["status"], "not_configured", msg=name)
            self.assertIsNone(by_name[name]["tokens_estimated"], msg=name)
            self.assertIsNone(by_name[name]["estimate_method"], msg=name)

        self.assertEqual(by_name["grok"]["status"], "unsupported")
        self.assertIsNone(by_name["grok"]["tokens_estimated"])
        self.assertIsNone(by_name["grok"]["estimate_method"])


class TestInstallerOfflineSmoke(unittest.TestCase):
    def test_bash_syntax_check(self) -> None:
        install_sh = COLLECTOR_DIR / "install.sh"
        self.assertTrue(install_sh.is_file())
        proc = subprocess.run(
            ["bash", "-n", str(install_sh)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr: {proc.stderr}")

    def test_dry_run_makes_no_filesystem_changes(self) -> None:
        install_sh = COLLECTOR_DIR / "install.sh"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            stub_bin = base / "stub-bin"
            _create_scheduler_stubs(stub_bin)
            env = _make_isolated_env(base, prepend_path=stub_bin)

            proc = subprocess.run(
                ["bash", str(install_sh), "--dry-run"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stderr: {proc.stderr}")
            self.assertIn("[dry-run]", proc.stdout)

            # Verify no files or subdirectories were created in isolated HOME/XDG dirs
            for key in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME"):
                self.assertEqual(
                    list(Path(env[key]).rglob("*")),
                    [],
                    msg=f"--dry-run should not write inside {key}",
                )

    def test_install_scheduler_none_and_uninstall(self) -> None:
        install_sh = COLLECTOR_DIR / "install.sh"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            stub_bin = base / "stub-bin"
            _create_scheduler_stubs(stub_bin)
            env = _make_isolated_env(base, prepend_path=stub_bin)

            home_dir = Path(env["HOME"])
            config_dir = Path(env["XDG_CONFIG_HOME"]) / "agent-usage"
            state_dir = Path(env["XDG_STATE_HOME"]) / "agent-usage"
            data_dir = Path(env["XDG_DATA_HOME"]) / "agent-usage"
            launcher = home_dir / ".local" / "bin" / "agent-usage-collect"
            config_file = config_dir / "config.json"

            install_proc = subprocess.run(
                [
                    "bash",
                    str(install_sh),
                    "--scheduler",
                    "none",
                    "--device",
                    "test-box",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
                check=False,
            )
            self.assertEqual(
                install_proc.returncode,
                0,
                msg=f"install failed:\nstdout: {install_proc.stdout}\nstderr: {install_proc.stderr}",
            )

            self.assertTrue(launcher.is_file())
            self.assertTrue(os.access(launcher, os.X_OK))
            self.assertTrue((data_dir / "agent_usage_collect" / "cli.py").is_file())
            self.assertEqual(
                list((data_dir / "agent_usage_collect").rglob("__pycache__")),
                [],
            )
            self.assertTrue(config_file.is_file())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(config_dir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(state_dir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(config_file.stat().st_mode), 0o600)

            cfg_data = json.loads(config_file.read_text(encoding="utf-8"))
            self.assertEqual(cfg_data["device"], "test-box")
            self.assertEqual(cfg_data["interval_minutes"], 30)

            # Execute installed launcher to confirm it runs cleanly and uses config.json
            run_proc = subprocess.run(
                [str(launcher), "--once", "--no-send"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
            self.assertEqual(run_proc.returncode, 0, msg=f"stderr: {run_proc.stderr}")
            report = json.loads(run_proc.stdout)
            self.assertEqual(report["device"], "test-box")
            self.assertEqual(
                [p["provider"] for p in report["providers"]],
                list(DEFAULT_PROVIDERS),
            )

            # Create a dummy webhook_secret file to confirm --uninstall keeps user secrets
            secret_file = config_dir / "webhook_secret"
            secret_file.write_text("dummy-secret-preserved\n", encoding="utf-8")
            os.chmod(secret_file, 0o600)

            uninstall_proc = subprocess.run(
                ["bash", str(install_sh), "--uninstall"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
            self.assertEqual(
                uninstall_proc.returncode,
                0,
                msg=f"uninstall failed:\nstdout: {uninstall_proc.stdout}\nstderr: {uninstall_proc.stderr}",
            )
            self.assertFalse(launcher.exists())
            self.assertFalse(data_dir.exists())
            self.assertTrue(config_file.is_file())
            self.assertTrue(secret_file.is_file())


if __name__ == "__main__":
    unittest.main()
