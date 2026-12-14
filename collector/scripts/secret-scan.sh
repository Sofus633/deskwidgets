#!/usr/bin/env bash
# Scan repository files for leaked tokens, secrets, private keys, and forbidden files.
# Exits 0 if clean, 1 if any finding is detected, 2 on usage/runtime error.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

usage() {
  cat <<'EOF'
Usage: secret-scan.sh [OPTIONS] [PATH...]

Scan tracked and untracked non-ignored files in the repository for leaked secrets.

Options:
  --self-test   Verify every detection rule against synthetic secrets in a temp dir
  -h, --help    Show this help message

If PATH arguments are given, only those files/directories are scanned.
EOF
}

if ! command -v python3 >/dev/null 2>&1; then
  printf 'error: python3 is required to run secret-scan.sh\n' >&2
  exit 2
fi

run_scanner() {
  local mode="$1"
  shift
  python3 - "$REPO_ROOT" "$mode" "$@" <<'PY'
import fnmatch
import os
import re
import subprocess
import sys
from pathlib import Path

repo_root = Path(sys.argv[1])
mode = sys.argv[2]
targets = sys.argv[3:]

BINARY_EXTENSIONS = frozenset(
    {
        ".webp",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".ico",
        ".bmp",
        ".pdf",
        ".zip",
        ".gz",
        ".tar",
        ".xz",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".pyc",
        ".pyo",
        ".so",
        ".dll",
        ".exe",
        ".sqlite",
        ".db",
    }
)

FORBIDDEN_BASENAMES = frozenset(
    {
        "tokens.json",
        "webhook_secret",
        ".credentials.json",
        "auth.json",
        "oauth_creds.json",
        "antigravity-oauth-token",
        "last.json",
        ".env",
    }
)

FORBIDDEN_GLOBS = (
    ".env.*",
    "*.pem",
    "*.key",
    "*.secret",
    "*webhook_secret*",
)

# Construct PEM header pattern dynamically so this script never matches itself.
_PEM_RE = re.compile(r"-----" + r"BEGIN [A-Z0-9 ]*PRIVATE KEY" + r"-----")

RULES: list[tuple[str, re.Pattern[str]]] = [
    (
        "anthropic-token",
        re.compile(r"\bsk-ant-(?:oat\d+|ort\d+|api\d*)-[A-Za-z0-9_-]{8,}\b"),
    ),
    (
        "anthropic-token-generic",
        re.compile(r"\bsk-ant-[A-Za-z0-9_-]{12,}\b"),
    ),
    (
        "google-oauth-access",
        re.compile(r"\bya29\.[A-Za-z0-9_.-]{8,}"),
    ),
    (
        "google-oauth-refresh",
        re.compile(r"(?<![A-Za-z0-9_:/-])1//[A-Za-z0-9_.-]{8,}"),
    ),
    (
        "google-client-secret",
        re.compile(r"\bGOCSPX-[A-Za-z0-9_-]{8,}"),
    ),
    (
        "google-api-key",
        re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    ),
    (
        "github-pat",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
    (
        "private-key",
        _PEM_RE,
    ),
    (
        "jwt-token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{8,}\b"),
    ),
    (
        "hardcoded-bearer",
        re.compile(
            r"(?i)Authorization[\"']?\s*[:=]\s*[\"']?Bearer\s+"
            r"(?!<[^>]+>|\{[^}]+\}|\$[A-Za-z0-9_{}]+|\[REDACTED\]|REDACTED\b)"
            r"[A-Za-z0-9._~+/=-]{6,}"
        ),
    ),
    (
        "hardcoded-webhook-secret",
        re.compile(
            r"(?i)(?:AGENT_USAGE_WEBHOOK_SECRET|webhook_secret)[\"']?\s*[:=]\s*[\"']"
            r"(?!<[^>]+>|\{[^}]+\}|\$[A-Za-z0-9_{}]+|\[REDACTED\]|REDACTED\b|\s*$)"
            r"[^\"'\s]{4,}[\"']"
        ),
    ),
    (
        "hardcoded-webhook-secret-unquoted",
        re.compile(
            r"(?i)\bAGENT_USAGE_WEBHOOK_SECRET\s*=\s*"
            r"(?![\"'$<{\[]|REDACTED\b)[^\s#;]{4,}"
        ),
    ),
]


def is_forbidden_name(path: Path) -> bool:
    name = path.name
    if name in FORBIDDEN_BASENAMES:
        return True
    for pat in FORBIDDEN_GLOBS:
        if fnmatch.fnmatch(name, pat):
            return True
    return False


def is_binary_file(path: Path) -> bool:
    if path.suffix.lower() in BINARY_EXTENSIONS:
        return True
    try:
        with path.open("rb") as fh:
            chunk = fh.read(8192)
    except OSError:
        return True
    return b"\x00" in chunk


def collect_repo_files() -> list[tuple[Path, str]]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        capture_output=True,
        check=True,
    )
    items: list[tuple[Path, str]] = []
    seen: set[str] = set()
    for raw in proc.stdout.split(b"\x00"):
        if not raw:
            continue
        rel = raw.decode("utf-8", errors="surrogateescape")
        if rel in seen:
            continue
        seen.add(rel)
        if rel.startswith(".git/") or rel == ".git":
            continue
        full = repo_root / rel
        if full.is_file() and not full.is_symlink():
            items.append((full, rel))
    items.sort(key=lambda item: item[1])
    return items


