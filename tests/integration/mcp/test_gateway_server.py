"""The real listener: bind, serve, drain and shut down (§3.1.1, §3.2.1, §3.2.2).

These are the only gateway tests that open a socket. They bind ``127.0.0.1:0`` (an
ephemeral port, so a developer machine never collides with a real run), talk HTTP over
TCP to the same ASGI application the other tests use, and assert the two lifecycle
guarantees the brief singles out: a taken port raises the frozen typed
:class:`~unsloth_remote.errors.GatewayBindError` with no fallback, and shutdown drains a
blocked tool call into a ``pending`` result without leaving an orphan task.
"""

from __future__ import annotations

import asyncio
import json
import socket
from typing import Any

import httpx2
import pytest
from mcp_support import (
    TOKEN,
    FakeApprovalPort,
    make_clock,
    make_runtime,
    make_services,
    make_settings,
)

from unsloth_remote.errors import GatewayBindError
from unsloth_remote.mcp.gateway_server import GatewayServer
from unsloth_remote.ports import ApprovalState


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


def _initialize() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0"},
        },
    }


def _call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def _build_server(**overrides: Any) -> GatewayServer:
    """Build a server on an ephemeral loopback port, overridable per test."""
    settings = overrides.pop("settings", None) or make_settings()
    return GatewayServer(
        settings=settings,
        services=overrides.pop("services", None) or make_services(),
        clock=overrides.pop("clock", None) or make_clock(),
        host=overrides.pop("host", "127.0.0.1"),
        port=overrides.pop("port", 0),
        **overrides,
    )


async def test_the_server_binds_the_loopback_and_serves_the_full_surface() -> None:
    server = _build_server()
    port = await server.start()
    try:
        assert 1 <= port <= 65535
        assert server.bound_port == port
        assert server.running is True
        async with httpx2.AsyncClient(timeout=10.0) as client:
            health = await client.get(f"http://127.0.0.1:{port}/healthz")
            assert health.status_code == 200
            assert health.json()["tools"] == 6

            init = await client.post(
                f"http://127.0.0.1:{port}/mcp",
                content=json.dumps(_initialize()),
                headers={**_auth(), "Content-Type": "application/json"},
            )
            assert init.status_code == 200
            assert init.headers["mcp-session-id"].startswith("urms_")

            unauthorized = await client.post(
                f"http://127.0.0.1:{port}/mcp",
                content=json.dumps(_initialize()),
                headers={"Content-Type": "application/json"},
            )
            assert unauthorized.status_code == 401
            assert unauthorized.content == b'{"error":"unauthorized"}'

            get_stream = await client.get(f"http://127.0.0.1:{port}/mcp", headers=_auth())
            assert get_stream.status_code == 405
            assert get_stream.headers["allow"] == "POST, DELETE"

            closed = await client.delete(
                f"http://127.0.0.1:{port}/mcp",
                headers={**_auth(), "Mcp-Session-Id": "urms_" + "0" * 32},
            )
            assert closed.status_code == 204
    finally:
        await server.stop()
    assert server.running is False


async def test_a_taken_port_raises_the_typed_bind_error_and_never_falls_back() -> None:
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    taken = int(holder.getsockname()[1])
    try:
        server = GatewayServer(
            settings=make_settings(),
            services=make_services(),
            clock=make_clock(),
            host="127.0.0.1",
            port=taken,
        )
        with pytest.raises(GatewayBindError) as raised:
            await server.start()
        assert raised.value.code == "gateway_bind_failed"
        assert str(taken) in raised.value.user_message
        assert server.running is False
    finally:
        holder.close()


async def test_a_non_loopback_host_is_refused_before_binding() -> None:
    server = GatewayServer(
        settings=make_settings(),
        services=make_services(),
        clock=make_clock(),
        host="0.0.0.0",
        port=0,
    )
    with pytest.raises(GatewayBindError):
        await server.start()
    assert server.running is False


async def test_stop_is_idempotent_and_releases_the_port() -> None:
    server = _build_server()
    port = await server.start()
    await server.stop()
    await server.stop()
    assert server.running is False

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", port))
    finally:
        probe.close()


async def test_start_is_idempotent_while_running() -> None:
    server = _build_server()
    port = await server.start()
    try:
        assert await server.start() == port
    finally:
        await server.stop()


async def test_shutdown_drains_a_blocked_call_into_a_pending_result() -> None:
    """§3.2.2: a blocked tool call returns ``pending`` within the grace, never a 500."""
    approval = FakeApprovalPort()
    runtime = make_runtime(services=make_services(approval=approval))
    server = _build_server(runtime=runtime)
    port = await server.start()

    async with httpx2.AsyncClient(timeout=30.0) as client:
        blocked = asyncio.create_task(
            client.post(
                f"http://127.0.0.1:{port}/mcp",
                content=json.dumps(
                    _call(
                        "request_approval",
                        {
                            "action": "Delete 3 old checkpoints",
                            "summary": "Frees 12 GB.",
                            "timeout_s": 60,
                        },
                    )
                ),
                headers={**_auth(), "Content-Type": "application/json"},
            )
        )
        await asyncio.wait_for(approval.presented_event.wait(), timeout=5.0)

        await asyncio.wait_for(server.stop(), timeout=15.0)
        response = await asyncio.wait_for(blocked, timeout=5.0)

    assert response.status_code == 200
    payload = response.json()["result"]
    assert payload["isError"] is False
    assert payload["structuredContent"]["status"] == "pending"
    assert payload["structuredContent"]["approval_id"].startswith("apr_")
    # The decision was never made, so nothing may claim it was.
    assert approval.cancelled == []


