#!/usr/bin/env bash
# Update an existing Unsloth Remote installation (Linux/macOS).
#
# Reinstalls the package from the current checkout into the existing virtual
# environment and runs `pip check`. It preserves config.yaml, secrets/, data/ and
# logs/ and never deletes data. It does not run git; update the checkout yourself.
#
# Usage:
#   ./scripts/update.sh [--venv DIR] [--runtime-only] [--dry-run] [--help]
#
# Exit codes: 0 success, 1 failure, 2 usage error.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"

VENV_DIR=".venv"
RUNTIME_ONLY=0
DRY_RUN=0

usage() {
    cat <<'EOF'
Update an existing Unsloth Remote installation (Linux/macOS).

Options:
  --venv DIR        Virtual environment directory (default: .venv).
  --runtime-only    Install runtime dependencies only (no pytest/ruff/mypy).
  --dry-run         Print the actions; change nothing.
  -h, --help        Show this help.

What it does:
  1. verifies the checkout and the existing virtual environment (fails clearly
     if either is missing; it never creates a new environment),
  2. reinstalls the package in editable mode from this checkout,
  3. runs `pip check`,
  4. prints the restart and health-check commands.

It preserves config.yaml, secrets/, data/ and logs/ and never deletes data.
It does not run git pull: update the checkout first, then run this script.
EOF
}

step() {
    printf '[update] %s\n' "$*"
}

note() {
    printf '         %s\n' "$*"
}

fail() {
    printf '\n[update] FAILED: %s\n' "$*" >&2
    printf '[update] Nothing was deleted; fix the cause and run this script again.\n' >&2
    exit 1
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --venv)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            VENV_DIR="$2"
            shift 2
            ;;
        --runtime-only)
            RUNTIME_ONLY=1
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
            printf '[update] unknown argument: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

[ -f "$ROOT_DIR/pyproject.toml" ] || fail "pyproject.toml is missing from '$ROOT_DIR'; run this script from the repository checkout"
[ -d "$ROOT_DIR/src/unsloth_remote" ] || fail "src/unsloth_remote is missing from '$ROOT_DIR'; the checkout is incomplete"

case "$VENV_DIR" in
    /*) VENV_PATH="$VENV_DIR" ;;
    *) VENV_PATH="$ROOT_DIR/$VENV_DIR" ;;
esac

step "Repository: $ROOT_DIR"
step "Preserved (never touched by update): config.yaml, secrets/, data/, logs/"

if [ ! -d "$VENV_PATH" ]; then
    fail "virtual environment not found: $VENV_PATH. Run scripts/install.sh first."
fi

VENV_PYTHON="$VENV_PATH/bin/python"
[ -x "$VENV_PYTHON" ] || VENV_PYTHON="$VENV_PATH/Scripts/python.exe"
if [ ! -x "$VENV_PYTHON" ]; then
    fail "'$VENV_PATH' exists but contains no interpreter. Recreate it with scripts/install.sh."
fi

python_ok() {
    "$1" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1
}

python_ok "$VENV_PYTHON" || fail "'$VENV_PYTHON' is not Python 3.11 or newer; recreate the environment with scripts/install.sh"

if [ "$RUNTIME_ONLY" -eq 1 ]; then
    INSTALL_TARGET="."
else
    INSTALL_TARGET=".[dev]"
fi

if [ "$DRY_RUN" -eq 1 ]; then
    step "[dry-run] would run from $ROOT_DIR: \"$VENV_PYTHON\" -m pip install --disable-pip-version-check -e \"$INSTALL_TARGET\""
    step "[dry-run] would run: \"$VENV_PYTHON\" -m pip check"
    step "[dry-run] no file changed"
    exit 0
fi

step "Reinstalling package from $ROOT_DIR (-e \"$INSTALL_TARGET\")"
set +e
( cd -- "$ROOT_DIR" && "$VENV_PYTHON" -m pip install --disable-pip-version-check --no-input -e "$INSTALL_TARGET" )
code=$?
set -e
if [ "$code" -ne 0 ]; then
    fail "package installation failed (network/PyPI access?). Fix the cause and run this script again; it is safe to repeat."
fi

step "Checking dependency consistency (pip check)"
set +e
"$VENV_PYTHON" -m pip check
code=$?
set -e
if [ "$code" -ne 0 ]; then
    fail "pip check reported dependency problems. Review the output above; nothing was deleted."
fi

set +e
VERSION="$("$VENV_PYTHON" -c 'import unsloth_remote; print(unsloth_remote.__version__)' 2>/dev/null)"
code=$?
set -e
if [ "$code" -ne 0 ] || [ -z "$VERSION" ]; then
    fail "the updated package cannot be imported with '$VENV_PYTHON'."
fi
step "Updated package version: $VERSION"

printf '\n'
step "Restart the running process to use the updated code:"
note "systemd user unit:  systemctl --user restart unsloth-remote.service"
note "manual start:       ./.venv/bin/unsloth-remote"
note "health check:       ./scripts/healthcheck.sh"
printf '\n'
step "Done."
exit 0
