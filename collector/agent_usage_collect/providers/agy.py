"""Google Antigravity / Gemini (agy) usage provider."""

from __future__ import annotations

import json
import math
import sys
import urllib.parse
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from ..http_client import HttpTransportError
from ..normalizer import (
    build_provider_result,
    build_window,
    clamp_percent,
    normalize_reset_time,
    parse_timestamp_utc,
    utc_now,
)
from ..oauth import (
    generate_code_challenge,
    generate_code_verifier,
    generate_state,
    is_token_expired,
    parse_manual_callback_input,
    wait_for_oauth_callback,
)
from ..redact import redact_secrets
from .base import CollectorContext, Provider

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
# Preprod Code Assist host; the production host rejects Antigravity identities with 403.
QUOTA_URL = (
    "https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal:retrieveUserQuota"
)
CLIENT_ID = (
    "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com"
)
REDIRECT_URI = "http://localhost:51121/oauth-callback"
DEFAULT_USER_AGENT = "antigravity-cli/0.292.0"

SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/cclog",
    "https://www.googleapis.com/auth/experimentsandconfigs",
)

# Relative to ctx.home_dir, primary first. Read-only fallback.
CLI_CREDENTIAL_FILES: tuple[str, ...] = (
    ".gemini/antigravity-cli/antigravity-oauth-token",
    ".gemini/oauth_creds.json",
)

ESTIMATE_METHOD = "agy_local_session_logs"
NEON_4_ALIAS = "Gemini 4 Neon"


def _non_empty_str(value: Any) -> Optional[str]:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _as_non_neg_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and math.isfinite(value) and value >= 0:
        return int(value)
    return None


def _resolve_client_id(ctx: CollectorContext) -> str:
    env_val = _non_empty_str(ctx.env.get("AGENT_USAGE_AGY_CLIENT_ID"))
    if env_val:
        return env_val
    opt_val = _non_empty_str(ctx.config.provider_options.get("agy_client_id"))
    if opt_val:
        return opt_val
    return CLIENT_ID


def _resolve_client_secret(ctx: CollectorContext) -> Optional[str]:
    env_val = _non_empty_str(ctx.env.get("AGENT_USAGE_AGY_CLIENT_SECRET"))
    if env_val:
        return env_val
    return _non_empty_str(ctx.config.provider_options.get("agy_client_secret"))


def _resolve_user_agent(ctx: CollectorContext) -> str:
    opt_val = _non_empty_str(ctx.config.provider_options.get("agy_user_agent"))
    return opt_val or DEFAULT_USER_AGENT


def model_family(model_id: str) -> str:
    """Classify a Google Antigravity ``modelId`` into a usage window family."""
    lower = model_id.lower()
    if lower.startswith("gemini"):
        return "gemini"
    if lower.startswith("claude") or lower.startswith("gpt"):
        return "claude/gpt"
    return "other"


def model_alias(model_id: str) -> Optional[str]:
    """Return a human-friendly alias for known special models, or ``None``."""
    lower = model_id.lower()
    if lower == "gemini-4-neon" or (lower.startswith("gemini") and "neon" in lower):
        return NEON_4_ALIAS
    return None


def extract_cli_access_token(data: Any) -> Optional[str]:
    """Extract access token from top-level ``access_token`` or nested ``token.access_token``."""
    if not isinstance(data, Mapping):
        return None
    direct = _non_empty_str(data.get("access_token"))
    if direct:
        return direct
    nested_obj = data.get("token")
    if isinstance(nested_obj, Mapping):
        nested = _non_empty_str(nested_obj.get("access_token"))
        if nested:
            return nested
    return None