async def test_no_gateway_task_survives_stop() -> None:
    before = {task.get_name() for task in asyncio.all_tasks()}
    server = _build_server()
    await server.start()
    named = [task for task in asyncio.all_tasks() if task.get_name() == "gateway-serve"]
    assert len(named) == 1
    await server.stop()
    await asyncio.sleep(0)
    leftover = [
        task
        for task in asyncio.all_tasks()
        if task.get_name() == "gateway-serve" and not task.done()
    ]
    assert leftover == []
    assert {task.get_name() for task in asyncio.all_tasks()} - before == set()


async def test_a_decided_approval_survives_the_shutdown_path() -> None:
    """The decision wins if the owner answers before the drain starts."""
    approval = FakeApprovalPort()
    runtime = make_runtime(services=make_services(approval=approval))
    server = _build_server(runtime=runtime)
    port = await server.start()

    async with httpx2.AsyncClient(timeout=30.0) as client:
        blocked = asyncio.create_task(
            client.post(
                f"http://127.0.0.1:{port}/mcp",
                content=json.dumps(
                    _call(
                        "request_approval",
                        {"action": "Do the thing", "summary": "Because.", "timeout_s": 60},
                    )
                ),
                headers={**_auth(), "Content-Type": "application/json"},
            )
        )
        await asyncio.wait_for(approval.presented_event.wait(), timeout=5.0)
        approval.decide(approval.last_approval_id(), ApprovalState.approved)
        response = await asyncio.wait_for(blocked, timeout=5.0)
        await server.stop()

    payload = response.json()["result"]
    assert payload["isError"] is False
    assert payload["structuredContent"]["status"] == "approved"


# --------------------------------------------------------------------------- #
# Restart (D-1): start -> stop -> start must serve again, never SystemExit.
# --------------------------------------------------------------------------- #


async def _assert_serving(port: int) -> None:
    """Assert the listener on ``port`` answers health, discovery and a tool call."""
    async with httpx2.AsyncClient(timeout=10.0) as client:
        health = await client.get(f"http://127.0.0.1:{port}/healthz")
        init = await client.post(
            f"http://127.0.0.1:{port}/mcp",
            content=json.dumps(_initialize()),
            headers={**_auth(), "Content-Type": "application/json"},
        )
        status = await client.post(
            f"http://127.0.0.1:{port}/mcp",
            content=json.dumps(_call("get_status", {})),
            headers={**_auth(), "Content-Type": "application/json"},
        )
    assert health.status_code == 200
    assert health.json()["tools"] == 6
    assert init.status_code == 200
    assert init.headers["mcp-session-id"].startswith("urms_")
    assert status.status_code == 200
    assert status.json()["result"]["isError"] is False


async def test_start_stop_start_serves_again_with_no_system_exit() -> None:
    """D-1: the SDK session manager may run once per instance; a re-start must rebuild it."""
    server = _build_server()
    first = await server.start()
    await _assert_serving(first)
    await server.stop()
    assert server.running is False
    assert server.bound_port == first  # kept for reporting only

    second = await server.start()
    try:
        assert isinstance(second, int) and second > 0
        assert server.running is True
        # Per-run state is fresh: nothing is draining and no session survived.
        assert server.app.draining is False
        assert server.runtime.shutting_down is False
        assert server.registry.count() == 0
        await _assert_serving(second)
    finally:
        await server.stop()

    assert server.running is False
    named = [
        task
        for task in asyncio.all_tasks()
        if task.get_name() == "gateway-serve" and not task.done()
    ]
    assert named == []
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", second))
    finally:
        probe.close()


async def test_a_restart_rebinds_the_same_configured_port() -> None:
    """Port reuse across a restart, for the fixed 8790 deployment."""
    scout = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    scout.bind(("127.0.0.1", 0))
    port = int(scout.getsockname()[1])
    scout.close()

    server = _build_server(port=port)
    assert await server.start() == port
    await _assert_serving(port)
    await server.stop()
    assert await server.start() == port
    try:
        await _assert_serving(port)
    finally:
        await server.stop()


async def test_a_restarted_gateway_blocks_again_on_a_new_approval() -> None:
    """The shutdown signal is reset, so a blocked call after a restart really blocks."""
    approval = FakeApprovalPort()
    runtime = make_runtime(services=make_services(approval=approval))
    server = _build_server(runtime=runtime)
    port = await server.start()
    await server.stop()

    port = await server.start()
    try:
        async with httpx2.AsyncClient(timeout=30.0) as client:
            blocked = asyncio.create_task(
                client.post(
                    f"http://127.0.0.1:{port}/mcp",
                    content=json.dumps(
                        _call(
                            "request_approval",
                            {"action": "Do the thing", "summary": "Because.", "timeout_s": 60},
                        )
                    ),
                    headers={**_auth(), "Content-Type": "application/json"},
                )
            )
            await asyncio.wait_for(approval.presented_event.wait(), timeout=5.0)
            # It blocked (a call after a *failed* reset would have returned pending at
            # once), so the decision is what resolves it.
            approval.decide(approval.last_approval_id(), ApprovalState.approved)
            response = await asyncio.wait_for(blocked, timeout=5.0)
    finally:
        await server.stop()

    payload = response.json()["result"]
    assert payload["isError"] is False
    assert payload["structuredContent"]["status"] == "approved"
