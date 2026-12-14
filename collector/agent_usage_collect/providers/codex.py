"""Codex (OpenAI / ChatGPT) usage provider.

Supports:
- Collector-owned OAuth 2.0 + PKCE browser login (localhost callback or manual paste)
- Collector-owned OAuth device authorization flow (--device-auth)
- Own token refresh + rotation via auth.openai.com (never modifies ~/.codex/auth.json)
- Live usage fetch from ChatGPT wham/usage endpoint
- Read-only fallbacks: ~/.codex/auth.json (cli_file) and ~/.codex/sessions/**/*.jsonl
  (sessions_fallback)
- Estimated local token totals from ~/.codex/sessions/**/*.jsonl
"""

from __future__ import annotations

import json
import math
import sys
import time
import urllib.parse
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from ..http_client import HttpTransportError
from ..normalizer import (
    build_provider_result,
    build_window,
    normalize_reset_time,
    parse_timestamp_utc,
    utc_now,
    utc_now_iso,
)
from ..oauth import (
    decode_jwt_payload,
    generate_code_challenge,
    generate_code_verifier,
    generate_state,
    is_token_expired,
    parse_manual_callback_input,
    wait_for_oauth_callback,
)
from ..redact import redact_secrets
from .base import CollectorContext, Provider

ISSUER = "https://auth.openai.com"
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
AUTHORIZE_URL = f"{ISSUER}/oauth/authorize"
TOKEN_URL = f"{ISSUER}/oauth/token"
CALLBACK_HOST = "127.0.0.1"
CALLBACK_PORT = 1455
CALLBACK_PATH = "/auth/callback"
REDIRECT_URI = f"http://localhost:{CALLBACK_PORT}{CALLBACK_PATH}"
LOGIN_SCOPE = "openid profile email offline_access"
REFRESH_SCOPE = "openid profile email"
ORIGINATOR = "codex_cli_rs"

DEVICE_USERCODE_URL = f"{ISSUER}/api/accounts/deviceauth/usercode"
DEVICE_TOKEN_URL = f"{ISSUER}/api/accounts/deviceauth/token"
DEVICE_VERIFY_URL = f"{ISSUER}/codex/device"
DEVICE_REDIRECT_URI = f"{ISSUER}/deviceauth/callback"

WHAM_URL = "https://chatgpt.com/backend-api/wham/usage"
OPENAI_AUTH_CLAIM = "https://api.openai.com/auth"
ESTIMATE_METHOD = "codex_sessions_jsonl"

_DEFAULT_DEVICE_INTERVAL = 5.0
_DEFAULT_DEVICE_TIMEOUT = 900.0
_CALLBACK_TIMEOUT = 180.0


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _nonneg_int(value: Any) -> Optional[int]:
    if not _is_finite_number(value):
        return None
    num = int(value)
    return num if num >= 0 else None


