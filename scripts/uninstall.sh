#!/usr/bin/env bash
# Uninstall Unsloth Remote from this checkout (Linux/macOS, no sudo/root).
#
# Stops the documented service/process first, then removes the virtual
# environment and the systemd user unit (when present). It KEEPS config.yaml,
# secrets/, data/ and logs/ unless --purge is passed; purge requires an explicit
# typed confirmation (or --yes for automation).
#
# Usage:
#   ./scripts/uninstall.sh [--venv DIR] [--purge] [--yes] [--dry-run] [--help]
#
# Exit codes: 0 success, 1 failure/aborted, 2 usage error.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT_FILE="$UNIT_DIR/unsloth-remote.service"

VENV_DIR=".venv"
PURGE=0
ASSUME_YES=0
DRY_RUN=0

usage() {
    cat <<'EOF'
Uninstall Unsloth Remote from this checkout (Linux/macOS, no sudo/root).

Options:
  --venv DIR    Virtual environment directory (default: .venv).
  --purge       Also remove data/, logs/, secrets/ and config.yaml.
                Requires typing PURGE (or --yes for non-interactive use).
  --yes         Confirm --purge without an interactive prompt (automation).
  --dry-run     Print the plan; change nothing.
  -h, --help    Show this help.

Default removal: the virtual environment and the systemd user unit
(~/.config/systemd/user/unsloth-remote.service) after stopping the service
and any matching Unsloth Remote process.
Default keep: config.yaml, secrets/, data/, logs/, and the repository checkout.
EOF
}

step() {
    printf '[uninstall] %s\n' "$*"
}

note() {
    printf '            %s\n' "$*"
}

fail() {
    printf '\n[uninstall] FAILED: %s\n' "$*" >&2
    printf '[uninstall] Nothing was removed.\n' >&2
    exit 1
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --venv)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            VENV_DIR="$2"
            shift 2
            ;;
        --purge)
            PURGE=1
            shift
            ;;
        --yes)
            ASSUME_YES=1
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
            printf '[uninstall] unknown argument: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

