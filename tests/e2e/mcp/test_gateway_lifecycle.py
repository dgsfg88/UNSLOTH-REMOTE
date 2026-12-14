"""Lifecycle, drain, bind refusal and log hygiene (§3.1.1, §3.2, §3.16).

These tests own the process-level guarantees: a taken port refuses to start with the
frozen typed error and never falls back, shutdown is idempotent and leaves no orphan
task, a draining listener answers ``503`` + ``Retry-After`` while a blocked call still
returns ``pending``, and no token, body or filesystem path reaches a log record.
"""

from __future__ import annotations

import asyncio
import json
import socket
from typing import Any

import httpx2
import pytest
from gateway_support import (
    TOKEN,
    FakeApprovalPort,
    auth_headers,
    call_body,
    capture_logs,
    initialize_body,
    json_headers,
    make_clock,
    make_services,
    make_settings,
    mcp_session,
    open_http,
    record_text,
    running_gateway,
)

from unsloth_remote.errors import GatewayBindError
from unsloth_remote.mcp.gateway_server import GatewayServer
from unsloth_remote.ports import ApprovalState

pytestmark = pytest.mark.e2e

#: A body canary: if this reaches a log line, a message body was logged.
CANARY = "P4-10-CANARY"
PATH_CANARY = "C:\\Users\\owner\\private\\checkpoint.pt"
WRONG_TOKEN = TOKEN[:-1] + "z"


def build_server(**overrides: Any) -> GatewayServer:
    """Build a server with the test settings, overridable per test."""
    settings = overrides.pop("settings", None) or make_settings()
    return GatewayServer(
        settings=settings,
        services=overrides.pop("services", None) or make_services(),
        clock=make_clock(),
        host=overrides.pop("host", "127.0.0.1"),
        port=overrides.pop("port", 0),
        **overrides,
    )


# --------------------------------------------------------------------------- #
# Bind refusal (§3.1.1, §3.4.2 rule 1)
# --------------------------------------------------------------------------- #


async def test_a_taken_port_raises_the_typed_error_and_never_falls_back() -> None:
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    taken = int(holder.getsockname()[1])
    server = build_server(port=taken)
    try:
        with pytest.raises(GatewayBindError) as raised:
            await server.start()
        assert raised.value.code == "gateway_bind_failed"
        assert raised.value.retryable is False
        assert str(taken) in raised.value.user_message
        assert server.running is False
        assert server.bound_port == taken  # no silent fallback to another port
    finally:
        await server.stop()  # idempotent even when start failed
        holder.close()


async def test_a_non_loopback_host_is_refused_before_any_bind() -> None:
    server = build_server(host="0.0.0.0")
    with pytest.raises(GatewayBindError):
        await server.start()
    assert server.running is False


async def test_a_missing_gateway_token_refuses_to_serve() -> None:
    """§3.17: a gateway without a token is a startup error, never a token-less server."""
    settings = make_settings(token=None)
    server = build_server(settings=settings)
    with pytest.raises(Exception) as raised:  # noqa: B017 - code asserted below
        await server.start()
    assert getattr(raised.value, "code", None) == "config_secret_missing"
    assert server.running is False


# --------------------------------------------------------------------------- #
# Start/stop (§3.2.1, §3.2.2)
# --------------------------------------------------------------------------- #


async def test_start_and_stop_are_idempotent_and_the_port_is_released() -> None:
    server = build_server()
    port = await server.start()
    try:
        assert await server.start() == port
        assert server.running is True
        named = [task for task in asyncio.all_tasks() if task.get_name() == "gateway-serve"]
        assert len(named) == 1
    finally:
        await server.stop()
    await server.stop()
    assert server.running is False

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", port))
    finally:
        probe.close()


async def test_no_gateway_task_survives_stop() -> None:
    before = {task.get_name() for task in asyncio.all_tasks()}
    server = build_server()
    await server.start()
    await server.stop()
    await asyncio.sleep(0)
    leftover = [
        task
        for task in asyncio.all_tasks()
        if task.get_name() == "gateway-serve" and not task.done()
    ]
    assert leftover == []
    assert {task.get_name() for task in asyncio.all_tasks()} - before == set()


