"""Unit tests for the OpenCode local storage provider (strictly offline)."""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

COLLECTOR_DIR = Path(__file__).resolve().parent.parent
if str(COLLECTOR_DIR) not in sys.path:
    sys.path.insert(0, str(COLLECTOR_DIR))

from agent_usage_collect.config import CollectorConfig  # noqa: E402
from agent_usage_collect.http_client import HttpClient  # noqa: E402
from agent_usage_collect.providers import CollectorContext, get_provider  # noqa: E402
from agent_usage_collect.providers.opencode import (  # noqa: E402
    PROVIDER,
    OpenCodeProvider,
    resolve_data_dir,
)
from agent_usage_collect.tokens import TokenStore  # noqa: E402

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "opencode"
FIXED_NOW = datetime(2026, 12, 14, 18, 30, 0, tzinfo=timezone.utc)


def _make_ctx(
    home_dir: Path,
    env: Optional[dict[str, str]] = None,
    now: Optional[datetime] = FIXED_NOW,
) -> CollectorContext:
    cfg_dir = home_dir / ".config" / "agent-usage"
    state_dir = home_dir / ".local" / "state" / "agent-usage"
    effective_env = dict(env or {})
    config = CollectorConfig(
        device="test-device",
        config_dir=cfg_dir,
        state_dir=state_dir,
    )
    token_store = TokenStore(cfg_dir, use_keyring=False, env=effective_env)
    return CollectorContext(
        config=config,
        token_store=token_store,
        http_client=HttpClient(),
        home_dir=home_dir,
        env=effective_env,
        now=now,
    )


