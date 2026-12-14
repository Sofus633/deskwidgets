"""Secure token storage with optional OS keyring and 0600 file fallback."""

from __future__ import annotations

import copy
import json
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping, Optional, Union

_KEYRING_SERVICE = "agent-usage-collect"
_KEYRING_ACCOUNT = "tokens"
_KEYRING_LABEL = "agent-usage-collect tokens"


def ensure_private_dir(path: Path) -> None:
    """Create ``path`` if needed and restrict permissions to 0o700 on POSIX."""
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path, 0o700)


def write_private_file(path: Path, content: str) -> None:
    """Atomically write ``content`` to ``path`` with mode 0o600 inside a 0o700 dir."""
    ensure_private_dir(path.parent)
    tmp_name = f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    tmp_path = path.parent / tmp_name
    fd = os.open(
        str(tmp_path),
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        0o600,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


class TokenStore:
    """Store collector-owned OAuth tokens in OS keyring or a 0600 JSON file."""

    def __init__(
        self,
        config_dir: Union[Path, str],
        use_keyring: bool = True,
        env: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.config_dir = Path(config_dir)
        self.tokens_path = self.config_dir / "tokens.json"
        self._env: dict[str, str] = dict(os.environ) if env is None else dict(env)
        self._backend = self._detect_backend(use_keyring)

    @property
    def backend_name(self) -> str:
        """Name of the active token storage backend."""
        return self._backend

    def _detect_backend(self, use_keyring: bool) -> str:
        if not use_keyring or self._env.get("AGENT_USAGE_DISABLE_KEYRING") == "1":
            return "file"
        if sys.platform.startswith("linux"):
            if self._env.get("DBUS_SESSION_BUS_ADDRESS") and shutil.which("secret-tool"):
                return "secret-tool"
        elif sys.platform == "darwin":
            if shutil.which("security"):
                return "macos-keychain"
        return "file"

    def _read_file_all(self) -> dict[str, dict[str, Any]]:
        if not self.tokens_path.is_file():
            return {}
        try:
            raw = self.tokens_path.read_text(encoding="utf-8")
            if not raw.strip():
                return {}
            parsed = json.loads(raw)
        except (OSError, ValueError):
            return {}
        if not isinstance(parsed, dict):
            return {}
        return {
            str(k): dict(v)
            for k, v in parsed.items()
            if isinstance(k, str) and isinstance(v, dict)
        }

    def _write_file_all(self, data: dict[str, dict[str, Any]]) -> None:
        serialized = json.dumps(data, indent=2, sort_keys=True) + "\n"
        write_private_file(self.tokens_path, serialized)

    def _keyring_read_all(self) -> Optional[dict[str, dict[str, Any]]]:
        """Return token map from OS keyring, ``{}`` if empty, or ``None`` on error."""
        try:
            if self._backend == "secret-tool":
                proc = subprocess.run(
                    [
                        "secret-tool",
                        "lookup",
                        "service",
                        _KEYRING_SERVICE,
                        "account",
                        _KEYRING_ACCOUNT,
                    ],
                    capture_output=True,
                    text=True,
                    env=self._env,
                    timeout=5,
                    check=False,
                )
                if proc.returncode != 0:
                    # Exit code 1 with empty stderr indicates entry not found.
                    if proc.returncode == 1 and not proc.stderr.strip():
                        return {}
                    return None
                raw = proc.stdout.strip()
            elif self._backend == "macos-keychain":
                proc = subprocess.run(
                    [
                        "security",
                        "find-generic-password",
                        "-s",
                        _KEYRING_SERVICE,
                        "-a",
                        _KEYRING_ACCOUNT,
                        "-w",
                    ],
                    capture_output=True,
                    text=True,
                    env=self._env,
                    timeout=5,
                    check=False,
                )
                if proc.returncode == 44:  # errSecItemNotFound
                    return {}
                if proc.returncode != 0:
                    return None
                raw = proc.stdout.strip()
            else:
                return None
        except (OSError, subprocess.SubprocessError):
            return None

        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        return {
            str(k): dict(v)
            for k, v in parsed.items()
            if isinstance(k, str) and isinstance(v, dict)
        }

    def _keyring_write_all(self, data: dict[str, dict[str, Any]]) -> bool:
        serialized = json.dumps(data, separators=(",", ":"), sort_keys=True)
        try:
            if self._backend == "secret-tool":
                proc = subprocess.run(
                    [
                        "secret-tool",
                        "store",
                        "--label",
                        _KEYRING_LABEL,
                        "service",
                        _KEYRING_SERVICE,
                        "account",
                        _KEYRING_ACCOUNT,
                    ],
                    input=serialized,
                    capture_output=True,
                    text=True,
                    env=self._env,
                    timeout=5,
                    check=False,
                )
                return proc.returncode == 0
            if self._backend == "macos-keychain":
                # Pass via interactive stdin (-i) with hex (-X) so tokens never
                # appear on process argv.
                hex_payload = serialized.encode("utf-8").hex()
                cmd = (
                    f"add-generic-password -U -s {_KEYRING_SERVICE} "
                    f"-a {_KEYRING_ACCOUNT} -X {hex_payload}\n"
                )
                proc = subprocess.run(
                    ["security", "-i"],
                    input=cmd,
                    capture_output=True,
                    text=True,
                    env=self._env,
                    timeout=5,
                    check=False,
                )
                return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
        return False

    def _load_all(self) -> dict[str, dict[str, Any]]:
        if self._backend != "file":
            kr_data = self._keyring_read_all()
            if kr_data is not None:
                return kr_data
            # Keyring unavailable at runtime; fall back to file store.
            self._backend = "file"
        return self._read_file_all()

    def _save_all(self, data: dict[str, dict[str, Any]]) -> None:
        if self._backend != "file":
            if self._keyring_write_all(data):
                return
            self._backend = "file"
        self._write_file_all(data)

    def get(self, provider: str) -> Optional[dict[str, Any]]:
        """Return stored token dict for ``provider``, or ``None`` if absent."""
        all_tokens = self._load_all()
        entry = all_tokens.get(provider)
        return copy.deepcopy(entry) if entry is not None else None

    def set(self, provider: str, data: dict[str, Any]) -> None:
        """Persist token dict for ``provider``."""
        if not isinstance(data, dict):
            raise TypeError("Token data must be a dict")
        all_tokens = self._load_all()
        all_tokens[provider] = copy.deepcopy(data)
        self._save_all(all_tokens)

    def delete(self, provider: str) -> bool:
        """Delete stored token for ``provider``. Return True if it existed."""
        all_tokens = self._load_all()
        if provider not in all_tokens:
            return False
        del all_tokens[provider]
        self._save_all(all_tokens)
        return True

    def list_providers(self) -> list[str]:
        """Return sorted list of provider names that have stored tokens."""
        return sorted(self._load_all().keys())
