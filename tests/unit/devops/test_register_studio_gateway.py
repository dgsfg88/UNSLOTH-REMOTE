"""Offline tests for the Studio gateway registration helper (task P7-4b).

Every test uses ``httpx.MockTransport`` as a fake Studio: no live Studio, no real
Telegram/Studio/gateway credential and no network. Each test asserts that no secret
(Studio API key, gateway token, Telegram token) reaches stdout, stderr or a log
record.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from collections.abc import Mapping
from io import StringIO
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

pytestmark = pytest.mark.unit

#: Synthetic, documented-shape placeholders - not credentials.
STUDIO_KEY = "sk-unsloth-" + "1" * 32
GATEWAY_TOKEN = "urg_" + "2" * 43
OLD_GATEWAY_TOKEN = "urg_" + "3" * 43
TELEGRAM_TOKEN = "123456789:" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"

SERVER_ID = "a1b2c3d4e5f60718"
OTHER_SERVER_ID = "f0e1d2c3b4a59687"
DEFAULT_URL = "http://127.0.0.1:8790/mcp"

ALL_SECRETS = (STUDIO_KEY, GATEWAY_TOKEN, OLD_GATEWAY_TOKEN, TELEGRAM_TOKEN)


def base_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    """A complete, valid environment whose paths live under ``tmp_path``."""
    env = {
        "UNSLOTH_REMOTE_CONFIG": str(tmp_path / "config.yaml"),
        "UNSLOTH_REMOTE_STUDIO_API_KEY": STUDIO_KEY,
        "UNSLOTH_REMOTE_GATEWAY_TOKEN": GATEWAY_TOKEN,
        "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN": TELEGRAM_TOKEN,
        "UNSLOTH_REMOTE_TELEGRAM__OWNER_USER_ID": "111",
        "UNSLOTH_REMOTE_TELEGRAM__OWNER_CHAT_ID": "222",
        "UNSLOTH_REMOTE_APP__DATA_DIR": str(tmp_path / "data"),
        "UNSLOTH_REMOTE_APP__LOG_DIR": str(tmp_path / "logs"),
        "UNSLOTH_REMOTE_APP__SECRETS_DIR": str(tmp_path / "secrets"),
        "UNSLOTH_REMOTE_DATABASE__PATH": str(tmp_path / "data" / "unsloth_remote.db"),
        "UNSLOTH_REMOTE_MEDIA__ROOT": str(tmp_path / "data" / "media"),
        "UNSLOTH_REMOTE_MEDIA__TMP_ROOT": str(tmp_path / "data" / "tmp"),
        "UNSLOTH_REMOTE_LOGGING__FILE": str(tmp_path / "logs" / "app.jsonl"),
        "UNSLOTH_REMOTE_SECURITY__SECRET_FILE": str(tmp_path / "secrets" / "secrets.env"),
        "UNSLOTH_REMOTE_SECURITY__AUDIT_DIR": str(tmp_path / "logs"),
    }
    env.update(overrides)
    return env


def without(env: Mapping[str, str], *names: str) -> dict[str, str]:
    return {key: value for key, value in env.items() if key not in names}


def server_row(
    *,
    server_id: str = SERVER_ID,
    display_name: str = "Unsloth Remote",
    url: str = DEFAULT_URL,
    token: str = GATEWAY_TOKEN,
    enabled: bool = True,
) -> dict[str, Any]:
    """One fake ``McpServerResponse`` row (includes its stored headers, like Studio)."""
    return {
        "id": server_id,
        "display_name": display_name,
        "url": url,
        "headers": {"Authorization": f"Bearer {token}"},
        "is_enabled": enabled,
    }


class FakeStudio:
    """Scriptable fake of Studio's ``/api/mcp/servers`` routes."""

    def __init__(self, servers: list[dict[str, Any]] | None = None) -> None:
        self.servers: list[dict[str, Any]] = list(servers or [])
        self.requests: list[httpx.Request] = []
        self.refresh_status = 200
        self.refresh_body: dict[str, Any] = {"ok": True, "tool_count": 2}
        self.refresh_exception: Exception | None = None
        self.tools_status = 200
        self.tools: list[dict[str, Any]] = [
            {"name": "notify_user", "inputSchema": {"type": "object"}},
            {"name": "ask_user", "inputSchema": {"type": "object"}},
        ]
        self.fail_status: int | None = None
        self.fail_body: str = ""
        self._next_id = 0

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_status is not None:
            return httpx.Response(
                self.fail_status,
                content=self.fail_body,
                headers={"content-type": "application/json"},
            )
        path = request.url.path
        method = request.method
        if path == "/api/mcp/servers/":
            if method == "GET":
                return httpx.Response(200, json=self.servers)
            if method == "POST":
                payload = json.loads(request.content or b"{}")
                self._next_id += 1
                server_id = f"{self._next_id:016x}"
                row = {
                    "id": server_id,
                    "display_name": payload["display_name"],
                    "url": payload["url"],
                    "headers": payload.get("headers") or {},
                    "is_enabled": payload.get("is_enabled", True),
                }
                self.servers.append(row)
                return httpx.Response(201, json=row)
        prefix = "/api/mcp/servers/"
        if path.startswith(prefix):
            rest = path[len(prefix) :]
            if rest.endswith("/refresh") and method == "POST":
                if self.refresh_exception is not None:
                    raise self.refresh_exception
                return httpx.Response(self.refresh_status, json=self.refresh_body)
            if rest.endswith("/tools") and method == "GET":
                if self.tools_status >= 400:
                    return httpx.Response(self.tools_status, json={"detail": "cold"})
                return httpx.Response(200, json=self.tools)
            server_id = rest
            row = next((item for item in self.servers if item["id"] == server_id), None)
            if row is None:
                return httpx.Response(404, json={"detail": "MCP server not found"})
            if method == "PUT":
                payload = json.loads(request.content or b"{}")
                row.update(payload)
                return httpx.Response(200, json=row)
            if method == "DELETE":
                self.servers = [item for item in self.servers if item["id"] != server_id]
                return httpx.Response(204)
        return httpx.Response(404, json={"detail": "not found"})

    def paths(self) -> list[tuple[str, str]]:
        return [(request.method, request.url.path) for request in self.requests]


