"""OpenCode local storage usage provider (strictly read-only)."""

from __future__ import annotations

import contextlib
import json
import math
import sqlite3
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from ..normalizer import build_provider_result, parse_timestamp_utc, utc_now
from .base import CollectorContext, Provider

_SQLITE_TABLE_CANDIDATES: tuple[str, ...] = ("message", "session_message")
_SQLITE_TIME_COLUMNS: tuple[str, ...] = (
    "time_created",
    "created_at",
    "timestamp",
    "time_updated",
    "updated_at",
)


@dataclass
class _UsageBuckets:
    """Accumulated token and cost counters for all-time and last-7-days windows."""

    all_total_tokens: int = 0
    all_input_tokens: int = 0
    all_output_tokens: int = 0
    all_cost: float = 0.0
    week_total_tokens: int = 0
    week_input_tokens: int = 0
    week_output_tokens: int = 0
    week_cost: float = 0.0
    message_count: int = 0
    malformed_count: int = 0

    def add(
        self,
        *,
        total_tokens: int,
        input_tokens: int,
        output_tokens: int,
        cost: float,
        in_last_7_days: bool,
    ) -> None:
        self.message_count += 1
        self.all_total_tokens += total_tokens
        self.all_input_tokens += input_tokens
        self.all_output_tokens += output_tokens
        self.all_cost += cost
        if in_last_7_days:
            self.week_total_tokens += total_tokens
            self.week_input_tokens += input_tokens
            self.week_output_tokens += output_tokens
            self.week_cost += cost


def _expand_path(raw: str, home_dir: Path) -> Path:
    """Expand leading ``~`` relative to ``home_dir`` without reading host env."""
    text = raw.strip()
    if text == "~":
        return home_dir
    if text.startswith("~/"):
        return home_dir / text[2:]
    return Path(text)


def resolve_data_dir(ctx: CollectorContext) -> Path:
    """Resolve the OpenCode local data directory from ``ctx.env`` and ``ctx.home_dir``."""
    for env_key in ("OPENCODE_DATA_DIR", "OPENCODE_DATA"):
        val = ctx.env.get(env_key, "").strip()
        if val:
            return _expand_path(val, ctx.home_dir)

    xdg_data = ctx.env.get("XDG_DATA_HOME", "").strip()
    if xdg_data:
        return _expand_path(xdg_data, ctx.home_dir) / "opencode"

    return ctx.home_dir / ".local" / "share" / "opencode"


def _find_sqlite_dbs(data_dir: Path) -> list[Path]:
    """Return ``[opencode.db]`` if present, else all ``*.db`` files in ``data_dir``."""
    if not data_dir.is_dir():
        return []
    primary = data_dir / "opencode.db"
    if primary.is_file():
        return [primary]
    return sorted(p for p in data_dir.glob("*.db") if p.is_file())


def _find_legacy_json_files(data_dir: Path) -> list[Path]:
    """Return all legacy JSON message files under ``<data_dir>/storage/message``."""
    msg_dir = data_dir / "storage" / "message"
    if not msg_dir.is_dir():
        return []
    return sorted(p for p in msg_dir.rglob("*.json") if p.is_file())


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _to_non_negative_int(value: Any) -> int:
    if not _is_finite_number(value):
        return 0
    num = int(round(float(value)))
    return num if num > 0 else 0


def _to_non_negative_float(value: Any) -> float:
    if not _is_finite_number(value):
        return 0.0
    num = float(value)
    return num if num > 0.0 else 0.0


def _parse_any_timestamp(value: Any) -> Optional[datetime]:
    """Parse epoch ms/s, RFC 3339, or naive ISO 8601 strings as UTC."""
    parsed = parse_timestamp_utc(value)
    if parsed is not None:
        return parsed
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        return utc_now(dt)
    return None


def _extract_message_timestamp(
    payload: dict[str, Any],
    row_time: Any = None,
) -> Optional[datetime]:
    """Extract a UTC timestamp from SQLite row column or JSON payload fields."""
    if row_time is not None:
        ts = _parse_any_timestamp(row_time)
        if ts is not None:
            return ts

    time_obj = payload.get("time")
    if isinstance(time_obj, dict):
        for key in ("created", "completed", "updated"):
            ts = _parse_any_timestamp(time_obj.get(key))
            if ts is not None:
                return ts

    for key in ("time_created", "created_at", "createdAt", "timestamp", "time_updated"):
        ts = _parse_any_timestamp(payload.get(key))
        if ts is not None:
            return ts

    return None


