#!/usr/bin/env bash
# Remove the Unsloth Remote systemd USER unit (Linux, no sudo/root).
#
# Stops and disables unsloth-remote.service (when systemd is available), removes
# the unit file and reloads the user manager. Idempotent: safe to run when the
# unit is not installed. It does not remove data/, secrets/, logs/ or config.yaml;
# use scripts/uninstall.sh for the full removal.
#
# Usage:
#   ./scripts/autostart-uninstall.sh [--unit-dir DIR] [--dry-run] [--help]
#
# Exit codes: 0 success, 1 failure, 2 usage error.

set -euo pipefail

UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
DRY_RUN=0

usage() {
    cat <<'EOF'
Remove the Unsloth Remote systemd USER unit (Linux, no sudo/root).

Options:
  --unit-dir DIR   systemd user unit directory
                   (default: ${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user).
  --dry-run        Print the plan; change nothing.
  -h, --help       Show this help.

Removes only ~/.config/systemd/user/unsloth-remote.service and stops/disables
the user unit. Data, secrets, logs and config.yaml are untouched.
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
        --unit-dir)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            UNIT_DIR="$2"
            shift 2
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

UNIT_FILE="$UNIT_DIR/unsloth-remote.service"
HAS_SYSTEMCTL=0
if command -v systemctl >/dev/null 2>&1; then
    HAS_SYSTEMCTL=1
fi

if [ ! -f "$UNIT_FILE" ]; then
    if [ "$HAS_SYSTEMCTL" -eq 1 ] && systemctl --user is-active --quiet unsloth-remote.service 2>/dev/null; then
        step "unit file absent but unsloth-remote.service is active"
    else
        step "Unsloth Remote systemd user unit is not installed ($UNIT_FILE)"
        exit 0
    fi
fi

if [ "$DRY_RUN" -eq 1 ]; then
    step "[dry-run] would run: systemctl --user disable --now unsloth-remote.service"
    step "[dry-run] would remove: $UNIT_FILE"
    step "[dry-run] would run: systemctl --user daemon-reload"
    step "[dry-run] no change made"
    exit 0
fi

if [ "$HAS_SYSTEMCTL" -eq 1 ]; then
    systemctl --user disable --now unsloth-remote.service >/dev/null 2>&1 || true
fi

if [ -f "$UNIT_FILE" ]; then
    rm -f -- "$UNIT_FILE"
    note "removed: $UNIT_FILE"
fi

if [ "$HAS_SYSTEMCTL" -eq 1 ]; then
    systemctl --user daemon-reload >/dev/null 2>&1 || true
    note "reloaded: systemd user manager"
fi

step "Done. Data, secrets, logs and config.yaml were not touched."
exit 0
