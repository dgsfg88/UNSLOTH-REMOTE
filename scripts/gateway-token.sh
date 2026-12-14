#!/usr/bin/env bash
# Generate or rotate the Unsloth Remote gateway token (Linux/macOS).
#
# Writes UNSLOTH_REMOTE_GATEWAY_TOKEN=urg_<43 URL-safe chars> into
# secrets/secrets.env without ever printing the token, and applies owner-only
# permissions (chmod 600). Refuses to overwrite an existing token without
# --force. Other lines in the secret file are preserved.
#
# Usage:
#   ./scripts/gateway-token.sh [--secret-file PATH] [--force] [--keep-previous]
#                              [--drop-previous] [--dry-run] [--venv DIR] [--help]
#
# Exit codes: 0 success, 1 failure, 2 usage/refusal.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
HELPER="$SCRIPT_DIR/ops_helper.py"

SECRET_FILE="secrets/secrets.env"
VENV_DIR=".venv"
FORCE=0
KEEP_PREVIOUS=0
DROP_PREVIOUS=0
DRY_RUN=0

usage() {
    cat <<'EOF'
Generate or rotate the Unsloth Remote gateway token (Linux/macOS).

Options:
  --secret-file PATH  Secret file to update (default: secrets/secrets.env).
                      A relative path is resolved against the repository root.
  --force             Overwrite an existing UNSLOTH_REMOTE_GATEWAY_TOKEN.
  --keep-previous     Store the old token as
                      UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS (planned rotation).
  --drop-previous     Remove UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS
                      (emergency revocation / end of grace window).
  --dry-run           Report what would change; do not write.
  --venv DIR          Virtual environment directory (default: .venv).
  -h, --help          Show this help.

The token value is never printed. The file is written with owner-only
permissions. Refresh Studio after rotating:
  ./.venv/bin/python scripts/register_studio_gateway.py --register
See docs/OPERATIONS.md for the full rotation procedure.
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --secret-file)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            SECRET_FILE="$2"
            shift 2
            ;;
        --venv)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            VENV_DIR="$2"
            shift 2
            ;;
        --force)
            FORCE=1
            shift
            ;;
        --keep-previous)
            KEEP_PREVIOUS=1
            shift
            ;;
        --drop-previous)
            DROP_PREVIOUS=1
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
            printf '[gateway-token] unknown argument: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

[ -f "$HELPER" ] || { printf '[gateway-token] FAILED: helper script missing: %s\n' "$HELPER" >&2; exit 1; }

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
    printf '[gateway-token] FAILED: no Python 3.11+ interpreter found\n' >&2
    exit 1
fi

helper_args=(gateway-token --root "$ROOT_DIR" --secret-file "$SECRET_FILE")
if [ "$FORCE" -eq 1 ]; then helper_args+=(--force); fi
if [ "$KEEP_PREVIOUS" -eq 1 ]; then helper_args+=(--keep-previous); fi
if [ "$DROP_PREVIOUS" -eq 1 ]; then helper_args+=(--drop-previous); fi
if [ "$DRY_RUN" -eq 1 ]; then helper_args+=(--dry-run); fi

set +e
"$PYTHON_BIN" "$HELPER" "${helper_args[@]}"
code=$?
set -e
exit "$code"