def extract_cli_expiry(data: Any) -> Any:
    """Extract expiry from CLI credential JSON (epoch ms or RFC 3339)."""
    if not isinstance(data, Mapping):
        return None
    for key in ("expiry_date", "expires_at", "expiry"):
        if data.get(key) is not None:
            return data.get(key)
    nested_obj = data.get("token")
    if isinstance(nested_obj, Mapping):
        for key in ("expiry", "expiry_date", "expires_at"):
            if nested_obj.get(key) is not None:
                return nested_obj.get(key)
    return None


def read_cli_credential(
    home_dir: Path,
) -> tuple[Optional[str], Any, Optional[str]]:
    """Read CLI OAuth credentials from ``home_dir`` (read-only).

    Mirrors ``agy.luau`` fallback semantics: if a candidate file exists but is
    unreadable, invalid JSON, or missing an access token, records ``parse_error``
    and continues to the next candidate.

    Returns ``(access_token, expiry_raw, error_status)``.
    """
    last_status: Optional[str] = None
    for rel in CLI_CREDENTIAL_FILES:
        path = home_dir / rel
        if not path.is_file():
            continue
        try:
            raw = path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except (OSError, ValueError):
            last_status = "parse_error"
            continue

        token = extract_cli_access_token(parsed)
        if token is not None:
            return token, extract_cli_expiry(parsed), None
        last_status = "parse_error"

    return None, None, last_status or "not_configured"


def parse_quota_response(
    payload: Any,
) -> tuple[Optional[list[dict[str, Any]]], Optional[list[dict[str, Any]]], Optional[str]]:
    """Parse ``retrieveUserQuota`` JSON payload into ``(windows, buckets, note)``.

    Returns ``(None, None, None)`` if the payload structure is invalid.
    """
    if not isinstance(payload, Mapping):
        return None, None, None
    raw_buckets = payload.get("buckets")
    if not isinstance(raw_buckets, list):
        return None, None, None

    buckets: list[dict[str, Any]] = []
    # Group by (family, resets_at_key) keeping max used_percent per group.
    grouped: dict[tuple[str, str], tuple[str, Optional[str], float]] = {}
    has_neon_4 = False

    for item in raw_buckets:
        if not isinstance(item, Mapping):
            return None, None, None
        raw_model_id = _non_empty_str(item.get("modelId"))
        if raw_model_id is None:
            return None, None, None

        remaining_raw = item.get("remainingFraction")
        if (
            isinstance(remaining_raw, bool)
            or not isinstance(remaining_raw, (int, float))
            or not math.isfinite(remaining_raw)
        ):
            return None, None, None

        remaining_fraction = float(remaining_raw)
        used_percent = clamp_percent((1.0 - remaining_fraction) * 100.0)
        resets_at = normalize_reset_time(item.get("resetTime"))
        family = model_family(raw_model_id)
        alias = model_alias(raw_model_id)
        if alias == NEON_4_ALIAS:
            has_neon_4 = True

        bucket_entry: dict[str, Any] = {
            "model_id": raw_model_id,
            "alias": alias,
            "family": family,
            "remaining_fraction": remaining_fraction,
            "used_percent": used_percent,
            "resets_at": resets_at,
        }
        token_type = _non_empty_str(item.get("tokenType"))
        if token_type is not None:
            bucket_entry["token_type"] = token_type
        buckets.append(bucket_entry)

        group_key = (family, resets_at or "")
        existing = grouped.get(group_key)
        if existing is None or used_percent > existing[2]:
            grouped[group_key] = (family, resets_at, used_percent)

    windows: list[dict[str, Any]] = []
    for key in sorted(grouped.keys()):
        family, resets_at, max_used = grouped[key]
        windows.append(
            build_window(
                label=family,
                used_percent=max_used,
                window_minutes=0,
                resets_at=resets_at,
            )
        )

    note: Optional[str] = None
    if not has_neon_4:
        note = "No Gemini 4 Neon bucket present in quota response."

    return windows, buckets, note


