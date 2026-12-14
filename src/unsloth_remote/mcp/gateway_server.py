"""The loopback streamable-HTTP MCP gateway server (P4-8).

Three layers, each with one job:

``GatewayMCPServer``
    An :class:`mcp.server.mcpserver.MCPServer` whose tools are the frozen seven. It
    overrides ``list_tools`` and ``call_tool`` so discovery is served from the static
    catalogue (§3.3.3) and a call is dispatched through :class:`GatewayRuntime` — the
    SDK's own argument model and tool manager are bypassed, because the frozen schemas
    of §3.7 and the ``invalid_argument``/``isError`` result shapes are the contract, not
    a derived model.

``GatewayApp``
    A small outer ASGI application that owns everything the SDK must not: the ordered
    guard chain of §3.4.2 (peer, ``Host``, ``Origin``), the bearer token check
    (§3.4.1), ``GET /healthz`` (§3.2.3), ``GET /mcp`` → ``405`` with ``Allow``,
    ``DELETE /mcp`` → ``204`` for any session, the 256 KiB body cap, the drain window
    (``503 gateway_shutting_down``), the session table of §3.2.4, and the rule that
    **no code path answers 404 on the MCP path** (H-2: Studio would replay the call).

``GatewayServer``
    The lifecycle: bind ``127.0.0.1:8790`` ourselves so a taken port raises the frozen
    typed :class:`~unsloth_remote.errors.GatewayBindError` (never a fallback port),
    drive ``uvicorn.Server`` directly, drain in-flight calls for up to 10 s and shut
    down without leaving an orphan task.

Transport choices and why:

* ``stateless_http=True`` + our own session table. The SDK's stateful manager answers
  ``404`` for an unknown session and ``503`` at its own session cap; both are forbidden
  here (§3.2.4). In stateless mode every POST is handled independently, so a session is
  exactly what the contract says it is — serialization and audit correlation — and the
  runtime is free to mint and evict ids without ever failing a request.
* ``json_response=True``: Studio accepts JSON or SSE, and we never send a
  server-initiated message, so there is no stream to keep open (§3.3.1).
* ``transport_security`` with an empty origin allowlist: the SDK independently rejects
  any ``Origin`` and any non-loopback ``Host``, as defence in depth behind our guards.
* ``proxy_headers=False``: ``X-Forwarded-For``/``Forwarded`` must be ignored entirely
  (§3.4.2 rule 5) — uvicorn's default would rewrite the peer from them.
* ``access_log=False`` and no ``server`` header: no request path ever reaches a log
  record, and no version banner is advertised.
"""

from __future__ import annotations

import asyncio
import contextvars
import ipaddress
import json
import socket
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Any, Final

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_PARAMS, CallToolResult, TextContent
from mcp_types import Tool as WireTool
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

import unsloth_remote
from unsloth_remote.config import GatewaySettings
from unsloth_remote.errors import GatewayBindError, error_for
from unsloth_remote.monitoring.clock import SystemClock
from unsloth_remote.monitoring.ids import SystemIdGenerator
from unsloth_remote.monitoring.logging import ComponentLogger, get_logger
from unsloth_remote.ports import Clock, IdGenerator

from . import catalog
from .gateway_auth import AuditHook, GatewayTokenAuthority
from .gateway_tools import GatewayRuntime, UnknownToolError
from .services import GatewayServices
from .sessions import SessionLimitError, SessionRegistry

__all__ = [
    "DRAIN_GRACE_S",
    "GATEWAY_NAME",
    "HEALTH_PATH",
    "MCP_PATH",
    "GatewayApp",
    "GatewayMCPServer",
    "GatewayServer",
    "build_gateway_server",
]

_LOG: Final[ComponentLogger] = get_logger("mcp")

#: The one listener path Studio registers (``http://127.0.0.1:8790/mcp``, §3.1).
MCP_PATH: Final[str] = "/mcp"

#: Operational readiness, our own scripts only (§3.2.3).
HEALTH_PATH: Final[str] = "/healthz"

#: Advertised MCP server name (Studio shows it as the external server's title).
GATEWAY_NAME: Final[str] = "unsloth-remote-gateway"

#: §3.2.2: in-flight requests get a bounded 10 s grace on shutdown.
DRAIN_GRACE_S: Final[float] = 10.0

#: The only host the gateway may bind, and the only loopback literal Studio registers.
LOOPBACK_HOST: Final[str] = "127.0.0.1"

#: Host-header allowlist entries are built from the serving port (§3.4.2 rule 3).
_ALLOWED_HOSTNAMES: Final[tuple[str, ...]] = ("127.0.0.1", "localhost")

#: ``Allow`` header for ``/mcp`` (§3.3.1): POST carries JSON-RPC, DELETE ends a session.
_ALLOW_MCP: Final[str] = "POST, DELETE"

#: Retry hint for the retryable transport refusals (§3.14.1).
_DRAIN_RETRY_S: Final[int] = 10
_SESSION_RETRY_S: Final[int] = 5


