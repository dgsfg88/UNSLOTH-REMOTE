#!/usr/bin/env bash
# Install the Unsloth Remote systemd USER unit (Linux, no sudo/root).
#
# Renders scripts/autostart/unsloth-remote.service.in into
# ${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/unsloth-remote.service, reloads
# the user manager, enables the unit and restarts it (unless --no-start).
#
# Usage:
#   ./scripts/autostart-install.sh [--repo DIR] [--venv DIR] [--unit-dir DIR]
#                                  [--no-start] [--dry-run] [--help]
#
# Exit codes: 0 success, 1 failure, 2 usage error.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_REPO="$(cd -- "$SCRIPT_DIR/.." && pwd)"
TEMPLATE="$SCRIPT_DIR/autostart/unsloth-remote.service.in"

REPO_DIR="$DEFAULT_REPO"
VENV_DIR=".venv"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
NO_START=0
DRY_RUN=0

usage() {
    cat <<'EOF'
Install the Unsloth Remote systemd USER unit (Linux, no sudo/root).

Options:
  --repo DIR       Repository root (default: parent of scripts/).
  --venv DIR       Virtual environment directory (default: .venv, relative to
                   the repository root).
  --unit-dir DIR   systemd user unit directory
                   (default: ${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user).
  --no-start       Enable the unit but do not start/restart it now.
  --dry-run        Print the plan; change nothing.
  -h, --help       Show this help.

The unit runs: <venv>/bin/python -m unsloth_remote.main
with WorkingDirectory=<repo>, Restart=on-failure and logs in <repo>/logs/.
It is a user unit: no root, no system-wide files, no public port.
Uninstall with ./scripts/autostart-uninstall.sh.
EOF
}

step() {
    printf '[autostart] %s\n' "$*"
}

note() {
    printf '            %s\n' "$*"
}

fail() {
    printf '\n[autostart] FAILED: %s\n' "$*" >&2
    exit 1
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --repo)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            REPO_DIR="$2"
            shift 2
            ;;
        --venv)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            VENV_DIR="$2"
            shift 2
            ;;
        --unit-dir)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            UNIT_DIR="$2"
            shift 2
            ;;
        --no-start)
            NO_START=1
            shift
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            printf '[autostart] unknown argument: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

[ -d "$REPO_DIR" ] || fail "repository directory not found: $REPO_DIR"
REPO_ABS="$(cd -- "$REPO_DIR" && pwd)"
[ -f "$TEMPLATE" ] || fail "unit template not found: $TEMPLATE"

case "$VENV_DIR" in
    /*) VENV_PATH="$VENV_DIR" ;;
    *) VENV_PATH="$REPO_ABS/$VENV_DIR" ;;
esac
VENV_PYTHON="$VENV_PATH/bin/python"
if [ ! -x "$VENV_PYTHON" ]; then
    fail "virtual environment python not found: $VENV_PYTHON. Run scripts/install.sh in $REPO_ABS first."
fi

UNIT_FILE="$UNIT_DIR/unsloth-remote.service"

content="$(cat "$TEMPLATE")"
content="${content//__REPO_ROOT__/$REPO_ABS}"
content="${content//__VENV_PYTHON__/$VENV_PYTHON}"

step "Rendering systemd user unit for $REPO_ABS"
note "template:   $TEMPLATE"
note "target:     $UNIT_FILE"
note "exec:       $VENV_PYTHON -m unsloth_remote.main"
note "workingdir: $REPO_ABS"

if [ "$DRY_RUN" -eq 1 ]; then
    step "[dry-run] would write $UNIT_FILE"
    step "[dry-run] would create logs directory: $REPO_ABS/logs"
    step "[dry-run] would run: systemctl --user daemon-reload"
    step "[dry-run] would run: systemctl --user enable unsloth-remote.service"
    if [ "$NO_START" -eq 0 ]; then
        step "[dry-run] would run: systemctl --user restart unsloth-remote.service"
    fi
    step "[dry-run] no change made"
    exit 0
fi

if ! command -v systemctl >/dev/null 2>&1; then
    fail "systemctl not found; a systemd user manager is required. Nothing was changed."
fi

mkdir -p -- "$UNIT_DIR" "$REPO_ABS/logs"
TEMP_FILE="$UNIT_FILE.tmp.$$"
printf '%s\n' "$content" > "$TEMP_FILE"
chmod 644 "$TEMP_FILE"
mv -f -- "$TEMP_FILE" "$UNIT_FILE"
note "wrote: $UNIT_FILE"

set +e
systemctl --user daemon-reload
code=$?
set -e
[ "$code" -eq 0 ] || fail "systemctl --user daemon-reload failed (is a systemd user manager available for this session?)"

set +e
systemctl --user enable unsloth-remote.service
code=$?
set -e
[ "$code" -eq 0 ] || fail "systemctl --user enable unsloth-remote.service failed"

if [ "$NO_START" -eq 0 ]; then
    set +e
    systemctl --user restart unsloth-remote.service
    code=$?
    set -e
    if [ "$code" -ne 0 ]; then
        printf '\n[autostart] Unit installed and enabled, but starting it failed.\n' >&2
        printf '[autostart] Check: journalctl --user -u unsloth-remote.service -n 50\n' >&2
        printf '[autostart]        ./scripts/healthcheck.sh\n' >&2
        exit 1
    fi
    note "started: unsloth-remote.service"
fi

printf '\n'
step "Useful commands (no sudo):"
note "status:  systemctl --user status unsloth-remote.service"
note "logs:    journalctl --user -u unsloth-remote.service -f"
note "app log: $REPO_ABS/logs/app.jsonl"
note "health:  ./scripts/healthcheck.sh"
note "optional boot-without-login (owner choice): loginctl enable-linger \"$USER\""
printf '\n'
step "Done."
exit 0