def _create_v1_db(db_path: Path, rows: list[tuple[str, Optional[int], str]], *, wal: bool = False) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE message (
                id TEXT PRIMARY KEY,
                time_created INTEGER,
                data TEXT
            )
            """
        )
        conn.executemany(
            "INSERT INTO message (id, time_created, data) VALUES (?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def _create_v2_db(db_path: Path, rows: list[tuple[str, Optional[str], str]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE session_message (
                id TEXT PRIMARY KEY,
                created_at TEXT,
                data TEXT
            )
            """
        )
        conn.executemany(
            "INSERT INTO session_message (id, created_at, data) VALUES (?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


class TestOpenCodeProvider(unittest.TestCase):
    def test_provider_registration_and_login_not_supported(self) -> None:
        loaded = get_provider("opencode")
        self.assertIs(loaded, PROVIDER)
        self.assertIsInstance(loaded, OpenCodeProvider)
        self.assertEqual(loaded.name, "opencode")
        self.assertFalse(loaded.supports_login)

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(Path(tmp))
            with self.assertRaises(NotImplementedError) as cm:
                loaded.login(ctx)
            self.assertEqual(
                str(cm.exception),
                "opencode uses local storage only; no account login needed.",
            )

    def test_data_dir_resolution_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "fake_home"
            home.mkdir()

            # Default: <home_dir>/.local/share/opencode
            ctx_default = _make_ctx(home, env={})
            self.assertEqual(
                resolve_data_dir(ctx_default),
                home / ".local" / "share" / "opencode",
            )

            # XDG_DATA_HOME
            ctx_xdg = _make_ctx(home, env={"XDG_DATA_HOME": str(home / "xdg_data")})
            self.assertEqual(
                resolve_data_dir(ctx_xdg),
                home / "xdg_data" / "opencode",
            )

            # OPENCODE_DATA overrides XDG_DATA_HOME
            ctx_data = _make_ctx(
                home,
                env={
                    "XDG_DATA_HOME": str(home / "xdg_data"),
                    "OPENCODE_DATA": str(home / "custom_data"),
                },
            )
            self.assertEqual(resolve_data_dir(ctx_data), home / "custom_data")

            # OPENCODE_DATA_DIR overrides OPENCODE_DATA
            ctx_dir = _make_ctx(
                home,
                env={
                    "XDG_DATA_HOME": str(home / "xdg_data"),
                    "OPENCODE_DATA": str(home / "custom_data"),
                    "OPENCODE_DATA_DIR": "~/explicit_opencode",
                },
            )
            self.assertEqual(resolve_data_dir(ctx_dir), home / "explicit_opencode")

    def test_sqlite_v1_db_and_7day_cutoff_and_no_token_double_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            db_path = home / ".local" / "share" / "opencode" / "opencode.db"

            # FIXED_NOW = 2026-12-14T18:30:00Z -> cutoff = 2026-12-07T18:30:00Z (1796668200000 ms)
            rows = [
                # User message: ignored
                (
                    "m1",
                    1797163100000,
                    json.dumps({"role": "user", "text": "hello"}),
                ),
                # Recent assistant message with explicit tokens.total (>0)
                (
                    "m2",
                    1797163200000,  # 2026-12-13T12:00:00Z
                    json.dumps(
                        {
                            "role": "assistant",
                            "cost": 0.0123456,
                            "tokens": {
                                "total": 1800,
                                "input": 1200,
                                "output": 600,
                                "reasoning": 300,
                                "cache": {"read": 4000, "write": 200},
                            },
                        }
                    ),
                ),
                # Exact 7-day boundary: included in last_7_days; no tokens.total -> input + output ONLY
                (
                    "m3",
                    1796668200000,  # 2026-12-07T18:30:00Z
                    json.dumps(
                        {
                            "role": "assistant",
                            "cost": 0.005,
                            "tokens": {
                                "input": 500,
                                "output": 250,
                                "reasoning": 100,
                                "cache": {"read": 2000, "write": 50},
                            },
                        }
                    ),
                ),
                # 1 second before 7-day cutoff: all-time ONLY; tokens.total=0 -> fallback to input+output
                (
                    "m4",
                    1796668199000,  # 2026-12-07T18:29:59Z
                    json.dumps(
                        {
                            "tokens": {
                                "total": 0,
                                "input": 1000,
                                "output": 400,
                                "cache": {"read": 900},
                            },
                            "cost": 0.01,
                        }
                    ),
                ),
                # Malformed JSON row: skipped gracefully
                ("m5", 1797242400000, "{not valid json"),
                # Non-dict JSON row: skipped gracefully
                ("m6", 1797242400000, "[1, 2, 3]"),
            ]
            _create_v1_db(db_path, rows, wal=True)
            before_stat = db_path.stat()

            ctx = _make_ctx(home)
            result = PROVIDER.collect(ctx)

            after_stat = db_path.stat()
            self.assertEqual(before_stat.st_size, after_stat.st_size)
            self.assertEqual(before_stat.st_mtime_ns, after_stat.st_mtime_ns)

            self.assertEqual(result["provider"], "opencode")
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["source"], "local_storage")
            self.assertEqual(result["windows"], [])
            self.assertEqual(result["estimate_method"], "opencode_sqlite_db")

            # Recent (m2 + m3): total=1800+750=2550, input=1700, output=850, cost=0.017346
            # All (m2 + m3 + m4): total=2550+1400=3950, input=2700, output=1250, cost=0.027346
            self.assertEqual(
                result["totals"],
                {
                    "all": {"total_tokens": 3950, "cost": 0.027346},
                    "last_7_days": {"total_tokens": 2550, "cost": 0.017346},
                },
            )
            self.assertEqual(
                result["tokens_estimated"],
                {
                    "all": {
                        "total_tokens": 3950,
                        "input_tokens": 2700,
                        "output_tokens": 1250,
                    },
                    "last_7_days": {
                        "total_tokens": 2550,
                        "input_tokens": 1700,
                        "output_tokens": 850,
                    },
                },
            )

    def test_sqlite_v2_db_custom_filename_and_iso_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            # Non-default .db filename (when opencode.db is absent)
            db_path = home / ".local" / "share" / "opencode" / "session_store.db"

            rows = [
                # RFC 3339 Z timestamp (within 7 days)
                (
                    "sm1",
                    "2026-12-14T10:00:00Z",
                    json.dumps(
                        {
                            "role": "assistant",
                            "cost": 0.0025,
                            "tokens": {"input": 300, "output": 200},
                        }
                    ),
                ),
                # Naive ISO SQLite CURRENT_TIMESTAMP format (within 7 days)
                (
                    "sm2",
                    "2026-12-10 08:15:00",
                    json.dumps(
                        {
                            "role": "assistant",
                            "cost": 0.0035,
                            "tokens": {"total": 900, "input": 500, "output": 400},
                        }
                    ),
                ),
                # Older than 7 days (Unix seconds inside JSON when column is NULL)
                (
                    "sm3",
                    None,
                    json.dumps(
                        {
                            "role": "assistant",
                            "time": {"created": 1796029200},  # 2026-11-30T09:00:00Z
                            "cost": 0.014,
                            "tokens": {"input": 700, "output": 300},
                        }
                    ),
                ),
            ]
            _create_v2_db(db_path, rows)

            ctx = _make_ctx(home)
            result = PROVIDER.collect(ctx)

            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["source"], "local_storage")
            self.assertEqual(result["estimate_method"], "opencode_sqlite_db")
            self.assertEqual(
                result["totals"],
                {
                    "all": {"total_tokens": 2400, "cost": 0.02},
                    "last_7_days": {"total_tokens": 1400, "cost": 0.006},
                },
            )
            self.assertEqual(
                result["tokens_estimated"],
                {
                    "all": {
                        "total_tokens": 2400,
                        "input_tokens": 1500,
                        "output_tokens": 900,
                    },
                    "last_7_days": {
                        "total_tokens": 1400,
                        "input_tokens": 800,
                        "output_tokens": 600,
                    },
                },
            )

    def test_legacy_json_fallback_using_fixtures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            ctx = _make_ctx(home, env={"OPENCODE_DATA_DIR": str(FIXTURES_DIR)})
            result = PROVIDER.collect(ctx)

            self.assertEqual(result["provider"], "opencode")
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["source"], "local_storage")
            self.assertEqual(result["windows"], [])
            self.assertEqual(result["estimate_method"], "opencode_json_storage")

            # msg_002 (recent, total=1500, in=1000, out=500, cost=0.012345)
            # msg_003 (recent, no total -> 600+400=1000, in=600, out=400, cost=0.005111)
            # msg_004 (old, total=0 -> 2000+1000=3000, in=2000, out=1000, cost=0.025)
            # msg_001 (user -> ignored), msg_005 (malformed -> skipped)
            self.assertEqual(
                result["totals"],
                {
                    "all": {"total_tokens": 5500, "cost": 0.042456},
                    "last_7_days": {"total_tokens": 2500, "cost": 0.017456},
                },
            )
            self.assertEqual(
                result["tokens_estimated"],
                {
                    "all": {
                        "total_tokens": 5500,
                        "input_tokens": 3600,
                        "output_tokens": 1900,
                    },
                    "last_7_days": {
                        "total_tokens": 2500,
                        "input_tokens": 1600,
                        "output_tokens": 900,
                    },
                },
            )

    def test_no_double_count_when_both_sqlite_and_legacy_json_exist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            data_dir = home / ".local" / "share" / "opencode"
            shutil.copytree(FIXTURES_DIR / "storage", data_dir / "storage")

            # SQLite has its own single message; legacy JSON must NOT be added on top
            _create_v1_db(
                data_dir / "opencode.db",
                [
                    (
                        "m_sql",
                        1797163200000,
                        json.dumps(
                            {
                                "role": "assistant",
                                "cost": 0.001,
                                "tokens": {"total": 250, "input": 150, "output": 100},
                            }
                        ),
                    )
                ],
            )

            ctx = _make_ctx(home)
            result = PROVIDER.collect(ctx)

            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["estimate_method"], "opencode_sqlite_db")
            self.assertEqual(
                result["totals"],
                {
                    "all": {"total_tokens": 250, "cost": 0.001},
                    "last_7_days": {"total_tokens": 250, "cost": 0.001},
                },
            )

    def test_empty_sqlite_falls_back_to_legacy_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            data_dir = home / ".local" / "share" / "opencode"
            shutil.copytree(FIXTURES_DIR / "storage", data_dir / "storage")
            _create_v1_db(data_dir / "opencode.db", [])

            ctx = _make_ctx(home)
            result = PROVIDER.collect(ctx)

            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["estimate_method"], "opencode_json_storage")
            self.assertEqual(result["totals"]["all"]["total_tokens"], 5500)

    def test_missing_storage_returns_not_configured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            ctx = _make_ctx(home)
            result = PROVIDER.collect(ctx)

            self.assertEqual(result["provider"], "opencode")
            self.assertEqual(result["status"], "not_configured")
            self.assertEqual(result["source"], "local_storage")
            self.assertEqual(result["windows"], [])
            self.assertIsNone(result["tokens_estimated"])
            self.assertIsNone(result["estimate_method"])
            self.assertEqual(result["note"], "OpenCode local storage not found.")
            self.assertNotIn("totals", result)

    def test_corrupt_sqlite_without_json_fallback_returns_parse_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            db_path = home / ".local" / "share" / "opencode" / "opencode.db"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            db_path.write_bytes(b"definitely not a valid sqlite database file")

            ctx = _make_ctx(home)
            result = PROVIDER.collect(ctx)

            self.assertEqual(result["provider"], "opencode")
            self.assertEqual(result["status"], "parse_error")
            self.assertEqual(result["source"], "local_storage")
            self.assertEqual(result["windows"], [])
            self.assertIsNone(result["tokens_estimated"])
            self.assertIsNone(result["estimate_method"])
            self.assertIn("note", result)

    def test_corrupt_sqlite_with_valid_json_fallback_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            data_dir = home / ".local" / "share" / "opencode"
            shutil.copytree(FIXTURES_DIR / "storage", data_dir / "storage")
            (data_dir / "opencode.db").write_bytes(b"corrupt sqlite bytes")

            ctx = _make_ctx(home)
            result = PROVIDER.collect(ctx)

            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["estimate_method"], "opencode_json_storage")
            self.assertEqual(result["totals"]["all"]["total_tokens"], 5500)

    def test_auth_status_reports_storage_state_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            ctx = _make_ctx(home)

            # None present
            st_none = PROVIDER.auth_status(ctx)
            self.assertEqual(
                st_none,
                {
                    "provider": "opencode",
                    "supports_login": False,
                    "own_login": False,
                    "storage_present": False,
                    "storage_type": None,
                },
            )

            # JSON present
            ctx_json = _make_ctx(home, env={"OPENCODE_DATA_DIR": str(FIXTURES_DIR)})
            st_json = PROVIDER.auth_status(ctx_json)
            self.assertEqual(
                st_json,
                {
                    "provider": "opencode",
                    "supports_login": False,
                    "own_login": False,
                    "storage_present": True,
                    "storage_type": "json",
                },
            )

            # SQLite present
            db_path = home / ".local" / "share" / "opencode" / "opencode.db"
            _create_v1_db(db_path, [])
            st_sql = PROVIDER.auth_status(ctx)
            self.assertEqual(
                st_sql,
                {
                    "provider": "opencode",
                    "supports_login": False,
                    "own_login": False,
                    "storage_present": True,
                    "storage_type": "sqlite",
                },
            )


if __name__ == "__main__":
    unittest.main()
