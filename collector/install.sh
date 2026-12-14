#!/usr/bin/env bash
# User-level installer for agent-usage-collect.
# No root/sudo. Writes only inside user home/XDG/Termux directories.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_PKG="${SCRIPT_DIR}/agent_usage_collect"
SRC_BIN="${SCRIPT_DIR}/bin/agent-usage-collect"

DEVICE_NAME=""
INTERVAL_MINUTES=30
INTERVAL_EXPLICIT=0
SCHEDULER="auto"
DRY_RUN=0
UNINSTALL=0

CRON_TAG="# agent-usage-collect"
TERMUX_JOB_ID=4230

usage() {
  cat <<'EOF'
Usage: install.sh [OPTIONS]

User-level installer for agent-usage-collect (no root required).

Options:
  --device NAME        Set device name in config.json
  --interval MINUTES   Collection interval in minutes (default: 30)
  --scheduler MODE     Scheduler: auto | systemd | cron | termux | none (default: auto)
  --dry-run            Show planned actions without changing anything
  --uninstall          Remove installed files and scheduled job (keeps tokens and secrets)
  -h, --help           Show this help message
EOF
}

die() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

info() {
  printf '%s\n' "$*"
}

dry() {
  printf '[dry-run] %s\n' "$*"
}

is_termux() {
  case "${PREFIX:-}" in
    *com.termux*) return 0 ;;
  esac
  command -v termux-info >/dev/null 2>&1
}

has_systemd_user() {
  command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1
}

shell_quote() {
  # Single-quote a string safely for POSIX sh.
  printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

# Parse CLI flags.
while [ $# -gt 0 ]; do
  case "$1" in
    --device)
      [ $# -ge 2 ] || { printf 'error: --device requires a value\n' >&2; exit 2; }
      DEVICE_NAME="$2"
      shift 2
      ;;
    --device=*)
      DEVICE_NAME="${1#--device=}"
      shift
      ;;
    --interval)
      [ $# -ge 2 ] || { printf 'error: --interval requires a value\n' >&2; exit 2; }
      INTERVAL_MINUTES="$2"
      INTERVAL_EXPLICIT=1
      shift 2
      ;;
    --interval=*)
      INTERVAL_MINUTES="${1#--interval=}"
      INTERVAL_EXPLICIT=1
      shift
      ;;
    --scheduler)
      [ $# -ge 2 ] || { printf 'error: --scheduler requires a value\n' >&2; exit 2; }
      SCHEDULER="$2"
      shift 2
      ;;
    --scheduler=*)
      SCHEDULER="${1#--scheduler=}"
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --uninstall)
      UNINSTALL=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      printf 'error: unknown option: %s\n' "$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "${INTERVAL_MINUTES}" in
  ''|*[!0-9]*|0)
    printf 'error: --interval must be a positive integer (got: %s)\n' "${INTERVAL_MINUTES}" >&2
    exit 2
    ;;
esac

case "${SCHEDULER}" in
  auto|systemd|cron|termux|none) ;;
  *)
    printf 'error: invalid --scheduler value: %s (expected: auto, systemd, cron, termux, none)\n' "${SCHEDULER}" >&2
    exit 2
    ;;
esac

# User-level target paths only.
CONFIG_DIR="${AGENT_USAGE_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/agent-usage}"
STATE_DIR="${AGENT_USAGE_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/agent-usage}"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/agent-usage"

if is_termux && [ -n "${PREFIX:-}" ]; then
  BIN_DIR="${PREFIX}/bin"
else
  BIN_DIR="${HOME}/.local/bin"
fi

LAUNCHER_PATH="${BIN_DIR}/agent-usage-collect"
SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SERVICE_FILE="${SYSTEMD_USER_DIR}/agent-usage-collect.service"
TIMER_FILE="${SYSTEMD_USER_DIR}/agent-usage-collect.timer"
TERMUX_BOOT_DIR="${HOME}/.termux/boot"
TERMUX_BOOT_SCRIPT="${TERMUX_BOOT_DIR}/start-agent-usage.sh"
TERMUX_JOB_SCRIPT="${DATA_DIR}/bin/run-once.sh"

