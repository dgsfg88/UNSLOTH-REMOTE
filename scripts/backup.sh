#!/usr/bin/env bash
# Backup Unsloth Remote state (Linux/macOS).
#
# Creates a timestamped directory under data/backups/ops/ (git-ignored) with:
#   - a consistent SQLite snapshot via sqlite3.Connection.backup (never a raw
#     copy of a WAL database),
#   - the media directory (data/media by default),
#   - config.yaml (when present),
#   - manifest.json with sha256, size and timestamps, plus the DB integrity check.
# secrets/ is NEVER included in a backup.
#
# Usage:
#   ./scripts/backup.sh [--output DIR] [--db PATH] [--media DIR] [--config PATH]
#                       [--venv DIR] [--dry-run] [--help]
#
# Exit codes: 0 success, 1 failure, 2 usage error.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
HELPER="$SCRIPT_DIR/ops_helper.py"

OUTPUT_DIR="data/backups/ops"
DB_PATH="data/unsloth_remote.db"
MEDIA_DIR="data/media"
CONFIG_PATH="config.yaml"
VENV_DIR=".venv"
DRY_RUN=0

usage() {
    cat <<'EOF'
Backup Unsloth Remote state (Linux/macOS).

Options:
  --output DIR    Backup parent directory (default: data/backups/ops).
  --db PATH       SQLite database file (default: data/unsloth_remote.db).
  --media DIR     Media directory (default: data/media).
  --config PATH   Configuration file (default: config.yaml).
  --venv DIR      Virtual environment directory (default: .venv).
  --dry-run       Print the plan; change nothing.
  -h, --help      Show this help.

Relative paths are resolved against the repository root. If you changed
database.path, media.root or app.data_dir in config.yaml, pass the matching
paths explicitly. Secrets are never included; back up secrets/ separately.
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --output)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            OUTPUT_DIR="$2"
            shift 2
            ;;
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
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            printf '[backup] unknown argument: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

[ -f "$HELPER" ] || { printf '[backup] helper script missing: %s\n' "$HELPER" >&2; exit 1; }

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
    printf '[backup] FAILED: no Python 3.11+ interpreter found\n' >&2
    exit 1
fi

helper_args=(backup --root "$ROOT_DIR" --output-dir "$OUTPUT_DIR" --db "$DB_PATH" --media "$MEDIA_DIR" --config "$CONFIG_PATH")
if [ "$DRY_RUN" -eq 1 ]; then
    helper_args+=(--dry-run)
fi

set +e
"$PYTHON_BIN" "$HELPER" "${helper_args[@]}"
code=$?
set -e
exit "$code"
