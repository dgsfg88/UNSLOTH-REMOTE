"""The Studio bridge: the only way Unsloth Remote talks to a local Unsloth Studio.

Module map (§4.1.1 ``studio`` row, owner ``unsloth-integration-engineer``):

=========================== ==================================================
``studio.api_client``       one ``httpx.AsyncClient``: auth, timeouts, capped
                            bodies, bounded idempotent-only retries, typed
                            errors, one structured record per attempt (P4-1)
``studio.errors``           the §4.4.2 mapping and the envelope parser (P4-1)
``studio.models``           list/select/load/unload (P4-2, not yet written)
``studio.chat``             non-streaming and streaming chat (P4-3)
``studio.jobs``             training/job read and control (P4-4)
``studio.health``           readiness, capability snapshot, reconnect (P4-6)
=========================== ==================================================

Rules this package obeys (``ADR-001``, ``ADR-002``, ``docs/INTERFACES.md``):

* HTTP only: no ``import studio.*``, no read of Studio's databases or its CLI key
  cache, no re-implementation of its JWT minting.
* One credential, ``Authorization: Bearer <studio.api_key>``, read from a
  :class:`~pydantic.SecretStr`; it never reaches the URL, a log record or an error.
* Chat and MCP are separate paths: nothing here is an MCP transport, and the
  upstream gateway (``mcp.gateway_server``) never calls the chat API.
"""

from __future__ import annotations

from .api_client import (
    DEFAULT_MAX_RESPONSE_BYTES,
    DEFAULT_MAX_STREAM_BYTES,
    DEFAULT_MAX_STREAM_LINE_BYTES,
    DEFAULT_RETRY_BUDGET_S,
    RETRYABLE_STATUSES,
    StudioClient,
    StudioResponse,
    StudioStream,
)
from .errors import (
    STUDIO_ERROR_CODES,
    StudioError,
    UpstreamError,
    classify_status,
    error_for_status,
    parse_upstream_error,
)
from .health import (
    MAX_BACKOFF_S,
    PROBE_TIMEOUT_S,
    StudioCatalogCache,
    StudioHealthMonitor,
)

__all__ = [
    "DEFAULT_MAX_RESPONSE_BYTES",
    "DEFAULT_MAX_STREAM_BYTES",
    "DEFAULT_MAX_STREAM_LINE_BYTES",
    "DEFAULT_RETRY_BUDGET_S",
    "MAX_BACKOFF_S",
    "PROBE_TIMEOUT_S",
    "RETRYABLE_STATUSES",
    "STUDIO_ERROR_CODES",
    "StudioCatalogCache",
    "StudioClient",
    "StudioError",
    "StudioHealthMonitor",
    "StudioResponse",
    "StudioStream",
    "UpstreamError",
    "classify_status",
    "error_for_status",
    "parse_upstream_error",
]