def _extract_token_counts(obj: Any) -> Optional[tuple[int, int, int]]:
    """Extract ``(total_tokens, input_tokens, output_tokens)`` from an explicit token dict.

    Returns ``None`` if no explicit numeric token fields are present.
    """
    if not isinstance(obj, Mapping):
        return None

    inp = None
    for key in ("input", "input_tokens", "prompt_tokens", "promptTokenCount"):
        val = _as_non_neg_int(obj.get(key))
        if val is not None:
            inp = val
            break

    out = None
    for key in ("output", "output_tokens", "completion_tokens", "candidatesTokenCount"):
        val = _as_non_neg_int(obj.get(key))
        if val is not None:
            out = val
            break

    cached = None
    for key in ("cached", "cached_tokens", "cachedContentTokenCount"):
        val = _as_non_neg_int(obj.get(key))
        if val is not None:
            cached = val
            break

    thoughts = None
    for key in ("thoughts", "thoughts_tokens", "thoughtsTokenCount"):
        val = _as_non_neg_int(obj.get(key))
        if val is not None:
            thoughts = val
            break

    tool = _as_non_neg_int(obj.get("tool"))

    total = None
    for key in ("total", "total_tokens", "totalTokenCount"):
        val = _as_non_neg_int(obj.get(key))
        if val is not None:
            total = val
            break

    if all(x is None for x in (inp, out, cached, thoughts, tool, total)):
        return None

    input_tokens = inp or 0
    output_tokens = out or 0
    if total is None:
        total = input_tokens + output_tokens + (cached or 0) + (thoughts or 0) + (tool or 0)

    return total, input_tokens, output_tokens


def _file_mtime_utc(path: Path) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


def _parse_entry_timestamp(
    obj: Mapping[str, Any],
    fallback: Optional[datetime],
) -> Optional[datetime]:
    for key in ("timestamp", "createdAt", "created_at", "time", "ts", "lastUpdated", "startTime"):
        dt = parse_timestamp_utc(obj.get(key))
        if dt is not None:
            return dt
    return fallback


