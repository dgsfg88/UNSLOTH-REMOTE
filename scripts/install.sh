#!/usr/bin/env bash
# Install Unsloth Remote into an isolated virtual environment (Linux/macOS).
#
# Idempotent and non-destructive: it never overwrites config.yaml, never deletes
# an existing environment and never creates, prints or stores a secret. It does
# not use sudo, does not install a service and does not open an inbound port.
#
# Usage:
#   ./scripts/install.sh [--python PATH] [--venv DIR] [--runtime-only]
#                        [--non-interactive] [--dry-run] [--no-editor] [--help]
#
# Exit codes: 0 success, 1 failure, 2 usage error.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"

PYTHON_PATH=""
VENV_DIR=".venv"
RUNTIME_ONLY=0
NON_INTERACTIVE=0
DRY_RUN=0
NO_EDITOR=0

usage() {
    cat <<'EOF'
Install Unsloth Remote into an isolated virtual environment (Linux/macOS).

Options:
  --python PATH       Interpreter to base the environment on (default: discover
                      python3 / python >= 3.11).
  --venv DIR          Virtual environment directory (default: .venv).
  --runtime-only      Install runtime dependencies only (no pytest/ruff/mypy).
  --non-interactive   Never prompt (automation).
  --dry-run           Print the actions; change nothing.
  --no-editor         Never offer to open config.yaml in an editor.
  -h, --help          Show this help.

The script never asks for or writes a secret. Set the three secrets in
secrets/secrets.env (owner-only, chmod 600) or in the environment:
  UNSLOTH_REMOTE_STUDIO_API_KEY
  UNSLOTH_REMOTE_GATEWAY_TOKEN
  UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN
EOF
}

step() {
    printf '[install] %s\n' "$*"
}

note() {
    printf '          %s\n' "$*"
}

problem() {
    printf '[install] %s\n' "$*" >&2
}

fail() {
    printf '\n[install] FAILED: %s\n' "$*" >&2
    printf '[install] Nothing was deleted; fix the cause and run this script again.\n' >&2
    exit 1
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --python)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            PYTHON_PATH="$2"
            shift 2
            ;;
        --venv)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            VENV_DIR="$2"
            shift 2
            ;;
        --runtime-only)
            RUNTIME_ONLY=1
            shift
            ;;
        --non-interactive)
            NON_INTERACTIVE=1
            shift
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --no-editor)
            NO_EDITOR=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            problem "unknown argument: $1"
            usage >&2
            exit 2
            ;;
    esac
done

python_ok() {
    # 0 when the interpreter exists and is >= 3.11.
    "$1" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1
}

find_python() {
    if [ -n "$PYTHON_PATH" ]; then
        command -v "$PYTHON_PATH" >/dev/null 2>&1 || fail "interpreter not found: $PYTHON_PATH"
        python_ok "$PYTHON_PATH" || fail "$PYTHON_PATH is not Python 3.11 or newer"
        printf '%s\n' "$PYTHON_PATH"
        return 0
    fi
    local candidate
    for candidate in python3.14 python3.13 python3.12 python3.11 python3 python; do
        if command -v "$candidate" >/dev/null 2>&1 && python_ok "$candidate"; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    fail "no Python 3.11+ interpreter found (install one, or pass --python PATH)"
}

