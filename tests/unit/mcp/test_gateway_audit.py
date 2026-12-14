"""Gateway audit hook wiring (P8-2-B1a): every emitted event reaches a provided sink.

The defect B1 (SR-32/TM-92) was that ``GatewayServer`` handed the token authority a
log-only hook, so ``gateway.auth_failed``, ``gateway.token_rotated`` and
``gateway.token_revoked`` never reached a configured audit callable. These tests drive
the real ``GatewayServer`` ASGI stack with an injected recording audit hook and assert:

* all four event families (``gateway.call.audited``, ``gateway.auth_failed``,
  ``gateway.token_rotated``, ``gateway.token_revoked``) arrive, plus ``gateway.auth_ok``;
* every field is an id, enum, count, digest or peer address — never a token value, a
  request body or a path;
* an injected runtime is attached to the same hook;
* a raising sink never breaks authentication or a tool call;
* the no-audit path still serves normally.
"""

from __future__ import annotations

import json
from typing import Any

import httpx2
from mcp_support import (
    TOKEN,
    TOKEN_PREVIOUS,
    RecordingAudit,
    make_clock,
    make_runtime,
    make_services,
    make_settings,
)

from unsloth_remote.mcp.gateway_auth import token_id
from unsloth_remote.mcp.gateway_server import GatewayServer

PEER = ("127.0.0.1", 54_321)
WRONG_TOKEN = TOKEN[:-1] + "z"

#: The exact field vocabulary each event may carry. A stray token/body/path key fails.
_ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "gateway.auth_ok": frozenset({"token_id", "peer", "reason"}),
    "gateway.auth_failed": frozenset({"token_id", "peer", "reason"}),
    "gateway.token_rotated": frozenset({"old_token_id", "new_token_id", "rotation_grace_s"}),
    "gateway.token_revoked": frozenset({"old_token_id", "new_token_id"}),
    "gateway.call.audited": frozenset(
        {
            "tool",
            "token_id",
            "outcome",
            "error_code",
            "args_digest",
            "latency_ms",
            "approval_id",
            "join_count",
            "question_id",
            "notification_id",
            "send_id",
            "artifact_id",
            "sha256",
            "size_bytes",
        }
    ),
}


def _server(
    *,
    audit: Any = None,
    runtime: Any = None,
    services: Any = None,
    **settings_overrides: Any,
) -> GatewayServer:
    """Build a ``GatewayServer`` bound to the ASGI-test port (no socket is opened)."""
    settings = make_settings(
        token_previous=TOKEN_PREVIOUS,
        rotation_grace_s=600,
        **settings_overrides,
    )
    return GatewayServer(
        settings=settings,
        services=services if services is not None else make_services(),
        runtime=runtime,
        clock=make_clock(),
        host="127.0.0.1",
        port=8790,
        audit=audit,
    )


def _headers(token: str | None) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _initialize() -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "0"},
            },
        }
    )


def _notify(message: str) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "notify_user", "arguments": {"message": message}},
        }
    )


def _status_call() -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_status", "arguments": {}},
        }
    )