cron_schedule_expr() {
  local mins="$1"
  if [ "$mins" -lt 60 ]; then
    printf '*/%s * * * *' "$mins"
  elif [ "$mins" -eq 60 ]; then
    printf '0 * * * *'
  else
    local hours=$((mins / 60))
    if [ "$hours" -lt 1 ]; then
      hours=1
    fi
    printf '0 */%s * * *' "$hours"
  fi
}

install_crontab_entry() {
  if ! command -v crontab >/dev/null 2>&1; then
    info "Note: crontab command not found. Install cron (or cronie on Termux) and re-run."
    return 1
  fi

  local expr
  expr="$(cron_schedule_expr "${INTERVAL_MINUTES}")"
  if [ "${INTERVAL_MINUTES}" -gt 60 ] && [ $((INTERVAL_MINUTES % 60)) -ne 0 ]; then
    info "Note: cron rounded ${INTERVAL_MINUTES} minutes to every $((INTERVAL_MINUTES / 60)) hour(s)."
  fi

  local quoted_launcher
  quoted_launcher="$(shell_quote "${LAUNCHER_PATH}")"
  local cron_line="${expr} ${quoted_launcher} --once >/dev/null 2>&1 ${CRON_TAG}"

  if [ "${DRY_RUN}" -eq 1 ]; then
    dry "Update user crontab with: ${cron_line}"
    return 0
  fi

  local existing filtered
  existing="$(crontab -l 2>/dev/null || true)"
  filtered="$(printf '%s\n' "${existing}" | grep -v "${CRON_TAG}" || true)"

  if [ -n "$(printf '%s' "${filtered}" | tr -d '[:space:]')" ]; then
    printf '%s\n%s\n' "${filtered}" "${cron_line}" | crontab -
  else
    printf '%s\n' "${cron_line}" | crontab -
  fi
  info "Installed crontab job (every ${INTERVAL_MINUTES}m)."
}

remove_crontab_entry() {
  if ! command -v crontab >/dev/null 2>&1; then
    return 0
  fi
  local existing
  existing="$(crontab -l 2>/dev/null || true)"
  if ! printf '%s\n' "${existing}" | grep -q "${CRON_TAG}"; then
    return 0
  fi
  if [ "${DRY_RUN}" -eq 1 ]; then
    dry "Remove '${CRON_TAG}' line from user crontab"
    return 0
  fi
  local filtered
  filtered="$(printf '%s\n' "${existing}" | grep -v "${CRON_TAG}" || true)"
  if [ -n "$(printf '%s' "${filtered}" | tr -d '[:space:]')" ]; then
    printf '%s\n' "${filtered}" | crontab -
  else
    crontab -r 2>/dev/null || printf '' | crontab -
  fi
  info "Removed crontab entry."
}

install_systemd_timer() {
  local exec_cmd="${LAUNCHER_PATH} --once"
  case "${LAUNCHER_PATH}" in
    *[[:space:]]*)
      exec_cmd="\"${LAUNCHER_PATH}\" --once"
      ;;
  esac

  if [ "${DRY_RUN}" -eq 1 ]; then
    dry "Create directory ${SYSTEMD_USER_DIR}"
    dry "Write ${SERVICE_FILE} (Type=oneshot, ExecStart=${exec_cmd})"
    dry "Write ${TIMER_FILE} (OnBootSec=2m, OnUnitActiveSec=${INTERVAL_MINUTES}m, Persistent=true)"
    dry "Run: systemctl --user daemon-reload && systemctl --user enable --now agent-usage-collect.timer"
    return 0
  fi

  mkdir -p "${SYSTEMD_USER_DIR}"

  cat > "${SERVICE_FILE}" <<EOF
[Unit]
Description=Collect AI agent usage and send to webhook
After=network-online.target

[Service]
Type=oneshot
ExecStart=${exec_cmd}
EOF

  cat > "${TIMER_FILE}" <<EOF
[Unit]
Description=Run agent-usage-collect every ${INTERVAL_MINUTES} minutes

[Timer]
OnBootSec=2m
OnUnitActiveSec=${INTERVAL_MINUTES}m
Persistent=true