resolve_path() {
    case "$1" in
        /*) printf '%s\n' "$1" ;;
        *) printf '%s\n' "$ROOT_DIR/$1" ;;
    esac
}

step "Repository: $ROOT_DIR"
PYTHON_BIN="$(find_python)"
step "Python: $(command -v "$PYTHON_BIN") ($("$PYTHON_BIN" --version 2>&1))"

VENV_PATH="$(resolve_path "$VENV_DIR")"
VENV_PYTHON="$VENV_PATH/bin/python"
[ -x "$VENV_PYTHON" ] || VENV_PYTHON="$VENV_PATH/Scripts/python.exe"

if [ -d "$VENV_PATH" ]; then
    step "Virtual environment: $VENV_PATH (kept)"
    [ -x "$VENV_PYTHON" ] || fail "'$VENV_PATH' exists but contains no interpreter; move it away or pass --venv DIR"
    python_ok "$VENV_PYTHON" || fail "'$VENV_PATH' is not Python 3.11+; remove it manually and run this script again"
    note "interpreter: $("$VENV_PYTHON" --version 2>&1)"
elif [ "$DRY_RUN" -eq 1 ]; then
    step "[dry-run] would create virtual environment: $VENV_PATH"
else
    step "Creating virtual environment: $VENV_PATH"
    "$PYTHON_BIN" -m venv "$VENV_PATH" || fail "virtual environment creation failed ('venv' module missing?)"
    VENV_PYTHON="$VENV_PATH/bin/python"
    note "interpreter: $("$VENV_PYTHON" --version 2>&1)"
fi

if [ "$RUNTIME_ONLY" -eq 1 ]; then
    INSTALL_TARGET="."
else
    INSTALL_TARGET=".[dev]"
fi

if [ "$DRY_RUN" -eq 1 ]; then
    step "[dry-run] would run: \"$VENV_PYTHON\" -m pip install -e \"$INSTALL_TARGET\" (from $ROOT_DIR)"
    step "[dry-run] would copy config.example.yaml -> config.yaml when absent"
    step "[dry-run] would create directories: data, logs, secrets"
else
    step "Installing dependencies: -e \"$INSTALL_TARGET\""
    ( cd -- "$ROOT_DIR" && "$VENV_PYTHON" -m pip install --disable-pip-version-check -e "$INSTALL_TARGET" ) \
        || fail "dependency installation failed; check network/PyPI access and run this script again (it is safe to repeat)"
    note "installed: editable package from $ROOT_DIR"

    if [ -e "$ROOT_DIR/config.yaml" ]; then
        step "Configuration: config.yaml (kept, never overwritten)"
    elif [ ! -f "$ROOT_DIR/config.example.yaml" ]; then
        fail "config.example.yaml is missing from $ROOT_DIR; the checkout is incomplete"
    else
        cp "$ROOT_DIR/config.example.yaml" "$ROOT_DIR/config.yaml"
        step "Configuration: created config.yaml from config.example.yaml"
        note "edit it: telegram.owner_user_id, telegram.owner_chat_id,"
        note "         telegram.allowed_user_ids (values marked REPLACE)."
    fi

    for directory in data logs secrets; do
        path="$ROOT_DIR/$directory"
        if [ -d "$path" ]; then
            continue
        fi
        mkdir -p "$path"
        note "created: $path"
    done
fi

step "Secrets are not created by this script and are never printed."
for name in UNSLOTH_REMOTE_STUDIO_API_KEY UNSLOTH_REMOTE_GATEWAY_TOKEN UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN; do
    if [ -n "${!name:-}" ]; then
        note "$name : set in this shell"
    else
        note "$name : not set in this shell"
    fi
done
if [ -f "$ROOT_DIR/secrets/secrets.env" ]; then
    note "secret file: secrets/secrets.env (present)"
else
    note "secret file: secrets/secrets.env (missing)"
fi

printf '\n'
step "Next steps"
cat <<EOF
  1. Put the three secrets in secrets/secrets.env (owner-only) or in this shell:
       cp .env.example secrets/secrets.env
       \$EDITOR secrets/secrets.env
       chmod 600 secrets/secrets.env
     Names: UNSLOTH_REMOTE_STUDIO_API_KEY, UNSLOTH_REMOTE_GATEWAY_TOKEN,
            UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN. They must all differ.
  2. Verify Unsloth Studio is running on 127.0.0.1:8888 (its default).
  3. Start the bot from the repository root (config paths are relative):
       ./.venv/bin/python -m unsloth_remote.main
  4. Stop it with Ctrl+C. No inbound port is opened; Telegram is polled outbound.
EOF
printf '\n'
note "Studio registration of the loopback MCP gateway (port 8790, path /mcp) is"
note "documented in docs/INSTALLATION.md. The gateway itself lands in P4-8."
printf '\n'

if [ "$DRY_RUN" -eq 0 ] && [ "$NON_INTERACTIVE" -eq 0 ] && [ "$NO_EDITOR" -eq 0 ] && [ -t 0 ]; then
    answer=""
    read -r -p "[install] Open config.yaml in an editor now? [y/N] " answer || answer=""
    case "$answer" in
        [yY]*) "${EDITOR:-vi}" "$ROOT_DIR/config.yaml" ;;
        *) ;;
    esac
fi

step "Done."
exit 0