case "$VENV_DIR" in
    /*) VENV_PATH="$VENV_DIR" ;;
    *) VENV_PATH="$ROOT_DIR/$VENV_DIR" ;;
esac

find_app_pids() {
    # Match only this installation's process: the module entry point, or the
    # console script inside the configured virtual environment. Never match the
    # repository directory name itself (which can be "unsloth-remote").
    ps -eo pid=,command= 2>/dev/null | while read -r pid args; do
        [ -n "$pid" ] || continue
        case "$args" in
            *"-m unsloth_remote.main"*) printf '%s\n' "$pid" ;;
            *"$VENV_PATH/bin/unsloth-remote"*) printf '%s\n' "$pid" ;;
        esac
    done
}

# ---------------------------------------------------------------------------
# 1. Plan (printed before any action)
# ---------------------------------------------------------------------------
step "Plan for $ROOT_DIR"

UNIT_PRESENT=0
if [ -f "$UNIT_FILE" ]; then
    UNIT_PRESENT=1
    note "stop, disable and remove systemd user unit: $UNIT_FILE"
elif command -v systemctl >/dev/null 2>&1 && systemctl --user is-active --quiet unsloth-remote.service 2>/dev/null; then
    UNIT_PRESENT=1
    note "stop and disable systemd user unit: unsloth-remote.service"
fi

PIDS="$(find_app_pids || true)"
if [ -n "$PIDS" ]; then
    note "stop running Unsloth Remote process id(s): $(printf '%s' "$PIDS" | tr '\n' ' ')"
else
    note "no running Unsloth Remote process found"
fi

VENV_PRESENT=0
if [ -d "$VENV_PATH" ]; then
    if [ ! -f "$VENV_PATH/pyvenv.cfg" ]; then
        fail "'$VENV_PATH' exists but is not a virtual environment (no pyvenv.cfg); refusing to remove it."
    fi
    if [ "$VENV_PATH" = "$ROOT_DIR" ] || [ "$VENV_PATH" = "/" ] || [ -z "$VENV_PATH" ]; then
        fail "refusing to remove unsafe virtual environment path: $VENV_PATH"
    fi
    VENV_PRESENT=1
    note "remove virtual environment: $VENV_PATH"
else
    note "virtual environment: $VENV_PATH (absent, nothing to remove)"
fi

if [ "$PURGE" -eq 1 ]; then
    for item in data logs secrets; do
        if [ -e "$ROOT_DIR/$item" ]; then
            note "PURGE: remove directory $ROOT_DIR/$item"
        fi
    done
    if [ -e "$ROOT_DIR/config.yaml" ]; then
        note "PURGE: remove file $ROOT_DIR/config.yaml"
    fi
else
    note "keep: config.yaml, secrets/, data/, logs/"
fi
note "keep: repository checkout $ROOT_DIR (remove it yourself if desired)"

if [ "$DRY_RUN" -eq 1 ]; then
    step "[dry-run] no change made"
    exit 0
fi

# ---------------------------------------------------------------------------
# 2. Purge confirmation (before any action)
# ---------------------------------------------------------------------------
if [ "$PURGE" -eq 1 ] && [ "$ASSUME_YES" -eq 0 ]; then
    printf '\n'
    printf '[uninstall] PURGE permanently deletes data/, logs/, secrets/ and config.yaml.\n'
    printf '[uninstall] Type PURGE to confirm: '
    answer=""
    read -r answer || answer=""
    if [ "$answer" != "PURGE" ]; then
        fail "purge was not confirmed; nothing was changed."
    fi
fi

# ---------------------------------------------------------------------------
# 3. Stop documented service and process
# ---------------------------------------------------------------------------
if [ "$UNIT_PRESENT" -eq 1 ]; then
    if command -v systemctl >/dev/null 2>&1; then
        step "Stopping and disabling systemd user unit unsloth-remote.service"
        systemctl --user disable --now unsloth-remote.service >/dev/null 2>&1 || true
    fi
    if [ -f "$UNIT_FILE" ]; then
        rm -f -- "$UNIT_FILE"
        note "removed unit file: $UNIT_FILE"
        if command -v systemctl >/dev/null 2>&1; then
            systemctl --user daemon-reload >/dev/null 2>&1 || true
        fi
    fi
fi

PIDS="$(find_app_pids || true)"
if [ -n "$PIDS" ]; then
    step "Stopping Unsloth Remote process id(s): $(printf '%s' "$PIDS" | tr '\n' ' ')"
    for pid in $PIDS; do
        kill -TERM "$pid" 2>/dev/null || true
    done
    waited=0
    while [ -n "$(find_app_pids || true)" ] && [ "$waited" -lt 10 ]; do
        sleep 1
        waited=$((waited + 1))
    done
    PIDS="$(find_app_pids || true)"
    if [ -n "$PIDS" ]; then
        step "Process still running after 10s; sending SIGKILL to: $(printf '%s' "$PIDS" | tr '\n' ' ')"
        for pid in $PIDS; do
            kill -KILL "$pid" 2>/dev/null || true
        done
    fi
fi

# ---------------------------------------------------------------------------
# 4. Remove virtual environment (package) and optional purge targets
# ---------------------------------------------------------------------------
if [ "$VENV_PRESENT" -eq 1 ]; then
    step "Removing virtual environment: $VENV_PATH"
    rm -rf -- "$VENV_PATH"
    note "removed: $VENV_PATH"
fi

if [ "$PURGE" -eq 1 ]; then
    for item in data logs secrets; do
        if [ -e "$ROOT_DIR/$item" ]; then
            step "Purging: $ROOT_DIR/$item"
            rm -rf -- "$ROOT_DIR/$item"
        fi
    done
    if [ -e "$ROOT_DIR/config.yaml" ]; then
        step "Purging: $ROOT_DIR/config.yaml"
        rm -f -- "$ROOT_DIR/config.yaml"
    fi
else
    step "Kept: config.yaml, secrets/, data/, logs/"
fi

printf '\n'
step "Keep: repository checkout $ROOT_DIR"
step "Done."
exit 0
