"""Restart semantics of :class:`GatewayServer` (D-1, P4-10 follow-up).

The SDK's streamable-HTTP session manager may only be run **once per instance**; a second
``start()`` after ``stop()`` therefore has to rebuild the MCP server, the session manager
and the ASGI wrapper. Worse, uvicorn turns a failing lifespan into ``sys.exit(3)``, so a
library call would kill the process. These tests pin both halves of the fix at unit
speed: the rebuild (through :class:`~unsloth_remote.mcp.sessions.SessionRegistry`) and the
`SystemExit` → typed-error conversion, without opening a socket to a live client.

The end-to-end restart (real listener, HTTP after the second bind, port reuse) lives in
``tests/integration/mcp/test_gateway_server.py``.
"""

from __future__ import annotations

import socket
from typing import Any

import pytest
import uvicorn
from mcp_support import make_clock, make_services, make_settings

from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.mcp.gateway_server import GatewayServer
from unsloth_remote.mcp.sessions import SessionRegistry
from unsloth_remote.monitoring.ids import SequenceIdGenerator


def _build_server(**overrides: Any) -> GatewayServer:
    """Build a server on an ephemeral loopback port."""
    return GatewayServer(
        settings=overrides.pop("settings", None) or make_settings(),
        services=overrides.pop("services", None) or make_services(),
        clock=overrides.pop("clock", None) or make_clock(),
        host=overrides.pop("host", "127.0.0.1"),
        port=overrides.pop("port", 0),
        **overrides,
    )


def test_a_session_table_can_be_cleared_for_a_restart() -> None:
    """D-1: a restart must not inherit live sessions (they are not persisted, §3.2.4)."""
    clock = make_clock()
    registry = SessionRegistry(max_sessions=4, idle_s=60.0, clock=clock, ids=SequenceIdGenerator())
    first, _ = registry.acquire(None, is_initialize=True)
    second, _ = registry.acquire(None, is_initialize=True)
    assert registry.count() == 2
    registry.reset()
    assert registry.count() == 0
    # A pre-restart id is then simply unknown, and H-2 says that is tolerated.
    again, minted = registry.acquire(first, is_initialize=False)
    assert minted is True
    assert again not in {first, second}
    assert registry.count() == 1


def test_reset_is_idempotent_and_keeps_in_flight_tolerance() -> None:
    clock = make_clock()
    registry = SessionRegistry(max_sessions=2, idle_s=60.0, clock=clock, ids=SequenceIdGenerator())
    session_id, _ = registry.acquire(None, is_initialize=True)
    registry.begin(session_id)
    registry.reset()
    registry.begin(session_id)  # unknown after the reset: ignored, never raises
    registry.end(session_id)
    assert registry.count() == 0


async def test_uvicorn_system_exit_is_converted_to_a_typed_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-1: ``sys.exit(3)`` from uvicorn's failed lifespan must never escape ``start``."""
    captured: dict[str, socket.socket] = {}

    async def failing_startup(self: uvicorn.Server, sockets: Any = None) -> None:
        captured["sock"] = sockets[0]
        raise SystemExit(3)

    monkeypatch.setattr(uvicorn.Server, "startup", failing_startup)
    server = _build_server()
    with pytest.raises(UnslothRemoteError) as raised:
        await server.start()

    assert raised.value.code == "internal"
    assert raised.value.retryable is True
    assert "3" in raised.value.message
    assert server.running is False
    assert captured["sock"].fileno() == -1  # the bound socket was closed, not leaked
    assert server.app is not None  # a fresh app can still be built for the retry
    await server.stop()  # idempotent after a failed start


async def test_a_failed_start_can_be_retried_without_a_stale_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a failed start the object is ready for another attempt (no half state)."""
    calls: list[int] = []

    async def failing_startup(self: uvicorn.Server, sockets: Any = None) -> None:
        calls.append(1)
        raise SystemExit(3)

    monkeypatch.setattr(uvicorn.Server, "startup", failing_startup)
    server = _build_server()
    with pytest.raises(UnslothRemoteError):
        await server.start()
    with pytest.raises(UnslothRemoteError):
        await server.start()
    assert len(calls) == 2
    assert server.running is False
    await server.stop()