def _extract_usage(
    payload: dict[str, Any],
    row_time: Any,
    cutoff: datetime,
    buckets: _UsageBuckets,
) -> bool:
    """Parse one message dict and add assistant/usage metrics into ``buckets``.

    Returns ``True`` if the entry was recognized as an assistant or usage-bearing
    message, ``False`` otherwise (for example, a plain user message).
    """
    role = payload.get("role")
    raw_tokens = payload.get("tokens")
    if not isinstance(raw_tokens, dict):
        alt_usage = payload.get("usage")
        raw_tokens = alt_usage if isinstance(alt_usage, dict) else None

    raw_cost = payload.get("cost")
    has_tokens = isinstance(raw_tokens, dict) and len(raw_tokens) > 0
    has_cost = _is_finite_number(raw_cost)

    if role != "assistant" and not (has_tokens or has_cost):
        return False

    input_tokens = 0
    output_tokens = 0
    total_tokens = 0

    if isinstance(raw_tokens, dict):
        for key in ("input", "input_tokens", "prompt_tokens"):
            if key in raw_tokens and _is_finite_number(raw_tokens[key]):
                input_tokens = _to_non_negative_int(raw_tokens[key])
                break

        for key in ("output", "output_tokens", "completion_tokens"):
            if key in raw_tokens and _is_finite_number(raw_tokens[key]):
                output_tokens = _to_non_negative_int(raw_tokens[key])
                break

        explicit_total: Optional[int] = None
        for key in ("total", "total_tokens"):
            val = raw_tokens.get(key)
            if _is_finite_number(val) and float(val) > 0.0:
                explicit_total = _to_non_negative_int(val)
                break

        if explicit_total is not None and explicit_total > 0:
            total_tokens = explicit_total
        else:
            total_tokens = input_tokens + output_tokens

    cost = _to_non_negative_float(raw_cost)
    msg_ts = _extract_message_timestamp(payload, row_time=row_time)
    in_last_7_days = msg_ts is not None and msg_ts >= cutoff

    buckets.add(
        total_tokens=total_tokens,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost=cost,
        in_last_7_days=in_last_7_days,
    )
    return True


def _sqlite_ro_uri(db_path: Path) -> str:
    quoted = urllib.parse.quote(str(db_path), safe="/:\\")
    return f"file:{quoted}?mode=ro"


def _read_single_sqlite_db(
    db_path: Path,
    cutoff: datetime,
    buckets: _UsageBuckets,
) -> tuple[bool, int]:
    """Read messages from a single SQLite database strictly read-only.

    Returns ``(table_found, messages_added)``.
    Raises ``sqlite3.DatabaseError`` if the database cannot be opened or read.
    """
    uri = _sqlite_ro_uri(db_path)
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row[0] for row in cursor.fetchall() if row and isinstance(row[0], str)}

        table_found = False
        messages_added = 0

        for table_name in _SQLITE_TABLE_CANDIDATES:
            if table_name not in tables:
                continue

            cursor.execute(f'PRAGMA table_info("{table_name}")')
            columns = [row[1] for row in cursor.fetchall() if len(row) > 1]
            if "data" not in columns:
                continue

            table_found = True
            time_col = next((c for c in _SQLITE_TIME_COLUMNS if c in columns), None)

            if time_col is not None:
                query = f'SELECT data, "{time_col}" FROM "{table_name}"'
            else:
                query = f'SELECT data, NULL FROM "{table_name}"'

            cursor.execute(query)
            table_messages = 0
            for raw_data, row_time in cursor:
                if raw_data is None:
                    continue
                if isinstance(raw_data, bytes):
                    try:
                        raw_text = raw_data.decode("utf-8")
                    except UnicodeDecodeError:
                        buckets.malformed_count += 1
                        continue
                elif isinstance(raw_data, str):
                    raw_text = raw_data
                else:
                    buckets.malformed_count += 1
                    continue

                try:
                    payload = json.loads(raw_text)
                except json.JSONDecodeError:
                    buckets.malformed_count += 1
                    continue

                if not isinstance(payload, dict):
                    buckets.malformed_count += 1
                    continue

                if _extract_usage(payload, row_time, cutoff, buckets):
                    table_messages += 1

            messages_added += table_messages
            if table_messages > 0:
                # Stop after the first populated table to prevent double-counting
                # if both v1 and v2 tables coexist in one database.
                break

        return table_found, messages_added


def _read_sqlite_dbs(
    db_paths: list[Path],
    cutoff: datetime,
) -> tuple[_UsageBuckets, bool, Optional[str]]:
    """Read usage from candidate SQLite databases.

    Returns ``(buckets, readable_db_found, last_error)``.
    """
    buckets = _UsageBuckets()
    readable_db_found = False
    last_error: Optional[str] = None

    for db_path in db_paths:
        try:
            _table_found, _added = _read_single_sqlite_db(db_path, cutoff, buckets)
            readable_db_found = True
        except sqlite3.DatabaseError as exc:
            last_error = str(exc) or exc.__class__.__name__
        except OSError as exc:
            last_error = str(exc) or exc.__class__.__name__

    return buckets, readable_db_found, last_error