def invoke(
    script: ModuleType,
    env: Mapping[str, str],
    studio: FakeStudio | httpx.MockTransport,
    *argv: str,
) -> tuple[int, str, str]:
    """Run the CLI in-process with captured streams and a fake transport."""
    out = StringIO()
    err = StringIO()
    transport = studio.transport() if isinstance(studio, FakeStudio) else studio
    code = script.run_cli(list(argv), env=env, transport=transport, out=out, err=err)
    return int(code), out.getvalue(), err.getvalue()


def assert_no_secrets(caplog: pytest.LogCaptureFixture, *texts: str) -> None:
    """No secret value and no Authorization header ever reaches output or logs."""
    combined = "\n".join(texts) + "\n" + caplog.text
    for secret in ALL_SECRETS:
        assert secret not in combined
    assert "Bearer " not in combined


# --------------------------------------------------------------------------- #
# register
# --------------------------------------------------------------------------- #


def test_register_creates_when_missing(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    env = base_env(tmp_path, UNSLOTH_REMOTE_GATEWAY__PORT="8791")
    studio = FakeStudio([])

    code, out, err = invoke(register_script, env, studio, "--register")

    assert code == 0
    assert err == ""
    assert "created server_id=" in out
    assert "enabled=true" in out
    assert studio.paths() == [
        ("GET", "/api/mcp/servers/"),
        ("POST", "/api/mcp/servers/"),
    ]
    list_request, create_request = studio.requests
    for request in (list_request, create_request):
        assert request.headers["authorization"] == f"Bearer {STUDIO_KEY}"
        assert request.headers["accept"] == "application/json"
        assert STUDIO_KEY not in str(request.url)
        assert GATEWAY_TOKEN not in str(request.url)
    payload = json.loads(create_request.content)
    assert payload == {
        "display_name": "Unsloth Remote",
        "url": "http://127.0.0.1:8791/mcp",
        "headers": {"Authorization": f"Bearer {GATEWAY_TOKEN}"},
        "is_enabled": True,
    }
    assert_no_secrets(caplog, out, err)


def test_register_is_idempotent_when_matching(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    env = base_env(tmp_path)
    studio = FakeStudio([server_row()])

    code, out, err = invoke(register_script, env, studio, "--register")

    assert code == 0
    assert err == ""
    assert out == f"unchanged server_id={SERVER_ID} enabled=true\n"
    assert studio.paths() == [("GET", "/api/mcp/servers/")]
    assert_no_secrets(caplog, out, err)


def test_register_updates_headers_when_token_differs(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    env = base_env(tmp_path)
    studio = FakeStudio([server_row(token=OLD_GATEWAY_TOKEN)])

    code, out, err = invoke(register_script, env, studio, "--register")

    assert code == 0
    assert err == ""
    assert out == f"updated server_id={SERVER_ID} enabled=true\n"
    assert studio.paths() == [
        ("GET", "/api/mcp/servers/"),
        ("PUT", f"/api/mcp/servers/{SERVER_ID}"),
    ]
    payload = json.loads(studio.requests[1].content)
    assert payload == {"headers": {"Authorization": f"Bearer {GATEWAY_TOKEN}"}}
    assert studio.servers[0]["headers"] == {"Authorization": f"Bearer {GATEWAY_TOKEN}"}
    assert_no_secrets(caplog, out, err)


def test_register_reenables_when_disabled(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    env = base_env(tmp_path)
    studio = FakeStudio([server_row(enabled=False)])

    code, out, err = invoke(register_script, env, studio, "--register")

    assert code == 0
    assert err == ""
    assert out == f"updated server_id={SERVER_ID} enabled=true\n"
    assert studio.paths() == [
        ("GET", "/api/mcp/servers/"),
        ("PUT", f"/api/mcp/servers/{SERVER_ID}"),
    ]
    assert json.loads(studio.requests[1].content) == {"is_enabled": True}
    assert studio.servers[0]["is_enabled"] is True
    assert_no_secrets(caplog, out, err)


def test_register_ignores_other_servers(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = base_env(tmp_path)
    studio = FakeStudio(
        [
            server_row(
                server_id=OTHER_SERVER_ID,
                display_name="Something Else",
                url=DEFAULT_URL,
            ),
            server_row(
                server_id=OTHER_SERVER_ID,
                display_name="Unsloth Remote",
                url="http://127.0.0.1:9999/mcp",
            ),
        ]
    )

    code, out, err = invoke(register_script, env, studio, "--register")

    assert code == 0
    assert "created server_id=" in out
    assert studio.paths() == [
        ("GET", "/api/mcp/servers/"),
        ("POST", "/api/mcp/servers/"),
    ]
    assert_no_secrets(caplog, out, err)


# --------------------------------------------------------------------------- #
# status / remove
# --------------------------------------------------------------------------- #


def test_status_lists_matching_server_without_headers(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = base_env(tmp_path)
    studio = FakeStudio(
        [
            server_row(),
            server_row(server_id=OTHER_SERVER_ID, display_name="Other"),
        ]
    )

    code, out, err = invoke(register_script, env, studio, "--status")

    assert code == 0
    assert err == ""
    assert out == f"server_id={SERVER_ID} url={DEFAULT_URL} enabled=true\n"
    assert studio.paths() == [("GET", "/api/mcp/servers/")]
    assert_no_secrets(caplog, out, err)


def test_status_not_registered(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = base_env(tmp_path)
    studio = FakeStudio([])

    code, out, err = invoke(register_script, env, studio, "--status")

    assert code == 0
    assert err == ""
    assert out == f"not registered url={DEFAULT_URL}\n"
    assert_no_secrets(caplog, out, err)


def test_remove_deletes_only_matching_and_is_idempotent(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = base_env(tmp_path)
    studio = FakeStudio(
        [
            server_row(),
            server_row(server_id=OTHER_SERVER_ID, display_name="Other"),
        ]
    )

    code, out, err = invoke(register_script, env, studio, "--remove")

    assert code == 0
    assert out == f"removed server_id={SERVER_ID}\n"
    assert studio.paths() == [
        ("GET", "/api/mcp/servers/"),
        ("DELETE", f"/api/mcp/servers/{SERVER_ID}"),
    ]
    assert [row["id"] for row in studio.servers] == [OTHER_SERVER_ID]

    studio.requests.clear()
    code2, out2, err2 = invoke(register_script, env, studio, "--remove")
    assert code2 == 0
    assert out2 == f"not registered url={DEFAULT_URL}\n"
    assert studio.paths() == [("GET", "/api/mcp/servers/")]
    assert_no_secrets(caplog, out, err, out2, err2)


# --------------------------------------------------------------------------- #
# refresh
# --------------------------------------------------------------------------- #


def test_refresh_success_prints_count_and_names_only(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = base_env(tmp_path)
    studio = FakeStudio([server_row()])

    code, out, err = invoke(register_script, env, studio, "--register", "--refresh")

    assert code == 0
    assert err == ""
    assert f"unchanged server_id={SERVER_ID} enabled=true" in out
    assert "refresh ok tool_count=2 tools=notify_user, ask_user" in out
    assert "inputSchema" not in out
    assert studio.paths() == [
        ("GET", "/api/mcp/servers/"),
        ("POST", f"/api/mcp/servers/{SERVER_ID}/refresh"),
        ("GET", f"/api/mcp/servers/{SERVER_ID}/tools"),
    ]
    refresh_request = studio.requests[1]
    timeout = refresh_request.extensions.get("timeout")
    assert isinstance(timeout, dict)
    assert all(float(value) == 8.0 for value in timeout.values())
    assert_no_secrets(caplog, out, err)


def test_refresh_reported_failure_is_a_warning(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = base_env(tmp_path)
    studio = FakeStudio([server_row()])
    studio.refresh_body = {"ok": False, "tool_count": 0, "error": f"boom {GATEWAY_TOKEN}"}

    code, out, err = invoke(register_script, env, studio, "--register", "--refresh")

    assert code == 0
    assert f"unchanged server_id={SERVER_ID} enabled=true" in out
    assert "warning: refresh failed" in err
    assert "60 s" in err
    assert "refresh ok" not in out
    # The session tools route is not queried after a failed refresh.
    assert studio.paths() == [
        ("GET", "/api/mcp/servers/"),
        ("POST", f"/api/mcp/servers/{SERVER_ID}/refresh"),
    ]
    assert_no_secrets(caplog, out, err)


def test_refresh_timeout_is_a_warning_not_a_crash(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = base_env(tmp_path)
    studio = FakeStudio([server_row()])
    studio.refresh_exception = httpx.ReadTimeout("timed out")

    code, out, err = invoke(register_script, env, studio, "--register", "--refresh")

    assert code == 0
    assert f"unchanged server_id={SERVER_ID} enabled=true" in out
    assert "warning: refresh failed" in err
    assert "timed out" in err
    assert_no_secrets(caplog, out, err)


def test_refresh_http_error_is_a_warning_not_a_crash(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = base_env(tmp_path)

    class RefreshFails(FakeStudio):
        def handle(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/refresh"):
                self.requests.append(request)
                return httpx.Response(409, json={"detail": "cooling off"})
            return super().handle(request)

    studio = RefreshFails([server_row()])

    code, out, err = invoke(register_script, env, studio, "--register", "--refresh")

    assert code == 0
    assert "warning: refresh failed" in err
    assert "HTTP 409" in err
    assert "refresh ok" not in out
    assert_no_secrets(caplog, out, err)


# --------------------------------------------------------------------------- #
# HTTP status mapping and timeouts
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, "HTTP 401"),
        (409, "HTTP 409"),
        (500, "HTTP 500"),
    ],
)
def test_http_error_statuses_map_to_exit_1_without_body(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    status: int,
    expected: str,
) -> None:
    env = base_env(tmp_path)
    studio = FakeStudio([])
    studio.fail_status = status
    studio.fail_body = json.dumps({"detail": f"secret {STUDIO_KEY} {GATEWAY_TOKEN}"})

    code, out, err = invoke(register_script, env, studio, "--register")

    assert code == 1
    assert out == ""
    assert expected in err
    # Non-retryable statuses are attempted exactly once (bounded, no storm).
    assert len(studio.requests) == 1
    assert_no_secrets(caplog, out, err)


def test_timeout_exits_1_with_bounded_retries(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = base_env(tmp_path)
    attempts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        raise httpx.ReadTimeout("timed out")

    code, out, err = invoke(register_script, env, httpx.MockTransport(handler), "--status")

    assert code == 1
    assert out == ""
    assert "timed out" in err
    # Default studio.max_retries is 1: one attempt plus one retry, never a storm.
    assert len(attempts) == 2
    assert_no_secrets(caplog, out, err)


def test_network_error_exits_1_without_details(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = base_env(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed with header Bearer {STUDIO_KEY}")

    code, out, err = invoke(register_script, env, httpx.MockTransport(handler), "--status")

    assert code == 1
    assert "network_error" in err
    assert_no_secrets(caplog, out, err)


# --------------------------------------------------------------------------- #
# configuration / secret failures (exit 2, value-free)
# --------------------------------------------------------------------------- #


def test_missing_secret_exits_2_without_any_value(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = without(base_env(tmp_path), "UNSLOTH_REMOTE_STUDIO_API_KEY")
    studio = FakeStudio([])

    code, out, err = invoke(register_script, env, studio, "--status")

    assert code == 2
    assert out == ""
    assert "config_secret_missing" in err
    assert "UNSLOTH_REMOTE_STUDIO_API_KEY" in err
    assert studio.requests == []
    assert_no_secrets(caplog, out, err)


def test_secret_collision_exits_2_without_any_value(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = base_env(
        tmp_path,
        UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS=GATEWAY_TOKEN,
    )
    studio = FakeStudio([])

    code, out, err = invoke(register_script, env, studio, "--register")

    assert code == 2
    assert out == ""
    assert "config_secret_collision" in err
    assert studio.requests == []
    assert_no_secrets(caplog, out, err)


def test_invalid_config_exits_2_naming_only_the_field(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = base_env(tmp_path, UNSLOTH_REMOTE_GATEWAY__PORT="8888")
    studio = FakeStudio([])

    code, out, err = invoke(register_script, env, studio, "--register")

    assert code == 2
    assert out == ""
    assert "config_invalid" in err
    assert "gateway.port" in err
    assert "8888" not in err
    assert studio.requests == []
    assert_no_secrets(caplog, out, err)


def test_secret_file_error_exits_2_without_any_value(
    register_script: ModuleType,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    secret_file = secrets_dir / "secrets.env"
    secret_file.write_text(
        f"UNSLOTH_REMOTE_STUDIO_API_KEY={STUDIO_KEY}\n"
        f"UNSLOTH_REMOTE_GATEWAY_TOKEN={GATEWAY_TOKEN}\n"
        f"UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN={TELEGRAM_TOKEN}\n"
        "UNSUPPORTED_KEY=value\n",
        encoding="utf-8",
    )
    if sys.platform != "win32":
        secret_file.chmod(0o600)

    env = without(
        base_env(tmp_path),
        "UNSLOTH_REMOTE_STUDIO_API_KEY",
        "UNSLOTH_REMOTE_GATEWAY_TOKEN",
        "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN",
    )
    studio = FakeStudio([])

    code, out, err = invoke(register_script, env, studio, "--register")

    assert code == 2
    assert out == ""
    assert "config_" in err
    assert studio.requests == []
    assert_no_secrets(caplog, out, err)


# --------------------------------------------------------------------------- #
# CLI surface
# --------------------------------------------------------------------------- #


def test_help_works_without_configuration(register_script: ModuleType) -> None:
    script_path = Path(register_script.__file__ or "")
    result = subprocess.run(
        [sys.executable, str(script_path), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    for flag in ("--register", "--status", "--remove", "--refresh"):
        assert flag in result.stdout
    assert "Exit codes" in result.stdout


def test_conflicting_modes_are_a_usage_error(
    register_script: ModuleType,
    tmp_path: Path,
) -> None:
    env = base_env(tmp_path)
    with pytest.raises(SystemExit) as excinfo:
        register_script.run_cli(
            ["--status", "--remove"], env=env, transport=FakeStudio().transport()
        )
    assert excinfo.value.code == 2


def test_refresh_without_register_mode_is_a_usage_error(
    register_script: ModuleType,
    tmp_path: Path,
) -> None:
    env = base_env(tmp_path)
    with pytest.raises(SystemExit) as excinfo:
        register_script.run_cli(
            ["--status", "--refresh"], env=env, transport=FakeStudio().transport()
        )
    assert excinfo.value.code == 2