@dataclass(frozen=True, slots=True)
class _CallContext:
    """Per-request correlation for :meth:`GatewayMCPServer.call_tool` (§3.12).

    It travels in a :class:`contextvars.ContextVar` because the SDK's tool handler is
    invoked from a task the ASGI layer starts; context variables are copied into that
    task, and in stateless mode every request gets a fresh one, so a session id can
    never leak between requests.
    """

    session_id: str | None
    token_id: str | None


_CALL_CONTEXT: Final[contextvars.ContextVar[_CallContext | None]] = contextvars.ContextVar(
    "unsloth_remote_mcp_call", default=None
)


# --------------------------------------------------------------------------- #
# The MCP server: static discovery, controlled dispatch
# --------------------------------------------------------------------------- #


class GatewayMCPServer(MCPServer):
    """The seven-tool MCP server behind :class:`GatewayApp` (§3.5, §3.3.3).

    Args:
        runtime: the tool implementation seam.
        version: the gateway version advertised on ``initialize``.

    Failure modes: :class:`ValueError` from the SDK for an invalid server name; a tool
    call never raises for a domain outcome (see :meth:`call_tool`).
    """

    def __init__(self, *, runtime: GatewayRuntime, version: str) -> None:
        """Build the server and keep the runtime. Failure modes: none."""
        super().__init__(
            name=GATEWAY_NAME,
            version=version,
            instructions=(
                "Communication tools for the owner of this machine: notify, request an "
                "approval, wait for one, ask a question, send a stored artifact, read "
                "status, or send a regular file inside an owner-configured workspace "
                "root. They cannot run commands or change models; no tool accepts an "
                "arbitrary path."
            ),
            # No `subscriptions/listen` stream: we never send a server-initiated message.
            subscriptions=False,
        )
        self._runtime = runtime
        _restrict_to_tools(self)

    async def list_tools(self) -> list[WireTool]:
        """Return the frozen seven-tool catalogue (§3.7).

        Inputs: none. Outputs: a shallow copy of
        :data:`unsloth_remote.mcp.catalog.TOOLS` — constants, so there is no database
        query, no config re-read, no file stat, no network call and no lock on this
        path (§3.3.3, H-4).
        Failure modes: none.
        """
        return list(catalog.TOOLS)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Any = None,
    ) -> CallToolResult:
        """Dispatch one ``tools/call`` through the gateway runtime (§3.6.1).

        Args:
            name: the tool name from the JSON-RPC request.
            arguments: the raw argument object.
            context: the SDK's request context; unused, because nothing here needs a
                client capability (no sampling, no elicitation, no roots).

        Returns:
            A ``CallToolResult`` carrying the model-facing text block and the
            ``structuredContent`` machine truth; ``is_error`` is set only when nothing
            was delivered and nothing can be concluded.

        Failure modes: raises :class:`mcp.shared.exceptions.MCPError` with ``-32602`` for
        a name outside the closed seven (an unknown tool is a protocol error, never an
        ``isError`` result the model could probe with), and lets the SDK convert any
        unexpected exception into a logged, generic failure.
        """
        call = _CALL_CONTEXT.get() or _CallContext(session_id=None, token_id=None)
        try:
            result = await self._runtime.call_tool(
                name,
                arguments,
                session_id=call.session_id,
                token_id=call.token_id,
            )
        except UnknownToolError as exc:
            raise MCPError(INVALID_PARAMS, "Unknown tool") from exc
        return CallToolResult(
            content=[TextContent(type="text", text=result.text)],
            structured_content=dict(result.structured),
            is_error=result.is_error,
        )


# --------------------------------------------------------------------------- #
# The outer ASGI application: guards, auth, health, routing, limits
# --------------------------------------------------------------------------- #