[Install]
WantedBy=timers.target
EOF

  if has_systemd_user; then
    systemctl --user daemon-reload
    systemctl --user enable --now agent-usage-collect.timer
    info "Installed and enabled systemd user timer (every ${INTERVAL_MINUTES}m)."
  else
    info "Wrote systemd user units to ${SYSTEMD_USER_DIR}."
    info "User systemd bus is not active right now. Enable later with:"
    info "  systemctl --user daemon-reload && systemctl --user enable --now agent-usage-collect.timer"
  fi
}

remove_systemd_timer() {
  if [ ! -e "${SERVICE_FILE}" ] && [ ! -e "${TIMER_FILE}" ]; then
    return 0
  fi
  if [ "${DRY_RUN}" -eq 1 ]; then
    dry "Disable and remove systemd user units (${SERVICE_FILE}, ${TIMER_FILE})"
    return 0
  fi
  if has_systemd_user; then
    systemctl --user disable --now agent-usage-collect.timer >/dev/null 2>&1 || true
  fi
  rm -f "${SERVICE_FILE}" "${TIMER_FILE}"
  if has_systemd_user; then
    systemctl --user daemon-reload >/dev/null 2>&1 || true
  fi
  info "Removed systemd user timer and service."
}

install_termux_scheduler() {
  local sh_shebang="#!/usr/bin/env sh"
  if [ -n "${PREFIX:-}" ] && [ -x "${PREFIX}/bin/sh" ]; then
    sh_shebang="#!${PREFIX}/bin/sh"
  fi

  if command -v termux-job-scheduler >/dev/null 2>&1; then
    local effective_mins="${INTERVAL_MINUTES}"
    if [ "${effective_mins}" -lt 15 ]; then
      info "Note: Android JobScheduler minimum period is 15 minutes; using 15m."
      effective_mins=15
    fi
    local period_ms=$((effective_mins * 60 * 1000))
    if [ "${DRY_RUN}" -eq 1 ]; then
      dry "Write runner script ${TERMUX_JOB_SCRIPT}"
      dry "Schedule with: termux-job-scheduler --script ${TERMUX_JOB_SCRIPT} --job-id ${TERMUX_JOB_ID} --period-ms ${period_ms} --network any --persisted true"
      return 0
    fi
    mkdir -p "${DATA_DIR}/bin"
    cat > "${TERMUX_JOB_SCRIPT}" <<EOF
${sh_shebang}
$(shell_quote "${LAUNCHER_PATH}") --once >/dev/null 2>&1
EOF
    chmod 700 "${TERMUX_JOB_SCRIPT}"
    termux-job-scheduler \
      --script "${TERMUX_JOB_SCRIPT}" \
      --job-id "${TERMUX_JOB_ID}" \
      --period-ms "${period_ms}" \
      --network any \
      --persisted true
    info "Scheduled Termux job (id ${TERMUX_JOB_ID}, every ${effective_mins}m)."
    return 0
  fi

  # Fallback on Termux: Termux:Boot script + cronie crontab.
  if [ "${DRY_RUN}" -eq 1 ]; then
    dry "Create ${TERMUX_BOOT_DIR} and write ${TERMUX_BOOT_SCRIPT} (chmod +x)"
  else
    mkdir -p "${TERMUX_BOOT_DIR}"
    cat > "${TERMUX_BOOT_SCRIPT}" <<EOF
${sh_shebang}
# Start cron daemon on device boot for agent-usage-collect.
if command -v crond >/dev/null 2>&1; then
  pgrep -x crond >/dev/null 2>&1 || crond
fi
EOF
    chmod 755 "${TERMUX_BOOT_SCRIPT}"
    info "Wrote Termux:Boot script: ${TERMUX_BOOT_SCRIPT}"
  fi

  if ! install_crontab_entry; then
    info "Install cronie in Termux: pkg install cronie termux-services"
    info "Then re-run: ./collector/install.sh --scheduler termux"
  fi
}

remove_termux_scheduler() {
  if command -v termux-job-scheduler >/dev/null 2>&1; then
    if [ "${DRY_RUN}" -eq 1 ]; then
      dry "Cancel Termux job id ${TERMUX_JOB_ID}"
    else
      termux-job-scheduler --cancel --job-id "${TERMUX_JOB_ID}" >/dev/null 2>&1 || true
    fi
  fi
  if [ -e "${TERMUX_BOOT_SCRIPT}" ]; then
    if [ "${DRY_RUN}" -eq 1 ]; then
      dry "Remove ${TERMUX_BOOT_SCRIPT}"
    else
      rm -f "${TERMUX_BOOT_SCRIPT}"
      info "Removed Termux:Boot script."
    fi
  fi
}

