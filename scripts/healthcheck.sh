#!/usr/bin/env bash
# Health check for Unsloth Remote (Linux/macOS).
#
# Checks: process/systemd user unit, loopback gateway TCP port, Studio
# GET /api/health, SQLite database file presence, and recent ERROR/CRITICAL log
# entries in logs/app.jsonl. Never prints secrets or configuration values.
#
# Exit codes:
#   0  healthy
#   1  degraded (one or more checks did not pass)
#   2  check failed (bad usage or required tool missing)
#
# Usage:
#   ./scripts/healthcheck.sh [--venv DIR] [--gateway-port PORT]
#                            [--studio-url URL] [--db PATH] [--log PATH]
#                            [--window-minutes N] [--timeout S] [--help]

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
HELPER="$SCRIPT_DIR/ops_helper.py"

VENV_DIR=".venv"
GATEWAY_PORT="8790"
STUDIO_URL="http://127.0.0.1:8888/api/health"
DB_PATH="data/unsloth_remote.db"
LOG_PATH="logs/app.jsonl"
WINDOW_MINUTES="60"
TIMEOUT_SECONDS="3"

usage() {
    cat <<'EOF'
Health check for Unsloth Remote (Linux/macOS).

Options:
  --venv DIR          Virtual environment directory (default: .venv).
  --gateway-port N    Loopback gateway port to probe (default: 8790).
  --studio-url URL    Studio health URL (default: http://127.0.0.1:8888/api/health).
  --db PATH           SQLite database file, relative to the repo root
                      (default: data/unsloth_remote.db).
  --log PATH          JSON log file, relative to the repo root (default: logs/app.jsonl).
  --window-minutes N  Recent-error window in minutes (default: 60).
  --timeout S         Network probe timeout in seconds (default: 3).
  -h, --help          Show this help.

Exit codes: 0 healthy, 1 degraded, 2 check failed.
No secret value is ever printed.
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --venv)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            VENV_DIR="$2"
            shift 2
            ;;
        --gateway-port)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            GATEWAY_PORT="$2"
            shift 2
            ;;
        --studio-url)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            STUDIO_URL="$2"
            shift 2
            ;;
        --db)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            DB_PATH="$2"
            shift 2
            ;;
        --log)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            LOG_PATH="$2"
            shift 2
            ;;
        --window-minutes)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            WINDOW_MINUTES="$2"
            shift 2
            ;;
        --timeout)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            TIMEOUT_SECONDS="$2"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            printf '[healthcheck] unknown argument: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

case "$GATEWAY_PORT" in
    ''|*[!0-9]*) printf '[healthcheck] invalid --gateway-port: %s\n' "$GATEWAY_PORT" >&2; exit 2 ;;
esac
case "$WINDOW_MINUTES" in
    ''|*[!0-9]*) printf '[healthcheck] invalid --window-minutes: %s\n' "$WINDOW_MINUTES" >&2; exit 2 ;;
esac

if [ ! -f "$HELPER" ]; then
    printf '[failed] helper script missing: %s\n' "$HELPER" >&2
    exit 2
fi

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
    printf '[failed] no Python 3.11+ interpreter found for the health probes\n' >&2
    exit 2
fi

DEGRADED=0

pass() {
    printf '[ok] %s\n' "$*"
}

degraded() {
    printf '[degraded] %s\n' "$*"
    DEGRADED=1
}

CAPTURE_OUTPUT=""
CAPTURE_STATUS=0
capture_helper() {
    set +e
    CAPTURE_OUTPUT="$("$PYTHON_BIN" "$HELPER" "$@" 2>&1)"
    CAPTURE_STATUS=$?
    set -e
}

find_app_pids() {
    ps -eo pid=,command= 2>/dev/null | while read -r pid args; do
        [ -n "$pid" ] || continue
        case "$args" in
            *"-m unsloth_remote.main"*) printf '%s\n' "$pid" ;;
            *"$VENV_PATH/bin/unsloth-remote"*) printf '%s\n' "$pid" ;;
        esac
    done
}