async def test_provided_audit_hook_receives_auth_rotation_revocation_and_call_events() -> None:
    audit = RecordingAudit()
    server = _server(audit=audit)
    app = server.app
    authority = app.authority
    message = "Training finished with loss 0.412 after three epochs"

    transport = httpx2.ASGITransport(app=app, client=PEER)
    async with app.lifespan():
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8790"
        ) as http:
            refused = await http.post("/mcp", content=_initialize(), headers=_headers(WRONG_TOKEN))
            assert refused.status_code == 401
            assert refused.content == b'{"error":"unauthorized"}'

            init = await http.post("/mcp", content=_initialize(), headers=_headers(TOKEN))
            assert init.status_code == 200
            called = await http.post("/mcp", content=_notify(message), headers=_headers(TOKEN))
            assert called.status_code == 200
            assert called.json()["result"]["isError"] is False

    # Rotation/revocation are authority operations; both events must reach the sink.
    authority.rotate(current=TOKEN_PREVIOUS, previous=TOKEN, rotation_grace_s=600)
    authority.revoke()

    names = audit.names()
    for expected in (
        "gateway.auth_failed",
        "gateway.auth_ok",
        "gateway.call.audited",
        "gateway.token_rotated",
        "gateway.token_revoked",
    ):
        assert expected in names, f"{expected} never reached the audit hook"

    failed = audit.rows("gateway.auth_failed")[0]
    assert failed["token_id"] == token_id(WRONG_TOKEN)
    assert failed["reason"] == "mismatch"
    assert failed["peer"] == "127.0.0.1"

    accepted = [row for row in audit.rows("gateway.auth_ok") if row["token_id"] == token_id(TOKEN)]
    assert accepted
    assert accepted[-1]["reason"] == "ok"

    call = audit.rows("gateway.call.audited")[-1]
    assert call["tool"] == "notify_user"
    assert call["token_id"] == token_id(TOKEN)
    assert call["outcome"] == "ok"
    assert call["error_code"] is None
    assert str(call["notification_id"]).startswith("ntf_")

    rotated = audit.rows("gateway.token_rotated")[0]
    assert rotated["old_token_id"] == token_id(TOKEN)
    assert rotated["new_token_id"] == token_id(TOKEN_PREVIOUS)
    assert rotated["rotation_grace_s"] == 600

    revoked = audit.rows("gateway.token_revoked")[0]
    assert revoked["old_token_id"] == token_id(TOKEN)
    assert revoked["new_token_id"] == token_id(TOKEN_PREVIOUS)

    # Fields are ids/enums/counts/digests only — no token value, body or request path.
    for event, fields in audit.events:
        assert set(fields) <= _ALLOWED_FIELDS[event], f"{event} carried unexpected fields"
    everything = repr(audit.events)
    for secret in (TOKEN, TOKEN_PREVIOUS, WRONG_TOKEN, message):
        assert secret not in everything
    assert "/mcp" not in everything


async def test_an_injected_runtime_is_wired_to_the_server_audit_hook() -> None:
    services = make_services()
    runtime = make_runtime(services=services)
    audit = RecordingAudit()
    server = _server(audit=audit, runtime=runtime, services=services)
    app = server.app

    transport = httpx2.ASGITransport(app=app, client=PEER)
    async with app.lifespan():
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8790"
        ) as http:
            refused = await http.post("/mcp", content=_initialize(), headers=_headers(None))
            assert refused.status_code == 401
            status = await http.post("/mcp", content=_status_call(), headers=_headers(TOKEN))
            assert status.status_code == 200
            assert status.json()["result"]["isError"] is False

    assert "gateway.auth_failed" in audit.names()
    call = audit.rows("gateway.call.audited")[-1]
    assert call["tool"] == "get_status"
    assert call["outcome"] == "ok"


async def test_a_raising_audit_sink_never_breaks_auth_or_a_tool_call() -> None:
    seen: list[str] = []

    def sink(event: str, fields: object) -> None:
        seen.append(event)
        raise RuntimeError("audit sink down")

    server = _server(audit=sink)
    app = server.app

    transport = httpx2.ASGITransport(app=app, client=PEER)
    async with app.lifespan():
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8790"
        ) as http:
            refused = await http.post("/mcp", content=_initialize(), headers=_headers(None))
            assert refused.status_code == 401
            assert refused.content == b'{"error":"unauthorized"}'
            status = await http.post("/mcp", content=_status_call(), headers=_headers(TOKEN))
            assert status.status_code == 200
            assert status.json()["result"]["isError"] is False

    assert "gateway.auth_failed" in seen
    assert "gateway.call.audited" in seen


async def test_no_audit_hook_still_serves_normally() -> None:
    server = _server()
    app = server.app

    transport = httpx2.ASGITransport(app=app, client=PEER)
    async with app.lifespan():
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8790"
        ) as http:
            refused = await http.post("/mcp", content=_initialize(), headers=_headers(None))
            assert refused.status_code == 401
            status = await http.post("/mcp", content=_status_call(), headers=_headers(TOKEN))
            assert status.status_code == 200
            assert status.json()["result"]["isError"] is False
