"""Secret redaction utilities for logs, errors, and output."""

from __future__ import annotations

import re
from typing import Iterable

REDACTED = "[REDACTED]"

# Patterns ordered from structured fields to standalone token formats.
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([^\s\"',\}\];]+)")
_QUOTED_SECRET_FIELD_RE = re.compile(
    r"(?i)([\"']?(?:access_token|refresh_token|id_token|client_secret|webhook_secret)"
    r"[\"']?\s*[:=]\s*)([\"'])([^\"']*)\2"
)
_UNQUOTED_SECRET_FIELD_RE = re.compile(
    r"(?i)(\b(?:access_token|refresh_token|id_token|client_secret|webhook_secret)"
    r"\s*[:=]\s*)([^\s&\"',\}\];]+)"
)
_ANTHROPIC_KEY_RE = re.compile(r"\bsk-ant-[A-Za-z0-9_\-]+")
_GOOGLE_ACCESS_RE = re.compile(r"\bya29\.[A-Za-z0-9_\-\.]+")
_GOOGLE_REFRESH_RE = re.compile(r"(?<![A-Za-z0-9_\-])1//[A-Za-z0-9_\-\.]+")
_GOOGLE_CLIENT_SECRET_RE = re.compile(r"\bGOCSPX-[A-Za-z0-9_\-]+")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]*")


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Return ``text`` with tokens, secret JSON fields, and extra secrets redacted."""
    result = text if isinstance(text, str) else str(text)

    # Replace explicit secrets first (longest-first to avoid partial replacement).
    secrets_list = sorted(
        {s for s in extra_secrets if isinstance(s, str) and s},
        key=len,
        reverse=True,
    )
    for secret in secrets_list:
        result = result.replace(secret, REDACTED)

    result = _BEARER_RE.sub(rf"\1{REDACTED}", result)
    result = _QUOTED_SECRET_FIELD_RE.sub(rf"\1\2{REDACTED}\2", result)
    result = _UNQUOTED_SECRET_FIELD_RE.sub(rf"\1{REDACTED}", result)
    result = _JWT_RE.sub(REDACTED, result)
    result = _ANTHROPIC_KEY_RE.sub(REDACTED, result)
    result = _GOOGLE_ACCESS_RE.sub(REDACTED, result)
    result = _GOOGLE_REFRESH_RE.sub(REDACTED, result)
    result = _GOOGLE_CLIENT_SECRET_RE.sub(REDACTED, result)
    return result