do_uninstall() {
  info "Uninstalling agent-usage-collect..."
  remove_systemd_timer
  remove_crontab_entry
  remove_termux_scheduler

  if [ -e "${LAUNCHER_PATH}" ] || [ -L "${LAUNCHER_PATH}" ]; then
    if [ "${DRY_RUN}" -eq 1 ]; then
      dry "Remove launcher ${LAUNCHER_PATH}"
    else
      rm -f "${LAUNCHER_PATH}"
      info "Removed launcher: ${LAUNCHER_PATH}"
    fi
  fi

  if [ -d "${DATA_DIR}" ]; then
    if [ "${DRY_RUN}" -eq 1 ]; then
      dry "Remove runtime directory ${DATA_DIR}"
    else
      rm -rf "${DATA_DIR}"
      info "Removed runtime directory: ${DATA_DIR}"
    fi
  fi

  info ""
  info "Uninstall complete."
  info "Your user config, tokens, and secrets were kept safe:"
  info "  Config:         ${CONFIG_DIR}/config.json"
  info "  Tokens:         ${CONFIG_DIR}/tokens.json"
  info "  Webhook secret: ${CONFIG_DIR}/webhook_secret"
  info "  State dir:      ${STATE_DIR}"
  info "Delete those files manually if you no longer need them."
}

if [ "${UNINSTALL}" -eq 1 ]; then
  do_uninstall
  exit 0
fi

# Verify source layout and Python 3.
[ -d "${SRC_PKG}" ] || die "Package directory not found: ${SRC_PKG}"
[ -f "${SRC_BIN}" ] || die "CLI script not found: ${SRC_BIN}"

if ! command -v python3 >/dev/null 2>&1; then
  if is_termux; then
    die "python3 is required. Install it with: pkg install python"
  else
    die "python3 is required. Please install Python 3 and try again."
  fi
fi

# 1. Create private config and state directories (chmod 700).
if [ "${DRY_RUN}" -eq 1 ]; then
  dry "Create ${CONFIG_DIR} (chmod 700)"
  dry "Create ${STATE_DIR} (chmod 700)"
else
  mkdir -p "${CONFIG_DIR}" "${STATE_DIR}"
  chmod 700 "${CONFIG_DIR}" "${STATE_DIR}"
fi

# 2. Copy lightweight runtime (excluding __pycache__ and .pyc/.pyo).
if [ "${DRY_RUN}" -eq 1 ]; then
  dry "Copy ${SRC_PKG} (excluding __pycache__) to ${DATA_DIR}/agent_usage_collect"
  dry "Copy ${SRC_BIN} to ${DATA_DIR}/bin/agent-usage-collect (chmod 755)"
else
  mkdir -p "${DATA_DIR}/bin"
  rm -rf "${DATA_DIR}/agent_usage_collect"
  cp -R "${SRC_PKG}" "${DATA_DIR}/agent_usage_collect"
  find "${DATA_DIR}/agent_usage_collect" -type d -name '__pycache__' -exec rm -rf {} +
  find "${DATA_DIR}/agent_usage_collect" -type f \( -name '*.pyc' -o -name '*.pyo' \) -exec rm -f {} +
  cp "${SRC_BIN}" "${DATA_DIR}/bin/agent-usage-collect"
  chmod 755 "${DATA_DIR}/bin/agent-usage-collect"
  if command -v termux-fix-shebang >/dev/null 2>&1; then
    termux-fix-shebang "${DATA_DIR}/bin/agent-usage-collect" >/dev/null 2>&1 || true
  fi
fi

# 3. Install user launcher script.
WRAPPER_SHEBANG="#!/usr/bin/env sh"
if is_termux && [ -n "${PREFIX:-}" ] && [ -x "${PREFIX}/bin/sh" ]; then
  WRAPPER_SHEBANG="#!${PREFIX}/bin/sh"
fi

if [ "${DRY_RUN}" -eq 1 ]; then
  dry "Create ${BIN_DIR} and write launcher ${LAUNCHER_PATH} (chmod 755)"
