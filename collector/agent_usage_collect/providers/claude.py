"""Claude (Anthropic) usage provider with own OAuth PKCE login and CLI fallback."""

from __future__ import annotations

import json
import math
import sys
import urllib.parse
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from ..http_client import HttpResponse, HttpTransportError
from ..normalizer import (
    build_provider_result,
    build_window,
    clamp_percent,
    normalize_reset_time,
    parse_timestamp_utc,
    utc_now,
    utc_now_iso,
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

CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
AUTHORIZE_URL = "https://claude.ai/oauth/authorize"
TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
MANUAL_REDIRECT_URI = "https://platform.claude.com/oauth/code/callback"
SCOPES = "user:profile user:inference user:sessions:claude_code"

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
ANTHROPIC_BETA_HEADER = "oauth-2025-04-20"
DEFAULT_USER_AGENT = "claude-code/2.1.0"
ESTIMATE_METHOD = "claude_projects_jsonl"

_CORE_WINDOW_SPECS: tuple[tuple[str, str, int], ...] = (
    ("five_hour", "five_hour", 300),
    ("seven_day", "seven_day", 10080),
)

_OPTIONAL_WINDOW_SPECS: tuple[tuple[str, str, int], ...] = (
    ("seven_day_sonnet", "seven_day_sonnet", 10080),
    ("seven_day_opus", "seven_day_opus", 10080),
    ("seven_day_oauth_apps", "seven_day_oauth_apps", 10080),
)


def _non_empty_str(value: Any) -> Optional[str]:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _non_neg_int(value: Any) -> Optional[int]:
    if _is_finite_number(value) and value >= 0:
        return int(value)
    return None


def _resolve_user_agent(ctx: CollectorContext) -> str:
    opts = ctx.config.provider_options
    if isinstance(opts, Mapping):
        custom = _non_empty_str(opts.get("claude_user_agent"))
        if custom:
            return custom
    return DEFAULT_USER_AGENT


def resolve_claude_config_dir(ctx: CollectorContext) -> Path:
    """Resolve Claude's local config dir without reading real OS $HOME."""
    raw_dir = _non_empty_str(ctx.env.get("CLAUDE_CONFIG_DIR"))
    if raw_dir:
        if raw_dir == "~":
            return ctx.home_dir
        if raw_dir.startswith("~/") or raw_dir.startswith("~\\"):
            return ctx.home_dir / raw_dir[2:]
        return Path(raw_dir)
    return ctx.home_dir / ".claude"


def _build_authorize_url(
    *,
    redirect_uri: str,
    code_challenge: str,
    state: str,
    include_code_param: bool,
) -> str:
    params: list[tuple[str, str]] = [
        ("client_id", CLIENT_ID),
        ("response_type", "code"),
        ("redirect_uri", redirect_uri),
        ("scope", SCOPES),
        ("code_challenge", code_challenge),
        ("code_challenge_method", "S256"),
        ("state", state),
    ]
    if include_code_param:
        params.append(("code", "true"))
    return f"{AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"


def _compute_expires_at(
    payload: Mapping[str, Any],
    now: Optional[datetime] = None,
) -> Optional[str]:
    expires_in = payload.get("expires_in")
    if _is_finite_number(expires_in) and float(expires_in) > 0:
        expiry_dt = utc_now(now) + timedelta(seconds=float(expires_in))
        return expiry_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if "expires_at" in payload:
        return normalize_reset_time(payload.get("expires_at"))
    return None


def _extract_error_detail(
    resp: HttpResponse,
    extra_secrets: tuple[str, ...] = (),
) -> Optional[str]:
    """Extract a short, secret-redacted error summary from an HTTP error body."""
    try:
        parsed = resp.json()
    except ValueError:
        parsed = None

    detail: Optional[str] = None
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict):
            err_type = _non_empty_str(err.get("type"))
            err_msg = _non_empty_str(err.get("message"))
            if err_type and err_msg:
                detail = f"{err_type}: {err_msg}"
            else:
                detail = err_msg or err_type
        elif isinstance(err, str) and err.strip():
            desc = _non_empty_str(parsed.get("error_description"))
            detail = f"{err.strip()}: {desc}" if desc else err.strip()
        elif isinstance(parsed.get("message"), str) and parsed["message"].strip():
            detail = parsed["message"].strip()

    if detail:
        clean = " ".join(detail.split())
        if len(clean) > 160:
            clean = clean[:157] + "..."
        return redact_secrets(clean, extra_secrets=extra_secrets)
    return None


