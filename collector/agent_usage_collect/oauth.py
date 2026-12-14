"""OAuth PKCE, JWT payload decoding, expiry checks, and localhost callback helpers."""

from __future__ import annotations

import base64
import binascii
import hashlib
import http.server
import json
import secrets
import time
import urllib.parse
from datetime import datetime
from typing import Any, Callable, Optional, Union

from .normalizer import parse_timestamp_utc, utc_now
from .redact import redact_secrets


def generate_code_verifier(length: int = 64) -> str:
    """Generate an RFC 7636 PKCE code verifier (43..128 URL-safe characters)."""
    if not (43 <= length <= 128):
        raise ValueError("PKCE code_verifier length must be between 43 and 128")
    verifier = secrets.token_urlsafe(length)[:length]
    return verifier


def generate_code_challenge(verifier: str) -> str:
    """Compute the S256 PKCE code_challenge for ``verifier``."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def generate_state(nbytes: int = 24) -> str:
    """Generate a cryptographically random OAuth state token."""
    return secrets.token_urlsafe(nbytes)


def decode_jwt_payload(token: str) -> dict[str, Any]:
    """Base64url-decode the payload segment of a JWT without signature verification.

    Returns ``{}`` on malformed or non-dict input.
    """
    if not isinstance(token, str) or not token:
        return {}
    parts = token.split(".")
    if len(parts) < 2 or not parts[1]:
        return {}
    segment = parts[1]
    padded = segment + "=" * ((4 - len(segment) % 4) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def is_token_expired(
    expires_at: Any,
    now: Optional[Union[datetime, int, float]] = None,
    skew_seconds: int = 60,
) -> bool:
    """Return True if ``expires_at`` is at or before ``now + skew_seconds``.

    Supports epoch seconds, epoch milliseconds (> 1e12), digits-only strings,
    and RFC 3339 / ISO 8601 strings. Returns False when ``expires_at`` is None.
    """
    if expires_at is None:
        return False
    expiry_dt = parse_timestamp_utc(expires_at)
    if expiry_dt is None:
        return True
    if now is None:
        now_dt = utc_now()
    elif isinstance(now, datetime):
        now_dt = utc_now(now)
    else:
        parsed_now = parse_timestamp_utc(now)
        now_dt = parsed_now if parsed_now is not None else utc_now()
    return expiry_dt.timestamp() <= (now_dt.timestamp() + float(skew_seconds))


def parse_manual_callback_input(
    raw_input: str,
) -> tuple[Optional[str], Optional[str]]:
    """Parse a manually pasted OAuth callback into ``(code, state)``.

    Accepts:
    - Full redirect URL: ``http://localhost:1455/callback?code=...&state=...``
    - Query string: ``?code=...&state=...`` or ``code=...&state=...``
    - Hash-delimited paste: ``<code>#<state>``
    - Bare authorization code: ``<code>``
    """
    if not isinstance(raw_input, str):
        return None, None
    text = raw_input.strip()
    if not text:
        return None, None

    if "://" in text or text.startswith("/") or text.startswith("?"):
        parsed = urllib.parse.urlparse(text)
        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        code = params.get("code", [None])[0]
        state = params.get("state", [None])[0]
        if code:
            return code.strip() or None, (state.strip() if state else None)
        if parsed.fragment:
            frag_params = urllib.parse.parse_qs(
                parsed.fragment, keep_blank_values=False
            )
            f_code = frag_params.get("code", [None])[0]
            f_state = frag_params.get("state", [None])[0]
            if f_code:
                return f_code.strip() or None, (f_state.strip() if f_state else None)
        return None, None

    if "code=" in text and "#" not in text:
        params = urllib.parse.parse_qs(text.lstrip("?"), keep_blank_values=False)
        code = params.get("code", [None])[0]
        state = params.get("state", [None])[0]
        if code:
            return code.strip() or None, (state.strip() if state else None)

    if "#" in text:
        code_part, state_part = text.split("#", 1)
        code_clean = code_part.strip() or None
        state_clean = state_part.strip() or None
        return code_clean, state_clean

    return text, None


class _OAuthCallbackServer(http.server.HTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        expected_path: str,
        expected_state: Optional[str],
    ) -> None:
        self.expected_path = expected_path
        self.expected_state = expected_state
        self.result_code: Optional[str] = None
        self.result_state: Optional[str] = None
        self.result_error: Optional[Exception] = None
        self.done: bool = False
        super().__init__(server_address, _OAuthCallbackHandler)


class _OAuthCallbackHandler(http.server.BaseHTTPRequestHandler):
    server: _OAuthCallbackServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Never log request paths/queries because they contain OAuth codes/states.
        return

    def _send_plain(self, status: int, body: str) -> None:
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        req_path = parsed.path or "/"
        if req_path != self.server.expected_path:
            self._send_plain(404, "Not found.\n")
            return

        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        error = params.get("error", [None])[0]
        if error:
            desc = params.get("error_description", [""])[0]
            msg = redact_secrets(
                f"OAuth provider returned error: {error}"
                + (f" ({desc})" if desc else "")
            )
            self._send_plain(400, "Sign-in failed. You may close this window.\n")
            self.server.result_error = RuntimeError(msg)
            self.server.done = True
            return

        code = params.get("code", [None])[0]
        state = params.get("state", [None])[0]

        if not code:
            self._send_plain(400, "Missing authorization code.\n")
            return

        if (
            self.server.expected_state is not None
            and state != self.server.expected_state
        ):
            self._send_plain(400, "Invalid OAuth state.\n")
            self.server.result_error = ValueError("OAuth state mismatch")
            self.server.done = True
            return

        self._send_plain(
            200,
            "Sign-in complete. You may close this window and return to the terminal.\n",
        )
        self.server.result_code = code
        self.server.result_state = state
        self.server.done = True


def wait_for_oauth_callback(
    host: str,
    port: int,
    expected_path: str,
    expected_state: Optional[str],
    timeout: float = 180.0,
    *,
    on_ready: Optional[Callable[[int], None]] = None,
) -> tuple[str, Optional[str]]:
    """Run a temporary localhost HTTP callback server on 127.0.0.1 and wait for ``(code, state)``."""
    if host not in ("127.0.0.1", "localhost", ""):
        raise ValueError("OAuth callback server must bind to 127.0.0.1")

    norm_path = expected_path if expected_path.startswith("/") else f"/{expected_path}"
    server = _OAuthCallbackServer(("127.0.0.1", int(port)), norm_path, expected_state)
    try:
        actual_port = int(server.server_address[1])
        if on_ready is not None:
            on_ready(actual_port)

        deadline = time.monotonic() + float(timeout)
        while not server.done:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for OAuth callback")
            server.timeout = min(0.5, remaining)
            server.handle_request()

        if server.result_error is not None:
            raise server.result_error
        if server.result_code is None:
            raise RuntimeError("OAuth callback finished without authorization code")
        return server.result_code, server.result_state
    finally:
        server.server_close()