async def test_a_second_start_on_the_same_object_serves_again() -> None:
    """D-1: ``start()`` after ``stop()`` rebuilds the run and serves; no ``SystemExit``."""
    server = build_server()
    first = await server.start()
    assert first != 0
    await server.stop()
    assert server.running is False
    second = 0
    try:
        try:
            second = await server.start()
        except SystemExit as exc:  # pragma: no cover - the D-1 regression guard
            pytest.fail(f"SystemExit({exc.code}) escaped GatewayServer.start()")
        assert server.running is True
        assert server.app.draining is False
        assert server.runtime.shutting_down is False
        assert server.registry.count() == 0
        async with httpx2.AsyncClient(
            base_url=f"http://127.0.0.1:{second}", timeout=10.0
        ) as client:
            health = await client.get("/healthz")
            initialized = await client.post(
                "/mcp",
                content=json.dumps(initialize_body()),
                headers=json_headers(),
            )
    finally:
        await server.stop()
    assert health.status_code == 200
    assert initialized.status_code == 200
    assert initialized.headers["mcp-session-id"].startswith("urms_")
    assert server.bound_port == second


async def test_a_released_port_can_be_reused_by_a_new_listener() -> None:
    first = build_server()
    port = await first.start()
    await first.stop()

    second = build_server(port=port)
    bound = await second.start()
    try:
        assert bound == port
        async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10.0) as client:
            health = await client.get("/healthz")
        assert health.status_code == 200
    finally:
        await second.stop()


# --------------------------------------------------------------------------- #
# Drain (§3.2.2)
# --------------------------------------------------------------------------- #


async def test_a_draining_gateway_refuses_new_requests_with_503_and_retry_after() -> None:
    async with running_gateway() as gateway:
        gateway.server.app.begin_drain()
        async with open_http(gateway) as client:
            refused = await client.post(
                "/mcp", content=json.dumps(initialize_body()), headers=json_headers()
            )
            health = await client.get("/healthz")
            closed = await client.request("DELETE", "/mcp")

    assert refused.status_code == 503
    assert refused.headers["retry-after"] == "10"
    assert refused.json() == {"error": "gateway_shutting_down"}
    # Readiness and session close keep working during the drain.
    assert health.status_code == 200
    assert closed.status_code == 204


async def test_shutdown_drains_a_blocked_call_into_pending_and_keeps_the_record() -> None:
    approval = FakeApprovalPort(block_timeout_s=30.0)
    async with running_gateway(services=make_services(approval=approval)) as gateway:
        async with open_http(gateway, read_timeout=30.0) as client:
            blocked = asyncio.create_task(
                client.post(
                    "/mcp",
                    content=json.dumps(
                        call_body(
                            "request_approval",
                            {
                                "action": "Delete 3 old checkpoints",
                                "summary": "Frees 12 GB.",
                                "timeout_s": 120,
                            },
                        )
                    ),
                    headers=json_headers(),
                )
            )
            await asyncio.wait_for(approval.presented_event.wait(), timeout=5.0)
            approval_id = approval.last_approval_id()

            await asyncio.wait_for(gateway.server.stop(), timeout=15.0)
            response = await asyncio.wait_for(blocked, timeout=10.0)

        payload = response.json()["result"]
        record = await gateway.services.approval.get(approval_id)
        assert record is not None

    assert response.status_code == 200
    assert payload["isError"] is False
    assert payload["structuredContent"]["status"] == "pending"
    assert payload["structuredContent"]["approval_id"] == approval_id
    assert record.state == "pending"  # the decision was never made, and nothing claims it
    assert approval.cancelled == []


async def test_a_decision_that_arrives_before_the_drain_wins() -> None:
    approval = FakeApprovalPort(block_timeout_s=30.0)
    async with running_gateway(services=make_services(approval=approval)) as gateway:
        async with open_http(gateway, read_timeout=30.0) as client:
            blocked = asyncio.create_task(
                client.post(
                    "/mcp",
                    content=json.dumps(
                        call_body(
                            "request_approval",
                            {"action": "Do the thing", "summary": "Because.", "timeout_s": 120},
                        )
                    ),
                    headers=json_headers(),
                )
            )
            await asyncio.wait_for(approval.presented_event.wait(), timeout=5.0)
            approval.decide(approval.last_approval_id(), ApprovalState.approved)
            response = await asyncio.wait_for(blocked, timeout=10.0)
            await gateway.server.stop()

    payload = response.json()["result"]
    assert payload["isError"] is False
    assert payload["structuredContent"]["status"] == "approved"


async def test_a_pending_approval_survives_a_gateway_restart_and_resumes() -> None:
    """§3.15: a new runtime over the same persisted service resolves a pending wait."""
    approval = FakeApprovalPort(block=False)
    services = make_services(approval=approval)
    settings = make_settings()
    clock = make_clock()

    async with running_gateway(settings=settings, services=services, clock=clock) as first:
        async with mcp_session(first) as session:
            pending = await session.call_tool(
                "request_approval",
                {"action": "Do the thing", "summary": "Because.", "timeout_s": 5},
            )
            structured = dict(pending.structured_content or {})
            approval_id = structured["approval_id"]

    approval.decide(approval_id, ApprovalState.approved)

    async with running_gateway(settings=settings, services=services, clock=clock) as second:
        async with mcp_session(second) as session:
            resumed = await session.call_tool("wait_for_approval", {"approval_id": approval_id})
            text = resumed.content[0].text
            resumed_structured = dict(resumed.structured_content or {})

    assert resumed.is_error is False
    assert text.startswith(f"Approved. approval_id {approval_id}")
    assert resumed_structured["status"] == "approved"
    assert resumed_structured["replay"] is True
    assert len(approval.presented) == 1, "restart must not send a second card"
    record = await services.approval.get(approval_id)
    assert record is not None
    assert record.state == "approved"