def _header_case_insensitive(
    headers: Mapping[str, str],
    name: str,
) -> Optional[str]:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return _non_empty_str(value)
    return None


def extract_cli_credentials(
    creds: Any,
) -> tuple[Optional[str], Optional[Any], Optional[str]]:
    """Extract ``(access_token, expires_at, plan)`` from parsed ``.credentials.json``.

    Mirrors ``agent-usage/providers/claude.luau``: ``claudeAiOauth.accessToken``
    wins over top-level ``access_token`` when present.
    """
    if not isinstance(creds, dict):
        return None, None, None

    oauth = creds.get("claudeAiOauth")
    raw_token: Any = None
    if isinstance(oauth, dict):
        raw_token = oauth.get("accessToken")
    if raw_token is None:
        raw_token = creds.get("access_token")

    token = _non_empty_str(raw_token)

    expires_at: Optional[Any] = None
    plan: Optional[str] = None
    if isinstance(oauth, dict):
        raw_exp = oauth.get("expiresAt")
        if _is_finite_number(raw_exp) or isinstance(raw_exp, str):
            expires_at = raw_exp
        plan = _non_empty_str(oauth.get("subscriptionType"))

    return token, expires_at, plan


def _parse_extra_usage(raw_extra: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw_extra, dict):
        return None

    is_enabled = raw_extra.get("is_enabled")
    if is_enabled is False:
        return None

    credits: dict[str, Any] = {}
    if isinstance(is_enabled, bool):
        credits["is_enabled"] = is_enabled

    has_numeric = False
    for key in ("used_credits", "monthly_limit"):
        val = raw_extra.get(key)
        if _is_finite_number(val):
            credits[key] = float(val)
            has_numeric = True

    util = raw_extra.get("utilization")
    if _is_finite_number(util):
        credits["utilization"] = clamp_percent(float(util))
        has_numeric = True

    currency = _non_empty_str(raw_extra.get("currency"))
    if currency:
        credits["currency"] = currency

    if is_enabled is True or has_numeric:
        return credits
    return None


def parse_usage_response(
    body: str,
) -> tuple[Optional[list[dict[str, Any]]], Optional[dict[str, Any]], str]:
    """Parse ``/api/oauth/usage`` JSON body into ``(windows, credits, status)``."""
    if not isinstance(body, str):
        return None, None, "parse_error"
    try:
        payload = json.loads(body)
    except ValueError:
        return None, None, "parse_error"
    if not isinstance(payload, dict):
        return None, None, "parse_error"

    windows: list[dict[str, Any]] = []

    for label, key, minutes in _CORE_WINDOW_SPECS:
        value = payload.get(key)
        if value is None:
            continue
        if not isinstance(value, dict):
            return None, None, "parse_error"
        utilization = value.get("utilization")
        if not _is_finite_number(utilization):
            return None, None, "parse_error"
        windows.append(
            build_window(
                label=label,
                used_percent=float(utilization),
                window_minutes=minutes,
                resets_at=value.get("resets_at"),
            )
        )

    for label, key, minutes in _OPTIONAL_WINDOW_SPECS:
        value = payload.get(key)
        if value is None or not isinstance(value, dict):
            continue
        utilization = value.get("utilization")
        if not _is_finite_number(utilization):
            continue
        windows.append(
            build_window(
                label=label,
                used_percent=float(utilization),
                window_minutes=minutes,
                resets_at=value.get("resets_at"),
            )
        )

    if not windows:
        return None, None, "parse_error"

    credits = _parse_extra_usage(payload.get("extra_usage"))
    return windows, credits, "ok"


