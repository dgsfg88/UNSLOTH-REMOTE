"""The upstream MCP gateway: Studio agents call *us* to reach their owner (P4-8/9).

Module map (``docs/INTERFACES.md`` §4.1.1 ``mcp`` row, owner
``unsloth-integration-engineer``):

============================= =================================================
``mcp.catalog``               the frozen seven-tool catalogue: names, descriptions
                              and flat schemas, built once from constants (§3.5,
                              §3.7). The static discovery path (§3.3.3).
``mcp.text``                  sanitising, sentinel neutralisation (M-7), the
                              outbound secret-shape scan (B-2), canonical
                              fingerprinting and card rendering (§3.6.3).
``mcp.state``                 process-local volumes: request-rate windows, wait
                              permits, dedupe caches and UI-hint counters (§3.13;
                              pending caps and the card budget are durable).
``mcp.limits``                sliding request windows, dedupe cache, wait gate and
                              non-authoritative counters (§3.13).
``mcp.services``              the injected port bundle (including the structural
                              workspace ingress seam) and the structural
                              approval/question backend protocols (§3.18).
``mcp.gateway_auth``          constant-time bearer check, rotation and the
                              emergency revocation mode (§3.4).
``mcp.gateway_tools``         the seven tool implementations and the §3.14.2 error
                              mapping (P4-9/P7-8).
``mcp.sessions``              the MCP session table: minting, LRU eviction, idle
                              expiry, never a 404 (H-2/H-4).
``mcp.gateway_server``        the loopback streamable-HTTP server, the ASGI guard
                              chain, ``/healthz`` and the uvicorn lifecycle.
``mcp.status``                the cached ``get_status`` snapshot provider.
============================= =================================================

Rules this package obeys (ADR-001, ADR-002, ``docs/SECURITY.md`` §2/§3/§5):

* **Loopback only.** The listener binds the IPv4 literal ``127.0.0.1`` on the fixed port
  ``8790``; there is no override flag and no fallback port (§3.1.1, §3.4.2 rule 1).
* **Communication only.** Seven tools (six communication-only plus the v1.1 read-only
  workspace ingress); no shell, no arbitrary path, no URL, no model or training
  control, and no direct Telegram call — every effect goes through an injected port
  (§1.1, §3.18, ADR-004).
* **MCP is not chat.** Nothing here calls the Studio chat API, and the chat path never
  goes through MCP (AGENTS.md).
* **Discovery is sacred.** ``initialize``/``tools/list`` are answered from constants
  with no I/O, no lock and no rate limit (H-4, §3.3.3).
* **No secret ever leaves.** The token is compared in constant time, identified only by
  ``token_id``, and never appears in a log line, a result, an audit row or ``/healthz``.
"""

from __future__ import annotations

from .catalog import TOOL_NAMES, TOOLS
from .gateway_auth import GatewayTokenAuthority, token_id
from .gateway_server import (
    DRAIN_GRACE_S,
    GATEWAY_NAME,
    HEALTH_PATH,
    MCP_PATH,
    GatewayApp,
    GatewayMCPServer,
    GatewayServer,
    build_gateway_server,
)
from .gateway_tools import (
    GatewayArgumentError,
    GatewayRuntime,
    SecretShapedError,
    ToolFailure,
    ToolResult,
    UnknownToolError,
)
from .services import ApprovalBackend, GatewayServices, QuestionBackend, WorkspaceIngressPort
from .sessions import SessionLimitError, SessionRegistry
from .state import GatewayState
from .status import GatewayStatusProvider

__all__ = [
    "DRAIN_GRACE_S",
    "GATEWAY_NAME",
    "HEALTH_PATH",
    "MCP_PATH",
    "TOOL_NAMES",
    "TOOLS",
    "ApprovalBackend",
    "GatewayApp",
    "GatewayArgumentError",
    "GatewayMCPServer",
    "GatewayRuntime",
    "GatewayServer",
    "GatewayServices",
    "GatewayState",
    "GatewayStatusProvider",
    "GatewayTokenAuthority",
    "QuestionBackend",
    "SecretShapedError",
    "SessionLimitError",
    "SessionRegistry",
    "ToolFailure",
    "ToolResult",
    "UnknownToolError",
    "WorkspaceIngressPort",
    "build_gateway_server",
    "token_id",
]