resolve_under_root() {
    case "$1" in
        /*) printf '%s\n' "$1" ;;
        [A-Za-z]:[\\/]*) printf '%s\n' "$1" ;;
        *) printf '%s\n' "$ROOT_DIR/$1" ;;
    esac
}

printf '[healthcheck] repository %s\n' "$ROOT_DIR"

# 1. Installation / process / service state
if [ -x "$VENV_PATH/bin/python" ] || [ -x "$VENV_PATH/Scripts/python.exe" ]; then
    pass "installation: virtual environment present"
else
    degraded "installation: virtual environment missing ($VENV_PATH)"
fi

SERVICE_ACTIVE=0
if command -v systemctl >/dev/null 2>&1; then
    if systemctl --user is-active --quiet unsloth-remote.service 2>/dev/null; then
        SERVICE_ACTIVE=1
    fi
fi
PIDS="$(find_app_pids || true)"
if [ "$SERVICE_ACTIVE" -eq 1 ]; then
    pass "process: systemd user unit unsloth-remote.service is active"
elif [ -n "$PIDS" ]; then
    COUNT="$(printf '%s\n' "$PIDS" | grep -c . || true)"
    pass "process: running (pid count: $COUNT)"
else
    degraded "process: not running (no systemd user unit active and no matching process)"
fi

# 2. Loopback gateway port
capture_helper probe-gateway --host 127.0.0.1 --port "$GATEWAY_PORT" --timeout "$TIMEOUT_SECONDS"
if [ "$CAPTURE_STATUS" -eq 0 ] && [ "$CAPTURE_OUTPUT" = "reachable" ]; then
    pass "gateway: 127.0.0.1:$GATEWAY_PORT reachable"
else
    degraded "gateway: 127.0.0.1:$GATEWAY_PORT not reachable"
fi

# 3. Studio /api/health
capture_helper probe-http --url "$STUDIO_URL" --timeout "$TIMEOUT_SECONDS"
if [ "$CAPTURE_STATUS" -eq 0 ]; then
    pass "studio: $STUDIO_URL ($CAPTURE_OUTPUT)"
else
    degraded "studio: $STUDIO_URL unhealthy ($CAPTURE_OUTPUT)"
fi

# 4. Database file presence
DB_ABS="$(resolve_under_root "$DB_PATH")"
if [ -f "$DB_ABS" ] && [ -s "$DB_ABS" ]; then
    pass "database: present ($DB_PATH)"
else
    degraded "database: missing or empty ($DB_PATH)"
fi

# 5. Recent log errors
capture_helper count-errors --root "$ROOT_DIR" --log "$LOG_PATH" --window-minutes "$WINDOW_MINUTES"
if [ "$CAPTURE_STATUS" -ne 0 ]; then
    degraded "logs: log file not found ($LOG_PATH)"
else
    LOG_STATE="$(printf '%s\n' "$CAPTURE_OUTPUT" | sed -n 's/^state=//p' | head -n 1)"
    LOG_ERRORS="$(printf '%s\n' "$CAPTURE_OUTPUT" | sed -n 's/^errors=//p' | head -n 1)"
    if [ "$LOG_STATE" = "present" ] && [ "${LOG_ERRORS:-0}" -eq 0 ]; then
        pass "logs: 0 ERROR/CRITICAL entries in last ${WINDOW_MINUTES}m ($LOG_PATH)"
    elif [ "$LOG_STATE" = "present" ]; then
        degraded "logs: ${LOG_ERRORS:-unknown} ERROR/CRITICAL entries in last ${WINDOW_MINUTES}m ($LOG_PATH)"
    else
        degraded "logs: log file not found ($LOG_PATH)"
    fi
fi

printf '\n'
if [ "$DEGRADED" -eq 0 ]; then
    printf '[healthcheck] result: healthy\n'
    exit 0
fi
printf '[healthcheck] result: degraded\n'
exit 1
