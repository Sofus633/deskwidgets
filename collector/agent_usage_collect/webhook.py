"""Webhook delivery with last-report retry queue."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Union

from .http_client import HttpClient, HttpTransportError
from .redact import redact_secrets
from .tokens import write_private_file


@dataclass
class SendResult:
    """Outcome of attempting to deliver a usage report to the webhook."""

    sent: bool
    status_code: Optional[int] = None
    missing_secret: bool = False
    retried_previous: bool = False
    saved_for_retry: bool = False
    warning: Optional[str] = None
    error: Optional[str] = None


def _save_last_report(last_path: Path, report: dict[str, Any]) -> None:
    serialized = json.dumps(report, indent=2) + "\n"
    write_private_file(last_path, serialized)


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def send_report(
    report: dict[str, Any],
    webhook_url: str,
    secret: Optional[str],
    state_dir: Union[Path, str],
    http_client: Optional[HttpClient] = None,
) -> SendResult:
    """POST ``report`` to ``webhook_url`` with Bearer auth and offline retry queue."""
    clean_secret = secret.strip() if isinstance(secret, str) else ""
    if not clean_secret:
        return SendResult(
            sent=False,
            status_code=None,
            missing_secret=True,
            retried_previous=False,
            saved_for_retry=False,
            warning=(
                "Webhook secret not configured (set AGENT_USAGE_WEBHOOK_SECRET "
                "or create webhook_secret with chmod 600); skipping send."
            ),
            error=None,
        )

    client = http_client if http_client is not None else HttpClient()
    state_path = Path(state_dir)
    last_path = state_path / "last.json"
    headers = {
        "Authorization": f"Bearer {clean_secret}",
        "Content-Type": "application/json",
    }

    retried_previous = False
    if last_path.is_file():
        try:
            prev_raw = last_path.read_text(encoding="utf-8")
            prev_report = json.loads(prev_raw)
        except (OSError, ValueError):
            prev_report = None
        if isinstance(prev_report, dict):
            try:
                prev_resp = client.request(
                    "POST",
                    webhook_url,
                    headers=headers,
                    json_body=prev_report,
                )
                if 200 <= prev_resp.status < 300:
                    _unlink_quiet(last_path)
                    retried_previous = True
            except HttpTransportError:
                pass

    try:
        resp = client.request(
            "POST",
            webhook_url,
            headers=headers,
            json_body=report,
        )
    except HttpTransportError as exc:
        _save_last_report(last_path, report)
        return SendResult(
            sent=False,
            status_code=None,
            missing_secret=False,
            retried_previous=retried_previous,
            saved_for_retry=True,
            warning=None,
            error=redact_secrets(str(exc), extra_secrets=(clean_secret,)),
        )

    if 200 <= resp.status < 300:
        if last_path.is_file():
            _unlink_quiet(last_path)
        return SendResult(
            sent=True,
            status_code=resp.status,
            missing_secret=False,
            retried_previous=retried_previous,
            saved_for_retry=False,
            warning=None,
            error=None,
        )

    _save_last_report(last_path, report)
    snippet = resp.body.strip().replace("\n", " ")[:200]
    err_detail = f"Webhook returned HTTP {resp.status}"
    if snippet:
        err_detail = f"{err_detail}: {snippet}"
    return SendResult(
        sent=False,
        status_code=resp.status,
        missing_secret=False,
        retried_previous=retried_previous,
        saved_for_retry=True,
        warning=None,
        error=redact_secrets(err_detail, extra_secrets=(clean_secret,)),
    )