def _read_legacy_json_files(
    json_paths: list[Path],
    cutoff: datetime,
) -> tuple[_UsageBuckets, int]:
    """Read usage from legacy JSON message files.

    Returns ``(buckets, valid_json_file_count)``.
    """
    buckets = _UsageBuckets()
    valid_json_files = 0

    for path in json_paths:
        try:
            raw = path.read_text(encoding="utf-8")
            payload = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            buckets.malformed_count += 1
            continue

        if not isinstance(payload, dict):
            buckets.malformed_count += 1
            continue

        valid_json_files += 1
        _extract_usage(payload, row_time=None, cutoff=cutoff, buckets=buckets)

    return buckets, valid_json_files


def _build_ok_result(
    provider_name: str,
    buckets: _UsageBuckets,
    estimate_method: str,
) -> dict[str, Any]:
    return build_provider_result(
        provider=provider_name,
        status="ok",
        windows=[],
        source="local_storage",
        totals={
            "all": {
                "total_tokens": buckets.all_total_tokens,
                "cost": round(buckets.all_cost, 6),
            },
            "last_7_days": {
                "total_tokens": buckets.week_total_tokens,
                "cost": round(buckets.week_cost, 6),
            },
        },
        tokens_estimated={
            "all": {
                "total_tokens": buckets.all_total_tokens,
                "input_tokens": buckets.all_input_tokens,
                "output_tokens": buckets.all_output_tokens,
            },
            "last_7_days": {
                "total_tokens": buckets.week_total_tokens,
                "input_tokens": buckets.week_input_tokens,
                "output_tokens": buckets.week_output_tokens,
            },
        },
        estimate_method=estimate_method,
    )


class OpenCodeProvider(Provider):
    """Collects token and cost totals from OpenCode local SQLite or JSON storage."""

    name: str = "opencode"
    supports_login: bool = False

    def login(
        self,
        ctx: CollectorContext,
        *,
        device_auth: bool = False,
        manual: bool = False,
    ) -> dict[str, Any]:
        raise NotImplementedError(
            "opencode uses local storage only; no account login needed."
        )

    def auth_status(self, ctx: CollectorContext) -> dict[str, Any]:
        data_dir = resolve_data_dir(ctx)
        db_paths = _find_sqlite_dbs(data_dir)
        json_paths = _find_legacy_json_files(data_dir)

        storage_type: Optional[str]
        if db_paths:
            storage_present = True
            storage_type = "sqlite"
        elif json_paths:
            storage_present = True
            storage_type = "json"
        else:
            storage_present = False
            storage_type = None

        return {
            "provider": self.name,
            "supports_login": False,
            "own_login": False,
            "storage_present": storage_present,
            "storage_type": storage_type,
        }

    def collect(self, ctx: CollectorContext) -> dict[str, Any]:
        data_dir = resolve_data_dir(ctx)
        now = utc_now(ctx.now)
        cutoff = now - timedelta(days=7)

        db_paths = _find_sqlite_dbs(data_dir)
        json_paths = _find_legacy_json_files(data_dir)

        sqlite_error: Optional[str] = None
        sqlite_readable = False
        sqlite_buckets: Optional[_UsageBuckets] = None

        if db_paths:
            sqlite_buckets, sqlite_readable, sqlite_error = _read_sqlite_dbs(
                db_paths, cutoff
            )
            if sqlite_readable and sqlite_buckets.message_count > 0:
                return _build_ok_result(
                    self.name,
                    sqlite_buckets,
                    estimate_method="opencode_sqlite_db",
                )

        if json_paths:
            json_buckets, valid_json_files = _read_legacy_json_files(json_paths, cutoff)
            if valid_json_files > 0:
                return _build_ok_result(
                    self.name,
                    json_buckets,
                    estimate_method="opencode_json_storage",
                )
            if not db_paths:
                return build_provider_result(
                    provider=self.name,
                    status="parse_error",
                    windows=[],
                    source="local_storage",
                    tokens_estimated=None,
                    estimate_method=None,
                    note="Failed to parse OpenCode legacy JSON storage files.",
                )

        if db_paths:
            if sqlite_readable and sqlite_buckets is not None:
                return _build_ok_result(
                    self.name,
                    sqlite_buckets,
                    estimate_method="opencode_sqlite_db",
                )
            return build_provider_result(
                provider=self.name,
                status="parse_error",
                windows=[],
                source="local_storage",
                tokens_estimated=None,
                estimate_method=None,
                note=(
                    f"Failed to read OpenCode SQLite database: {sqlite_error}"
                    if sqlite_error
                    else "Failed to read OpenCode SQLite database."
                ),
            )

        return build_provider_result(
            provider=self.name,
            status="not_configured",
            windows=[],
            source="local_storage",
            tokens_estimated=None,
            estimate_method=None,
            note="OpenCode local storage not found.",
        )


PROVIDER = OpenCodeProvider()