def _has_project_logs(claude_dir: Path) -> bool:
    projects_dir = claude_dir / "projects"
    if not projects_dir.is_dir():
        return False
    try:
        for path in projects_dir.rglob("*.jsonl"):
            if path.is_file():
                return True
    except OSError:
        return False
    return False


def estimate_local_tokens(
    claude_dir: Path,
    now: Optional[datetime] = None,
) -> tuple[Optional[dict[str, dict[str, int]]], Optional[str]]:
    """Estimate Claude token usage from read-only ``projects/**/*.jsonl`` logs.

    Deduplicates streaming chunks by ``message.id`` (or ``requestId``), keeping
    the chunk with the highest ``(output_tokens, total_tokens)``. Returns
    ``(None, None)`` when no token usage records exist.
    """
    projects_dir = claude_dir / "projects"
    if not projects_dir.is_dir():
        return None, None

    try:
        jsonl_files = sorted(
            p for p in projects_dir.rglob("*.jsonl") if p.is_file()
        )
    except OSError:
        return None, None

    if not jsonl_files:
        return None, None

    # key -> (output_tokens, total_tokens, input_tokens, cache_read_tokens, cache_creation_tokens, ts_dt)
    deduped: dict[tuple[str, Any], tuple[int, int, int, int, int, datetime]] = {}
    anon_counter = 0

    for file_path in jsonl_files:
        try:
            file_mtime = datetime.fromtimestamp(
                file_path.stat().st_mtime, tz=timezone.utc
            )
            handle = file_path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue

        with handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue

                message = entry.get("message")
                if not isinstance(message, dict):
                    continue
                usage = message.get("usage")
                if not isinstance(usage, dict):
                    continue

                raw_in = _non_neg_int(usage.get("input_tokens"))
                raw_out = _non_neg_int(usage.get("output_tokens"))
                raw_cache_create = _non_neg_int(
                    usage.get("cache_creation_input_tokens")
                )
                raw_cache_read = _non_neg_int(usage.get("cache_read_input_tokens"))

                if (
                    raw_in is None
                    and raw_out is None
                    and raw_cache_create is None
                    and raw_cache_read is None
                ):
                    continue

                in_tok = raw_in or 0
                out_tok = raw_out or 0
                cache_create_tok = raw_cache_create or 0
                cache_read_tok = raw_cache_read or 0
                total_tok = in_tok + out_tok + cache_create_tok + cache_read_tok

                entry_ts = parse_timestamp_utc(entry.get("timestamp")) or file_mtime

                msg_id = _non_empty_str(message.get("id"))
                req_id = _non_empty_str(entry.get("requestId"))
                if msg_id:
                    dedup_key: tuple[str, Any] = ("msg", msg_id)
                elif req_id:
                    dedup_key = ("req", req_id)
                else:
                    anon_counter += 1
                    dedup_key = ("anon", anon_counter)

                candidate = (
                    out_tok,
                    total_tok,
                    in_tok,
                    cache_read_tok,
                    cache_create_tok,
                    entry_ts,
                )
                existing = deduped.get(dedup_key)
                if existing is None or (
                    candidate[0],
                    candidate[1],
                    candidate[5].timestamp(),
                ) > (
                    existing[0],
                    existing[1],
                    existing[5].timestamp(),
                ):
                    deduped[dedup_key] = candidate

    if not deduped:
        return None, None

    now_dt = utc_now(now)
    cutoff_7d = now_dt - timedelta(days=7)

    all_totals = {
        "total_tokens": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
    }
    last_7d_totals = {
        "total_tokens": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
    }

    for out_tok, total_tok, in_tok, cache_read_tok, cache_create_tok, ts_dt in deduped.values():
        all_totals["total_tokens"] += total_tok
        all_totals["input_tokens"] += in_tok
        all_totals["output_tokens"] += out_tok
        all_totals["cache_read_tokens"] += cache_read_tok
        all_totals["cache_creation_tokens"] += cache_create_tok

        if ts_dt >= cutoff_7d:
            last_7d_totals["total_tokens"] += total_tok
            last_7d_totals["input_tokens"] += in_tok
            last_7d_totals["output_tokens"] += out_tok
            last_7d_totals["cache_read_tokens"] += cache_read_tok
            last_7d_totals["cache_creation_tokens"] += cache_create_tok

    return {"all": all_totals, "last_7_days": last_7d_totals}, ESTIMATE_METHOD