else
  mkdir -p "${BIN_DIR}"
  rm -f "${LAUNCHER_PATH}"
  cat > "${LAUNCHER_PATH}" <<EOF
${WRAPPER_SHEBANG}
exec python3 $(shell_quote "${DATA_DIR}/bin/agent-usage-collect") "\$@"
EOF
  chmod 755 "${LAUNCHER_PATH}"
  info "Installed agent-usage-collect to ${LAUNCHER_PATH}"
fi

# 4. Safely create or update config.json when --device or --interval is given.
CONFIG_FILE="${CONFIG_DIR}/config.json"
if [ -n "${DEVICE_NAME}" ] || [ "${INTERVAL_EXPLICIT}" -eq 1 ]; then
  if [ "${DRY_RUN}" -eq 1 ]; then
    dry "Update ${CONFIG_FILE} (device='${DEVICE_NAME:-<keep>}', interval_minutes=${INTERVAL_MINUTES}) without touching secrets"
  else
    python3 - "${CONFIG_FILE}" "${DEVICE_NAME}" "${INTERVAL_MINUTES}" <<'PY'
import json
import os
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
device = sys.argv[2].strip()
interval = int(sys.argv[3])

data = {}
if cfg_path.is_file():
    raw = cfg_path.read_text(encoding="utf-8").strip()
    if raw:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise SystemExit(f"error: {cfg_path} does not contain a JSON object")
        data = parsed

if device:
    data["device"] = device
data["interval_minutes"] = interval

tmp_path = cfg_path.parent / f".{cfg_path.name}.{os.getpid()}.tmp"
fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, cfg_path)
except BaseException:
    try:
        tmp_path.unlink()
    except OSError:
        pass
    raise
PY
    info "Updated config: ${CONFIG_FILE}"
  fi
fi

# 5. Configure scheduler.
RESOLVED_SCHEDULER="${SCHEDULER}"
if [ "${SCHEDULER}" = "auto" ]; then
  if is_termux; then
    RESOLVED_SCHEDULER="termux"
  elif has_systemd_user; then
    RESOLVED_SCHEDULER="systemd"
  elif command -v crontab >/dev/null 2>&1; then
    RESOLVED_SCHEDULER="cron"
  else
    RESOLVED_SCHEDULER="manual"
  fi
fi

case "${RESOLVED_SCHEDULER}" in
  termux)
    install_termux_scheduler
    ;;
  systemd)
    install_systemd_timer
    ;;
  cron)
    install_crontab_entry || true
    ;;
  none)
    info "Skipped scheduler setup (--scheduler none)."
    ;;
  manual)
    info "No supported scheduler detected automatically."
    info "Run this command on a schedule (every ${INTERVAL_MINUTES} minutes):"
    info "  ${LAUNCHER_PATH} --once"
    ;;
esac

# 6. Short numbered next steps (no secrets printed or requested).
info ""
info "Next steps:"
STEP=1

case ":${PATH}:" in
  *":${BIN_DIR}:"*) ;;
  *)
    info "${STEP}. Add ${BIN_DIR} to your PATH (add this line to ~/.bashrc or ~/.zshrc):"
    info "   export PATH=\"${BIN_DIR}:\$PATH\""
    STEP=$((STEP + 1))
    ;;
esac

info "${STEP}. Save your webhook secret yourself (never paste it into chat):"
info "   install -m 600 /dev/null \"${CONFIG_DIR}/webhook_secret\""
info "   Then paste the secret into ${CONFIG_DIR}/webhook_secret using your editor (for example: nano \"${CONFIG_DIR}/webhook_secret\")."
info "   Or set the environment variable AGENT_USAGE_WEBHOOK_SECRET."
STEP=$((STEP + 1))

info "${STEP}. Sign in to your accounts (approve each sign-in yourself):"
info "   agent-usage-collect login codex"
info "   agent-usage-collect login claude"
info "   agent-usage-collect login agy"
STEP=$((STEP + 1))

info "${STEP}. Test locally without sending:"
info "   agent-usage-collect --once --no-send"
STEP=$((STEP + 1))

info "${STEP}. Check collector status:"
info "   agent-usage-collect status"