# --------------------------------------------------------------------------- #
# Log hygiene (§3.16: no token, no body, no path)
# --------------------------------------------------------------------------- #


async def test_no_token_no_body_and_no_path_reaches_a_log_record(
    capfd: pytest.CaptureFixture[str],
) -> None:
    """§3.16: the token, a message body and a filesystem path never reach a log line.

    Two sinks are inspected: the stdlib records (when the JSON pipeline is installed,
    our tree does not propagate to the root logger, so a handler is attached to
    ``unsloth_remote`` too) and the captured stdout/stderr (structlog's unconfigured
    default writes there). Third-party lines are included for the token and body
    assertions; the *path* assertion is narrowed to our own ``_event_name=`` records,
    because a client's own request log legitimately names the endpoint it called.
    """
    with capture_logs() as records:
        async with running_gateway() as gateway:
            async with open_http(gateway, token=WRONG_TOKEN) as client:
                await client.post(
                    "/mcp",
                    content=json.dumps(initialize_body()),
                    headers=json_headers(WRONG_TOKEN),
                )
            async with open_http(gateway) as client:
                await client.post(
                    "/mcp",
                    content=json.dumps(
                        call_body(
                            "notify_user",
                            {"message": f"{CANARY} wrote {PATH_CANARY}"},
                        )
                    ),
                    headers=json_headers(),
                )
    output = capfd.readouterr()
    stdlib_text = "\n".join(record_text(record) for record in records)
    everything = "\n".join([stdlib_text, output.out, output.err])
    our_lines = [
        line
        for line in (output.out + output.err).splitlines()
        if "_event_name=" in line or '"_event_name"' in line
    ]
    our_stdlib = [
        record_text(record) for record in records if record.name.startswith("unsloth_remote")
    ]

    assert "gateway.auth_failed" in everything  # the probe really exercised the path
    assert "gateway.started" in everything
    for secret in (TOKEN, WRONG_TOKEN):
        assert secret not in everything
    assert CANARY not in everything
    assert PATH_CANARY not in everything
    assert not any("/mcp" in line for line in our_lines), our_lines
    assert not any("/mcp" in line for line in our_stdlib), our_stdlib
    assert not any(PATH_CANARY in line for line in our_stdlib)


async def test_the_startup_record_states_the_bind_and_never_the_secret(
    capfd: pytest.CaptureFixture[str],
) -> None:
    with capture_logs() as records:
        async with running_gateway() as gateway:
            port = gateway.port
    output = capfd.readouterr()
    everything = "\n".join([*(record_text(record) for record in records), output.out, output.err])
    assert "gateway.started" in everything
    assert f"port={port}" in everything
    assert "host=127.0.0.1" in everything
    assert TOKEN not in everything


async def test_an_unauthenticated_delete_is_401_not_204() -> None:
    """The token check precedes the session-close path (§3.4.1)."""
    async with running_gateway() as gateway:
        async with open_http(gateway, token=None) as client:
            response = await client.request(
                "DELETE", "/mcp", headers={"Mcp-Session-Id": "urms_" + "0" * 32}
            )
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_healthz_stays_untokened_while_a_token_is_required_everywhere_else() -> None:
    async with running_gateway() as gateway:
        async with open_http(gateway, token=None) as client:
            health = await client.get("/healthz")
            unauthorized = await client.post(
                "/mcp",
                content=json.dumps(initialize_body()),
                headers={"Content-Type": "application/json"},
            )
    assert health.status_code == 200
    assert unauthorized.status_code == 401
    assert TOKEN not in health.text
    assert "Bearer" not in health.text


async def test_authorization_header_is_required_even_with_a_hostile_body() -> None:
    """No token ⇒ 401, and the body is never parsed for a JSON-RPC error."""
    async with running_gateway() as gateway:
        async with open_http(gateway, token=None) as client:
            response = await client.post(
                "/mcp",
                content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
                headers={"Content-Type": "application/json", **auth_headers(None)},
            )
    assert response.status_code == 401
    assert response.content == b'{"error":"unauthorized"}'