def collect_target_files(paths: list[str]) -> list[tuple[Path, str]]:
    items: list[tuple[Path, str]] = []
    for raw_target in paths:
        target = Path(raw_target)
        if target.is_file():
            items.append((target, str(target)))
        elif target.is_dir():
            for root_dir, dirnames, filenames in os.walk(target):
                dirnames[:] = sorted(d for d in dirnames if d != ".git")
                for fname in sorted(filenames):
                    p = Path(root_dir) / fname
                    if p.is_file() and not p.is_symlink():
                        items.append((p, str(p)))
        else:
            print(f"error: path not found: {raw_target}", file=sys.stderr)
            sys.exit(2)
    return items


def scan_files(files: list[tuple[Path, str]]) -> tuple[int, list[str]]:
    scanned = 0
    findings: list[str] = []

    for full_path, display_path in files:
        if is_forbidden_name(full_path):
            findings.append(f"{display_path}:0: [forbidden-secret-file]")

        if is_binary_file(full_path):
            continue

        scanned += 1
        try:
            text = full_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            findings.append(f"{display_path}:0: [read-error] {exc}")
            continue

        for lineno, line in enumerate(text.splitlines(), start=1):
            matched_rules: list[str] = []
            for rule_name, pattern in RULES:
                if pattern.search(line):
                    # Avoid duplicate generic report if specific anthropic rule matched.
                    if rule_name == "anthropic-token-generic" and "anthropic-token" in matched_rules:
                        continue
                    matched_rules.append(rule_name)
                    findings.append(f"{display_path}:{lineno}: [{rule_name}]")

    return scanned, findings


if mode == "repo":
    file_list = collect_repo_files()
elif mode == "paths":
    file_list = collect_target_files(targets)
else:
    print(f"error: unknown mode {mode}", file=sys.stderr)
    sys.exit(2)

scanned_count, detected = scan_files(file_list)

if detected:
    print(f"secret-scan: FAILED ({len(detected)} finding(s) across {scanned_count} text file(s))", file=sys.stderr)
    for item in detected:
        print(f"  FAIL: {item}", file=sys.stderr)
    sys.exit(1)

print(f"secret-scan: OK ({scanned_count} text file(s) scanned, 0 findings)")
sys.exit(0)
PY
}

run_self_test() {
  local tmp_dir
  tmp_dir="$(mktemp -d)"
  trap 'rm -rf -- "${tmp_dir:-}"' EXIT

  python3 - "$tmp_dir" <<'PY'
import sys
from pathlib import Path

root = Path(sys.argv[1])

# Build synthetic test payloads dynamically so this script stays clean under self-scan.
cases = {
    "anthropic_oat.txt": "token=" + "sk-ant-" + "oat01-AbCdEfGhIjKlMnOpQrStUvWx\n",
    "anthropic_ort.txt": "token=" + "sk-ant-" + "ort01-ZyXwVuTsRqPoNmLkJiHgFeDc\n",
    "anthropic_api.txt": "key=" + "sk-ant-" + "api03-1234567890abcdefGHIJKLMN\n",
    "google_access.txt": "tok=" + "ya29" + ".a0AfH6SMB_synthetic_test_token\n",
    "google_refresh.txt": "ref=" + "1//" + "0gSyntheticRefreshToken12345\n",
    "google_client_secret.txt": "sec=" + "GOCSPX" + "-SyntheticClientSecret999\n",
    "google_api_key.txt": "api=" + "AIza" + "SySyntheticTestApiKey1234567890abcd\n",
    "github_ghp.txt": "pat=" + "ghp_" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ123456\n",
    "github_fine.txt": "pat=" + "github_pat_" + "11ABCDEFG0123456789_synthetic\n",
    "private_key.txt": "-----" + "BEGIN RSA PRIVATE KEY" + "-----\nfakebody\n",
    "jwt.txt": ".".join(
        (
            "eyJ" + "hbGciOiJIUzI1NiJ9",
            "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0",
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
        )
    )
    + "\n",
    "bearer.txt": "Authorization: " + "Bearer " + "live_synthetic_bearer_999\n",
    "webhook_quoted.txt": "AGENT_USAGE_WEBHOOK_SECRET=" + '"whsec_synthetic_12345"\n',
    "webhook_unquoted.txt": "export " + "AGENT_USAGE_WEBHOOK_SECRET=" + "whsec_unquoted_12345\n",
    "tokens.json": '{"note": "empty"}\n',
}

for fname, content in cases.items():
    (root / fname).write_text(content, encoding="utf-8")

(root / "clean.txt").write_text(
    "Authorization: Bearer <secret>\n"
    "Authorization: Bearer {access_token}\n"
    "Authorization: Bearer [REDACTED]\n"
    "AGENT_USAGE_WEBHOOK_SECRET=<your-secret>\n"
    "No real secrets here.\n",
    encoding="utf-8",
)
PY

  local failed=0
  local f
  for f in "${tmp_dir}"/*; do
    local base
    base="$(basename "$f")"
    if [ "$base" = "clean.txt" ]; then
      if ! run_scanner paths "$f" >/dev/null 2>&1; then
        printf 'self-test FAIL: clean.txt unexpectedly triggered scanner\n' >&2
        failed=1
      fi
    else
      if run_scanner paths "$f" >/dev/null 2>&1; then
        printf 'self-test FAIL: %s was NOT caught by scanner\n' "$base" >&2
        failed=1
      fi
    fi
  done

  if [ "$failed" -ne 0 ]; then
    exit 1
  fi
  printf 'secret-scan: self-test PASSED (all 15 synthetic secret cases caught, clean file passed)\n'
}

case "${1:-}" in
  -h|--help)
    usage
    exit 0
    ;;
  --self-test)
    run_self_test
    exit 0
    ;;
  "")
    run_scanner repo
    ;;
  *)
    run_scanner paths "$@"
    ;;
esac
