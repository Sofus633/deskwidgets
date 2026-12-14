"""Configuration and webhook secret loading."""

from __future__ import annotations

import json
import os
import socket
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Union

DEFAULT_WEBHOOK_URL = (
    "https://api2.cursor.sh/automations/webhook/"
    "a380671c-ec56-5809-a85c-5449d040eed9"
)
DEFAULT_PROVIDERS: tuple[str, ...] = ("codex", "claude", "agy", "opencode", "grok")


@dataclass
class CollectorConfig:
    """Runtime configuration for the usage collector."""

    device: str
    webhook_url: str = DEFAULT_WEBHOOK_URL
    interval_minutes: int = 30
    providers: tuple[str, ...] = DEFAULT_PROVIDERS
    config_dir: Path = field(
        default_factory=lambda: Path.home() / ".config" / "agent-usage"
    )
    state_dir: Path = field(
        default_factory=lambda: Path.home() / ".local" / "state" / "agent-usage"
    )
    provider_options: dict[str, Any] = field(default_factory=dict)


def _resolve_config_dir(home: Path, env: Mapping[str, str]) -> Path:
    explicit = env.get("AGENT_USAGE_CONFIG_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    xdg = env.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "agent-usage"
    return home / ".config" / "agent-usage"


def _resolve_state_dir(home: Path, env: Mapping[str, str]) -> Path:
    explicit = env.get("AGENT_USAGE_STATE_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    xdg = env.get("XDG_STATE_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "agent-usage"
    return home / ".local" / "state" / "agent-usage"


def _read_config_file(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        return {}
    raw = config_path.read_text(encoding="utf-8")
    if not raw.strip():
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Config file {config_path} must contain a JSON object")
    return data


def load_config(
    cli_device: Optional[str] = None,
    home_dir: Optional[Union[Path, str]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> CollectorConfig:
    """Load collector configuration from CLI args, environment, and config.json."""
    effective_env: Mapping[str, str] = os.environ if env is None else env
    home = Path(home_dir) if home_dir is not None else Path.home()

    config_dir = _resolve_config_dir(home, effective_env)
    state_dir = _resolve_state_dir(home, effective_env)

    file_cfg = _read_config_file(config_dir / "config.json")

    device = ""
    if isinstance(cli_device, str) and cli_device.strip():
        device = cli_device.strip()
    elif isinstance(file_cfg.get("device"), str) and file_cfg["device"].strip():
        device = file_cfg["device"].strip()
    else:
        device = socket.gethostname()

    env_webhook = effective_env.get("AGENT_USAGE_WEBHOOK_URL", "").strip()
    cfg_webhook = (
        file_cfg.get("webhook_url", "").strip()
        if isinstance(file_cfg.get("webhook_url"), str)
        else ""
    )
    webhook_url = env_webhook or cfg_webhook or DEFAULT_WEBHOOK_URL

    raw_interval = file_cfg.get("interval_minutes", 30)
    if (
        isinstance(raw_interval, int)
        and not isinstance(raw_interval, bool)
        and raw_interval > 0
    ):
        interval_minutes = raw_interval
    else:
        interval_minutes = 30

    raw_providers = file_cfg.get("providers")
    if isinstance(raw_providers, (list, tuple)) and all(
        isinstance(p, str) and p.strip() for p in raw_providers
    ):
        providers: tuple[str, ...] = tuple(p.strip() for p in raw_providers)
    else:
        providers = DEFAULT_PROVIDERS

    raw_options = file_cfg.get("provider_options")
    provider_options: dict[str, Any] = (
        dict(raw_options) if isinstance(raw_options, dict) else {}
    )

    return CollectorConfig(
        device=device,
        webhook_url=webhook_url,
        interval_minutes=interval_minutes,
        providers=providers,
        config_dir=config_dir,
        state_dir=state_dir,
        provider_options=provider_options,
    )


def load_webhook_secret(
    config_dir: Union[Path, str],
    env: Optional[Mapping[str, str]] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Load the webhook secret from environment or ``<config_dir>/webhook_secret``.

    Returns ``(secret, warning)``. Never includes the secret in any warning.
    """
    effective_env: Mapping[str, str] = os.environ if env is None else env
    env_secret = effective_env.get("AGENT_USAGE_WEBHOOK_SECRET", "").strip()
    if env_secret:
        return env_secret, None

    secret_path = Path(config_dir) / "webhook_secret"
    if not secret_path.is_file():
        return None, None

    warning: Optional[str] = None
    if os.name == "posix":
        mode = stat.S_IMODE(secret_path.stat().st_mode)
        if mode & 0o077 != 0:
            warning = (
                f"Webhook secret file {secret_path} has overly permissive mode "
                f"{oct(mode)}; please run: chmod 600 {secret_path}"
            )

    content = secret_path.read_text(encoding="utf-8").strip()
    if not content:
        return None, warning
    return content, warning
