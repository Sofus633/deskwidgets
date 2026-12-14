"""Minimal stdlib HTTP client with secret-redacted transport errors."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

from .redact import redact_secrets

_SENSITIVE_HEADER_NAMES = frozenset(
    {"authorization", "proxy-authorization", "x-api-key", "api-key"}
)


@dataclass
class HttpResponse:
    """HTTP response container."""

    status: int
    headers: dict[str, str]
    body: str

    def json(self) -> Any:
        """Parse response body as JSON, redacting secrets on parse error."""
        try:
            return json.loads(self.body)
        except ValueError as exc:
            raise ValueError(
                redact_secrets(f"Invalid JSON response (HTTP {self.status}): {exc}")
            ) from None


class HttpTransportError(Exception):
    """Network or transport failure with secrets redacted from the message."""

    def __init__(self, message: str, extra_secrets: Iterable[str] = ()) -> None:
        super().__init__(redact_secrets(message, extra_secrets=extra_secrets))


def _extract_secret_values(headers: Mapping[str, str]) -> list[str]:
    secrets_found: list[str] = []
    for key, value in headers.items():
        if key.lower() in _SENSITIVE_HEADER_NAMES and value:
            secrets_found.append(value)
            parts = value.split(None, 1)
            if len(parts) == 2 and parts[1]:
                secrets_found.append(parts[1])
    return secrets_found


def _has_header(headers: Mapping[str, str], target: str) -> bool:
    target_lower = target.lower()
    return any(k.lower() == target_lower for k in headers)


class HttpClient:
    """Thin ``urllib.request`` wrapper with consistent JSON/form handling."""

    def __init__(
        self,
        user_agent: str = "agent-usage-collect/0.1.0",
        default_timeout: float = 15.0,
    ) -> None:
        self.user_agent = user_agent
        self.default_timeout = default_timeout

    def request(
        self,
        method: str,
        url: str,
        headers: Optional[Mapping[str, str]] = None,
        json_body: Optional[Any] = None,
        form_body: Optional[Mapping[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> HttpResponse:
        """Execute an HTTP request and return an ``HttpResponse``.

        HTTP error status codes (4xx/5xx) are returned as ``HttpResponse``.
        Connection, DNS, timeout, or transport errors raise ``HttpTransportError``.
        """
        if json_body is not None and form_body is not None:
            raise ValueError("Specify at most one of json_body or form_body")

        req_headers: dict[str, str] = dict(headers) if headers else {}
        extra_secrets = _extract_secret_values(req_headers)

        data: Optional[bytes] = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            if not _has_header(req_headers, "Content-Type"):
                req_headers["Content-Type"] = "application/json"
        elif form_body is not None:
            data = urllib.parse.urlencode(form_body).encode("utf-8")
            if not _has_header(req_headers, "Content-Type"):
                req_headers["Content-Type"] = "application/x-www-form-urlencoded"

        if not _has_header(req_headers, "User-Agent"):
            req_headers["User-Agent"] = self.user_agent

        effective_timeout = self.default_timeout if timeout is None else timeout
        method_upper = method.upper()
        req = urllib.request.Request(
            url=url,
            data=data,
            headers=req_headers,
            method=method_upper,
        )

        try:
            with urllib.request.urlopen(req, timeout=effective_timeout) as resp:
                raw_body = resp.read().decode("utf-8", errors="replace")
                resp_headers = {k: v for k, v in resp.headers.items()}
                status = getattr(resp, "status", resp.getcode())
                return HttpResponse(
                    status=int(status),
                    headers=resp_headers,
                    body=raw_body,
                )
        except urllib.error.HTTPError as exc:
            try:
                raw_body = exc.read().decode("utf-8", errors="replace")
            except OSError:
                raw_body = ""
            resp_headers = (
                {k: v for k, v in exc.headers.items()} if exc.headers else {}
            )
            status_code = int(exc.code)
            try:
                exc.close()
            except OSError:
                pass
            return HttpResponse(
                status=status_code,
                headers=resp_headers,
                body=raw_body,
            )
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            raise HttpTransportError(
                f"HTTP request failed ({method_upper} {url}): {exc}",
                extra_secrets=extra_secrets,
            ) from None