def _nonempty_str(value: Any) -> Optional[str]:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _extract_error_summary(body: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Extract a short redacted error summary from an OAuth/API error body."""
    try:
        parsed = json.loads(body)
    except ValueError:
        return ""
    if not isinstance(parsed, dict):
        return ""

    parts: list[str] = []
    err = parsed.get("error")
    if isinstance(err, dict):
        code = _nonempty_str(err.get("code")) or _nonempty_str(err.get("type"))
        msg = _nonempty_str(err.get("message"))
        if code:
            parts.append(code)
        if msg:
            parts.append(msg)
    elif isinstance(err, str) and err.strip():
        parts.append(err.strip())

    desc = _nonempty_str(parsed.get("error_description")) or _nonempty_str(
        parsed.get("message")
    )
    if desc and desc not in parts:
        parts.append(desc)

    if not parts:
        return ""
    return redact_secrets(": ".join(parts), extra_secrets=extra_secrets)


def extract_account_id_from_jwt(token: Optional[str]) -> Optional[str]:
    """Extract ``chatgpt_account_id`` from an OpenAI JWT payload."""
    if not token:
        return None
    payload = decode_jwt_payload(token)
    if not payload:
        return None
    auth_claim = payload.get(OPENAI_AUTH_CLAIM)
    if isinstance(auth_claim, dict):
        acct = _nonempty_str(auth_claim.get("chatgpt_account_id"))
        if acct:
            return acct
    return _nonempty_str(payload.get("chatgpt_account_id"))


def extract_account_id(
    id_token: Optional[str] = None,
    access_token: Optional[str] = None,
) -> Optional[str]:
    """Extract ``chatgpt_account_id`` from ``id_token`` or ``access_token`` JWTs."""
    return extract_account_id_from_jwt(id_token) or extract_account_id_from_jwt(
        access_token
    )


def _extract_jwt_exp(token: Optional[str]) -> Optional[int]:
    if not token:
        return None
    payload = decode_jwt_payload(token)
    exp = payload.get("exp")
    if _is_finite_number(exp):
        return int(exp)
    return None


def _compute_expires_at(
    token_payload: dict[str, Any],
    access_token: str,
    id_token: Optional[str],
    now: Optional[datetime],
) -> Optional[int]:
    expires_in = token_payload.get("expires_in")
    if _is_finite_number(expires_in) and float(expires_in) > 0:
        return int(utc_now(now).timestamp() + float(expires_in))

    raw_expires_at = token_payload.get("expires_at")
    if raw_expires_at is not None:
        parsed_dt = parse_timestamp_utc(raw_expires_at)
        if parsed_dt is not None:
            return int(parsed_dt.timestamp())

    jwt_exp = _extract_jwt_exp(access_token)
    if jwt_exp is not None:
        return jwt_exp
    return _extract_jwt_exp(id_token)


def build_authorize_url(
    *,
    code_challenge: str,
    state: str,
    redirect_uri: str = REDIRECT_URI,
    client_id: str = CLIENT_ID,
) -> str:
    """Build the OpenAI OAuth 2.0 + PKCE authorization URL."""
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": LOGIN_SCOPE,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "id_token_add_organizations": "true",
        "codex_cli_simplified_flow": "true",
        "state": state,
        "originator": ORIGINATOR,
    }
    return f"{AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"


def parse_cli_credentials(content: str) -> Optional[tuple[str, str]]:
    """Parse ``access_token`` and ``account_id`` from ``~/.codex/auth.json`` text."""
    try:
        data = json.loads(content)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    tokens = data.get("tokens")
    if not isinstance(tokens, dict):
        return None

    access_token = _nonempty_str(tokens.get("access_token"))
    if not access_token:
        return None

    account_id = _nonempty_str(tokens.get("account_id"))
    if not account_id:
        id_token = _nonempty_str(tokens.get("id_token"))
        account_id = extract_account_id(id_token=id_token, access_token=access_token)
    if not account_id:
        return None
    return access_token, account_id


def _parse_wham_window(label: str, raw: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    used = raw.get("used_percent")
    seconds = raw.get("limit_window_seconds")
    if not _is_finite_number(used) or not _is_finite_number(seconds):
        return None
    if float(seconds) < 0:
        return None
    window_minutes = int(float(seconds)) // 60
    reset_at = raw.get("reset_at")
    return build_window(
        label=label,
        used_percent=float(used),
        window_minutes=window_minutes,
        resets_at=reset_at,
    )


def parse_wham_payload(
    payload: Any,
) -> Optional[tuple[list[dict[str, Any]], Optional[str], Any]]:
    """Parse a ChatGPT wham/usage JSON payload into ``(windows, plan, credits)``.

    Returns ``None`` if no valid rate-limit windows are present.
    """
    if not isinstance(payload, dict):
        return None
    rate_limit = payload.get("rate_limit")
    if not isinstance(rate_limit, dict):
        return None

    windows: list[dict[str, Any]] = []
    primary = _parse_wham_window("primary", rate_limit.get("primary_window"))
    if primary is not None:
        windows.append(primary)
    secondary = _parse_wham_window("secondary", rate_limit.get("secondary_window"))
    if secondary is not None:
        windows.append(secondary)

    if not windows:
        return None

    plan = _nonempty_str(payload.get("plan_type"))
    credits = payload.get("credits")
    return windows, plan, credits


def _parse_rollout_window(label: str, raw: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    used = raw.get("used_percent")
    if not _is_finite_number(used):
        return None

    raw_minutes = raw.get("window_minutes")
    if _is_finite_number(raw_minutes) and float(raw_minutes) >= 0:
        window_minutes = int(float(raw_minutes))
    else:
        raw_seconds = raw.get("limit_window_seconds")
        if _is_finite_number(raw_seconds) and float(raw_seconds) >= 0:
            window_minutes = int(float(raw_seconds)) // 60
        else:
            return None

    resets_at = raw.get("resets_at") if "resets_at" in raw else raw.get("reset_at")
    return build_window(
        label=label,
        used_percent=float(used),
        window_minutes=window_minutes,
        resets_at=resets_at,
    )


def _extract_event_rate_limits(event: Any) -> Optional[dict[str, Any]]:
    if not isinstance(event, dict):
        return None
    rl = event.get("rate_limits")
    if isinstance(rl, dict):
        return rl
    payload = event.get("payload")
    if isinstance(payload, dict):
        nested = payload.get("rate_limits")
        if isinstance(nested, dict):
            return nested
    return None


def parse_rollout_rate_limits(content: str) -> Optional[list[dict[str, Any]]]:
    """Return windows from the last valid ``rate_limits`` entry in a JSONL string."""
    last_windows: Optional[list[dict[str, Any]]] = None
    for line in content.splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            event = json.loads(text)
        except ValueError:
            continue
        rl = _extract_event_rate_limits(event)
        if not isinstance(rl, dict):
            continue
        windows: list[dict[str, Any]] = []
        primary = _parse_rollout_window("primary", rl.get("primary"))
        if primary is not None:
            windows.append(primary)
        secondary = _parse_rollout_window("secondary", rl.get("secondary"))
        if secondary is not None:
            windows.append(secondary)
        if windows:
            last_windows = windows
    return last_windows


def _iter_session_files(home_dir: Path) -> list[tuple[float, Path]]:
    """Return ``(mtime, path)`` for ``<home_dir>/.codex/sessions/**/*.jsonl`` newest first."""
    sessions_dir = home_dir / ".codex" / "sessions"
    if not sessions_dir.is_dir():
        return []
    entries: list[tuple[float, Path]] = []
    try:
        candidates = sessions_dir.rglob("*.jsonl")
    except OSError:
        return []
    for path in candidates:
        try:
            if not path.is_file():
                continue
            mtime = path.stat().st_mtime
        except OSError:
            continue
        entries.append((mtime, path))
    entries.sort(key=lambda item: (item[0], str(item[1])), reverse=True)
    return entries


def read_sessions_rate_limits(
    session_files: list[tuple[float, Path]],
) -> Optional[list[dict[str, Any]]]:
    """Find the newest session file with valid ``rate_limits`` windows."""
    for _, path in session_files:
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        windows = parse_rollout_rate_limits(content)
        if windows:
            return windows
    return None


def _extract_token_count_info(event: Any) -> Optional[dict[str, Any]]:
    if not isinstance(event, dict):
        return None
    payload = event.get("payload")
    if isinstance(payload, dict) and payload.get("type") == "token_count":
        info = payload.get("info")
        if isinstance(info, dict):
            return info
    if event.get("type") == "token_count":
        info = event.get("info")
        if isinstance(info, dict):
            return info
        if isinstance(payload, dict):
            nested_info = payload.get("info")
            if isinstance(nested_info, dict):
                return nested_info
    return None


def _extract_event_timestamp(
    event: dict[str, Any],
    fallback_dt: datetime,
) -> datetime:
    ts = parse_timestamp_utc(event.get("timestamp"))
    if ts is not None:
        return ts
    payload = event.get("payload")
    if isinstance(payload, dict):
        ts = parse_timestamp_utc(payload.get("timestamp"))
        if ts is not None:
            return ts
    return fallback_dt


def _parse_token_usage_tuple(raw: Any) -> Optional[tuple[int, int, int]]:
    """Return ``(total_tokens, input_tokens, output_tokens)`` or ``None``."""
    if not isinstance(raw, dict):
        return None
    inp = _nonneg_int(raw.get("input_tokens"))
    out = _nonneg_int(raw.get("output_tokens"))
    total = _nonneg_int(raw.get("total_tokens"))
    if total is None and inp is not None and out is not None:
        total = inp + out
    if total is None and inp is None and out is None:
        return None
    return (total or 0, inp or 0, out or 0)


def _pick_higher_usage(
    current: Optional[tuple[int, int, int]],
    candidate: tuple[int, int, int],
) -> tuple[int, int, int]:
    if current is None:
        return candidate
    if (candidate[0], candidate[1] + candidate[2]) >= (
        current[0],
        current[1] + current[2],
    ):
        return candidate
    return current


def estimate_local_tokens(
    session_files: list[tuple[float, Path]],
    now: Optional[datetime] = None,
) -> tuple[Optional[dict[str, dict[str, int]]], Optional[str]]:
    """Estimate local Codex token usage from session JSONL logs.

    Returns ``(tokens_estimated, estimate_method)`` or ``(None, None)`` when no
    session logs with numeric token usage are present.
    """
    if not session_files:
        return None, None

    cutoff = utc_now(now) - timedelta(days=7)
    all_total = 0
    all_input = 0
    all_output = 0
    recent_total = 0
    recent_input = 0
    recent_output = 0
    found_any = False

    for mtime, path in session_files:
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        file_mtime_dt = datetime.fromtimestamp(mtime, tz=timezone.utc)

        file_max_total: Optional[tuple[int, int, int]] = None
        file_max_before_cutoff: Optional[tuple[int, int, int]] = None
        file_max_recent_total: Optional[tuple[int, int, int]] = None

        file_has_last = False
        file_last_all = [0, 0, 0]
        file_last_recent = [0, 0, 0]

        for line in content.splitlines():
            text = line.strip()
            if not text:
                continue
            try:
                event = json.loads(text)
            except ValueError:
                continue
            info = _extract_token_count_info(event)
            if info is None:
                continue

            event_ts = _extract_event_timestamp(event, file_mtime_dt)
            is_recent = event_ts >= cutoff

            total_usage = _parse_token_usage_tuple(info.get("total_token_usage"))
            if total_usage is not None:
                file_max_total = _pick_higher_usage(file_max_total, total_usage)
                if is_recent:
                    file_max_recent_total = _pick_higher_usage(
                        file_max_recent_total, total_usage
                    )
                else:
                    file_max_before_cutoff = _pick_higher_usage(
                        file_max_before_cutoff, total_usage
                    )

            last_usage = _parse_token_usage_tuple(info.get("last_token_usage"))
            if last_usage is not None:
                file_has_last = True
                file_last_all[0] += last_usage[0]
                file_last_all[1] += last_usage[1]
                file_last_all[2] += last_usage[2]
                if is_recent:
                    file_last_recent[0] += last_usage[0]
                    file_last_recent[1] += last_usage[1]
                    file_last_recent[2] += last_usage[2]

        if file_max_total is not None:
            found_any = True
            all_total += file_max_total[0]
            all_input += file_max_total[1]
            all_output += file_max_total[2]
            if file_max_recent_total is not None:
                base = file_max_before_cutoff or (0, 0, 0)
                recent_total += max(0, file_max_recent_total[0] - base[0])
                recent_input += max(0, file_max_recent_total[1] - base[1])
                recent_output += max(0, file_max_recent_total[2] - base[2])
        elif file_has_last:
            found_any = True
            all_total += file_last_all[0]
            all_input += file_last_all[1]
            all_output += file_last_all[2]
            recent_total += file_last_recent[0]
            recent_input += file_last_recent[1]
            recent_output += file_last_recent[2]

    if not found_any:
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


class CodexProvider(Provider):
    """OpenAI / ChatGPT Codex usage provider."""

    name: str = "codex"
    supports_login: bool = True

    def _default_output(self, message: str) -> None:
        print(message, file=sys.stderr)

    def _exchange_auth_code(
        self,
        ctx: CollectorContext,
        *,
        code: str,
        code_verifier: str,
        redirect_uri: str,
    ) -> dict[str, Any]:
        extra_secrets = (code, code_verifier)
        resp = ctx.http_client.request(
            "POST",
            TOKEN_URL,
            form_body={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": CLIENT_ID,
                "code_verifier": code_verifier,
            },
        )
        if resp.status < 200 or resp.status > 299:
            summary = _extract_error_summary(resp.body, extra_secrets=extra_secrets)
            detail = f": {summary}" if summary else ""
            raise RuntimeError(
                redact_secrets(
                    f"OpenAI token exchange failed (HTTP {resp.status}){detail}",
                    extra_secrets=extra_secrets,
                )
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise RuntimeError(
                redact_secrets(
                    f"OpenAI token exchange returned invalid JSON: {exc}",
                    extra_secrets=extra_secrets,
                )
            ) from None
        if not isinstance(payload, dict):
            raise RuntimeError("OpenAI token exchange returned a non-object JSON body")
        return payload

    def _persist_token_payload(
        self,
        ctx: CollectorContext,
        payload: dict[str, Any],
        *,
        auth_method: str,
        previous: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        access_token = _nonempty_str(payload.get("access_token"))
        if not access_token:
            raise RuntimeError("OpenAI token response missing access_token")

        prev = previous or {}
        refresh_token = _nonempty_str(payload.get("refresh_token")) or _nonempty_str(
            prev.get("refresh_token")
        )
        id_token = _nonempty_str(payload.get("id_token")) or _nonempty_str(
            prev.get("id_token")
        )
        account_id = extract_account_id(
            id_token=id_token, access_token=access_token
        ) or _nonempty_str(prev.get("account_id"))
        expires_at = _compute_expires_at(payload, access_token, id_token, ctx.now)

        now_iso = utc_now_iso(ctx.now)
        record: dict[str, Any] = {
            "access_token": access_token,
            "auth_method": prev.get("auth_method") or auth_method,
            "obtained_at": prev.get("obtained_at") or now_iso,
        }
        if refresh_token:
            record["refresh_token"] = refresh_token
        if id_token:
            record["id_token"] = id_token
        if account_id:
            record["account_id"] = account_id
        if expires_at is not None:
            record["expires_at"] = expires_at
        if previous is not None:
            record["refreshed_at"] = now_iso

        ctx.token_store.set(self.name, record)
        return record

    def _login_pkce(
        self,
        ctx: CollectorContext,
        *,
        manual: bool,
        input_fn: Callable[[str], str],
        output_fn: Callable[[str], None],
        open_browser_fn: Callable[[str], Any],
        callback_wait_fn: Callable[..., tuple[str, Optional[str]]],
    ) -> dict[str, Any]:
        verifier = generate_code_verifier(64)
        challenge = generate_code_challenge(verifier)
        state = generate_state()
        auth_url = build_authorize_url(
            code_challenge=challenge,
            state=state,
            redirect_uri=REDIRECT_URI,
            client_id=CLIENT_ID,
        )

        code: Optional[str] = None
        returned_state: Optional[str] = None

        if manual:
            output_fn("Open this URL in your browser to sign in to OpenAI / Codex:")
            output_fn(auth_url)
            output_fn(
                "After signing in, copy the full redirect URL (or authorization code) and paste it below."
            )
            raw = input_fn("Paste redirect URL or authorization code: ")
            code, returned_state = parse_manual_callback_input(raw)
        else:
            def _on_ready(_port: int) -> None:
                output_fn("Opening browser for OpenAI / Codex sign-in...")
                output_fn(f"If the browser does not open, visit:\n{auth_url}")
                try:
                    open_browser_fn(auth_url)
                except Exception:  # noqa: BLE001
                    pass

            try:
                code, returned_state = callback_wait_fn(
                    CALLBACK_HOST,
                    CALLBACK_PORT,
                    CALLBACK_PATH,
                    state,
                    timeout=_CALLBACK_TIMEOUT,
                    on_ready=_on_ready,
                )
            except OSError:
                output_fn(
                    f"Could not listen on http://localhost:{CALLBACK_PORT}{CALLBACK_PATH}. "
                    "Falling back to manual paste."
                )
                output_fn(auth_url)
                try:
                    raw = input_fn("Paste redirect URL or authorization code: ")
                except EOFError:
                    raise RuntimeError(
                        "Local callback port is unavailable and no manual input was provided; "
                        "retry with --manual or --device-auth."
                    ) from None
                code, returned_state = parse_manual_callback_input(raw)

        if not code:
            raise RuntimeError("No authorization code received from OpenAI sign-in")
        if returned_state is not None and returned_state != state:
            raise ValueError("OAuth state mismatch")

        token_payload = self._exchange_auth_code(
            ctx,
            code=code,
            code_verifier=verifier,
            redirect_uri=REDIRECT_URI,
        )
        return self._persist_token_payload(ctx, token_payload, auth_method="pkce")

    def _login_device_auth(
        self,
        ctx: CollectorContext,
        *,
        output_fn: Callable[[str], None],
        sleep_fn: Callable[[float], None],
    ) -> dict[str, Any]:
        init_resp = ctx.http_client.request(
            "POST",
            DEVICE_USERCODE_URL,
            json_body={"client_id": CLIENT_ID},
        )
        if init_resp.status < 200 or init_resp.status > 299:
            summary = _extract_error_summary(init_resp.body)
            detail = f": {summary}" if summary else ""
            raise RuntimeError(
                f"OpenAI device authorization start failed (HTTP {init_resp.status}){detail}"
            )
        try:
            init_data = init_resp.json()
        except ValueError as exc:
            raise RuntimeError(
                f"OpenAI device authorization returned invalid JSON: {exc}"
            ) from None
        if not isinstance(init_data, dict):
            raise RuntimeError("OpenAI device authorization returned non-object JSON")

        device_auth_id = _nonempty_str(init_data.get("device_auth_id"))
        user_code = _nonempty_str(init_data.get("user_code")) or _nonempty_str(
            init_data.get("usercode")
        )
        if not device_auth_id or not user_code:
            raise RuntimeError(
                "OpenAI device authorization response missing device_auth_id or user_code"
            )

        raw_interval = init_data.get("interval", _DEFAULT_DEVICE_INTERVAL)
        try:
            interval = max(1.0, float(raw_interval))
        except (TypeError, ValueError):
            interval = _DEFAULT_DEVICE_INTERVAL

        raw_expires = init_data.get("expires_in", _DEFAULT_DEVICE_TIMEOUT)
        try:
            max_wait = max(interval, float(raw_expires))
        except (TypeError, ValueError):
            max_wait = _DEFAULT_DEVICE_TIMEOUT

        output_fn(f"Open {DEVICE_VERIFY_URL} in your browser.")
        output_fn(f"Enter this one-time code: {user_code}")

        elapsed = 0.0
        authorization_code: Optional[str] = None
        code_verifier: Optional[str] = None

        while True:
            poll_resp = ctx.http_client.request(
                "POST",
                DEVICE_TOKEN_URL,
                json_body={
                    "device_auth_id": device_auth_id,
                    "user_code": user_code,
                },
            )
            if 200 <= poll_resp.status <= 299:
                try:
                    poll_data = poll_resp.json()
                except ValueError as exc:
                    raise RuntimeError(
                        f"OpenAI device token poll returned invalid JSON: {exc}"
                    ) from None
                if not isinstance(poll_data, dict):
                    raise RuntimeError("OpenAI device token poll returned non-object JSON")
                authorization_code = _nonempty_str(poll_data.get("authorization_code"))
                code_verifier = _nonempty_str(poll_data.get("code_verifier"))
                if not authorization_code or not code_verifier:
                    raise RuntimeError(
                        "OpenAI device token poll missing authorization_code or code_verifier"
                    )
                break

            pending = False
            if poll_resp.status in (403, 404, 429):
                pending = True
                if poll_resp.status == 429:
                    interval += 2.0
            elif poll_resp.status == 400:
                try:
                    err_body = poll_resp.json()
                except ValueError:
                    err_body = {}
                err_code = (
                    err_body.get("error") if isinstance(err_body, dict) else None
                )
                if err_code == "authorization_pending":
                    pending = True
                elif err_code == "slow_down":
                    pending = True
                    interval += 5.0

            if not pending:
                summary = _extract_error_summary(poll_resp.body)
                detail = f": {summary}" if summary else ""
                raise RuntimeError(
                    f"OpenAI device authorization failed (HTTP {poll_resp.status}){detail}"
                )

            if elapsed >= max_wait:
                raise TimeoutError("Timed out waiting for OpenAI device authorization")
            sleep_fn(interval)
            elapsed += interval

        token_payload = self._exchange_auth_code(
            ctx,
            code=authorization_code,
            code_verifier=code_verifier,
            redirect_uri=DEVICE_REDIRECT_URI,
        )
        return self._persist_token_payload(
            ctx, token_payload, auth_method="device_auth"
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
        sleep_fn: Optional[Callable[[float], None]] = None,
        callback_wait_fn: Optional[Callable[..., tuple[str, Optional[str]]]] = None,
    ) -> dict[str, Any]:
        """Run interactive OpenAI OAuth PKCE or device-code login."""
        in_fn = input_fn if input_fn is not None else input
        out_fn = output_fn if output_fn is not None else self._default_output
        browser_fn = (
            open_browser_fn if open_browser_fn is not None else webbrowser.open
        )
        slp_fn = sleep_fn if sleep_fn is not None else time.sleep
        wait_fn = (
            callback_wait_fn
            if callback_wait_fn is not None
            else wait_for_oauth_callback
        )

        if device_auth:
            record = self._login_device_auth(ctx, output_fn=out_fn, sleep_fn=slp_fn)
        else:
            record = self._login_pkce(
                ctx,
                manual=manual,
                input_fn=in_fn,
                output_fn=out_fn,
                open_browser_fn=browser_fn,
                callback_wait_fn=wait_fn,
            )

        expires_at = record.get("expires_at")
        return {
            "provider": self.name,
            "status": "ok",
            "auth_method": record.get("auth_method"),
            "account_id_present": bool(record.get("account_id")),
            "has_refresh_token": bool(record.get("refresh_token")),
            "expires_at": (
                normalize_reset_time(expires_at) if expires_at is not None else None
            ),
            "backend": ctx.token_store.backend_name,
        }

    def _refresh_own_token(
        self,
        ctx: CollectorContext,
        record: dict[str, Any],
    ) -> tuple[Optional[dict[str, Any]], Optional[str], Optional[str]]:
        """Refresh collector-owned Codex OAuth token.

        Returns ``(updated_record, error_status, error_note)``.
        Never touches ``~/.codex/auth.json``.
        """
        refresh_token = _nonempty_str(record.get("refresh_token"))
        if not refresh_token:
            return None, "auth_expired", "Stored Codex token expired with no refresh_token."

        extra_secrets = tuple(
            s
            for s in (
                _nonempty_str(record.get("access_token")),
                refresh_token,
                _nonempty_str(record.get("id_token")),
            )
            if s
        )
        try:
            resp = ctx.http_client.request(
                "POST",
                TOKEN_URL,
                json_body={
                    "client_id": CLIENT_ID,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "scope": REFRESH_SCOPE,
                },
            )
        except HttpTransportError as exc:
            return (
                None,
                "network_error",
                redact_secrets(
                    f"OpenAI token refresh network error: {exc}",
                    extra_secrets=extra_secrets,
                ),
            )

        if resp.status in (400, 401, 403):
            summary = _extract_error_summary(resp.body, extra_secrets=extra_secrets)
            detail = f": {summary}" if summary else ""
            return (
                None,
                "auth_expired",
                redact_secrets(
                    f"OpenAI token refresh rejected (HTTP {resp.status}){detail}",
                    extra_secrets=extra_secrets,
                ),
            )

        if resp.status < 200 or resp.status > 299:
            return (
                None,
                "network_error",
                f"OpenAI token refresh failed with HTTP {resp.status}.",
            )

        try:
            payload = resp.json()
        except ValueError:
            return None, "parse_error", "OpenAI token refresh returned invalid JSON."

        if not isinstance(payload, dict) or not _nonempty_str(
            payload.get("access_token")
        ):
            return (
                None,
                "parse_error",
                "OpenAI token refresh response missing access_token.",
            )

        updated = self._persist_token_payload(
            ctx,
            payload,
            auth_method=str(record.get("auth_method") or "pkce"),
            previous=record,
        )
        return updated, None, None

    def _fetch_wham(
        self,
        ctx: CollectorContext,
        access_token: str,
        account_id: Optional[str],
    ) -> tuple[
        str,
        Optional[int],
        Optional[tuple[list[dict[str, Any]], Optional[str], Any]],
        Optional[str],
    ]:
        """Call ChatGPT wham/usage and return ``(status, http_status, parsed_tuple, note)``."""
        headers: dict[str, str] = {"Authorization": f"Bearer {access_token}"}
        if account_id:
            headers["ChatGPT-Account-Id"] = account_id

        extra_secrets = (access_token,)
        try:
            resp = ctx.http_client.request("GET", WHAM_URL, headers=headers)
        except HttpTransportError as exc:
            return (
                "network_error",
                None,
                None,
                redact_secrets(str(exc), extra_secrets=extra_secrets),
            )

        if resp.status in (401, 403):
            return (
                "auth_expired",
                resp.status,
                None,
                f"Wham usage endpoint rejected credentials (HTTP {resp.status}).",
            )
        if resp.status < 200 or resp.status > 299:
            return (
                "network_error",
                resp.status,
                None,
                f"Wham usage endpoint returned HTTP {resp.status}.",
            )

        try:
            payload = resp.json()
        except ValueError:
            return (
                "parse_error",
                resp.status,
                None,
                "Wham usage endpoint returned invalid JSON.",
            )

        parsed = parse_wham_payload(payload)
        if parsed is None:
            return (
                "parse_error",
                resp.status,
                None,
                "Wham usage response missing valid rate_limit windows.",
            )

        return "ok", resp.status, parsed, None

    def _read_cli_file(self, home_dir: Path) -> Optional[tuple[str, str]]:
        auth_path = home_dir / ".codex" / "auth.json"
        if not auth_path.is_file():
            return None
        try:
            content = auth_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return parse_cli_credentials(content)

    def collect(self, ctx: CollectorContext) -> dict[str, Any]:
        """Collect Codex usage via own login, CLI file fallback, or session fallback."""
        session_files = _iter_session_files(ctx.home_dir)
        tokens_estimated, estimate_method = estimate_local_tokens(
            session_files, now=ctx.now
        )

        own_record = ctx.token_store.get(self.name)
        live_status = "not_configured"
        live_source: Optional[str] = None
        live_note: Optional[str] = None

        if isinstance(own_record, dict):
            live_source = "own_login"
            active_record = own_record
            refreshed_once = False

            access_token = _nonempty_str(active_record.get("access_token"))
            expires_at = active_record.get("expires_at")
            if expires_at is None and access_token:
                expires_at = _extract_jwt_exp(access_token)

            needs_refresh = (not access_token) or (
                expires_at is not None
                and is_token_expired(expires_at, now=ctx.now)
            )
            if needs_refresh and _nonempty_str(active_record.get("refresh_token")):
                updated, err_status, err_note = self._refresh_own_token(
                    ctx, active_record
                )
                refreshed_once = True
                if updated is not None:
                    active_record = updated
                    access_token = _nonempty_str(active_record.get("access_token"))
                else:
                    live_status = err_status or "auth_expired"
                    live_note = err_note
                    access_token = None

            if access_token:
                account_id = _nonempty_str(
                    active_record.get("account_id")
                ) or extract_account_id(
                    id_token=_nonempty_str(active_record.get("id_token")),
                    access_token=access_token,
                )
                status, http_status, parsed, note = self._fetch_wham(
                    ctx, access_token, account_id
                )

                if (
                    http_status == 401
                    and not refreshed_once
                    and _nonempty_str(active_record.get("refresh_token"))
                ):
                    updated, err_status, err_note = self._refresh_own_token(
                        ctx, active_record
                    )
                    if updated is not None:
                        new_access = _nonempty_str(updated.get("access_token"))
                        new_account = _nonempty_str(
                            updated.get("account_id")
                        ) or extract_account_id(
                            id_token=_nonempty_str(updated.get("id_token")),
                            access_token=new_access,
                        )
                        if new_access:
                            status, http_status, parsed, note = self._fetch_wham(
                                ctx, new_access, new_account
                            )
                    else:
                        status = err_status or "auth_expired"
                        parsed = None
                        note = err_note

                if status == "ok" and parsed is not None:
                    windows, plan, credits = parsed
                    return build_provider_result(
                        provider=self.name,
                        status="ok",
                        windows=windows,
                        source="own_login",
                        tokens_estimated=tokens_estimated,
                        estimate_method=estimate_method,
                        plan=plan,
                        credits=credits,
                    )
                live_status = status
                live_note = note
            elif live_status == "not_configured":
                live_status = "auth_expired"
                live_note = "Stored Codex login is missing a valid access_token."
        else:
            cli_creds = self._read_cli_file(ctx.home_dir)
            if cli_creds is not None:
                live_source = "cli_file"
                cli_token, cli_account = cli_creds
                status, _, parsed, note = self._fetch_wham(ctx, cli_token, cli_account)
                if status == "ok" and parsed is not None:
                    windows, plan, credits = parsed
                    return build_provider_result(
                        provider=self.name,
                        status="ok",
                        windows=windows,
                        source="cli_file",
                        tokens_estimated=tokens_estimated,
                        estimate_method=estimate_method,
                        plan=plan,
                        credits=credits,
                    )
                live_status = status
                live_note = note

        fallback_windows = read_sessions_rate_limits(session_files)
        if fallback_windows is not None:
            fallback_note: Optional[str] = None
            if live_source is not None and live_status != "not_configured":
                fallback_note = (
                    f"Live Codex fetch failed ({live_status}); using local session fallback."
                )
            return build_provider_result(
                provider=self.name,
                status="ok",
                windows=fallback_windows,
                source="sessions_fallback",
                tokens_estimated=tokens_estimated,
                estimate_method=estimate_method,
                note=fallback_note,
            )

        return build_provider_result(
            provider=self.name,
            status=live_status,
            windows=[],
            source=live_source,
            tokens_estimated=tokens_estimated,
            estimate_method=estimate_method,
            note=live_note,
        )

    def auth_status(self, ctx: CollectorContext) -> dict[str, Any]:
        """Return safe non-secret authentication status metadata for Codex."""
        own = ctx.token_store.get(self.name)
        cli_auth_path = ctx.home_dir / ".codex" / "auth.json"
        session_files = _iter_session_files(ctx.home_dir)
        return {
            "provider": self.name,
            "supports_login": self.supports_login,
            "own_login": own is not None,
            "cli_file_present": cli_auth_path.is_file(),
            "sessions_present": bool(session_files),
            "backend": ctx.token_store.backend_name,
        }


PROVIDER = CodexProvider()
