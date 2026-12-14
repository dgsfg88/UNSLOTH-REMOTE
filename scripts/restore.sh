#!/usr/bin/env bash
# Restore Unsloth Remote state from a backup (Linux/macOS).
#
# Refuses to run while Unsloth Remote is active (systemd user unit or matching
# process). Requires explicit confirmation (typing RESTORE) unless --yes is
# passed. Verifies manifest checksums and the SQLite integrity check before
# touching any file. Saves the current database and config.yaml as pre-restore
# copies. Never prints secret values (secrets/ is not part of a backup).
#
# Usage:
#   ./scripts/restore.sh BACKUP_DIR [--db PATH] [--media DIR] [--config PATH]
#                                  [--venv DIR] [--yes] [--dry-run] [--help]
#
# Exit codes: 0 success, 1 failure/aborted, 2 usage error.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
HELPER="$SCRIPT_DIR/ops_helper.py"

BACKUP_DIR=""
DB_PATH="data/unsloth_remote.db"
MEDIA_DIR="data/media"
CONFIG_PATH="config.yaml"
VENV_DIR=".venv"
ASSUME_YES=0
DRY_RUN=0

usage() {
    cat <<'EOF'
Restore Unsloth Remote state from a backup (Linux/macOS).

Usage:
  ./scripts/restore.sh BACKUP_DIR [options]

Options:
  --db PATH       SQLite database file (default: data/unsloth_remote.db).
  --media DIR     Media directory (default: data/media).
  --config PATH   Configuration file (default: config.yaml).
  --venv DIR      Virtual environment directory (default: .venv).
  --yes           Confirm restore without the interactive RESTORE prompt.
  --dry-run       Verify the backup and print the plan; change nothing.
  -h, --help      Show this help.

Safety:
  - refuses while Unsloth Remote is active (systemd user unit or process),
  - verifies manifest sha256 values and SQLite integrity before writing,
  - saves the current database under data/backups/pre-restore-*.db and the
    current config.yaml as <name>.pre-restore-*.yaml,
  - media files from the backup overwrite matching paths; extra current files
    are not deleted,
  - secrets/ is not restored (it is never included in a backup).
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --db)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            DB_PATH="$2"
            shift 2
            ;;
        --media)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            MEDIA_DIR="$2"
            shift 2
            ;;
        --config)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            CONFIG_PATH="$2"
            shift 2
            ;;
        --venv)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            VENV_DIR="$2"
            shift 2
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
        --)
            shift
            while [ "$#" -gt 0 ]; do
                [ -z "$BACKUP_DIR" ] || { usage >&2; exit 2; }
                BACKUP_DIR="$1"
                shift
            done
            ;;
        -)
            printf '[restore] unknown argument: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
        -*)
            printf '[restore] unknown argument: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
        *)
            [ -z "$BACKUP_DIR" ] || { printf '[restore] unexpected argument: %s\n' "$1" >&2; exit 2; }
            BACKUP_DIR="$1"
            shift
            ;;
    esac
done

if [ -z "$BACKUP_DIR" ]; then
    printf '[restore] missing BACKUP_DIR\n' >&2
    usage >&2
    exit 2
fi
if [ ! -f "$HELPER" ]; then
    printf '[restore] FAILED: helper script missing: %s\n' "$HELPER" >&2
    exit 1
fi

case "$BACKUP_DIR" in
    /*) BACKUP_ABS="$BACKUP_DIR" ;;
    [A-Za-z]:[\\/]*) BACKUP_ABS="$BACKUP_DIR" ;;
    *) BACKUP_ABS="$ROOT_DIR/$BACKUP_DIR" ;;
esac

case "$VENV_DIR" in
    /*) VENV_PATH="$VENV_DIR" ;;
    *) VENV_PATH="$ROOT_DIR/$VENV_DIR" ;;
esac

python_ok() {
    "$1" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1
}

find_python() {
    if [ -x "$VENV_PATH/bin/python" ] && python_ok "$VENV_PATH/bin/python"; then
        printf '%s\n' "$VENV_PATH/bin/python"
        return 0
    fi
    if [ -x "$VENV_PATH/Scripts/python.exe" ] && python_ok "$VENV_PATH/Scripts/python.exe"; then
        printf '%s\n' "$VENV_PATH/Scripts/python.exe"
        return 0
    fi
    local candidate
    for candidate in python3 python; do
        if command -v "$candidate" >/dev/null 2>&1 && python_ok "$candidate"; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

PYTHON_BIN="$(find_python || true)"
if [ -z "$PYTHON_BIN" ]; then
    printf '[restore] FAILED: no Python 3.11+ interpreter found\n' >&2
    exit 1
fi

find_app_pids() {
    ps -eo pid=,command= 2>/dev/null | while read -r pid args; do
        [ -n "$pid" ] || continue
        case "$args" in
            *"-m unsloth_remote.main"*) printf '%s\n' "$pid" ;;
            *"$VENV_PATH/bin/unsloth-remote"*) printf '%s\n' "$pid" ;;
        esac
    done
}

# Refuse while the application is active.
if command -v systemctl >/dev/null 2>&1; then
    if systemctl --user is-active --quiet unsloth-remote.service 2>/dev/null; then
        printf '[restore] FAILED: the systemd user unit unsloth-remote.service is active.\n' >&2
        printf '[restore] Stop it first: systemctl --user stop unsloth-remote.service. Nothing was changed.\n' >&2
        exit 1
    fi
fi
PIDS="$(find_app_pids || true)"
if [ -n "$PIDS" ]; then
    printf '[restore] FAILED: Unsloth Remote appears to be running (pid(s): %s).\n' "$(printf '%s' "$PIDS" | tr '\n' ' ')" >&2
    printf '[restore] Stop it first (service or Ctrl+C). Nothing was changed.\n' >&2
    exit 1
fi

helper_args=(restore "$BACKUP_ABS" --root "$ROOT_DIR" --db "$DB_PATH" --media "$MEDIA_DIR" --config "$CONFIG_PATH")

if [ "$DRY_RUN" -eq 1 ]; then
    printf '[restore] dry-run: verifying backup and printing the plan (no changes)\n'
    set +e
    "$PYTHON_BIN" "$HELPER" "${helper_args[@]}" --dry-run
    code=$?
    set -e
    exit "$code"
fi

if [ "$ASSUME_YES" -eq 0 ]; then
    printf '\n'
    printf '[restore] This will restore the database, media files and config.yaml from:\n'
    printf '          %s\n' "$BACKUP_ABS"
    printf '[restore] The current database and config.yaml are saved as pre-restore copies first.\n'
    printf '[restore] Type RESTORE to continue: '
    answer=""
    read -r answer || answer=""
    if [ "$answer" != "RESTORE" ]; then
        printf '\n[restore] restore was not confirmed; nothing was changed.\n' >&2
        exit 1
    fi
fi

set +e
"$PYTHON_BIN" "$HELPER" "${helper_args[@]}" --yes
code=$?
set -e
exit "$code"
