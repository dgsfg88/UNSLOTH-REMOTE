"""Discovery through a real MCP client (§3.3.3, §3.5, §3.7, H-4).

``initialize`` and ``tools/list`` are the two calls Studio makes inside an 8 s probe
budget, and a failure costs the owner all seven tools for 60 s. These tests therefore use
the real ``mcp`` streamable-HTTP client over a real loopback listener and assert the
frozen payload **and** the availability properties: static (no port I/O), constant-time
and exempt from every volume control. The last test also closes **O-1** — whether the
SDK tolerates ``405`` on the server-initiated ``GET`` stream.
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx2
import pytest
from gateway_support import (
    TOKEN,
    auth_headers,
    call_body,
    initialize_body,
    json_headers,
    mcp_session,
    open_http,
    running_gateway,
)
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from unsloth_remote.mcp import catalog

pytestmark = pytest.mark.e2e

#: The Studio probe budget (§3.3.3): a discovery failure costs a 60 s cool-off.
STUDIO_PROBE_BUDGET_S = 8.0

#: The frozen capability set: tools only, no listChanged notifications (§3.3.3).
FROZEN_CAPABILITIES = {"tools": {"listChanged": False}}


async def test_a_real_client_initializes_and_lists_exactly_the_seven_frozen_tools() -> None:
    async with running_gateway() as gateway:
        async with mcp_session(gateway) as session:
            listed = await session.list_tools()
            info = session.initialize_result

    assert [tool.name for tool in listed.tools] == list(catalog.TOOL_NAMES)
    assert listed.next_cursor is None
    assert info is not None
    assert info.server_info.name == "unsloth-remote-gateway"
    assert info.server_info.version == gateway.server.version
    assert info.capabilities.tools is not None
    assert info.capabilities.resources is None
    assert info.capabilities.prompts is None
    assert info.capabilities.logging is None


async def test_every_tool_reports_the_frozen_description_schema_and_meta() -> None:
    async with running_gateway() as gateway:
        async with mcp_session(gateway) as session:
            listed = await session.list_tools()

    for tool in listed.tools:
        assert tool.description == catalog.DESCRIPTIONS[tool.name], tool.name
        assert dict(tool.input_schema) == dict(catalog.SCHEMAS[tool.name]), tool.name
        assert tool.meta == {"ui": {"visibility": ["model"]}}, tool.name
        # §3.7: flat schemas only — Studio forwards them verbatim to llama.cpp.
        encoded = json.dumps(tool.input_schema)
        assert "$ref" not in encoded
        assert "anyOf" not in encoded
        assert tool.input_schema.get("additionalProperties") is False, tool.name


async def test_the_wire_payload_uses_the_underscored_meta_key_and_the_frozen_caps() -> None:
    """The `_meta` alias is what Studio reads; a `meta` field would be invisible to it."""
    async with running_gateway() as gateway:
        async with open_http(gateway) as client:
            init = await client.post(
                "/mcp", content=json.dumps(initialize_body()), headers=json_headers()
            )
            session_id = init.headers["mcp-session-id"]
            listing = await client.post(
                "/mcp",
                content=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                headers={**json_headers(), "Mcp-Session-Id": session_id},
            )

    assert init.status_code == 200
    assert init.json()["result"]["capabilities"] == FROZEN_CAPABILITIES
    assert session_id.startswith("urms_")
    assert len(session_id) == len("urms_") + 32

    tools = listing.json()["result"]["tools"]
    assert [tool["name"] for tool in tools] == list(catalog.TOOL_NAMES)
    for tool in tools:
        assert tool["_meta"] == {"ui": {"visibility": ["model"]}}
        assert "meta" not in tool
        assert tool["inputSchema"]["additionalProperties"] is False


async def test_prompts_and_resources_families_are_method_not_found() -> None:
    async with running_gateway() as gateway:
        async with open_http(gateway) as client:
            answers = {
                method: await client.post(
                    "/mcp",
                    content=json.dumps({"jsonrpc": "2.0", "id": 9, "method": method}),
                    headers=json_headers(),
                )
                for method in ("prompts/list", "resources/list", "resources/templates/list")
            }

    for method, response in answers.items():
        assert response.status_code == 200
        assert response.json()["error"]["code"] == -32601, method


async def test_discovery_touches_no_port_and_no_state() -> None:
    """§3.3.3: answered from constants — no port call, no record, byte-identical repeat."""
    async with running_gateway() as gateway:
        async with mcp_session(gateway) as session:
            first = await session.list_tools()
            second = await session.list_tools()

        ports_untouched = {
            "status": gateway.services.status.calls,
            "notification": len(gateway.services.notification.requests),
            "approval": len(gateway.services.approval.presented),
            "question": len(gateway.services.question.presented),
            "artifact": len(gateway.services.artifact.calls),
        }
        state_empty = (
            gateway.services.approval.records == () and gateway.services.question.records == ()
        )

        # Control: the fakes do observe a real call, so the zeros above are meaningful.
        async with mcp_session(gateway) as control:
            await control.call_tool("get_status", {})
        status_after_call = gateway.services.status.calls

    assert ports_untouched == {
        "status": 0,
        "notification": 0,
        "approval": 0,
        "question": 0,
        "artifact": 0,
    }
    assert state_empty is True
    assert status_after_call == 1
    assert [tool.model_dump() for tool in first.tools] == [
        tool.model_dump() for tool in second.tools
    ]


async def test_discovery_fits_the_studio_probe_budget() -> None:
    """§3.3.3: ``initialize`` + ``tools/list`` well inside the 8 s probe; warm ≤ 1 s."""
    async with running_gateway() as gateway:
        start = time.perf_counter()
        async with mcp_session(gateway) as session:
            cold = time.perf_counter() - start
            warm_start = time.perf_counter()
            await session.list_tools()
            warm = time.perf_counter() - warm_start

    assert cold < STUDIO_PROBE_BUDGET_S
    assert warm < 1.0


async def test_discovery_is_exempt_from_every_volume_control() -> None:
    """H-4: no ``429`` for ``initialize``/``tools/list``, even past the global limit."""
    async with running_gateway() as gateway:
        async with open_http(gateway) as client:
            statuses: list[int] = []
            for index in range(130):
                response = await client.post(
                    "/mcp",
                    content=json.dumps({"jsonrpc": "2.0", "id": index, "method": "tools/list"}),
                    headers=json_headers(),
                )
                statuses.append(response.status_code)
            initializes = [
                (
                    await client.post(
                        "/mcp",
                        content=json.dumps(initialize_body(index)),
                        headers=json_headers(),
                    )
                ).status_code
                for index in range(10)
            ]

    assert set(statuses) == {200}
    assert set(initializes) == {200}
    # The per-tool window is untouched by discovery: a normal call is still admitted.
    async with running_gateway() as gateway:
        async with mcp_session(gateway) as session:
            result = await session.call_tool("get_status", {})
    assert result.is_error is False


async def test_tools_list_still_answers_while_a_tool_call_is_blocked() -> None:
    """H-4/SR-15: a blocked approval must not lock discovery (no lock across the wait)."""
    async with running_gateway() as gateway:
        async with open_http(gateway, read_timeout=30.0) as client:
            blocked = asyncio.create_task(
                client.post(
                    "/mcp",
                    content=json.dumps(
                        call_body(
                            "request_approval",
                            {"action": "Do the long thing", "summary": "Waits.", "timeout_s": 30},
                        )
                    ),
                    headers=json_headers(),
                )
            )
            await asyncio.wait_for(gateway.services.approval.presented_event.wait(), timeout=5.0)
            start = time.perf_counter()
            listing = await client.post(
                "/mcp",
                content=json.dumps({"jsonrpc": "2.0", "id": 50, "method": "tools/list"}),
                headers=json_headers(),
            )
            elapsed = time.perf_counter() - start
            gateway.services.approval.decide(gateway.services.approval.last_approval_id())
            blocked_result = await blocked

    assert listing.status_code == 200
    assert len(listing.json()["result"]["tools"]) == 7
    assert elapsed < 1.0
    assert blocked_result.json()["result"]["structuredContent"]["status"] == "approved"


async def test_a_second_session_sees_the_same_catalogue_and_no_session_state() -> None:
    """Sessions are serialization only (§3.2.4): a second client sees the same seven."""
    async with running_gateway() as gateway:
        async with mcp_session(gateway) as first:
            first_names = [tool.name for tool in (await first.list_tools()).tools]
        async with mcp_session(gateway) as second:
            second_names = [tool.name for tool in (await second.list_tools()).tools]

    assert first_names == second_names == list(catalog.TOOL_NAMES)
    assert TOKEN not in json.dumps(first_names)


async def test_o1_the_real_client_tolerates_405_on_the_server_initiated_get_stream() -> None:
    """O-1: ``405`` on ``GET /mcp`` costs nothing functionally with SDK 2.3.0.

    Measured behaviour (deliberately time-based: the SDK's retry delay is 1 s): the
    client opens the server-initiated stream after ``notifications/initialized``, gets
    ``405``, treats it as a stream failure and retries once — ``MAX_RECONNECTION_ATTEMPTS
    = 2`` — before giving up. It never fails the session, so the SSE fallback the
    interface holds in reserve is **not** needed.
    """
    seen: list[str] = []

    async def record(request: httpx2.Request) -> None:
        seen.append(request.method)

    async with running_gateway() as gateway:
        async with httpx2.AsyncClient(
            base_url=gateway.base_url,
            headers=auth_headers(),
            timeout=30.0,
            event_hooks={"request": [record]},
        ) as http:
            async with streamable_http_client(gateway.mcp_url, http_client=http) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    await session.list_tools()
                    await asyncio.sleep(1.3)  # let the SDK's one retry happen
                    result = await session.call_tool("get_status", {})

    assert result.is_error is False
    assert seen.count("GET") >= 1, "the client did try the server-initiated stream"
    assert seen.count("GET") <= 2, "405 must not become an unbounded retry loop"
    assert seen.count("POST") >= 3
    assert seen.count("DELETE") <= 1