def estimate_local_tokens(
    home_dir: Path,
    now: Optional[datetime] = None,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Scan local Gemini/Antigravity session logs under ``home_dir`` (read-only).

    Never invents numbers: returns ``(None, None)`` when no explicit numeric
    token counts are found.
    """
    cutoff = utc_now(now) - timedelta(days=7)

    all_total = 0
    all_input = 0
    all_output = 0
    recent_total = 0
    recent_input = 0
    recent_output = 0
    found_entries = 0

    def _add(counts: tuple[int, int, int], entry_dt: Optional[datetime]) -> None:
        nonlocal all_total, all_input, all_output
        nonlocal recent_total, recent_input, recent_output, found_entries
        total, inp, out = counts
        all_total += total
        all_input += inp
        all_output += out
        found_entries += 1
        if entry_dt is not None and entry_dt >= cutoff:
            recent_total += total
            recent_input += inp
            recent_output += out

    # 1. Gemini CLI chat sessions: ~/.gemini/tmp/*/chats/session-*.json
    tmp_dir = home_dir / ".gemini" / "tmp"
    if tmp_dir.is_dir():
        for session_path in sorted(tmp_dir.glob("*/chats/session-*.json")):
            if not session_path.is_file():
                continue
            try:
                raw = session_path.read_text(encoding="utf-8")
                data = json.loads(raw)
            except (OSError, ValueError):
                continue
            if not isinstance(data, Mapping):
                continue

            file_dt = _parse_entry_timestamp(data, _file_mtime_utc(session_path))
            messages = data.get("messages")
            if not isinstance(messages, list):
                continue
            for msg in messages:
                if not isinstance(msg, Mapping):
                    continue
                counts = _extract_token_counts(msg.get("tokens"))
                if counts is None:
                    continue
                msg_dt = _parse_entry_timestamp(msg, file_dt)
                _add(counts, msg_dt)

    # 2. Antigravity JSONL logs:
    #    - ~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl
    #    - ~/.gemini/antigravity/logs/**/*.jsonl
    jsonl_paths: list[Path] = []
    seen_resolved: set[Path] = set()

    brain_dir = home_dir / ".gemini" / "antigravity" / "brain"
    if brain_dir.is_dir():
        for path in sorted(brain_dir.glob("*/.system_generated/logs/transcript.jsonl")):
            if path.is_file():
                resolved = path.resolve()
                if resolved not in seen_resolved:
                    seen_resolved.add(resolved)
                    jsonl_paths.append(path)

    logs_dir = home_dir / ".gemini" / "antigravity" / "logs"
    if logs_dir.is_dir():
        for path in sorted(logs_dir.rglob("*.jsonl")):
            if path.is_file():
                resolved = path.resolve()
                if resolved not in seen_resolved:
                    seen_resolved.add(resolved)
                    jsonl_paths.append(path)

    for jsonl_path in jsonl_paths:
        file_dt = _file_mtime_utc(jsonl_path)
        try:
            text = jsonl_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except ValueError:
                continue
            if not isinstance(record, Mapping):
                continue

            counts = None
            for field_name in ("usage", "token_usage", "tokens"):
                counts = _extract_token_counts(record.get(field_name))
                if counts is not None:
                    break
            if counts is None:
                nested_msg = record.get("message")
                if isinstance(nested_msg, Mapping):
                    for field_name in ("usage", "token_usage", "tokens"):
                        counts = _extract_token_counts(nested_msg.get(field_name))
                        if counts is not None:
                            break
            if counts is None:
                continue

            entry_dt = _parse_entry_timestamp(record, file_dt)
            _add(counts, entry_dt)

    if found_entries == 0:
        return None, None

    return (
        {
            "all": {
                "total_tokens": all_total,
                "input_tokens": all_input,
                "output_tokens": all_output,
            },
            "last_7_days": {
                "total_tokens": recent_total,
                "input_tokens": recent_input,
                "output_tokens": recent_output,
            },
        },
        ESTIMATE_METHOD,
    )


def _compute_expires_at(
    token_payload: Mapping[str, Any],
    now: Optional[datetime],
) -> Optional[str]:
    expires_in = token_payload.get("expires_in")
    if (
        not isinstance(expires_in, bool)
        and isinstance(expires_in, (int, float))
        and math.isfinite(expires_in)
        and expires_in > 0
    ):
        dt = utc_now(now) + timedelta(seconds=float(expires_in))
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return normalize_reset_time(token_payload.get("expires_at"))


def _format_oauth_error(status: int, body: str, extra_secrets: tuple[str, ...] = ()) -> str:
    detail = ""
    try:
        parsed = json.loads(body)
        if isinstance(parsed, Mapping):
            err = _non_empty_str(parsed.get("error"))
            desc = _non_empty_str(parsed.get("error_description"))
            if err and desc:
                detail = f": {err} ({desc})"
            elif err:
                detail = f": {err}"
    except ValueError:
        pass
    return redact_secrets(
        f"Google OAuth token request failed with HTTP {status}{detail}",
        extra_secrets=extra_secrets,
    )


class AgyProvider(Provider):
    """Google Antigravity / Gemini usage provider."""

    name: str = "agy"
    supports_login: bool = True

    def _build_authorize_url(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        state: str,
    ) -> str:
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        return f"{AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"

    def _refresh_own_token(
        self,
        ctx: CollectorContext,
        stored: Mapping[str, Any],
    ) -> tuple[Optional[dict[str, Any]], Optional[str], Optional[str]]:
        """Refresh collector-owned OAuth token via Google's token endpoint.

        Returns ``(updated_token_dict, error_status, note)``.
        NEVER touches CLI credential files under ``~/.gemini/``.
        """
        refresh_token = _non_empty_str(stored.get("refresh_token"))
        if not refresh_token:
            return None, "auth_expired", None

        client_id = _resolve_client_id(ctx)
        client_secret = _resolve_client_secret(ctx)

        form_body: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        }
        extra_secrets = [refresh_token]
        if client_secret:
            form_body["client_secret"] = client_secret
            extra_secrets.append(client_secret)

        try:
            resp = ctx.http_client.request(
                "POST",
                TOKEN_URL,
                form_body=form_body,
            )
        except HttpTransportError as exc:
            return None, "network_error", redact_secrets(str(exc), extra_secrets=extra_secrets)

        if resp.status in (400, 401):
            return (
                None,
                "auth_expired",
                _format_oauth_error(resp.status, resp.body, extra_secrets=tuple(extra_secrets)),
            )
        if not (200 <= resp.status < 300):
            return (
                None,
                "network_error",
                _format_oauth_error(resp.status, resp.body, extra_secrets=tuple(extra_secrets)),
            )

        try:
            data = resp.json()
        except ValueError as exc:
            return None, "parse_error", redact_secrets(str(exc), extra_secrets=extra_secrets)

        if not isinstance(data, Mapping):
            return None, "parse_error", "Invalid JSON token refresh response."

        new_access = _non_empty_str(data.get("access_token"))
        if not new_access:
            return None, "parse_error", "Token refresh response missing access_token."

        new_refresh = _non_empty_str(data.get("refresh_token")) or refresh_token
        expires_at = _compute_expires_at(data, ctx.now)

        updated: dict[str, Any] = {
            "access_token": new_access,
            "refresh_token": new_refresh,
            "expires_at": expires_at,
            "token_type": _non_empty_str(data.get("token_type"))
            or _non_empty_str(stored.get("token_type"))
            or "Bearer",
            "obtained_at": utc_now(ctx.now).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        scope = _non_empty_str(data.get("scope")) or _non_empty_str(stored.get("scope"))
        if scope:
            updated["scope"] = scope

        ctx.token_store.set(self.name, updated)
        return updated, None, None

    def _fetch_quota(
        self,
        ctx: CollectorContext,
        access_token: str,
    ) -> tuple[Optional[Any], Optional[str], Optional[str]]:
        """Call ``retrieveUserQuota`` and return ``(parsed_json, error_status, note)``."""
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "User-Agent": _resolve_user_agent(ctx),
        }
        try:
            resp = ctx.http_client.request(
                "POST",
                QUOTA_URL,
                headers=headers,
                json_body={},
            )
        except HttpTransportError as exc:
            return None, "network_error", redact_secrets(str(exc), extra_secrets=(access_token,))

        if resp.status == 401:
            return None, "auth_expired", None
        if not (200 <= resp.status < 300):
            return (
                None,
                "network_error",
                redact_secrets(
                    f"retrieveUserQuota returned HTTP {resp.status}",
                    extra_secrets=(access_token,),
                ),
            )

        try:
            data = resp.json()
        except ValueError as exc:
            return None, "parse_error", redact_secrets(str(exc), extra_secrets=(access_token,))

        return data, None, None

    def collect(self, ctx: CollectorContext) -> dict[str, Any]:
        """Collect normalized Google Antigravity usage windows, buckets, and local estimates."""
        tokens_estimated, estimate_method = estimate_local_tokens(
            ctx.home_dir, now=ctx.now
        )

        own_token = ctx.token_store.get(self.name)
        has_own_token = isinstance(own_token, Mapping) and bool(
            _non_empty_str(own_token.get("access_token"))
            or _non_empty_str(own_token.get("refresh_token"))
        )

        source: str
        access_token: Optional[str] = None
        refreshed_this_run = False

        if has_own_token and own_token is not None:
            source = "own_login"
            access_token = _non_empty_str(own_token.get("access_token"))
            needs_refresh = (access_token is None) or is_token_expired(
                own_token.get("expires_at"), now=ctx.now
            )
            if needs_refresh:
                updated, err_status, err_note = self._refresh_own_token(ctx, own_token)
                if err_status is not None or updated is None:
                    return build_provider_result(
                        provider=self.name,
                        status=err_status or "auth_expired",
                        source=source,
                        tokens_estimated=tokens_estimated,
                        estimate_method=estimate_method,
                        note=err_note,
                    )
                own_token = updated
                access_token = _non_empty_str(updated.get("access_token"))
                refreshed_this_run = True
        else:
            cli_token, cli_expiry, cli_err = read_cli_credential(ctx.home_dir)
            if cli_token is None:
                return build_provider_result(
                    provider=self.name,
                    status=cli_err or "not_configured",
                    source="cli_file" if cli_err == "parse_error" else None,
                    tokens_estimated=tokens_estimated,
                    estimate_method=estimate_method,
                )
            source = "cli_file"
            if cli_expiry is not None and is_token_expired(
                cli_expiry, now=ctx.now, skew_seconds=0
            ):
                return build_provider_result(
                    provider=self.name,
                    status="auth_expired",
                    source=source,
                    tokens_estimated=tokens_estimated,
                    estimate_method=estimate_method,
                )
            access_token = cli_token

        assert access_token is not None
        payload, fetch_err, fetch_note = self._fetch_quota(ctx, access_token)

        # Retry once after refresh ONLY for collector-owned logins.
        if (
            fetch_err == "auth_expired"
            and source == "own_login"
            and not refreshed_this_run
            and own_token is not None
            and _non_empty_str(own_token.get("refresh_token")) is not None
        ):
            updated, refresh_err, refresh_note = self._refresh_own_token(ctx, own_token)
            if refresh_err is not None or updated is None:
                return build_provider_result(
                    provider=self.name,
                    status=refresh_err or "auth_expired",
                    source=source,
                    tokens_estimated=tokens_estimated,
                    estimate_method=estimate_method,
                    note=refresh_note,
                )
            retry_token = _non_empty_str(updated.get("access_token"))
            assert retry_token is not None
            payload, fetch_err, fetch_note = self._fetch_quota(ctx, retry_token)

        if fetch_err is not None:
            return build_provider_result(
                provider=self.name,
                status=fetch_err,
                source=source,
                tokens_estimated=tokens_estimated,
                estimate_method=estimate_method,
                note=fetch_note,
            )

        windows, buckets, parse_note = parse_quota_response(payload)
        if windows is None or buckets is None:
            return build_provider_result(
                provider=self.name,
                status="parse_error",
                source=source,
                tokens_estimated=tokens_estimated,
                estimate_method=estimate_method,
                note="Unexpected retrieveUserQuota response structure.",
            )

        return build_provider_result(
            provider=self.name,
            status="ok",
            windows=windows,
            source=source,
            tokens_estimated=tokens_estimated,
            estimate_method=estimate_method,
            buckets=buckets,
            note=parse_note,
        )

    def login(
        self,
        ctx: CollectorContext,
        *,
        device_auth: bool = False,
        manual: bool = False,
        input_fn: Optional[Callable[[str], str]] = None,
        output_fn: Optional[Callable[[str], None]] = None,
        open_browser_fn: Optional[Callable[[str], Any]] = None,
    ) -> dict[str, Any]:
        """Run interactive Google OAuth 2.0 + PKCE login and save tokens in ``ctx.token_store``."""
        client_id = _resolve_client_id(ctx)
        client_secret = _resolve_client_secret(ctx)
        redirect_uri = REDIRECT_URI

        verifier = generate_code_verifier()
        challenge = generate_code_challenge(verifier)
        state = generate_state()

        auth_url = self._build_authorize_url(
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=challenge,
            state=state,
        )

        emit = output_fn if output_fn is not None else (lambda msg: print(msg, file=sys.stderr))
        read_input = input_fn if input_fn is not None else input
        open_browser = open_browser_fn if open_browser_fn is not None else webbrowser.open

        def _prompt_manual() -> tuple[str, Optional[str]]:
            emit("Open this URL in your browser to sign in to Google (Antigravity):")
            emit(auth_url)
            raw = read_input("Paste the full redirect URL (or authorization code): ")
            code_val, state_val = parse_manual_callback_input(raw)
            if not code_val:
                raise ValueError("No authorization code was provided.")
            if state_val is not None and state_val != state:
                raise ValueError("OAuth state mismatch.")
            return code_val, state_val

        use_manual = bool(manual or device_auth)
        if use_manual:
            if device_auth and not manual:
                emit(
                    "Google Antigravity uses OAuth PKCE; using manual redirect URL paste mode."
                )
            code, _returned_state = _prompt_manual()
        else:
            parsed_redirect = urllib.parse.urlparse(redirect_uri)
            host = parsed_redirect.hostname or "127.0.0.1"
            port = parsed_redirect.port or 51121
            path = parsed_redirect.path or "/oauth-callback"

            def _on_ready(_bound_port: int) -> None:
                emit("Opening browser for Google (Antigravity) sign-in...")
                emit(f"If your browser does not open, visit:\n{auth_url}")
                try:
                    open_browser(auth_url)
                except Exception:  # noqa: BLE001
                    pass

            try:
                code, _returned_state = wait_for_oauth_callback(
                    host=host,
                    port=port,
                    expected_path=path,
                    expected_state=state,
                    timeout=180.0,
                    on_ready=_on_ready,
                )
            except OSError:
                emit(
                    f"Could not bind localhost callback port {port}; falling back to manual paste."
                )
                code, _returned_state = _prompt_manual()

        form_body: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        }
        extra_secrets: list[str] = [code, verifier]
        if client_secret:
            form_body["client_secret"] = client_secret
            extra_secrets.append(client_secret)

        resp = ctx.http_client.request(
            "POST",
            TOKEN_URL,
            form_body=form_body,
        )
        if not (200 <= resp.status < 300):
            raise RuntimeError(
                _format_oauth_error(
                    resp.status, resp.body, extra_secrets=tuple(extra_secrets)
                )
            )

        data = resp.json()
        if not isinstance(data, Mapping):
            raise ValueError("Invalid JSON response from Google token endpoint.")

        access_token = _non_empty_str(data.get("access_token"))
        if not access_token:
            raise ValueError("Google token response did not include an access_token.")

        refresh_token = _non_empty_str(data.get("refresh_token"))
        expires_at = _compute_expires_at(data, ctx.now)

        token_record: dict[str, Any] = {
            "access_token": access_token,
            "expires_at": expires_at,
            "token_type": _non_empty_str(data.get("token_type")) or "Bearer",
            "obtained_at": utc_now(ctx.now).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if refresh_token:
            token_record["refresh_token"] = refresh_token
        scope = _non_empty_str(data.get("scope"))
        if scope:
            token_record["scope"] = scope

        ctx.token_store.set(self.name, token_record)
        return {
            "provider": self.name,
            "logged_in": True,
            "has_refresh_token": bool(refresh_token),
            "expires_at": expires_at,
            "backend": ctx.token_store.backend_name,
        }

    def auth_status(self, ctx: CollectorContext) -> dict[str, Any]:
        """Return safe non-secret authentication status metadata."""
        token = ctx.token_store.get(self.name)
        has_own = isinstance(token, Mapping) and bool(
            _non_empty_str(token.get("access_token"))
            or _non_empty_str(token.get("refresh_token"))
        )
        cli_present = any(
            (ctx.home_dir / rel).is_file() for rel in CLI_CREDENTIAL_FILES
        )
        return {
            "provider": self.name,
            "supports_login": self.supports_login,
            "own_login": has_own,
            "cli_file_present": cli_present,
            "backend": ctx.token_store.backend_name,
        }


PROVIDER = AgyProvider()