class ClaudeProvider(Provider):
    """Collector provider for Anthropic Claude accounts."""

    name = "claude"
    supports_login = True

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
        """Run collector-owned OAuth + PKCE login and save tokens in ``ctx.token_store``."""
        in_fn = input_fn if input_fn is not None else input
        out_fn = (
            output_fn
            if output_fn is not None
            else (lambda msg: print(msg, file=sys.stderr))
        )
        browser_fn = open_browser_fn if open_browser_fn is not None else webbrowser.open

        verifier = generate_code_verifier()
        challenge = generate_code_challenge(verifier)
        state = generate_state()

        use_manual = bool(manual or device_auth)
        redirect_uri: str
        code: Optional[str]
        returned_state: Optional[str]

        if use_manual:
            redirect_uri = MANUAL_REDIRECT_URI
            auth_url = _build_authorize_url(
                redirect_uri=redirect_uri,
                code_challenge=challenge,
                state=state,
                include_code_param=True,
            )
            out_fn(f"Open this URL in your browser to sign in to Claude:\n{auth_url}")
            try:
                browser_fn(auth_url)
            except Exception:  # noqa: BLE001
                pass
            raw_paste = in_fn("Paste the code#state or callback URL from the browser: ")
            code, returned_state = parse_manual_callback_input(raw_paste)
            if not code:
                raise ValueError("No authorization code provided")
            if returned_state is not None and returned_state != state:
                raise ValueError("OAuth state mismatch")
        else:
            redirect_holder: list[str] = []

            def _on_ready(actual_port: int) -> None:
                local_redirect = f"http://localhost:{actual_port}/callback"
                redirect_holder.append(local_redirect)
                auth_url = _build_authorize_url(
                    redirect_uri=local_redirect,
                    code_challenge=challenge,
                    state=state,
                    include_code_param=False,
                )
                out_fn(
                    f"Open this URL in your browser to sign in to Claude:\n{auth_url}"
                )
                try:
                    browser_fn(auth_url)
                except Exception:  # noqa: BLE001
                    pass

            code, returned_state = wait_for_oauth_callback(
                "127.0.0.1",
                0,
                "/callback",
                expected_state=state,
                timeout=180.0,
                on_ready=_on_ready,
            )
            if not redirect_holder:
                raise RuntimeError("OAuth callback server failed to initialize")
            redirect_uri = redirect_holder[0]
            if returned_state is not None and returned_state != state:
                raise ValueError("OAuth state mismatch")

        effective_state = returned_state or state
        token_resp = ctx.http_client.request(
            "POST",
            TOKEN_URL,
            headers={
                "Accept": "application/json",
                "User-Agent": _resolve_user_agent(ctx),
            },
            json_body={
                "grant_type": "authorization_code",
                "code": code,
                "state": effective_state,
                "client_id": CLIENT_ID,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
        )
        if not (200 <= token_resp.status < 300):
            detail = _extract_error_detail(
                token_resp, extra_secrets=(code, verifier)
            )
            msg = f"Claude token exchange failed (HTTP {token_resp.status})"
            if detail:
                msg = f"{msg}: {detail}"
            raise RuntimeError(redact_secrets(msg, extra_secrets=(code, verifier)))

        payload = token_resp.json()
        if not isinstance(payload, dict):
            raise ValueError("Invalid token exchange response from Claude")

        access_token = _non_empty_str(payload.get("access_token"))
        if not access_token:
            raise ValueError("Claude token response missing access_token")

        refresh_token = _non_empty_str(payload.get("refresh_token"))
        expires_at = _compute_expires_at(payload, now=ctx.now)
        scope = _non_empty_str(payload.get("scope"))

        token_record: dict[str, Any] = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": expires_at,
            "obtained_at": utc_now_iso(ctx.now),
        }
        if scope:
            token_record["scope"] = scope

        ctx.token_store.set(self.name, token_record)
        return {
            "provider": self.name,
            "status": "ok",
            "authenticated": True,
            "has_refresh_token": bool(refresh_token),
            "expires_at": expires_at,
            "backend": ctx.token_store.backend_name,
        }

    def _refresh_own_token(
        self,
        ctx: CollectorContext,
        stored: Mapping[str, Any],
        refresh_token: str,
    ) -> tuple[Optional[str], Optional[str], Optional[str]]:
        """Refresh collector-owned OAuth token and persist rotated refresh_token.

        Returns ``(new_access_token, error_status, error_note)``.
        """
        try:
            resp = ctx.http_client.request(
                "POST",
                TOKEN_URL,
                headers={
                    "Accept": "application/json",
                    "User-Agent": _resolve_user_agent(ctx),
                },
                json_body={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": CLIENT_ID,
                },
            )
        except HttpTransportError as exc:
            return (
                None,
                "network_error",
                redact_secrets(str(exc), extra_secrets=(refresh_token,)),
            )

        if resp.status in (400, 401, 403):
            detail = _extract_error_detail(resp, extra_secrets=(refresh_token,))
            note = f"Token refresh rejected (HTTP {resp.status})"
            if detail:
                note = f"{note}: {detail}"
            return None, "auth_expired", redact_secrets(note, extra_secrets=(refresh_token,))

        if not (200 <= resp.status < 300):
            detail = _extract_error_detail(resp, extra_secrets=(refresh_token,))
            note = f"Token refresh failed (HTTP {resp.status})"
            if detail:
                note = f"{note}: {detail}"
            return None, "network_error", redact_secrets(note, extra_secrets=(refresh_token,))

        try:
            payload = resp.json()
        except ValueError:
            return None, "parse_error", "Invalid JSON in token refresh response"

        if not isinstance(payload, dict):
            return None, "parse_error", "Malformed token refresh response"

        new_access_token = _non_empty_str(payload.get("access_token"))
        if not new_access_token:
            return None, "auth_expired", "Token refresh response missing access_token"

        rotated_refresh_token = _non_empty_str(payload.get("refresh_token")) or refresh_token
        new_expires_at = _compute_expires_at(payload, now=ctx.now)

        updated_record: dict[str, Any] = dict(stored)
        updated_record["access_token"] = new_access_token
        updated_record["refresh_token"] = rotated_refresh_token
        updated_record["expires_at"] = new_expires_at
        updated_record["refreshed_at"] = utc_now_iso(ctx.now)
        scope = _non_empty_str(payload.get("scope"))
        if scope:
            updated_record["scope"] = scope

        ctx.token_store.set(self.name, updated_record)
        return new_access_token, None, None

    def _request_usage(
        self,
        ctx: CollectorContext,
        access_token: str,
    ) -> HttpResponse:
        return ctx.http_client.request(
            "GET",
            USAGE_URL,
            headers={
                "Authorization": f"Bearer {access_token}",
                "anthropic-beta": ANTHROPIC_BETA_HEADER,
                "User-Agent": _resolve_user_agent(ctx),
                "Accept": "application/json",
            },
        )

    def _map_usage_response(
        self,
        resp: HttpResponse,
        *,
        source: str,
        access_token: str,
        tokens_estimated: Optional[dict[str, dict[str, int]]],
        estimate_method: Optional[str],
        plan: Optional[str] = None,
    ) -> dict[str, Any]:
        if resp.status == 401:
            return build_provider_result(
                provider=self.name,
                status="auth_expired",
                source=source,
                tokens_estimated=tokens_estimated,
                estimate_method=estimate_method,
                plan=plan,
            )

        if resp.status == 429:
            retry_after = _header_case_insensitive(resp.headers, "Retry-After")
            detail = _extract_error_detail(resp, extra_secrets=(access_token,))
            note = "Rate limited by Anthropic usage API (HTTP 429)"
            if retry_after:
                note = f"{note}; retry after {retry_after}s"
            elif detail:
                note = f"{note}: {detail}"
            return build_provider_result(
                provider=self.name,
                status="network_error",
                source=source,
                tokens_estimated=tokens_estimated,
                estimate_method=estimate_method,
                plan=plan,
                note=redact_secrets(note, extra_secrets=(access_token,)),
            )

        if resp.status == 403:
            detail = _extract_error_detail(resp, extra_secrets=(access_token,))
            note = "Access denied by Anthropic usage API (HTTP 403)"
            if detail:
                note = f"{note}: {detail}"
            return build_provider_result(
                provider=self.name,
                status="network_error",
                source=source,
                tokens_estimated=tokens_estimated,
                estimate_method=estimate_method,
                plan=plan,
                note=redact_secrets(note, extra_secrets=(access_token,)),
            )

        if not (200 <= resp.status < 300):
            detail = _extract_error_detail(resp, extra_secrets=(access_token,))
            note = f"Anthropic usage API returned HTTP {resp.status}"
            if detail:
                note = f"{note}: {detail}"
            return build_provider_result(
                provider=self.name,
                status="network_error",
                source=source,
                tokens_estimated=tokens_estimated,
                estimate_method=estimate_method,
                plan=plan,
                note=redact_secrets(note, extra_secrets=(access_token,)),
            )

        windows, credits, parse_status = parse_usage_response(resp.body)
        if windows is None or parse_status != "ok":
            return build_provider_result(
                provider=self.name,
                status="parse_error",
                source=source,
                tokens_estimated=tokens_estimated,
                estimate_method=estimate_method,
                plan=plan,
            )

        return build_provider_result(
            provider=self.name,
            status="ok",
            windows=windows,
            source=source,
            tokens_estimated=tokens_estimated,
            estimate_method=estimate_method,
            plan=plan,
            credits=credits,
        )

    def _collect_own_login(
        self,
        ctx: CollectorContext,
        stored: dict[str, Any],
        tokens_estimated: Optional[dict[str, dict[str, int]]],
        estimate_method: Optional[str],
    ) -> dict[str, Any]:
        access_token = _non_empty_str(stored.get("access_token"))
        refresh_token = _non_empty_str(stored.get("refresh_token"))
        expires_at = stored.get("expires_at")
        refreshed = False

        if not access_token or is_token_expired(expires_at, now=ctx.now, skew_seconds=60):
            if not refresh_token:
                return build_provider_result(
                    provider=self.name,
                    status="auth_expired",
                    source="own_login",
                    tokens_estimated=tokens_estimated,
                    estimate_method=estimate_method,
                )
            new_access, err_status, err_note = self._refresh_own_token(
                ctx, stored, refresh_token
            )
            if err_status is not None or not new_access:
                return build_provider_result(
                    provider=self.name,
                    status=err_status or "auth_expired",
                    source="own_login",
                    tokens_estimated=tokens_estimated,
                    estimate_method=estimate_method,
                    note=err_note,
                )
            access_token = new_access
            refreshed = True

        try:
            resp = self._request_usage(ctx, access_token)
        except HttpTransportError as exc:
            return build_provider_result(
                provider=self.name,
                status="network_error",
                source="own_login",
                tokens_estimated=tokens_estimated,
                estimate_method=estimate_method,
                note=redact_secrets(str(exc), extra_secrets=(access_token,)),
            )

        if resp.status == 401 and not refreshed and refresh_token:
            new_access, err_status, err_note = self._refresh_own_token(
                ctx, stored, refresh_token
            )
            if err_status is not None or not new_access:
                return build_provider_result(
                    provider=self.name,
                    status=err_status or "auth_expired",
                    source="own_login",
                    tokens_estimated=tokens_estimated,
                    estimate_method=estimate_method,
                    note=err_note,
                )
            access_token = new_access
            try:
                resp = self._request_usage(ctx, access_token)
            except HttpTransportError as exc:
                return build_provider_result(
                    provider=self.name,
                    status="network_error",
                    source="own_login",
                    tokens_estimated=tokens_estimated,
                    estimate_method=estimate_method,
                    note=redact_secrets(str(exc), extra_secrets=(access_token,)),
                )

        return self._map_usage_response(
            resp,
            source="own_login",
            access_token=access_token,
            tokens_estimated=tokens_estimated,
            estimate_method=estimate_method,
        )

    def _collect_cli_file(
        self,
        ctx: CollectorContext,
        claude_dir: Path,
        tokens_estimated: Optional[dict[str, dict[str, int]]],
        estimate_method: Optional[str],
    ) -> dict[str, Any]:
        creds_path = claude_dir / ".credentials.json"
        if not creds_path.is_file():
            return build_provider_result(
                provider=self.name,
                status="not_configured",
                tokens_estimated=tokens_estimated,
                estimate_method=estimate_method,
            )

        try:
            raw = creds_path.read_text(encoding="utf-8")
        except OSError:
            return build_provider_result(
                provider=self.name,
                status="not_configured",
                tokens_estimated=tokens_estimated,
                estimate_method=estimate_method,
            )

        try:
            creds = json.loads(raw)
        except ValueError:
            return build_provider_result(
                provider=self.name,
                status="parse_error",
                source="cli_file",
                tokens_estimated=tokens_estimated,
                estimate_method=estimate_method,
            )

        if not isinstance(creds, dict):
            return build_provider_result(
                provider=self.name,
                status="parse_error",
                source="cli_file",
                tokens_estimated=tokens_estimated,
                estimate_method=estimate_method,
            )

        access_token, expires_at, plan = extract_cli_credentials(creds)
        if not access_token:
            return build_provider_result(
                provider=self.name,
                status="not_configured",
                tokens_estimated=tokens_estimated,
                estimate_method=estimate_method,
            )

        if expires_at is not None and is_token_expired(
            expires_at, now=ctx.now, skew_seconds=0
        ):
            return build_provider_result(
                provider=self.name,
                status="auth_expired",
                source="cli_file",
                tokens_estimated=tokens_estimated,
                estimate_method=estimate_method,
                plan=plan,
            )

        try:
            resp = self._request_usage(ctx, access_token)
        except HttpTransportError as exc:
            return build_provider_result(
                provider=self.name,
                status="network_error",
                source="cli_file",
                tokens_estimated=tokens_estimated,
                estimate_method=estimate_method,
                plan=plan,
                note=redact_secrets(str(exc), extra_secrets=(access_token,)),
            )

        return self._map_usage_response(
            resp,
            source="cli_file",
            access_token=access_token,
            tokens_estimated=tokens_estimated,
            estimate_method=estimate_method,
            plan=plan,
        )

    def collect(self, ctx: CollectorContext) -> dict[str, Any]:
        """Collect normalized Claude usage from own login or read-only CLI fallback."""
        claude_dir = resolve_claude_config_dir(ctx)
        tokens_estimated, estimate_method = estimate_local_tokens(
            claude_dir, now=ctx.now
        )

        stored = ctx.token_store.get(self.name)
        if isinstance(stored, dict):
            return self._collect_own_login(
                ctx, stored, tokens_estimated, estimate_method
            )

        return self._collect_cli_file(
            ctx, claude_dir, tokens_estimated, estimate_method
        )

    def auth_status(self, ctx: CollectorContext) -> dict[str, Any]:
        """Return safe non-secret auth and local state summary for Claude."""
        claude_dir = resolve_claude_config_dir(ctx)
        stored = ctx.token_store.get(self.name)
        has_own_login = isinstance(stored, dict) and bool(
            _non_empty_str(stored.get("access_token"))
            or _non_empty_str(stored.get("refresh_token"))
        )
        return {
            "provider": self.name,
            "supports_login": self.supports_login,
            "own_login": has_own_login,
            "cli_file_present": (claude_dir / ".credentials.json").is_file(),
            "logs_present": _has_project_logs(claude_dir),
            "backend": ctx.token_store.backend_name,
        }


PROVIDER = ClaudeProvider()