class GatewayApp:
    """The ASGI surface of the gateway: guards first, then the MCP transport.

    Args:
        settings: the ``gateway.*`` block (port, path, body cap, session table).
        runtime: the tool runtime (holds the shutdown signal for blocked calls).
        authority: the bearer-token authority.
        registry: the MCP session table.
        inner: the SDK's streamable-HTTP application.
        clock: the process clock (uptime and idle expiry).
        version: the gateway version reported by ``/healthz``.
        started_mono: the monotonic reading taken when the listener bound.
        port: the port the wrapper expects in ``Host``; must match the bound port.
        readiness: optional callable reporting whether tool calls can be persisted;
            ``False`` makes ``/healthz`` answer ``503`` with ``reason: storage``
            (§3.2.3). Defaults to always ready.
        logger: an optional component logger.

    Failure modes: none at construction. :meth:`__call__` never raises for a rejected
    request; every rejection is a JSON body with the frozen shape.
    """

    def __init__(
        self,
        *,
        settings: GatewaySettings,
        runtime: GatewayRuntime,
        authority: GatewayTokenAuthority,
        registry: SessionRegistry,
        inner: ASGIApp,
        clock: Clock,
        version: str,
        started_mono: float,
        port: int,
        path: str = MCP_PATH,
        readiness: Callable[[], bool] | None = None,
        logger: ComponentLogger | None = None,
    ) -> None:
        """Build the wrapper (see the class docstring). Failure modes: none."""
        self.settings = settings
        self.runtime = runtime
        self.inner = inner
        self.authority = authority
        self.registry = registry
        self.port = int(port)
        self.path = path
        self.version = version
        self.started_mono = float(started_mono)
        self._clock = clock
        self._readiness = readiness
        self._log = logger if logger is not None else _LOG
        self._draining = False
        self._inflight = 0
        self._idle = asyncio.Event()
        self._idle.set()

    # -- readiness and drain ------------------------------------------------ #

    @property
    def in_flight(self) -> int:
        """Number of requests currently being served. Never raises."""
        return self._inflight

    @property
    def draining(self) -> bool:
        """``True`` once shutdown began: new requests answer ``503``. Never raises."""
        return self._draining

    def begin_drain(self) -> None:
        """Refuse new requests and let blocked tool calls return ``pending`` (§3.2.2).

        Inputs: none. Outputs: ``None``. Failure modes: none; idempotent.
        """
        self._draining = True
        self.runtime.begin_shutdown()

    async def drain(self, grace_s: float = DRAIN_GRACE_S) -> bool:
        """Wait for in-flight requests to finish, bounded by ``grace_s``.

        Args:
            grace_s: seconds of grace (§3.2.2: 10 s).

        Returns:
            ``True`` when the listener is quiet, ``False`` when the grace expired (the
            caller then stops anyway; a stuck request is cancelled by the server).
        Failure modes: none; a timeout is reported, never raised.
        """
        if self._inflight == 0:
            return True
        with suppress(TimeoutError):
            await asyncio.wait_for(self._idle.wait(), grace_s)
        return self._inflight == 0

    @asynccontextmanager
    async def lifespan(self) -> Any:
        """Run the wrapped application's lifespan (the SDK session manager).

        Inputs: none. Outputs: an async context manager that starts and stops the MCP
        session manager. Failure modes: propagates the wrapped application's startup
        failure — the gateway must not pretend to serve discovery without it.
        """
        app = self.inner
        context = getattr(getattr(app, "router", None), "lifespan_context", None)
        if context is None:  # pragma: no cover - the SDK app is always Starlette
            yield
            return
        async with context(app):
            yield

    # -- ASGI --------------------------------------------------------------- #

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve one ASGI message.

        Inputs: the ASGI triple. Outputs: ``None``; the response is sent through
        ``send``. Failure modes: none for a rejected request — every refusal is a JSON
        body. Unhandled exceptions are left to the server, which answers ``500``.
        """
        if scope["type"] != "http":
            # Lifespan and WebSocket scopes belong to the wrapped application. We never
            # accept a WebSocket, and lifespan must reach the SDK session manager.
            await self.inner(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        path = _normalise_path(str(scope.get("path", "/")))
        headers = Headers(scope=scope)
        peer = _peer_host(scope)

        # --- guards, in the frozen order (§3.4.2), before the token and the body --- #
        if not _is_loopback(peer):
            await self._reject(send, 403, "forbidden_peer", peer=peer)
            return
        if not self._host_allowed(headers.get("host"), scope):
            await self._reject(send, 403, "forbidden_host", peer=peer)
            return
        if headers.get("origin") is not None:
            await self._reject(send, 403, "forbidden_origin", peer=peer)
            return

        if path == HEALTH_PATH:
            if method != "GET":
                await _json(send, 405, {"error": "method_not_allowed"}, headers={"Allow": "GET"})
                return
            await self._health(send)
            return

        if path != self.path:
            await _json(send, 404, {"error": "not_found"})
            return

        # --- authentication, before body parsing (§3.4.1) ---------------------- #
        outcome = self.authority.verify(headers.get("authorization"), peer=peer)
        if not outcome.ok:
            await _json(
                send,
                401,
                {"error": "unauthorized"},
                headers={"WWW-Authenticate": "Bearer"},
            )
            return

        if method == "GET":
            await _json(send, 405, {"error": "method_not_allowed"}, headers={"Allow": _ALLOW_MCP})
            return
        if method == "DELETE":
            # H-2: never 404, never an error, for any session id — including unknown.
            await _json(send, 204, None)
            return
        if method != "POST":
            await _json(send, 405, {"error": "method_not_allowed"}, headers={"Allow": _ALLOW_MCP})
            return

        if self._draining:
            await _json(
                send,
                503,
                {"error": "gateway_shutting_down"},
                headers={"Retry-After": str(_DRAIN_RETRY_S)},
            )
            return
        if not _is_json_content_type(headers.get("content-type")):
            await _json(send, 415, {"error": "unsupported_media_type"})
            return

        body, too_large = await _read_body(receive, self.settings.max_body_bytes)
        if too_large:
            await _json(send, 413, {"error": "request_too_large"})
            return

        is_initialize = _is_initialize(body)
        try:
            session_id, minted = self.registry.acquire(
                headers.get("mcp-session-id"), is_initialize=is_initialize
            )
        except SessionLimitError:
            await _json(
                send,
                429,
                {"error": "session_limit"},
                headers={"Retry-After": str(_SESSION_RETRY_S)},
            )
            return

        await self._forward(
            scope,
            receive,
            send,
            body=body,
            session_id=session_id,
            minted=minted,
            token_id=outcome.token_id,
        )

    async def _forward(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        *,
        body: bytes,
        session_id: str,
        minted: bool,
        token_id: str | None,
    ) -> None:
        """Delegate one authenticated JSON-RPC POST to the MCP transport.

        Inputs: the ASGI triple, the buffered body, the resolved session id, whether it
        was just minted (so the response must carry it) and the token id for the audit
        correlation.
        Outputs: ``None``.
        Failure modes: none added; the inner application's errors propagate to the
        server. The call context and the in-flight counter are always reset.
        """
        self.registry.begin(session_id)
        self._inflight += 1
        self._idle.clear()
        token = _CALL_CONTEXT.set(_CallContext(session_id=session_id, token_id=token_id))
        try:

            async def session_send(message: Message) -> None:
                if minted and message["type"] == "http.response.start":
                    MutableHeaders(scope=message)["Mcp-Session-Id"] = session_id
                await send(message)

            await self.inner(
                _canonical_scope(scope, self.path), _replay(body, receive), session_send
            )
        finally:
            _CALL_CONTEXT.reset(token)
            self.registry.end(session_id)
            self._inflight = max(0, self._inflight - 1)
            if self._inflight == 0:
                self._idle.set()

    async def _health(self, send: Send) -> None:
        """Answer ``GET /healthz`` with liveness only (§3.2.3).

        Inputs: the ASGI ``send``. Outputs: ``200`` with ``status``,
        ``gateway_version``, ``uptime_s`` and ``tools`` — or ``503`` with
        ``reason: storage`` when tool calls cannot be persisted. Never a pending count,
        an id, a secret, or a Telegram/Studio reachability claim.
        Failure modes: none.
        """
        ready = True
        if self._readiness is not None:
            try:
                ready = bool(self._readiness())
            except Exception:
                ready = False
        if not ready:
            await _json(send, 503, {"status": "unavailable", "reason": "storage"})
            return
        uptime = max(0, int(self._clock.monotonic() - self.started_mono))
        await _json(
            send,
            200,
            {
                "status": "ok",
                "gateway_version": self.version,
                "uptime_s": uptime,
                "tools": len(catalog.TOOL_NAMES),
            },
        )

    async def _reject(self, send: Send, status: int, code: str, *, peer: str | None) -> None:
        """Answer one guard refusal and audit it (id-free, no detail oracle)."""
        self._log.warning(
            "gateway.request_refused",
            msg="a request failed a transport guard",
            error_code=code,
            peer=peer,
        )
        await _json(send, status, {"error": code})

    def _host_allowed(self, host: str | None, scope: Scope) -> bool:
        """Check the ``Host`` header against the loopback allowlist (§3.4.2 rule 3).

        Inputs: the header value (``None`` when absent, e.g. HTTP/1.0) and the scope,
            from which the serving port is read when the server provides it.
        Outputs: ``True`` only for ``127.0.0.1:<port>`` or ``localhost:<port>``. An
            absent ``Host`` is a rejection, never a default (L-7).
        Failure modes: none.
        """
        if not host:
            return False
        port = self.port
        server = scope.get("server")
        if isinstance(server, (tuple, list)) and len(server) == 2:
            try:
                port = int(server[1])
            except (TypeError, ValueError):
                port = self.port
        expected = {f"{name}:{port}" for name in _ALLOWED_HOSTNAMES}
        return host.strip().lower() in expected


# --------------------------------------------------------------------------- #
# Lifecycle: bind, serve, drain, stop
# --------------------------------------------------------------------------- #


class GatewayServer:
    """Own the ``127.0.0.1:8790`` listener and the uvicorn lifecycle (§3.2, §3.1.1).

    Args:
        settings: the ``gateway.*`` block.
        services: the five ports and the owner chat id.
        runtime / authority / clock / ids: optional overrides, mainly for tests and for a
            composition root that already built them.
        version: the gateway version (defaults to the package version).
        host / port: optional bind overrides. Production uses the settings values; a
            test may pass ``port=0`` for an ephemeral port.
        readiness: optional ``/healthz`` persistence probe (§3.2.3).
        audit: optional audit hook handed to the runtime and the token authority.

    Failure modes: :meth:`start` raises :class:`~unsloth_remote.errors.GatewayBindError`
    when the port is taken or the host is not the loopback literal. There is **no**
    fallback port: a different port would silently break Studio's stored URL and cost a
    60 s discovery cool-off on every chat send (§3.1.1).

    Restart (D-1): ``start``→``stop``→``start`` is supported on one object. Each run gets
    a fresh MCP server, session manager and ASGI wrapper (the SDK forbids running one
    session manager twice), the runtime's shutdown signal is reset and the session table
    is cleared, so a restarted listener serves again instead of escaping ``SystemExit``.
    """

    def __init__(
        self,
        *,
        settings: GatewaySettings,
        services: GatewayServices,
        runtime: GatewayRuntime | None = None,
        authority: GatewayTokenAuthority | None = None,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
        version: str | None = None,
        host: str | None = None,
        port: int | None = None,
        readiness: Callable[[], bool] | None = None,
        audit: Any = None,
    ) -> None:
        """Build the server (see the class docstring). Failure modes: none."""
        self._settings = settings
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._ids: IdGenerator = ids if ids is not None else SystemIdGenerator()
        self._version = version if version is not None else unsloth_remote.__version__
        self._host = host if host is not None else settings.host
        #: The configured bind port. ``0`` means "pick an ephemeral port"; it is never
        #: rewritten with the port that was actually bound, so a restart re-asks the OS.
        self._port = int(port if port is not None else settings.port)
        #: The last port bound; ``None`` before the first successful bind.
        self._bound: int | None = None
        #: The optional audit hook handed to the runtime and the token authority. It is
        #: kept so the lazily built authority forwards the same events a pre-built
        #: runtime receives.
        self._audit = audit
        self._runtime = (
            runtime
            if runtime is not None
            else GatewayRuntime(
                settings=settings,
                services=services,
                clock=self._clock,
                ids=self._ids,
                audit=audit,
            )
        )
        if runtime is not None and audit is not None:
            # An injected runtime may have been built without the hook; honour the
            # server-level audit argument for tool calls as well as auth events.
            self._runtime.attach_audit(audit)
        self._authority = authority
        self._readiness = readiness
        self._log = _LOG
        self._registry = SessionRegistry(
            max_sessions=settings.max_sessions,
            idle_s=float(settings.session_idle_s),
            clock=self._clock,
            ids=self._ids,
        )
        self._started_mono = self._clock.monotonic()
        self._mcp: GatewayMCPServer | None = None
        self._app: GatewayApp | None = None
        self._uvicorn: uvicorn.Server | None = None
        self._socket: socket.socket | None = None
        self._serve_task: asyncio.Task[None] | None = None
        self._started = False
        self._stopped = False

    # -- accessors ---------------------------------------------------------- #

    @property
    def runtime(self) -> GatewayRuntime:
        """The tool runtime. Never raises."""
        return self._runtime

    @property
    def registry(self) -> SessionRegistry:
        """The session table. Never raises."""
        return self._registry

    @property
    def app(self) -> GatewayApp:
        """The ASGI application, rebuilt for every run.

        Inputs: none. Outputs: the application bound to the current serving port (the
        configured port while stopped).
        Failure modes: :class:`~unsloth_remote.errors.UnslothRemoteError`
        ``config_secret_missing`` when no token is configured.

        A new application is built after every :meth:`stop`, because the SDK's
        streamable-HTTP session manager may only be run once per instance (D-1). A
        test that only wants the ASGI surface (no socket) can hold this object;
        :meth:`start` always discards it and builds its own.
        """
        if self._app is None:
            self._app = self._build_app(port=self.bound_port)
        return self._app

    @property
    def bound_port(self) -> int:
        """The port currently bound; after a stop, the last port that was bound.

        Inputs: none. Outputs: an ``int``. Before the first :meth:`start` it is the
        configured port (``0`` when an ephemeral port was requested). The value is kept
        after :meth:`stop` so a caller can log or reuse it; the next :meth:`start` always
        binds the *configured* port, never this one, so a stale value is never inherited.
        Failure modes: none.
        """
        if self._bound is not None:
            return self._bound
        return self._port

    @property
    def running(self) -> bool:
        """``True`` between a successful :meth:`start` and :meth:`stop`. Never raises."""
        return self._started and not self._stopped

    @property
    def version(self) -> str:
        """The gateway version reported by ``/healthz`` and ``initialize``. Never raises."""
        return self._version

    @property
    def started_mono(self) -> float:
        """The monotonic reading taken at the last successful :meth:`start`.

        Inputs: none. Outputs: the float a
        :class:`~unsloth_remote.mcp.status.GatewayStatusProvider` needs for
        ``gateway.uptime_s``, so the composition root can build that provider without
        reaching into a private attribute. It is re-read on every start, so a restart
        reports a fresh uptime rather than a stale one.
        """
        return self._started_mono

    # -- build -------------------------------------------------------------- #

    def _build_app(self, *, port: int) -> GatewayApp:
        """Assemble a **fresh** MCP server and ASGI wrapper (and the authority on first use).

        Inputs: the port this application will be served on, used for the ``Host``
            allowlist fallback when the ASGI server does not report one.
        Outputs: a :class:`GatewayApp` whose SDK session manager has never been run.
        Failure modes: ``config_secret_missing`` when no token is configured.

        A fresh instance per run is what makes ``start``→``stop``→``start`` work:
        ``StreamableHTTPSessionManager.run()`` may only be called once per instance and
        raises otherwise, which uvicorn turns into ``SystemExit(3)`` (D-1). The token
        authority is kept across restarts on purpose — a rotation is not a restart — but
        everything that belongs to one run is rebuilt.
        """
        authority = self._authority
        if authority is None:
            token = self._settings.token
            if token is None:
                raise error_for("config_secret_missing", field="gateway.token")
            authority = GatewayTokenAuthority(
                token.get_secret_value(),
                previous=(
                    self._settings.token_previous.get_secret_value()
                    if self._settings.token_previous is not None
                    else None
                ),
                rotation_grace_s=self._settings.rotation_grace_s,
                audit=self._audit_hook(),
            )
            self._authority = authority
        self._mcp = GatewayMCPServer(runtime=self._runtime, version=self._version)
        transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[f"{name}:*" for name in _ALLOWED_HOSTNAMES],
            # Empty: Studio's MCP client is not a browser and sends no Origin, so any
            # browser request is by definition not Studio (§3.4.2 rule 4).
            allowed_origins=[],
        )
        inner = self._mcp.streamable_http_app(
            streamable_http_path=self._settings.path,
            json_response=True,
            stateless_http=True,
            max_request_body_size=self._settings.max_body_bytes,
            session_idle_timeout=None,
            max_sessions=None,
            transport_security=transport_security,
            host=self._host,
        )
        return GatewayApp(
            settings=self._settings,
            runtime=self._runtime,
            authority=authority,
            registry=self._registry,
            inner=inner,
            clock=self._clock,
            version=self._version,
            started_mono=self._started_mono,
            port=port,
            path=self._settings.path,
            readiness=self._readiness,
        )

    def _audit_hook(self) -> AuditHook:
        """Return the audit hook for the token authority.

        Inputs: none. Outputs: a callable that emits one redacted log record per auth
        event **and** forwards the same ``(event, fields)`` pair to the audit hook the
        server was constructed with, so ``gateway.auth_failed``,
        ``gateway.auth_ok``, ``gateway.token_rotated`` and ``gateway.token_revoked``
        are not log-only when a sink is provided. The fields carry token ids, a peer
        address and enum reasons, never a token value or header.
        Failure modes: none; the returned hook never raises, so a failing audit sink
        cannot break authentication.
        """

        def hook(event: str, fields: Mapping[str, Any]) -> None:
            try:
                if event == "gateway.auth_ok":
                    _LOG.debug(event, **dict(fields))
                else:
                    _LOG.warning(event, **dict(fields))
            except Exception:
                pass
            sink = self._audit
            if sink is None:
                return
            try:
                sink(event, fields)
            except Exception:
                pass

        return hook

    # -- lifecycle ---------------------------------------------------------- #

    async def start(self) -> int:
        """Bind the loopback port and start serving.

        Inputs: none. Outputs: the bound port.
        Failure modes: :class:`~unsloth_remote.errors.GatewayBindError` when
        ``gateway.host`` is not ``127.0.0.1`` or the port cannot be bound — the process
        must refuse to start rather than pick another port (§3.1.1).

        Restart support (D-1): after :meth:`stop`, a second call builds a **new** MCP
        server, session manager and ASGI wrapper, resets the runtime's shutdown signal
        and clears the session table, so ``start``→``stop``→``start`` serves again. It
        never lets ``SystemExit`` escape: uvicorn calls ``sys.exit(3)`` when an
        application's lifespan fails, and a library call must not kill the process — that
        path is converted into a typed ``internal`` error. Idempotent while running: the
        second call returns the existing port.
        """
        if self._started and not self._stopped:
            return self.bound_port
        if self._host != LOOPBACK_HOST:
            raise GatewayBindError(self._port)

        # Per-run state is reset *before* anything can fail, so a failed start leaves the
        # object ready for another attempt rather than half-shut-down.
        self._runtime.reset_shutdown()
        self._registry.reset()
        self._app = None
        self._mcp = None

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((self._host, self._port))
        except OSError as exc:
            sock.close()
            raise GatewayBindError(self._port) from exc

        serving_port = int(sock.getsockname()[1])
        self._started_mono = self._clock.monotonic()
        try:
            app = self._build_app(port=serving_port)
        except BaseException:
            sock.close()
            raise
        self._app = app

        config = uvicorn.Config(
            app,
            host=self._host,
            port=serving_port,
            lifespan="on",
            log_config=None,
            log_level="warning",
            access_log=False,
            proxy_headers=False,
            server_header=False,
            date_header=False,
            timeout_graceful_shutdown=int(DRAIN_GRACE_S),
        )
        config.load()
        server = uvicorn.Server(config)
        server.lifespan = config.lifespan_class(config)
        try:
            await server.startup(sockets=[sock])
        except SystemExit as exc:  # pragma: no cover - the D-1 guard, never expected
            # uvicorn's own failure path for a broken lifespan; convert it so a caller
            # sees a typed error instead of the interpreter trying to exit.
            sock.close()
            self._app = None
            self._mcp = None
            raise error_for(
                "internal",
                message=f"uvicorn startup exited with code {exc.code}",
            ) from None
        except BaseException:
            sock.close()
            self._app = None
            self._mcp = None
            raise

        self._uvicorn = server
        self._socket = sock
        self._bound = serving_port
        self._serve_task = asyncio.create_task(server.main_loop(), name="gateway-serve")
        self._started = True
        self._stopped = False
        self._log_started()
        return serving_port

    async def stop(self) -> None:
        """Drain in-flight requests and stop the listener (§3.2.2).

        Inputs: none. Outputs: ``None``.
        Failure modes: none; shutdown is idempotent and never raises, including after a
        failed :meth:`start`. Blocked tool calls return ``pending`` within ~2 s because
        the runtime's shutdown signal is raised before the drain starts. No orphan task or
        socket is left behind — the serve task is awaited, the socket is closed once, and
        the run-scoped ASGI objects are dropped so the next :meth:`start` rebuilds them.
        """
        if self._stopped:
            return
        self._stopped = True
        app = self._app
        if app is not None:
            app.begin_drain()
            await app.drain(DRAIN_GRACE_S)
        server = self._uvicorn
        serve_task = self._serve_task
        if server is not None:
            server.should_exit = True
        if serve_task is not None:
            with suppress(asyncio.CancelledError, Exception):
                await serve_task
        if server is not None:
            with suppress(Exception):
                await server.shutdown(sockets=[self._socket] if self._socket else None)
        if self._socket is not None:
            with suppress(OSError):
                self._socket.close()
        # Drop everything that belongs to this run: the next start() must build a new
        # session manager (D-1) and must not inherit a draining flag. `_bound` is kept
        # for reporting only; `start()` always binds the configured port.
        self._serve_task = None
        self._uvicorn = None
        self._socket = None
        self._app = None
        self._mcp = None
        self._started = False
        self._log.info("gateway.stopped", msg="the gateway listener is closed")

    # -- logging ------------------------------------------------------------ #

    def _log_started(self) -> None:
        """Record the bind at INFO, with no token and no request path. Never raises."""
        self._log.info(
            "gateway.started",
            msg="the loopback MCP gateway is listening",
            host=self._host,
            port=self.bound_port,
            tools=len(catalog.TOOL_NAMES),
            sessions_max=self._settings.max_sessions,
            gateway_version=self._version,
        )


def build_gateway_server(
    *,
    settings: GatewaySettings,
    services: GatewayServices,
    **kwargs: Any,
) -> GatewayServer:
    """Construct a :class:`GatewayServer` (composition-root convenience).

    Inputs: the settings, the port bundle and any :class:`GatewayServer` overrides.
    Outputs: the server object, not started.
    Failure modes: none; construction performs no I/O.
    """
    return GatewayServer(settings=settings, services=services, **kwargs)


# --------------------------------------------------------------------------- #
# Small ASGI and request helpers
# --------------------------------------------------------------------------- #


def _normalise_path(path: str) -> str:
    """Normalise a request path for matching, without a redirect (§3.1).

    Inputs: the raw ASGI path. Outputs: the path without a trailing slash, except for
    ``/`` itself, so ``/mcp`` and ``/mcp/`` behave identically.
    Failure modes: none.
    """
    if not path:
        return "/"
    trimmed = path.rstrip("/")
    return trimmed or "/"


def _canonical_scope(scope: Scope, path: str) -> Scope:
    """Return a scope whose path is the canonical MCP path (§3.1 "no redirect").

    Inputs: the ASGI scope and ``gateway.path``.
    Outputs: the same scope when the path already matches, otherwise a shallow copy
    with ``path``/``raw_path`` normalised. This is what makes ``/mcp`` and ``/mcp/``
    behave identically: the router underneath would otherwise answer a ``307`` for the
    trailing-slash form, and a redirect on a POST body is a needless failure mode.
    Failure modes: none.
    """
    if scope.get("path") == path:
        return scope
    child = dict(scope)
    child["path"] = path
    child["raw_path"] = path.encode("ascii")
    return child


def _peer_host(scope: Scope) -> str | None:
    """Return the socket peer host from an ASGI scope.

    Inputs: the scope. Outputs: the host string, or ``None`` when the server did not
    provide one (which the peer guard treats as a refusal, not a default).
    Failure modes: none.
    """
    client = scope.get("client")
    if not isinstance(client, (tuple, list)) or not client:
        return None
    host = client[0]
    return host if isinstance(host, str) else None


def _is_loopback(peer: str | None) -> bool:
    """Report whether a socket peer is loopback after explicit normalisation (M-4).

    Inputs: the peer host string, possibly the IPv4-mapped IPv6 form
    ``::ffff:a.b.c.d``. Outputs: ``True`` only for ``127.0.0.0/8`` or ``::1``.
    Failure modes: none; an unparseable value is not loopback.

    ``ipaddress.is_loopback()`` alone is deliberately **not** used: its handling of the
    mapped form is version-dependent, so relying on it would either reject a legitimate
    Studio peer or accept something it should not (TM-84).
    """
    if not peer:
        return False
    candidate = peer.strip().strip("[]")
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        mapped = address.ipv4_mapped
        if mapped is not None:
            address = mapped
        else:
            return address == ipaddress.IPv6Address("::1")
    return address in ipaddress.IPv4Network("127.0.0.0/8")


def _is_json_content_type(value: str | None) -> bool:
    """Report whether a ``Content-Type`` is JSON, allowing parameters (L-7).

    Inputs: the header value or ``None``. Outputs: ``True`` for ``application/json``
    with an optional ``; charset=…`` parameter.
    Failure modes: none.
    """
    if not value:
        return False
    media_type = value.split(";", 1)[0].strip().lower()
    return media_type == "application/json"


def _is_initialize(body: bytes) -> bool:
    """Report whether a POST body is an ``initialize`` request (H-4 exemption).

    Inputs: the buffered body. Outputs: ``True`` for a single or batched ``initialize``;
    ``False`` for anything unparseable, so a malformed body never mints a session and
    never becomes a 404 (§3.14.1: the transport answers the JSON-RPC parse error).
    Failure modes: none.
    """
    if not body:
        return False
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return False
    if isinstance(payload, list):
        return any(
            isinstance(item, dict) and item.get("method") == "initialize" for item in payload[:8]
        )
    return isinstance(payload, dict) and payload.get("method") == "initialize"


async def _read_body(receive: Receive, limit: int) -> tuple[bytes, bool]:
    """Read a request body with a hard cap (§3.3.2).

    Inputs: the ASGI ``receive`` and ``gateway.max_body_bytes``.
    Outputs: ``(body, too_large)``; ``too_large`` is ``True`` as soon as the cap is
    exceeded, so the caller answers ``413`` without buffering the rest.
    Failure modes: none; a disconnect simply ends the read.
    """
    chunks = bytearray()
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        chunk = message.get("body", b"")
        if len(chunks) + len(chunk) > limit:
            return bytes(chunks), True
        chunks.extend(chunk)
        if not message.get("more_body", False):
            break
    return bytes(chunks), False


def _replay(body: bytes, receive: Receive) -> Receive:
    """Wrap ``receive`` so the buffered body is delivered once, then the real stream.

    Inputs: the already-read body and the original ``receive``.
    Outputs: a ``receive`` callable for the inner application.
    Failure modes: none; after the buffered message the original stream is used, so an
    ``http.disconnect`` still arrives.
    """
    delivered = False

    async def replay() -> Message:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay


async def _json(
    send: Send,
    status: int,
    payload: Mapping[str, Any] | None,
    *,
    headers: Mapping[str, str] | None = None,
) -> None:
    """Send one JSON response, or a body-less response for ``204``.

    Inputs: the status, the payload (``None`` for no body) and any extra headers.
    Outputs: ``None``. Failure modes: none; the body is small by construction and never
    echoes a request value.
    """
    raw_headers = [(b"cache-control", b"no-store")]
    if headers:
        raw_headers.extend(
            (key.lower().encode("latin-1"), value.encode("latin-1"))
            for key, value in headers.items()
        )
    body = b""
    if payload is not None:
        body = json.dumps(dict(payload), separators=(",", ":")).encode("utf-8")
        raw_headers.append((b"content-type", b"application/json"))
        raw_headers.append((b"content-length", str(len(body)).encode("ascii")))
    await send({"type": "http.response.start", "status": status, "headers": raw_headers})
    await send({"type": "http.response.body", "body": body})


#: Methods the SDK registers on our behalf and §3.3.3 forbids us to advertise.
_FORBIDDEN_METHODS: Final[tuple[str, ...]] = (
    "prompts/list",
    "prompts/get",
    "resources/list",
    "resources/read",
    "resources/templates/list",
    "resources/subscribe",
    "resources/unsubscribe",
    "logging/setLevel",
    "completion/complete",
    "subscriptions/listen",
)


def _restrict_to_tools(server: GatewayMCPServer) -> None:
    """Drop every capability except ``tools`` from a freshly built server (§3.3.3).

    Inputs: the server, immediately after ``MCPServer.__init__``.
    Outputs: ``None``.
    Failure modes: none.

    The SDK derives the ``initialize`` capabilities from the request handlers it
    registered, and ``MCPServer`` always registers ``resources/*`` and ``prompts/*`` even
    when a server serves neither. §3.3.3 freezes the advertised set to
    ``{"tools": {"listChanged": false}}`` — no resources, no prompts, no logging —
    because each extra capability is either an unused code path or a round trip inside
    the 8 s Studio probe window. ``_request_handlers`` is the SDK's own registry and the
    only place that list exists; there is no public switch, so this single access is
    deliberate and is asserted by the integration test that checks ``initialize``.
    """
    handlers: dict[str, Any] = getattr(server._lowlevel_server, "_request_handlers", {})
    for method in _FORBIDDEN_METHODS:
        handlers.pop(method, None)
