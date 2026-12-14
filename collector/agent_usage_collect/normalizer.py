"""Output schema builders, UTC timestamp parsing, and percentage clamping."""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

VALID_STATUSES: tuple[str, ...] = (
    "ok",
    "not_configured",
    "auth_expired",
    "network_error",
    "parse_error",
    "unsupported",
)

VALID_SOURCES: tuple[str, ...] = (
    "own_login",
    "cli_file",
    "sessions_fallback",
    "local_storage",
)

_DIGITS_RE = re.compile(r"^\d+(?:\.\d+)?$")
_RFC3339_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d+))?(Z|z|([+-])(\d{2}):?(\d{2}))$"
)


def utc_now(now: Optional[datetime] = None) -> datetime:
    """Return a timezone-aware UTC datetime."""
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def utc_now_iso(now: Optional[datetime] = None) -> str:
    """Return a UTC ISO 8601 timestamp formatted as ``YYYY-MM-DDTHH:MM:SSZ``."""
    return utc_now(now).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_timestamp_utc(value: Any) -> Optional[datetime]:
    """Parse epoch seconds/milliseconds or RFC 3339 / ISO 8601 into UTC datetime."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return utc_now(value)
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return None
        ts = float(value)
        if abs(ts) > 1e12:
            ts = ts / 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if _DIGITS_RE.match(text):
            return parse_timestamp_utc(float(text))
        match = _RFC3339_RE.match(text)
        if not match:
            return None
        year = int(match.group(1))
        month = int(match.group(2))
        day = int(match.group(3))
        hour = int(match.group(4))
        minute = int(match.group(5))
        second = int(match.group(6))
        frac = match.group(7) or ""
        microsecond = int(frac[:6].ljust(6, "0")) if frac else 0

        tz_token = match.group(8)
        if tz_token in ("Z", "z"):
            tz = timezone.utc
        else:
            sign = -1 if match.group(9) == "-" else 1
            off_h = int(match.group(10))
            off_m = int(match.group(11))
            if off_h > 23 or off_m > 59:
                return None
            tz = timezone(timedelta(seconds=sign * (off_h * 3600 + off_m * 60)))

        try:
            dt = datetime(year, month, day, hour, minute, second, microsecond, tzinfo=tz)
        except ValueError:
            return None
        return dt.astimezone(timezone.utc)
    return None


def normalize_reset_time(value: Any) -> Optional[str]:
    """Normalize a reset timestamp into ``YYYY-MM-DDTHH:MM:SSZ`` or ``None``."""
    dt = parse_timestamp_utc(value)
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def clamp_percent(value: float) -> float:
    """Clamp ``value`` to ``[0.0, 100.0]`` and round to 2 decimal places."""
    num = float(value)
    if math.isnan(num):
        raise ValueError("Percentage value cannot be NaN")
    if num < 0.0:
        return 0.0
    if num > 100.0:
        return 100.0
    return round(num, 2)


def build_window(
    label: str,
    used_percent: float,
    window_minutes: int,
    resets_at: Any = None,
) -> dict[str, Any]:
    """Build a normalized usage window entry."""
    return {
        "label": str(label),
        "used_percent": clamp_percent(used_percent),
        "window_minutes": int(window_minutes),
        "resets_at": normalize_reset_time(resets_at),
    }


def build_provider_result(
    provider: str,
    status: str,
    windows: Optional[list[dict[str, Any]]] = None,
    source: Optional[str] = None,
    tokens_estimated: Optional[dict[str, Any]] = None,
    estimate_method: Optional[str] = None,
    buckets: Optional[list[dict[str, Any]]] = None,
    totals: Optional[dict[str, Any]] = None,
    plan: Optional[str] = None,
    credits: Optional[Any] = None,
    note: Optional[str] = None,
) -> dict[str, Any]:
    """Build a normalized provider result matching the Grok Bot ingest schema."""
    if status not in VALID_STATUSES:
        raise ValueError(f"Invalid status {status!r}; expected one of {VALID_STATUSES}")
    if source is not None and source not in VALID_SOURCES:
        raise ValueError(f"Invalid source {source!r}; expected one of {VALID_SOURCES}")

    result: dict[str, Any] = {
        "provider": str(provider),
        "status": status,
        "windows": list(windows) if windows is not None else [],
        "tokens_estimated": tokens_estimated,
        "estimate_method": estimate_method,
    }
    if source is not None:
        result["source"] = source
    if buckets is not None:
        result["buckets"] = buckets
    if totals is not None:
        result["totals"] = totals
    if plan is not None:
        result["plan"] = plan
    if credits is not None:
        result["credits"] = credits
    if note is not None:
        result["note"] = note
    return result


def build_report(
    device: str,
    providers: list[dict[str, Any]],
    generated_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """Build the top-level normalized collector report payload."""
    return {
        "device": str(device),
        "generated_at": utc_now_iso(generated_at),
        "providers": list(providers),
    }
