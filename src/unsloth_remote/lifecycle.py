"""Process lifecycle and composition root (P2-5, P3-1b, P3-4b, P7-4a, ``ARCHITECTURE.md`` §1.4).

One :class:`Runtime` object owns the start and stop sequence of the core platform.
It is the only place that knows the concrete storage, events, monitoring, secret,
Telegram, Studio, security-service, media-store/egress and upstream-MCP-gateway
classes (§2.2 rule 5) and it holds **no business logic**: it wires, starts, reports
health and stops. Since P5-8c the ``send_file`` port is the real
:class:`~unsloth_remote.media.MediaArtifactEgress` over
:class:`~unsloth_remote.media.FileMediaStore` and the lazily bound
:class:`~unsloth_remote.telegram.files.TelegramFileUploader`; the former fail-closed
``UnavailableArtifactEgressPort`` has been removed. When Telegram is absent the
uploader provider resolves to ``None`` and ``send_file`` fails closed with
``telegram_unavailable`` instead of raising. Since P7-9 the gateway service bundle also
carries the real :class:`~unsloth_remote.media.WorkspaceFileIngress` for
``send_workspace_file`` over ``media.workspace_roots`` and the open store; it is dropped
with the gateway/media store on stop or rollback and never aborts startup for empty or
unusable roots (the tool fails closed with ``workspace_root_not_configured``).

Startup order (``ARCHITECTURE.md`` §1.4, steps 1-6 plus health, telegram and readiness)
---------------------------------------------------------------------------------------

#. **config** — the immutable :class:`~unsloth_remote.config.Settings` snapshot;
   refuse a non-loopback ``gateway.host`` (§4.5.4, ``SECURITY.md`` §2 rule 1).
   When the runtime loads the configuration itself it first builds a
   :class:`~unsloth_remote.security.secrets.SecretFileProvider` from the environment
   and passes it to ``load_settings``, so ``secrets/secrets.env`` is a real source
   (P2-1b) and never silently ignored.
#. **logging** — :func:`~unsloth_remote.monitoring.logging.configure_logging`, kept
   as one :class:`~unsloth_remote.monitoring.logging.LoggingSetup`; logging is second
   so every later failure is recorded.
#. **secrets** — the real §1.4 step 3 check (SR-06, SR-09): the provider's loaded
   path is compared with the validated ``security.secret_file`` (a mismatch or an
   unread file fails closed before storage), then
   :func:`~unsloth_remote.security.secrets.verify_effective_secrets` re-checks
   distinctness over the merged tree.
#. **storage** — ``Database.open``: create, integrity-check, back up and migrate.
#. **reconcile** — the frozen §4.6.3 repair pass, **before** the bus and before any
   listener. With ``gateway.rotation_grace_s = 0`` every pending approval and
   question is expired with ``token_rotated`` first (H-3, §3.6) and the expired ids
   are returned to the composition root for the per-record audit.
#. **events** — the bounded journal plus the bus, started as one unit. The media
   store is opened right after reconciliation (always, not only when the gateway is
   enabled, because inbound media will need it regardless, P5-8c) and the cleanup
   sweeper runs one best-effort ``sweep(clock.now())`` at startup and then every
   ``media.cleanup_interval_s``. Immediately after the bus starts and before anyone
   can listen, the composition root (the single audit owner of P7-6a) writes one
   ``gateway.approval.expired``/``gateway.question.expired`` audit row per revoked
   record plus one ``gateway.token_revoked`` audit row and one
   ``gateway.token.revoked`` event with token ids only. Immediately after the bus
   the tier-2 audit exporter and the gateway audit sink also start (P8-2-B1b/B2b),
   before any audit-producing component; an unwritable audit directory degrades the
   optional ``audit`` health component instead of aborting. No lifecycle step is
   recorded for the media store, sweeper, audit sink or exporter: the frozen trace
   is unchanged.
#. **health** — register ``config``/``storage``/``events``/``logging`` plus the
   optional ``telegram`` component, take the first observation, and require
   readiness before serving anything.
#. **telegram** — build the Studio chat ports (:class:`~.SessionStoreAdapter`,
   ``StudioClient``/``StudioChat`` when the transport is enabled, P3-4b), build the
   card/approval/question/notification services and start the long-polling transport
   (P3-1b, P7-4a). The Telegram file uploader and
   :class:`~unsloth_remote.media.MediaArtifactEgress` are built just before the
   transport starts, so the uploader shares the bot's limiter and resolves the bot
   through the same lazy proxy as the card sender (``None`` until binding —
   fail-closed ``telegram_unavailable``). Skipped when ``telegram.enabled`` is false:
   no step is recorded for the transport itself, no telegram component appears and
   nothing is reported ``down``; the uploader then has no limiter and its provider
   stays ``None``.
#. **gateway** — build the Studio health monitor/catalog cache, the gateway services
   (with the real artifact egress) and the loopback MCP gateway, start it,
   register its **required** health component and start the background Studio probes
   (P4-6, P7-4a). Skipped when ``gateway.enabled`` is false.
#. **ready** — the runtime is running; ``app.ready`` logs the final aggregate.

Rehydration runs after reconciliation and before the gateway listener can serve:
``ApprovalService.rehydrate``/``QuestionService.rehydrate`` fail closed on cards whose
send never committed, and with ``gateway.rotation_grace_s == 0`` the services revoke any
remaining pending records with ``token_rotated`` (H-3).

Shutdown is the reverse order (§1.3): mark not ready, stop the gateway, stop the media
cleanup sweeper, close the notification outbox, stop the Telegram transport, close the
Studio client, stop the Studio monitor/catalog tasks, drain and stop the bus, drain the
gateway audit sink and flush/fsync/close the tier-2 audit exporter (P8-2-B1b/B2b), close
the database with ``PRAGMA wal_checkpoint(TRUNCATE)``, flush the log handlers. Every step is
idempotent; a failed start rolls back what it created — including a half-started
gateway, the sweeper task, the audit sink/exporter, a half-started transport, the
monitors and an already-built Studio client — and leaves the runtime ``failed``, never
half-running.

Chat ports are wired here, chat behaviour is not (P3-4b)
-------------------------------------------------------

``/chat`` is a Telegram command whose two dependencies are ports: the Studio chat client
(§4.2.4) and the session store (§4.2.7). The composition root builds both and hands them
to the injected :class:`TelegramFactory`, which passes them to
:class:`~unsloth_remote.telegram.TelegramBot`; the bot registers the command only when
both exist. Nothing about a turn — context bounds, error sentences, chunking — lives
here (P3-4a owns it).

* **Construction performs no I/O.** ``StudioClient`` opens an ``httpx.AsyncClient`` but
  sends nothing until a request is made, so a Studio that is down is *not* a startup
  failure: it becomes a ``studio_unavailable`` sentence on the first ``/chat`` turn.
* **A missing Studio credential is a startup failure.** ``StudioClient`` refuses an
  unset ``studio.api_key`` (``config_secret_missing``) rather than exist as a client that
  would send unauthenticated requests; :meth:`Runtime._wire_chat_ports` therefore raises
  before the transport is built, and the existing rollback closes what was already
  created. A partially wired process never serves.
* **The session store is a thin adapter.** :class:`SessionStoreAdapter` delegates to
  ``Database.sessions``; the repository answers ``bool`` for ``bind_persona``/``reset``
  while the frozen §4.2.7 protocol says ``None``, so the adapter drops that value.

Import boundary
---------------

This module and :mod:`unsloth_remote.main` are the **only** modules allowed to import
``unsloth_remote.studio``: the client is a transport the runtime owns and closes, exactly
like the Telegram transport. Since P7-4a the composition root also constructs
``unsloth_remote.mcp``'s upstream gateway server and the security-owned approval/question
services; since P5-8c it constructs the media store/egress over
``unsloth_remote.media`` and the Telegram file uploader. It still never imports
``unsloth_remote.agents``, ``httpx`` or ``uvicorn`` directly, and
:mod:`unsloth_remote.main` imports none of the feature transports — the Studio package
remains the one place that speaks Studio HTTP and the media package the one place that
validates media.

Telegram is optional, never a readiness gate (P3-1b)
----------------------------------------------------

``ARCHITECTURE.md`` §1.4 says "discovery must never fail because Telegram is still
connecting", so the transport is registered as an **optional** component
(``required=False``): ``running`` is ``ok``, ``backoff`` is ``degraded`` and
``stopped`` is ``down``, and none of the three changes readiness. A transport that
fails to start therefore rolls the whole start back (the same contract as every other
step) instead of leaving a process that claims to be running without its human
channel; the bot itself is stopped first, so no listener and no task survives.

The token never reaches this module's log records: the transport reads it once inside
its own builder, and the logging pipeline masks its exact value as well (§4.8.5).

Secrets never hot-reload (§4.5.5)
---------------------------------

The provider is built from one environment snapshot when the runtime is constructed,
and that snapshot stays authoritative for the process lifetime. A rotation takes
effect through a **new runtime** (a process restart), which builds a fresh provider:
:func:`build_secret_provider` is the single seam a reload path must call, and the
tests assert a second runtime sees the rotated file while the first one does not.
No runtime configuration hot-reload path exists (P8-2-B1c-W): the frozen §4.5.5
helper :func:`~unsloth_remote.config.reload_settings` is defined but never called,
the :class:`~unsloth_remote.events.types.ConfigReloaded` payload has **no producer**,
and therefore no ``config.reloaded`` audit row can be emitted. Adding a reload path
is a separate change that must also wire that audit row.

Audit hooks for Telegram and media (P8-2-B1c-W)
-----------------------------------------------

The tier-1 audit sink built by :meth:`Runtime._start_audit` is the single synchronous
hook handed to every audit-producing transport: the upstream gateway (P4), the
Telegram transport and notification port (B1c-T) and the media store and artifact
egress (B1c-M). The media store is opened before the audit step, so its
``audit_hook`` property is attached after the audit step and the boot-time sweep and
cleared when the services are dropped; the egress port receives the sink at
construction. The sink maps
``telegram.unknown_user``, ``telegram.notification.*``, ``media.ingested``,
``media.ingest_failed``, ``media.swept`` and ``media.egress.*`` to :class:`AuditRecord`
rows with ids/enums/digests/size only — never a path, filename, caption, body, user id
or file bytes. Sweep counts are deliberately not mapped: the frozen audit row has no
count columns, and misusing ``size_bytes`` or ``latency_ms`` would corrupt their
meaning.

No module-level state
---------------------

There is no global runtime, database, bus, provider or settings cache in this module:
a test can create two runtimes and they do not see each other. The only module-level
objects are an immutable enum and a logger handle.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Callable, Mapping
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Any, Final, Protocol, cast

from unsloth_remote import __version__ as PACKAGE_VERSION
from unsloth_remote.config import (
    CONFIG_INVALID,
    CONFIG_LOOPBACK_REFUSED,
    ConfigError,
    Settings,
    StudioSettings,
    TelegramSettings,
    load_settings,
)
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.events import (
    AppStarted,
    EventBus,
    EventFactory,
    EventJournal,
    GatewayTokenRevoked,
    RepositoryJournalStore,
    SingleResolutionLatch,
)
from unsloth_remote.mcp import (
    TOOL_NAMES,
    GatewayServer,
    GatewayServices,
    GatewayStatusProvider,
    token_id,
)
from unsloth_remote.media import FileMediaStore, MediaArtifactEgress, WorkspaceFileIngress
from unsloth_remote.monitoring.clock import SystemClock
from unsloth_remote.monitoring.health import (
    CheckOutcome,
    HealthCheck,
    HealthRegistry,
    HealthSnapshot,
)
from unsloth_remote.monitoring.ids import SystemIdGenerator
from unsloth_remote.monitoring.logging import (
    ComponentLogger,
    LoggingSetup,
    configure_logging,
    get_logger,
)
from unsloth_remote.monitoring.redaction import Redactor
from unsloth_remote.ports import (
    AuditHealth,
    AuditRecord,
    AuditSink,
    CatalogSnapshot,
    Clock,
    IdGenerator,
    IdKind,
    MediaStore,
    MessageRecord,
    Origin,
    Outcome,
    SessionKey,
    SessionRecord,
    SessionStore,
    StudioChatClient,
    StudioSnapshot,
    TelegramHealth,
)
from unsloth_remote.security import (
    APPROVAL_EXPIRED,
    QUESTION_EXPIRED,
    ApprovalService,
    AuditTrail,
    AuditWriter,
    QuestionService,
)
from unsloth_remote.security.audit import (
    AUDIT_REASON_DIR_UNWRITABLE,
    AUDIT_REASON_EXPORT_FAILED,
    AuditExporter,
    as_audit_sink,
)
from unsloth_remote.security.secrets import SecretFileProvider, verify_effective_secrets
from unsloth_remote.storage import Database, ReconcileOptions, reconcile
from unsloth_remote.storage.records import ReconciliationReport
from unsloth_remote.studio import StudioClient
from unsloth_remote.studio.chat import StudioChat
from unsloth_remote.studio.health import StudioCatalogCache, StudioHealthMonitor
from unsloth_remote.telegram import (
    DEFAULT_PERSONA_SLUG,
    ApprovalDecider,
    AuditHook,
    CardLookup,
    ChatLimits,
    QuestionAsker,
    RateLimiter,
    TelegramBot,
    TelegramCardSender,
    TelegramNotificationPort,
)
from unsloth_remote.telegram.files import TelegramFileUploader, UploadBot

__all__ = [
    "AUDIT_COMPONENT",
    "CHECK_TIMEOUT_S",
    "GATEWAY_COMPONENT",
    "GATEWAY_DISABLED",
    "GATEWAY_UNKNOWN",
    "HEALTH_COMPONENTS",
    "TELEGRAM_COMPONENT",
    "LifecycleStep",
    "Runtime",
    "RuntimePhase",
    "SessionRepositoryPort",
    "SessionStoreAdapter",
    "StudioCatalogWorker",
    "StudioChatFactory",
    "StudioClientFactory",
    "StudioClientPort",
    "StudioHealthWorker",
    "TelegramFactory",
    "TelegramTransport",
    "build_secret_provider",
    "build_studio_chat",
    "build_studio_client",
    "build_telegram_transport",
]

_LOG: Final[ComponentLogger] = get_logger("main")

#: Per-probe budget for the four startup health components (§4.7). A local probe that
#: takes longer than this is a `down`, not a slow start.
CHECK_TIMEOUT_S: Final[float] = 5.0

#: The components this composition root registers. Later phases add ``studio`` and
#: ``gateway``; none of them exists yet, and an unregistered component is never
#: reported as ``down`` (§4.7).
HEALTH_COMPONENTS: Final[tuple[str, ...]] = ("config", "storage", "events", "logging")

#: The optional Telegram component (P3-1b). Registered only when the transport is
#: enabled, always ``required=False``: Telegram never gates readiness.
TELEGRAM_COMPONENT: Final[str] = "telegram"

#: The required gateway component (P7-4a). Registered when ``gateway.enabled`` is
#: true and ``required=True``: a gateway that cannot bind aborts startup (§3.2.1).
GATEWAY_COMPONENT: Final[str] = "gateway"

#: The optional audit-export component (P8-2-B2b). It is always registered
#: ``required=False``: an unwritable/unsafe audit directory degrades tier-2 export and
#: is reported as ``degraded`` (path-free reason code), never as a readiness failure.
AUDIT_COMPONENT: Final[str] = "audit"

#: Task name of the tier-1 gateway audit sink worker (P8-2-B1b).
_GATEWAY_AUDIT_TASK_NAME: Final[str] = "gateway-audit-sink"

#: Bound of the in-memory gateway audit queue (a sync hook cannot await storage).
_GATEWAY_AUDIT_QUEUE_SIZE: Final[int] = 256

#: The gateway hook events mapped to tier-1 audit rows. ``gateway.auth_ok`` is
#: deliberately not persisted (one row per request would be noise); the required
#: security events are call outcomes, auth failures, rotation and revocation.
_GATEWAY_AUDIT_EVENTS: Final[frozenset[str]] = frozenset(
    {
        "gateway.call.audited",
        "gateway.auth_failed",
        "gateway.token_rotated",
        "gateway.token_revoked",
    }
)

#: The Telegram audit events (P8-2-B1c-T) mapped to tier-1 rows: unknown-user refusal
#: decisions and notification outcomes. Never a message body or a user id.
_TELEGRAM_AUDIT_EVENTS: Final[frozenset[str]] = frozenset(
    {
        "telegram.unknown_user",
        "telegram.notification.delivered",
        "telegram.notification.queued",
        "telegram.notification.failed",
    }
)

#: The media audit events (P8-2-B1c-M) mapped to tier-1 rows: ingest success/failure,
#: sweeps and artifact egress outcomes. Never a path, filename, caption or bytes.
_MEDIA_AUDIT_EVENTS: Final[frozenset[str]] = frozenset(
    {
        "media.ingested",
        "media.ingest_failed",
        "media.swept",
        "media.egress.delivered",
        "media.egress.queued",
        "media.egress.failed",
    }
)

#: Every hook event this composition root persists. Used only to keep the failure log
#: free of unknown event names; unknown events are ignored by :meth:`_to_record`.
_AUDIT_HOOK_EVENTS: Final[frozenset[str]] = (
    _GATEWAY_AUDIT_EVENTS | _TELEGRAM_AUDIT_EVENTS | _MEDIA_AUDIT_EVENTS
)

#: Allowed shape of one mapped audit field (ids, tool names, enums, hex digests).
#: Rejecting `/`, `\`, whitespace and control characters keeps paths and bodies out.
_AUDIT_FIELD_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")

#: Exact lower-case SHA-256 hex digest shape (``sha256`` / ``args_digest`` columns).
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")

#: ``Runtime.gateway_state`` when ``gateway.enabled`` is false (not an error).
GATEWAY_DISABLED: Final[str] = "disabled"

#: ``Runtime.gateway_state`` before the gateway step (or after a failed start).
GATEWAY_UNKNOWN: Final[str] = "unknown"

#: The three ``TelegramHealth.poller`` tokens of §4.2.9 — the only values that may
#: ever appear in the carrier or in a health record.
POLL_RUNNING: Final[str] = "running"
POLL_BACKOFF: Final[str] = "backoff"
POLL_STOPPED: Final[str] = "stopped"

#: §4.4.2 code for "the Telegram transport cannot deliver right now".
TELEGRAM_UNAVAILABLE: Final[str] = "telegram_unavailable"

#: ``Runtime.telegram_state`` when ``telegram.enabled`` is false: not an error, not
#: ``stopped``, and never a health verdict (§4.7 "unregistered is never down").
TELEGRAM_DISABLED: Final[str] = "disabled"

#: ``Runtime.telegram_state`` for an enabled transport that is not built yet (before
#: the telegram step, or after a failed start that rolled it back).
TELEGRAM_UNKNOWN: Final[str] = "unknown"

#: The only loopback literal the gateway may bind (§2 rule 1, §4.5.4).
_LOOPBACK_HOST: Final[str] = "127.0.0.1"

#: Task name of the background media cleanup sweeper (P5-8c); a test asserts no task
#: with this name outlives the runtime or a rolled-back start.
_MEDIA_SWEEPER_TASK_NAME: Final[str] = "media-cleanup"

#: The audit event for a startup emergency revocation (H-3, ``INTERFACES.md`` §3.4.3
#: step 5, ``SECURITY.md`` §3.3 step 5). The bus event keeps the frozen §4.3.2 dotted
#: name ``gateway.token.revoked``; the audit row uses the documented token_revoked name.
_TOKEN_REVOKED_AUDIT_EVENT: Final[str] = "gateway.token_revoked"


def build_secret_provider(env: Mapping[str, str] | None = None) -> SecretFileProvider:
    """Build a fresh secret-file provider from one environment snapshot (P2-1b).

    This is the one seam through which the composition root reaches ``secrets/``: it
    performs the file read, the owner-only ACL check, the grammar check and the
    effective-distinctness check, and it never re-reads afterwards. A reload must call
    it again rather than reuse a snapshot, because secrets never hot-reload (§4.5.5).

    Args:
        env: the environment snapshot (already copied by the caller); ``None`` means
            ``os.environ``.

    Returns:
        A ready :class:`~unsloth_remote.security.secrets.SecretFileProvider`. A missing
        secret file yields a provider that defines nothing — whether a secret is
        *required* stays ``config``'s decision.

    Failure modes:
        :class:`~unsloth_remote.config.ConfigError`: ``config_secret_file_permissions``
        (ACL), ``config_secret_collision`` (two effective secrets equal) or
        ``config_invalid`` (link, traversal, oversized or malformed file). No error
        carries a secret value or a filesystem path.
    """
    return SecretFileProvider.from_environment(env)


def _canonical(path: Path) -> Path:
    """Return the resolved absolute form of a configured path.

    The provider exposes the canonical identity of the file it loaded
    (``SecretFileProvider.path``), so the configured side must be canonicalised the
    same way before the two are compared: otherwise ``./secrets/../secrets/x.env`` and
    ``secrets/x.env`` would look different when they are the same file.

    Args:
        path: an absolute or relative path; a relative one is resolved by the caller
            against the process working directory, as ``security.secrets`` does.

    Returns:
        ``path.resolve()``, or ``os.path.abspath(path)`` when the platform cannot
        canonicalise it — the same fallback ``security.secrets._resolve_identity`` uses,
        so the two values stay comparable.

    Failure modes: none; the fallback never raises for a path under test.
    """
    try:
        return path.resolve()
    except OSError:  # pragma: no cover - resolve() succeeds for these paths in practice
        return Path(os.path.abspath(path))


class StudioClientPort(Protocol):
    """The slice of ``StudioClient`` the composition root owns (P3-4b).

    Declared with flat primitives for the same reason as
    :class:`TelegramTransport`: the runtime builds and closes one Studio client and
    needs nothing else from it, so a unit test can substitute a fake without an
    ``httpx`` transport, a credential or a socket. Everything a *turn* needs
    (``complete``/``stream``/``loaded_models``) is the frozen
    :class:`~unsloth_remote.ports.StudioChatClient` port, held by the chat adapter.
    """

    async def aclose(self) -> None:
        """Close the client and release its connection pool.

        Inputs: none. Outputs: ``None``; idempotent (a second call is a no-op).

        Failure modes: none surfaced for a normal failure; propagates
        :class:`asyncio.CancelledError` so a cancelled shutdown stays retryable.
        """
        ...


class StudioClientFactory(Protocol):
    """Build the Studio HTTP client from the ``studio`` section (P3-4b).

    The composition root is the only place that constructs it, so the seam is a
    callable a test replaces instead of patching ``httpx``.
    """

    def __call__(self, settings: StudioSettings) -> StudioClientPort:
        """Return an unrequested client.

        Args:
            settings: the immutable ``studio.*`` section (it carries the API key; it is
                never logged).

        Returns:
            A client that has performed no I/O. Building opens a connection pool but
            sends nothing.

        Failure modes: ``config_secret_missing`` when ``studio.api_key`` is unset — a
        value-free error (``StudioClient`` refuses to exist without a credential).
        """
        ...


class StudioChatFactory(Protocol):
    """Build the chat adapter over a Studio client (P3-4b).

    Separate from :class:`StudioClientFactory` so a test can wire a fake chat without a
    fake client, and so a future adapter (streaming, P3-5) can replace the default
    without touching the client seam.
    """

    def __call__(self, client: StudioClientPort, settings: StudioSettings) -> StudioChatClient:
        """Return the chat port bound to ``client``.

        Args:
            client: the client just built by :class:`StudioClientFactory`.
            settings: the same immutable ``studio.*`` section the client was built from.

        Returns:
            A :class:`~unsloth_remote.ports.StudioChatClient`: no I/O, no task and no
            connection of its own.

        Failure modes: :class:`ValueError` for an out-of-range adapter argument (a wiring
        error, raised before the transport is built).
        """
        ...


def build_studio_client(settings: StudioSettings) -> StudioClientPort:
    """Build the default Studio client: the real :class:`StudioClient` (P4-1).

    This is the production :class:`StudioClientFactory`; :class:`Runtime` uses it unless
    a test injects its own. Construction validates the credential and opens one
    ``httpx.AsyncClient``; it performs **no** request, so a Studio that is down cannot
    fail the startup.

    Args:
        settings: the ``studio.*`` section. ``api_key`` must be set.

    Returns:
        An unrequested :class:`~unsloth_remote.studio.api_client.StudioClient`.

    Failure modes: :class:`~unsloth_remote.config.ConfigError` (``config_secret_missing``)
    when ``studio.api_key`` is unset; nothing else, and no error names a value.
    """
    return StudioClient(settings)


def build_studio_chat(client: StudioClientPort, settings: StudioSettings) -> StudioChatClient:
    """Build the default chat adapter: :class:`~unsloth_remote.studio.chat.StudioChat`.

    Args:
        client: the client built by :func:`build_studio_client` (or an injected fake).
        settings: the ``studio.*`` section.

    Returns:
        The frozen §4.2.4 chat port over that client.

    Failure modes: :class:`ValueError` from the adapter's own argument validation (a
    wiring error). The ``cast`` is deliberate: the protocol exists so a *test* can inject
    a fake client, while :class:`~unsloth_remote.studio.chat.StudioChat` requires the
    concrete client, which is what the default factory always gets at runtime.
    """
    return StudioChat(cast(StudioClient, client), settings)


class StudioHealthWorker(Protocol):
    """The slice of :class:`StudioHealthMonitor` the runtime starts and stops (P7-4a)."""

    def snapshot(self) -> StudioSnapshot:
        """Return the cached Studio snapshot without I/O."""
        ...

    async def start(self) -> None:
        """Start the background probe loop (idempotent)."""
        ...

    async def stop(self) -> None:
        """Cancel and await the probe loop, leaving no orphan task."""
        ...


class StudioCatalogWorker(Protocol):
    """The slice of :class:`StudioCatalogCache` the runtime starts and stops (P7-4a)."""

    def snapshot(self) -> CatalogSnapshot:
        """Return the last good catalog snapshot without I/O."""
        ...

    async def start(self) -> None:
        """Start the background refresh loop (idempotent)."""
        ...

    async def stop(self) -> None:
        """Cancel and await the refresh loop, leaving no orphan task."""
        ...


class GatewayServerPort(Protocol):
    """The slice of :class:`~unsloth_remote.mcp.GatewayServer` the runtime drives."""

    @property
    def running(self) -> bool:
        """Whether the listener is bound and serving."""
        ...

    @property
    def runtime(self) -> object:
        """The tool runtime (carries the pending counters for ``get_status``)."""
        ...

    @property
    def registry(self) -> object:
        """The session table (carries the live session count for ``get_status``)."""
        ...

    @property
    def started_mono(self) -> float:
        """The monotonic reading taken when the listener bound."""
        ...

    @property
    def bound_port(self) -> int:
        """The port currently bound."""
        ...

    async def start(self) -> int:
        """Bind the loopback port and start serving."""
        ...

    async def stop(self) -> None:
        """Drain in-flight requests and stop the listener (idempotent)."""
        ...


class _BotApiSurface(Protocol):
    """The Bot API methods the lazy proxy forwards after the bot exists."""

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        disable_web_page_preview: bool = True,
        reply_markup: object | None = None,
    ) -> object:
        """Send one message."""
        ...

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        reply_markup: object | None = None,
    ) -> object:
        """Edit one message in place."""
        ...

    async def edit_message_reply_markup(
        self,
        chat_id: int,
        message_id: int,
        *,
        reply_markup: object | None = None,
    ) -> object:
        """Edit one message's inline keyboard."""
        ...


class _LazyBotProxy:
    """Lazy ``CardBot``/``MessageSender`` proxy bound after the Telegram app exists.

    The card sender and approval/question services must be constructed *before*
    :class:`TelegramBot` (the bot needs them for callbacks), while the Bot API surface
    only exists once the application is built/started. This proxy breaks that cycle
    without editing ``telegram`` modules: construction stores nothing, :meth:`bind`
    records the bot after ``start()``, and a call before binding fails with the typed
    ``telegram_unavailable`` error instead of an ``AttributeError``.

    Failure modes: methods propagate the bot's exceptions unchanged (the card/notifier
    layers convert delivery errors to receipts); a call before binding raises
    :class:`~unsloth_remote.errors.UnslothRemoteError` ``telegram_unavailable``.
    """

    __slots__ = ("_sender",)

    def __init__(self) -> None:
        """Create an unbound proxy. Failure modes: none."""
        self._sender: _BotApiSurface | None = None

    @property
    def bound(self) -> bool:
        """Whether a Bot API surface has been bound. Failure modes: none."""
        return self._sender is not None

    @property
    def sender(self) -> object | None:
        """Return the bound Bot API surface, or ``None`` before binding (P5-8c).

        Inputs: none. Outputs: the object bound by :meth:`bind`, or ``None``.
        Failure modes: none; the uploader's zero-argument provider turns ``None`` into
        the fail-closed ``telegram_unavailable`` receipt instead of raising.
        """
        return self._sender

    def bind(self, sender: object) -> None:
        """Bind the proxy to the bot surface (idempotent last bind wins). None."""
        self._sender = cast(_BotApiSurface, sender)

    def _require(self) -> _BotApiSurface:
        """Return the bound bot or raise ``telegram_unavailable``. Never returns ``None``."""
        if self._sender is None:
            raise UnslothRemoteError(
                "telegram_unavailable",
                message="the Telegram bot is not started yet",
            )
        return self._sender

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        disable_web_page_preview: bool = True,
        reply_markup: object | None = None,
    ) -> object:
        """Forward ``sendMessage`` to the bound bot.

        Failure modes: the bot's exception unchanged, or ``telegram_unavailable`` when
        unbound.
        """
        return await self._require().send_message(
            chat_id,
            text,
            parse_mode=parse_mode,
            disable_web_page_preview=disable_web_page_preview,
            reply_markup=reply_markup,
        )

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        reply_markup: object | None = None,
    ) -> object:
        """Forward ``editMessageText`` to the bound bot.

        Failure modes: the bot's exception unchanged, or ``telegram_unavailable`` when
        unbound.
        """
        return await self._require().edit_message_text(
            chat_id,
            message_id,
            text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
        )

    async def edit_message_reply_markup(
        self,
        chat_id: int,
        message_id: int,
        *,
        reply_markup: object | None = None,
    ) -> object:
        """Forward ``editMessageReplyMarkup`` to the bound bot.

        Failure modes: the bot's exception unchanged, or ``telegram_unavailable`` when
        unbound.
        """
        return await self._require().edit_message_reply_markup(
            chat_id,
            message_id,
            reply_markup=reply_markup,
        )


class _MediaCleanupSweeper:
    """Background media cleanup sweeper over a ``MediaStore`` (P5-8c).

    Runs one best-effort ``store.sweep(clock.now())`` inside :meth:`start` (awaited, so
    the startup sweep is deterministic and cannot race readiness) and then repeats it
    every ``media.cleanup_interval_s`` on one named asyncio task. The 900 s cadence is a
    real-time :func:`asyncio.sleep`, never the injected clock's ``sleep_until``: a
    :class:`~unsloth_remote.monitoring.clock.ManualClock` would return immediately and
    spin the loop.

    Args:
        store: the open :class:`~unsloth_remote.ports.MediaStore`.
        clock: injected clock; supplies the timezone-aware ``now`` for each sweep.
        interval_s: seconds between periodic sweeps (``media.cleanup_interval_s``).

    Inputs: none beyond the constructor; :meth:`start` and :meth:`stop` drive it.
    Outputs: structured per-sweep counts (``app.media_swept``) and value-free failure
    events (``app.media_sweep_failed``).

    Failure modes: :meth:`start` raises :class:`ValueError` for a non-positive interval;
    a failing sweep is logged with its code/class only (never a message, path or body)
    and never fails startup or stops the loop. :meth:`stop` cancels and awaits the task,
    leaving no orphan; a cancellation of the stop itself propagates so shutdown stays
    retryable.
    """

    __slots__ = ("_clock", "_interval_s", "_store", "_task")

    def __init__(self, store: MediaStore, *, clock: Clock, interval_s: float) -> None:
        """Create an unstarted sweeper. Failure modes: ``ValueError`` for interval <= 0."""
        interval = float(interval_s)
        if interval <= 0.0:
            raise ValueError("media cleanup interval must be positive")
        self._store = store
        self._clock = clock
        self._interval_s = interval
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Run the startup sweep and launch the periodic task (idempotent).

        Failure modes: none surfaced from the sweep (best effort, logged); propagates
        :class:`asyncio.CancelledError` if the caller is cancelled mid-sweep.
        """
        if self._task is not None and not self._task.done():
            return
        await self.sweep_once()
        self._task = asyncio.create_task(self._run(), name=_MEDIA_SWEEPER_TASK_NAME)

    async def sweep_once(self) -> None:
        """Run one sweep, logging counts or a value-free failure.

        Inputs: none. Outputs: ``None``.
        Failure modes: never raises for a sweep error; propagates
        :class:`asyncio.CancelledError` so cancellation is never mistaken for a failure.
        """
        try:
            report = await self._store.sweep(self._clock.now())
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - best effort: a sweep cannot fail startup
            _LOG.error(
                "app.media_sweep_failed",
                error_code=getattr(exc, "code", "internal"),
                error_class=type(exc).__name__,
            )
            return
        _LOG.info(
            "app.media_swept",
            deleted=report.deleted,
            freed_bytes=report.freed_bytes,
            skipped_referenced=report.skipped_referenced,
            failures=report.failures,
        )

    async def _run(self) -> None:
        """Wait one interval, sweep, repeat until cancelled."""
        while True:
            await asyncio.sleep(self._interval_s)
            await self.sweep_once()

    async def stop(self) -> None:
        """Cancel and await the periodic task (idempotent, no orphan task).

        Failure modes: none surfaced for a normal stop or a loop crash (logged without a
        body or path); propagates :class:`asyncio.CancelledError` when the caller
        cancels the stop, so the runtime can restore the reference and retry.
        """
        task, self._task = self._task, None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return
        except Exception:  # noqa: BLE001 - a crashed loop cannot block shutdown
            _LOG.error("app.media_sweeper_failed", step="stop")


class SessionRepositoryPort(Protocol):
    """The slice of ``SessionRepository`` :class:`SessionStoreAdapter` delegates to.

    Only the five frozen §4.2.7 operations are declared, so the adapter cannot quietly
    start using a storage method that is not part of the port. ``bind_persona`` and
    ``reset`` answer ``bool`` here because the repository reports whether a row changed;
    the adapter drops that value to satisfy the protocol (``None``).
    """

    async def get_or_create(self, key: SessionKey) -> SessionRecord:
        """Return the session for ``key``, creating it on first use."""
        ...

    async def bind_persona(self, session_id: str, persona_slug: str) -> bool:
        """Bind a session to a persona slug; ``True`` when a row was updated."""
        ...

    async def append_message(self, msg: MessageRecord) -> None:
        """Append one message and advance the session counters."""
        ...

    async def history(self, session_id: str, limit: int) -> tuple[MessageRecord, ...]:
        """Return the newest ``limit`` messages, oldest first."""
        ...

    async def reset(self, session_id: str) -> bool:
        """Archive a session; ``True`` when it was active and became archived."""
        ...


class SessionStoreAdapter:
    """Adapt ``Database.sessions`` to the frozen §4.2.7 :class:`SessionStore` port.

    The repository is the owner of the rows, the ids and the transaction; this class only
    narrows the two ``bool``-returning methods to the protocol's ``None`` and hides the
    methods that are not part of the port. It holds no state beyond the repository
    reference, creates no task and is not a cache: every call delegates.

    Args:
        repository: the open ``Database.sessions`` repository (or a test double).

    Failure modes: none of its own. Every documented ``storage_*`` failure of the
    repository propagates unchanged, and a cancellation propagates untouched.
    """

    __slots__ = ("_repository",)

    def __init__(self, repository: SessionRepositoryPort) -> None:
        """Store the repository delegate. Failure modes: none."""
        self._repository = repository

    async def get_or_create(self, key: SessionKey) -> SessionRecord:
        """Delegate :meth:`SessionRepositoryPort.get_or_create`.

        Inputs: a :class:`~unsloth_remote.ports.SessionKey`. Outputs: the existing or new
        :class:`~unsloth_remote.ports.SessionRecord`.
        Failure modes: the repository's ``storage_*`` taxonomy.
        """
        return await self._repository.get_or_create(key)

    async def bind_persona(self, session_id: str, persona_slug: str) -> None:
        """Delegate :meth:`SessionRepositoryPort.bind_persona` and drop its ``bool``.

        Inputs: session id and persona slug. Outputs: ``None`` (§4.2.7 shape).
        Failure modes: the repository's ``storage_*`` taxonomy.
        """
        await self._repository.bind_persona(session_id, persona_slug)

    async def append_message(self, msg: MessageRecord) -> None:
        """Delegate :meth:`SessionRepositoryPort.append_message`.

        Inputs: a :class:`~unsloth_remote.ports.MessageRecord` (already capped by the
        caller). Outputs: ``None``.
        Failure modes: the repository's ``storage_*`` taxonomy.
        """
        await self._repository.append_message(msg)

    async def history(self, session_id: str, limit: int) -> tuple[MessageRecord, ...]:
        """Delegate :meth:`SessionRepositoryPort.history`.

        Inputs: session id and a positive limit. Outputs: up to ``limit`` records, oldest
        first; empty for an unknown session.
        Failure modes: the repository's ``storage_*`` taxonomy and :class:`ValueError`
        for a non-positive limit.
        """
        return await self._repository.history(session_id, limit)

    async def reset(self, session_id: str) -> None:
        """Delegate :meth:`SessionRepositoryPort.reset` and drop its ``bool``.

        Inputs: session id. Outputs: ``None`` (§4.2.7 shape); the repository archives,
        it never deletes.
        Failure modes: the repository's ``storage_*`` taxonomy.
        """
        await self._repository.reset(session_id)


def _session_store_conformance(store: SessionStoreAdapter) -> SessionStore:
    """Assert at type-check time that the adapter is the frozen §4.2.7 session store."""
    return store


class TelegramTransport(Protocol):
    """The slice of the Telegram transport the composition root drives (P3-1b).

    Declared as a protocol with flat primitives so the lifecycle can be driven by the
    real :class:`~unsloth_remote.telegram.TelegramBot` **and** by a unit-test fake, with
    no import of ``python-telegram-bot`` in a test and no token anywhere near the
    runtime. The runtime only ever asks three questions: start, stop, and the poller
    token the frozen ``TelegramHealth`` carries (§4.2.9).
    """

    @property
    def poller(self) -> str:
        """Return the poller token: ``running``, ``backoff`` or ``stopped``.

        Inputs: none. Outputs: one of the three §4.2.9 tokens. Failure modes: none —
        a value outside the set is normalised by :func:`_poller_token` before it is
        reported.
        """
        ...

    async def start(self) -> None:
        """Build, initialise and start long polling.

        Inputs: none. Outputs: ``None`` once polling runs.

        Failure modes: ``config_*`` for an unusable configuration, or any transport
        error. The implementation rolls its own application back before raising; the
        composition root then runs :meth:`stop` as part of its startup rollback, so a
        failed start leaves neither a listener nor a task behind.
        """
        ...

    async def stop(self) -> None:
        """Stop polling and close the transport.

        Inputs: none. Outputs: ``None``; idempotent (a second call is a no-op).

        Failure modes: none surfaced for a normal failure; propagates
        :class:`asyncio.CancelledError` so a cancelled shutdown can be retried.
        """
        ...


class TelegramFactory(Protocol):
    """Build the Telegram transport from the ``telegram`` section plus injectables.

    The composition root is the only place that constructs a transport, so the
    collaborator wiring (health probe, id generator, monotonic clock, and the two
    ``/chat`` ports) is fixed here and a test replaces the whole factory instead of
    patching internals.
    """

    def __call__(
        self,
        settings: TelegramSettings,
        *,
        health: Callable[[], HealthSnapshot],
        ids: IdGenerator,
        clock: Callable[[], float],
        chat: StudioChatClient | None = None,
        sessions: SessionStore | None = None,
        persona_slug: str = DEFAULT_PERSONA_SLUG,
        chat_limits: ChatLimits | None = None,
        approvals: ApprovalDecider | None = None,
        questions: QuestionAsker | None = None,
        card_lookup: CardLookup | None = None,
        audit: AuditHook | None = None,
    ) -> TelegramTransport:
        """Return an unstarted transport.

        Args:
            settings: the immutable ``telegram`` section (it carries the token; it is
                never logged).
            health: the health probe ``/status`` renders (``Runtime.snapshot``: cheap,
                no I/O).
            ids: the injected id generator (§4.8.2, Q-4.5).
            clock: monotonic seconds for dedupe and refusal throttling.
            chat: the Studio chat port (§4.2.4) for ``/chat``, or ``None``. With
                ``sessions`` it is what makes the command exist at all (P3-4a/P3-4b).
            sessions: the session/message port (§4.2.7), the other half of ``/chat``.
            persona_slug: the persona a plain ``/chat`` conversation is bound to
                (``agents.default_persona``).
            chat_limits: context/prompt bounds for one turn (``agents.context_*``).
            approvals: storage-backed approval service for inline callbacks and
                ``/approve``/``/reject`` (P7-3/P7-4a), or ``None``.
            questions: storage-backed question service for option callbacks and
                reply-to-card answers, or ``None``.
            card_lookup: maps a question-card message id back to its ``qst_`` id
                (normally :class:`TelegramCardSender`).
            audit: the optional synchronous audit hook (P8-2-B1c-T) the composition
                root passes so unknown-user refusals reach ``audit_logs``.

        Returns:
            An unstarted transport. Building performs no I/O.

        Failure modes: ``config_*`` when the token is missing — a value-free error; and
        :class:`ValueError` from the ``/chat`` wiring check (invalid persona slug or
        reply size) before the bot can answer anyone.
        """
        ...


def build_telegram_transport(
    settings: TelegramSettings,
    *,
    health: Callable[[], HealthSnapshot],
    ids: IdGenerator,
    clock: Callable[[], float],
    chat: StudioChatClient | None = None,
    sessions: SessionStore | None = None,
    persona_slug: str = DEFAULT_PERSONA_SLUG,
    chat_limits: ChatLimits | None = None,
    approvals: ApprovalDecider | None = None,
    questions: QuestionAsker | None = None,
    card_lookup: CardLookup | None = None,
    audit: AuditHook | None = None,
) -> TelegramTransport:
    """Build the default Telegram transport: the real :class:`TelegramBot` (P3-1).

    This is the production :class:`TelegramFactory`; :class:`Runtime` uses it unless a
    test injects its own. Building is side-effect free: the
    ``python-telegram-bot`` application is created on the first :meth:`start`, so no
    socket, no token validation and no event-loop policy is touched here.

    Args:
        settings: the ``telegram`` section. ``enabled`` is the caller's decision; the
            token is read later, inside the transport.
        health: the probe ``/status`` renders; ``Runtime.snapshot`` is the intended
            value (last observed verdicts, never a fresh network probe).
        ids: the injected id generator, used for the ``corr_id`` of an error record and
            the ids of a stored chat turn.
        clock: monotonic seconds source for dedupe and the refusal throttle.
        chat: the Studio chat port; ``/chat`` is registered only when this and
            ``sessions`` are both present (P3-4a).
        sessions: the session/message port; the other half of ``/chat``.
        persona_slug: the persona a plain ``/chat`` conversation is bound to.
        chat_limits: context/prompt bounds for one turn.
        approvals: approval service for callbacks and fallback commands (P7-3).
        questions: question service for option/reply handlers.
        card_lookup: question-card message-id lookup.
        audit: optional synchronous audit hook forwarded to the bot (P8-2-B1c-T).

    Returns:
        A :class:`~unsloth_remote.telegram.TelegramBot` that has not started.

    Failure modes: none — construction validates nothing and performs no I/O; a
    missing token is refused by :meth:`~unsloth_remote.telegram.TelegramBot.start`,
    which surfaces ``config_secret_missing`` without naming a value.
    """
    return TelegramBot(
        settings,
        health=health,
        ids=ids,
        clock=clock,
        chat=chat,
        sessions=sessions,
        persona_slug=persona_slug,
        chat_limits=chat_limits,
        approvals=approvals,
        questions=questions,
        card_lookup=card_lookup,
        audit=audit,
    )


class RuntimePhase(StrEnum):
    """The coarse lifecycle state of one :class:`Runtime`.

    ``created`` → ``starting`` → ``running`` → ``stopping`` → ``stopped``, with
    ``failed`` when a start rolled back. The phase is what :meth:`Runtime.start` and
    :meth:`Runtime.stop` switch on to stay idempotent; it is never derived from the
    presence of an attribute.
    """

    CREATED = "created"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


class LifecycleStep(StrEnum):
    """One completed lifecycle step, recorded for diagnostics and tests.

    :attr:`Runtime.steps` is the ordered trace. It is the executable form of
    ``ARCHITECTURE.md`` §1.4, so a test can assert the contract without patching
    internals: a startup trace always begins
    ``config, logging, secrets, storage, reconcile, events, health, ready``, with
    ``telegram`` between ``health`` and ``gateway`` **only** when its transport is
    enabled and ``gateway`` between ``telegram`` and ``ready`` **only** when the
    gateway is enabled (a disabled subsystem records no step at all). A shutdown trace
    is ``stop``, then ``studio_closed`` **only** when a Studio client was built and
    closed (P3-4b), then ``drain, storage_closed, logs_flushed, stopped``.
    """

    CONFIG = "config"
    LOGGING = "logging"
    SECRETS = "secrets"
    STORAGE = "storage"
    RECONCILE = "reconcile"
    EVENTS = "events"
    HEALTH = "health"
    TELEGRAM = "telegram"
    GATEWAY = "gateway"
    READY = "ready"
    ROLLBACK = "rollback"
    STOP = "stop"
    STUDIO_CLOSED = "studio_closed"
    DRAIN = "drain"
    STORAGE_CLOSED = "storage_closed"
    LOGS_FLUSHED = "logs_flushed"
    STOPPED = "stopped"


def _internal(message: str) -> UnslothRemoteError:
    """Build the §4.4.2 catch-all error used for a lifecycle wiring defect.

    Args:
        message: one plain sentence naming the step, never a path or a secret.

    Returns:
        ``UnslothRemoteError("internal")`` with ``retryable=False``.

    Failure modes: none.
    """
    return UnslothRemoteError("internal", message=message)


def _pending_counter(servers: list[GatewayServerPort], field: str) -> int:
    """Read one live pending counter from the gateway runtime's state.

    Args:
        servers: the one-element holder assigned by the runtime once the server exists.
        field: ``approvals`` or ``questions``.

    Returns:
        The counter value, or ``0`` when the server or its runtime is not available
        yet. Never raises (``GatewayStatusProvider`` also guards its callables).

    Failure modes: none; a missing attribute degrades to ``0``.
    """
    if not servers:
        return 0
    runtime_obj = getattr(servers[0], "runtime", None)
    state = getattr(runtime_obj, "state", None)
    counters = getattr(state, "counters", None)
    value = getattr(counters, field, 0)
    return max(0, int(value)) if isinstance(value, int) else 0


def _session_count(servers: list[GatewayServerPort]) -> int:
    """Read the number of live MCP sessions from the gateway session registry.

    Args:
        servers: the one-element holder assigned by the runtime once the server exists.

    Returns:
        The registry's ``count()`` or ``0`` when unavailable. Never raises.

    Failure modes: none; any unexpected shape degrades to ``0``.
    """
    if not servers:
        return 0
    registry = getattr(servers[0], "registry", None)
    count = getattr(registry, "count", None)
    if not callable(count):
        return 0
    try:
        return max(0, int(count()))
    except Exception:  # noqa: BLE001 - status must never fail on a counter read
        return 0


def _poller_token(value: object) -> str:
    """Normalise a transport's poller state to a frozen §4.2.9 token.

    ``TelegramHealth.poller`` is a closed set of three strings, so a transport that
    answers anything else (a fake in a test, a future implementation) must never leak
    an out-of-contract value into a health record or a ``/status`` line.

    Args:
        value: whatever the transport reported.

    Returns:
        ``running``, ``backoff`` or ``stopped``; an unexpected value becomes
        ``stopped``, which is the fail-safe reading (nothing is polling).

    Failure modes: none.
    """
    if value == POLL_RUNNING:
        return POLL_RUNNING
    if value == POLL_BACKOFF:
        return POLL_BACKOFF
    return POLL_STOPPED


def _build_redactor(settings: Settings) -> Redactor:
    """Build the configured redactor shared by logging and the audit exporter (P8-2-B2b).

    Inputs:
        settings: the immutable snapshot; reads the four secret carriers
            (``telegram.bot_token``, ``studio.api_key``, ``gateway.token``,
            ``gateway.token_previous``) and ``security.redaction_extra_patterns``.

    Outputs:
        A :class:`~unsloth_remote.monitoring.redaction.Redactor` that masks the six
        built-in shapes, the configured secret values and every extra pattern. The
        values are handed straight to the redactor and never logged, formatted or
        returned.

    Failure modes:
        :class:`ValueError` from :class:`Redactor` for an invalid extra pattern (a
        configuration validation error, raised before any audit row can be written).
    """
    secrets: list[str] = []
    for candidate in (
        settings.telegram.bot_token,
        settings.studio.api_key,
        settings.gateway.token,
        settings.gateway.token_previous,
    ):
        if candidate is None:
            continue
        try:
            raw = candidate.get_secret_value()
        except Exception:  # noqa: BLE001 - a masking source must never fail startup
            continue
        if raw:
            secrets.append(raw)
    return Redactor(
        secrets=secrets,
        extra_patterns=settings.security.redaction_extra_patterns,
    )


def _safe_audit_field(value: object) -> str | None:
    """Return one audit field only when it is an id/enum/digest-shaped string.

    Inputs:
        value: a raw value from a gateway audit hook field.

    Outputs:
        The value when it is a short single-token string (digits, letters, ``_``,
        ``.``, ``:``, ``-``), unchanged; ``None`` for anything else. A value that the
        configured redactor would mask is also rejected, so a token-shaped string that
        reached an id field by mistake never reaches a row.

    Failure modes: none; never raises and never includes the rejected value in a log.
    """
    if not isinstance(value, str) or not value or len(value) > 128:
        return None
    if _AUDIT_FIELD_RE.fullmatch(value) is None:
        return None
    return value


def _safe_latency_ms(value: object) -> int | None:
    """Return a bounded non-negative integer latency, or ``None``.

    Inputs: a raw ``latency_ms`` field from the gateway hook.
    Outputs: the int when it is not a bool and lies in ``0..10**9``; ``None`` otherwise.
    Failure modes: none.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if 0 <= value <= 1_000_000_000:
        return value
    return None


def _safe_size_bytes(value: object) -> int | None:
    """Return a bounded non-negative byte size, or ``None``.

    Inputs: a raw ``size_bytes`` field from the gateway hook.
    Outputs: the int when it is not a bool and lies in ``0..10**12``; ``None`` otherwise.
    Failure modes: none.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if 0 <= value <= 1_000_000_000_000:
        return value
    return None


class _GatewayAuditSink:
    """Sync audit hook that persists ids/enums/digests only through a bounded queue.

    The gateway/server, token authority, Telegram transport/notifier and media
    store/egress call their audit hook synchronously (``(event, fields) -> None``),
    while the tier-1 sink (:class:`~unsloth_remote.security.audit.AuditExporter`)
    appends asynchronously. This adapter maps the four gateway security events
    (``gateway.call.audited``, ``gateway.auth_failed``, ``gateway.token_rotated``,
    ``gateway.token_revoked``), the Telegram events (``telegram.unknown_user`` and
    ``telegram.notification.*``) and the media events (``media.ingested``,
    ``media.ingest_failed``, ``media.swept`` and ``media.egress.*``) to
    :class:`~unsloth_remote.ports.AuditRecord` rows with ids, enums and digests only
    (including ``artifact_id``, ``send_id``, ``notification_id``, ``sha256`` and
    ``size_bytes`` — never a path, filename, caption, body, user id or bytes),
    enqueues them on a bounded in-memory queue and lets one background task call
    ``writer.append``. The hook returns immediately and never raises, so a slow or
    failing sink can never break authentication, a tool call, routing, sending,
    ingest or a sweep (B1a/B1b/B1c failure policy). Sweep counts are not mapped: the
    frozen row has no count columns.

    Inputs:
        database: the open database (id generator, schema version, clock).
        writer: the tier-1 append target, normally ``as_audit_sink(exporter)``.
        clock: the runtime clock (the record ``ts_ms``).
        redactor: configured redactor; a field value the redactor would mask is dropped
            instead of stored.
        max_queue: bound of the queue; an overflow drops the row and logs an ERROR with
            counters only (never the event body or a secret).

    Outputs:
        :meth:`__call__` enqueues one record; :meth:`start` / :meth:`stop` own the one
        named background task.

    Failure modes:
        None surfaced to the hook. A writer failure is logged (event name, error class
        and counters only) and the row is not retried; the caller is never failed.
        :meth:`stop` propagates :class:`asyncio.CancelledError` after restoring the
        task reference so a cancelled shutdown stays retryable.
    """

    __slots__ = (
        "_closing",
        "_clock",
        "_database",
        "_dropped",
        "_failed",
        "_max_queue",
        "_queue",
        "_redactor",
        "_task",
        "_writer",
    )

    def __init__(
        self,
        *,
        database: Database,
        writer: AuditSink,
        clock: Clock,
        redactor: Redactor,
        max_queue: int = _GATEWAY_AUDIT_QUEUE_SIZE,
    ) -> None:
        """Build an unstarted sink. Failure modes: ``ValueError`` for max_queue <= 0."""
        if max_queue < 1:
            raise ValueError("max_queue must be positive")
        self._database = database
        self._writer = writer
        self._clock = clock
        self._redactor = redactor
        self._max_queue = int(max_queue)
        self._queue: asyncio.Queue[AuditRecord | None] = asyncio.Queue(maxsize=self._max_queue)
        self._task: asyncio.Task[None] | None = None
        self._closing = False
        self._dropped = 0
        self._failed = 0

    def __call__(self, event: str, fields: Mapping[str, Any]) -> None:
        """Map and enqueue one audit event; never raises.

        Inputs:
            event: one of the mapped gateway, Telegram or media event names.
            fields: the hook's id/enum/digest mapping (unknown keys are ignored).

        Outputs:
            ``None``. The row is appended asynchronously by the background task.

        Failure modes:
            None surfaced: a full queue or a closing sink logs an ERROR with counters
            only and returns; the auth/tool call is never failed.
        """
        if self._closing:
            self._log_dropped(event, reason="closed")
            return
        try:
            record = self._to_record(event, fields)
        except Exception as exc:  # noqa: BLE001 - a hook failure must never break auth/calls
            _LOG.error(
                "audit.gateway_map_failed",
                audit_event=event if event in _AUDIT_HOOK_EVENTS else "unknown",
                error_class=type(exc).__name__,
            )
            return
        if record is None:
            return
        try:
            self._queue.put_nowait(record)
        except asyncio.QueueFull:
            self._log_dropped(event, reason="full")
        except Exception as exc:  # noqa: BLE001 - defensive: hook must never raise
            _LOG.error(
                "audit.gateway_enqueue_failed",
                audit_event=record.event,
                error_class=type(exc).__name__,
            )

    def _log_dropped(self, event: str, *, reason: str) -> None:
        """Count and log one dropped hook event with no field value or secret."""
        self._dropped += 1
        _LOG.error(
            "audit.gateway_dropped",
            audit_event=event if event in _AUDIT_HOOK_EVENTS else "unknown",
            reason=reason,
            dropped=self._dropped,
        )

    async def start(self) -> None:
        """Start the one named background worker (idempotent).

        Failure modes: none; a second call while the task runs is a no-op. Propagates
        :class:`asyncio.CancelledError` if the caller is cancelled.
        """
        if self._task is not None and not self._task.done():
            return
        self._closing = False
        self._task = asyncio.create_task(self._run(), name=_GATEWAY_AUDIT_TASK_NAME)

    async def _run(self) -> None:
        """Drain queued records through ``writer.append`` until the ``None`` sentinel."""
        while True:
            record = await self._queue.get()
            try:
                if record is None:
                    return
                try:
                    await self._writer.append(record)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - sink failure never breaks callers
                    self._failed += 1
                    _LOG.error(
                        "audit.gateway_append_failed",
                        audit_event=record.event,
                        error_class=type(exc).__name__,
                        failed=self._failed,
                    )
            finally:
                self._queue.task_done()

    async def stop(self) -> None:
        """Drain queued rows, then stop the background worker (idempotent, no orphan).

        Inputs: none. Outputs: ``None`` once every queued record has been handed to the
        writer (or the sink was never started).

        Failure modes: none surfaced — a failed append was already logged and drained;
        propagates :class:`asyncio.CancelledError` after restoring the task reference so
        a cancelled shutdown stays retryable.
        """
        task, self._task = self._task, None
        self._closing = True
        if task is None:
            return
        try:
            if not task.done():
                await self._queue.put(None)
            await task
        except asyncio.CancelledError:
            if task.cancelled():
                return
            self._task = task
            raise
        except Exception as exc:  # noqa: BLE001 - a stopped sink cannot block shutdown
            _LOG.error("audit.gateway_sink_stop_failed", error_class=type(exc).__name__)
            return
        if self._dropped or self._failed:
            _LOG.warning(
                "audit.gateway_sink_summary",
                dropped=self._dropped,
                failed=self._failed,
            )

    def _to_record(self, event: str, fields: Mapping[str, Any]) -> AuditRecord | None:
        """Map one hook event to a frozen :class:`AuditRecord` (ids/enums/digests only).

        Returns ``None`` for an event this adapter does not persist (``gateway.auth_ok``
        and unknown names). The mapping never copies an unknown field key.

        Failure modes: none expected; a programming error propagates to :meth:`__call__`
        which logs it without failing the caller.
        """
        if event not in _AUDIT_HOOK_EVENTS:
            return None
        now_ms = int(self._clock.now().timestamp() * 1000)
        audit_id = self._database.new_id(IdKind.AUDIT)
        schema_version = self._database.schema_version

        if event == "gateway.call.audited":
            raw_outcome = fields.get("outcome")
            try:
                outcome = Outcome(str(raw_outcome))
            except ValueError:
                outcome = Outcome.failed
            severity = "info" if outcome is Outcome.ok else "warning"
            return AuditRecord(
                audit_id=audit_id,
                ts_ms=now_ms,
                event=event,
                severity=severity,
                origin_module="mcp",
                corr_id=None,
                tool=self._field(fields.get("tool")),
                token_id=self._field(fields.get("token_id")),
                mcp_session_id=None,
                task_id=None,
                approval_id=self._field(fields.get("approval_id")),
                question_id=self._field(fields.get("question_id")),
                notification_id=self._field(fields.get("notification_id")),
                artifact_id=self._field(fields.get("artifact_id")),
                send_id=self._field(fields.get("send_id")),
                decision=None,
                decided_by=None,
                outcome=outcome,
                error_code=self._field(fields.get("error_code")),
                latency_ms=_safe_latency_ms(fields.get("latency_ms")),
                args_digest=self._field(fields.get("args_digest")),
                sha256=self._digest(fields.get("sha256")),
                size_bytes=_safe_size_bytes(fields.get("size_bytes")),
                schema_version=schema_version,
            )

        if event == "gateway.auth_failed":
            return AuditRecord(
                audit_id=audit_id,
                ts_ms=now_ms,
                event=event,
                severity="warning",
                origin_module="mcp",
                corr_id=None,
                tool=None,
                token_id=self._field(fields.get("token_id")),
                mcp_session_id=None,
                task_id=None,
                approval_id=None,
                question_id=None,
                notification_id=None,
                artifact_id=None,
                send_id=None,
                decision=None,
                decided_by=None,
                outcome=Outcome.rejected,
                error_code="unauthorized",
                latency_ms=None,
                args_digest=None,
                sha256=None,
                size_bytes=None,
                schema_version=schema_version,
            )

        if event == "telegram.unknown_user":
            return self._build(
                audit_id=audit_id,
                now_ms=now_ms,
                schema_version=schema_version,
                event=event,
                severity="warning",
                origin_module="telegram",
                outcome=Outcome.rejected,
                error_code=self._field(fields.get("error_code")) or "forbidden_actor",
            )

        if event in _TELEGRAM_AUDIT_EVENTS:
            # telegram.notification.delivered|queued|failed. ``Outcome`` is the closed
            # set ok|rejected|failed|dropped, so a queued notification is recorded as
            # Outcome.ok (submission succeeded; the event name preserves ``queued``).
            failed = event == "telegram.notification.failed"
            return self._build(
                audit_id=audit_id,
                now_ms=now_ms,
                schema_version=schema_version,
                event=event,
                severity="warning" if failed else "info",
                origin_module="telegram",
                outcome=Outcome.failed if failed else Outcome.ok,
                error_code=self._field(fields.get("error_code")),
                notification_id=self._field(fields.get("notification_id")),
            )

        if event == "media.ingested":
            return self._build(
                audit_id=audit_id,
                now_ms=now_ms,
                schema_version=schema_version,
                event=event,
                severity="info",
                origin_module="media",
                outcome=Outcome.ok,
                artifact_id=self._field(fields.get("artifact_id")),
                sha256=self._digest(fields.get("sha256")),
                size_bytes=_safe_size_bytes(fields.get("size_bytes")),
            )

        if event == "media.ingest_failed":
            return self._build(
                audit_id=audit_id,
                now_ms=now_ms,
                schema_version=schema_version,
                event=event,
                severity="warning",
                origin_module="media",
                outcome=Outcome.failed,
                error_code=self._field(fields.get("error_code")),
            )

        if event == "media.swept":
            # Counts (deleted/expired/skipped/failed/freed_bytes) are intentionally not
            # mapped: the frozen audit row has no count columns and repurposing
            # size_bytes/latency_ms would corrupt their meaning. Only ok/partial is
            # preserved through outcome/severity.
            partial = str(fields.get("outcome", "ok")) != "ok"
            return self._build(
                audit_id=audit_id,
                now_ms=now_ms,
                schema_version=schema_version,
                event=event,
                severity="warning" if partial else "info",
                origin_module="media",
                outcome=Outcome.failed if partial else Outcome.ok,
            )

        if event in _MEDIA_AUDIT_EVENTS:
            # media.egress.delivered|queued|failed.
            failed = event == "media.egress.failed"
            return self._build(
                audit_id=audit_id,
                now_ms=now_ms,
                schema_version=schema_version,
                event=event,
                severity="warning" if failed else "info",
                origin_module="media",
                outcome=Outcome.failed if failed else Outcome.ok,
                error_code=self._field(fields.get("error_code")),
                artifact_id=self._field(fields.get("artifact_id")),
                send_id=self._field(fields.get("send_id")),
                sha256=self._digest(fields.get("sha256")),
                size_bytes=_safe_size_bytes(fields.get("size_bytes")),
            )

        # gateway.token_rotated / gateway.token_revoked: one token_id column exists in
        # the frozen schema; the affected (old) generation wins, fallback new.
        token_id = self._field(fields.get("old_token_id")) or self._field(
            fields.get("new_token_id")
        )
        return AuditRecord(
            audit_id=audit_id,
            ts_ms=now_ms,
            event=event,
            severity="info",
            origin_module="mcp",
            corr_id=None,
            tool=None,
            token_id=token_id,
            mcp_session_id=None,
            task_id=None,
            approval_id=None,
            question_id=None,
            notification_id=None,
            artifact_id=None,
            send_id=None,
            decision=None,
            decided_by=None,
            outcome=Outcome.ok,
            error_code=None,
            latency_ms=None,
            args_digest=None,
            sha256=None,
            size_bytes=None,
            schema_version=schema_version,
        )

    def _build(
        self,
        *,
        audit_id: str,
        now_ms: int,
        schema_version: int,
        event: str,
        severity: str,
        origin_module: str,
        outcome: Outcome,
        error_code: str | None = None,
        notification_id: str | None = None,
        artifact_id: str | None = None,
        send_id: str | None = None,
        sha256: str | None = None,
        size_bytes: int | None = None,
    ) -> AuditRecord:
        """Construct one row for a Telegram/media event (ids/enums/digests only).

        Failure modes: none; every argument was already validated by the caller.
        """
        return AuditRecord(
            audit_id=audit_id,
            ts_ms=now_ms,
            event=event,
            severity=severity,
            origin_module=origin_module,
            corr_id=None,
            tool=None,
            token_id=None,
            mcp_session_id=None,
            task_id=None,
            approval_id=None,
            question_id=None,
            notification_id=notification_id,
            artifact_id=artifact_id,
            send_id=send_id,
            decision=None,
            decided_by=None,
            outcome=outcome,
            error_code=error_code,
            latency_ms=None,
            args_digest=None,
            sha256=sha256,
            size_bytes=size_bytes,
            schema_version=schema_version,
        )

    def _field(self, value: object) -> str | None:
        """Validate and optionally redact one mapped field; reject any other shape."""
        safe = _safe_audit_field(value)
        if safe is None:
            return None
        if self._redactor.text(safe, max_chars=256) != safe:
            return None
        return safe

    def _digest(self, value: object) -> str | None:
        """Return one lower-case 64-hex SHA-256 digest (after ``_field`` checks)."""
        safe = self._field(value)
        if safe is None or _SHA256_RE.fullmatch(safe) is None:
            return None
        return safe


class Runtime:
    """The composition root of the core platform: wire, start, report, stop.

    One instance per process, created by :mod:`unsloth_remote.main` and nowhere else.
    It owns the clock, the id generator, the database, the event journal/bus, the
    health registry and — when the transport is enabled — the Telegram transport, the
    Studio chat client/adapter and the session-store adapter. It exposes them as
    read-only attributes for the modules that will be wired in later phases (MCP
    gateway, media, agents).

    Args:
        settings: the immutable snapshot. ``None`` loads it once through
            :func:`~unsloth_remote.config.load_settings` **with a fresh secret-file
            provider** (see :func:`build_secret_provider`). A runtime never re-reads
            the environment or the secret file (§4.8.8).
        clock: injected :class:`~unsloth_remote.ports.Clock`; defaults to
            :class:`~unsloth_remote.monitoring.clock.SystemClock`.
        ids: injected :class:`~unsloth_remote.ports.IdGenerator`; defaults to
            :class:`~unsloth_remote.monitoring.ids.SystemIdGenerator`.
        cwd: base directory for relative configured paths (``database.path``,
            ``logging.file``); defaults to :func:`pathlib.Path.cwd`.
        env: the environment snapshot used for the settings load and the secret-file
            provider. It is copied once here, so the provider and ``load_settings``
            always see the same mapping (that is what lets the provider detect an
            environment/file collision). ``None`` means ``os.environ``; tests and
            embedding pass a mapping and never touch the process environment.
        telegram_factory: builds the Telegram transport for the ``telegram`` step
            (P3-1b); defaults to :func:`build_telegram_transport`, i.e. the real
            :class:`~unsloth_remote.telegram.TelegramBot`. A test injects a fake so no
            token, socket or ``python-telegram-bot`` application is created.
        studio_client_factory: builds the Studio HTTP client for the ``telegram`` step
            (P3-4b); defaults to :func:`build_studio_client`, i.e. the real
            ``StudioClient`` (no request at construction). A test injects a fake so no
            ``httpx`` pool and no Studio route are needed.
        studio_chat_factory: builds the chat adapter over that client (P3-4b); defaults
            to :func:`build_studio_chat`, i.e. the real ``StudioChat``.

    Failure modes of the constructor:
        * :class:`~unsloth_remote.config.ConfigError` (``config_*``) when the snapshot is
          loaded and invalid, including a secret-file ACL failure, a malformed or
          linked secret file and a collision between two effective secrets. No handler
          is installed yet, so ``main`` prints only the fixed §4.4.2 sentence.
        * Nothing else: no file, engine, thread, task, listener, transport or HTTP client
          is created before :meth:`start`.

    The class is not thread-safe; it is driven by one asyncio task on one loop.
    """

    __slots__ = (
        "_approval_service",
        "_audit_exporter",
        "_bot_proxy",
        "_bus",
        "_card_sender",
        "_checkpoint_result",
        "_clock",
        "_cwd",
        "_db",
        "_env",
        "_event_factory",
        "_gateway",
        "_gateway_audit_sink",
        "_gateway_services",
        "_gateway_status",
        "_health",
        "_ids",
        "_journal",
        "_lock",
        "_log_setup",
        "_media_egress",
        "_media_store",
        "_media_sweeper",
        "_media_uploader",
        "_notification_port",
        "_phase",
        "_provider",
        "_question_service",
        "_reconcile_report",
        "_records_rehydrated",
        "_redactor",
        "_revoked_approval_ids",
        "_revoked_question_ids",
        "_sessions",
        "_settings",
        "_steps",
        "_studio_catalog",
        "_studio_chat",
        "_studio_chat_factory",
        "_studio_client",
        "_studio_client_factory",
        "_studio_health",
        "_telegram",
        "_telegram_factory",
        "_workspace_ingress",
    )

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        telegram_factory: TelegramFactory | None = None,
        studio_client_factory: StudioClientFactory | None = None,
        studio_chat_factory: StudioChatFactory | None = None,
    ) -> None:
        """Build an unstarted runtime (see the class docstring)."""
        snapshot: Mapping[str, str] = dict(os.environ) if env is None else dict(env)
        self._env: Mapping[str, str] = snapshot
        self._telegram_factory: TelegramFactory = telegram_factory or build_telegram_transport
        self._telegram: TelegramTransport | None = None
        self._studio_client_factory: StudioClientFactory = (
            studio_client_factory or build_studio_client
        )
        self._studio_chat_factory: StudioChatFactory = studio_chat_factory or build_studio_chat
        self._studio_client: StudioClientPort | None = None
        self._studio_chat: StudioChatClient | None = None
        self._sessions: SessionStore | None = None
        self._studio_health: StudioHealthWorker | None = None
        self._studio_catalog: StudioCatalogWorker | None = None
        self._media_store: FileMediaStore | None = None
        self._media_uploader: TelegramFileUploader | None = None
        self._media_egress: MediaArtifactEgress | None = None
        self._media_sweeper: _MediaCleanupSweeper | None = None
        self._workspace_ingress: WorkspaceFileIngress | None = None
        self._bot_proxy: _LazyBotProxy | None = None
        self._card_sender: TelegramCardSender | None = None
        self._approval_service: ApprovalService | None = None
        self._question_service: QuestionService | None = None
        self._notification_port: TelegramNotificationPort | None = None
        self._gateway: GatewayServerPort | None = None
        self._gateway_services: GatewayServices | None = None
        self._gateway_status: GatewayStatusProvider | None = None
        self._audit_exporter: AuditExporter | None = None
        self._gateway_audit_sink: _GatewayAuditSink | None = None
        self._redactor: Redactor | None = None
        self._records_rehydrated: bool = False
        self._event_factory: EventFactory | None = None
        provider: SecretFileProvider | None
        if settings is None:
            provider = build_secret_provider(snapshot)
            resolved = load_settings(env=snapshot, secret_provider=provider)
        else:
            # An injected snapshot is authoritative: the calling process owns secret
            # loading, so this runtime holds no provider (step 3 still re-checks the
            # merged tree and refuses an unread secret file).
            provider = None
            resolved = settings
        self._provider: SecretFileProvider | None = provider
        self._settings: Settings = resolved
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._ids: IdGenerator = ids if ids is not None else SystemIdGenerator()
        self._cwd: Path = Path.cwd() if cwd is None else Path(cwd)
        self._phase: RuntimePhase = RuntimePhase.CREATED
        self._steps: list[LifecycleStep] = []
        self._lock = asyncio.Lock()
        self._db: Database | None = None
        self._bus: EventBus | None = None
        self._journal: EventJournal | None = None
        self._log_setup: LoggingSetup | None = None
        self._reconcile_report: ReconciliationReport | None = None
        self._revoked_approval_ids: tuple[str, ...] = ()
        self._revoked_question_ids: tuple[str, ...] = ()
        self._checkpoint_result: tuple[int, int, int] | None = None
        self._health = HealthRegistry.from_settings(self._settings, now=self._clock.now)
        # Not live until `ready`: a snapshot taken before startup must not advertise
        # readiness, and HealthRegistry treats an empty registry as "unknown".
        self._health.mark_stopped()

    # -- inspection -------------------------------------------------------- #

    @property
    def settings(self) -> Settings:
        """The immutable settings snapshot this runtime was built with (§4.8.8)."""
        return self._settings

    @property
    def clock(self) -> Clock:
        """The injected clock — the only time source of the process (§4.8.1)."""
        return self._clock

    @property
    def ids(self) -> IdGenerator:
        """The injected id generator (§4.8.2, Q-4.5)."""
        return self._ids

    @property
    def secret_provider(self) -> SecretFileProvider | None:
        """The secret-file snapshot built at construction, or ``None`` when injected.

        It is the provider that supplied the secrets of :attr:`settings`; it never
        re-reads the file and it is shared by nothing else. A rotation is visible only
        through a new runtime (§4.5.5, "secrets never hot-reload").
        """
        return self._provider

    @property
    def phase(self) -> RuntimePhase:
        """The current :class:`RuntimePhase`."""
        return self._phase

    @property
    def steps(self) -> tuple[LifecycleStep, ...]:
        """Every completed lifecycle step, oldest first (``ARCHITECTURE.md`` §1.4)."""
        return tuple(self._steps)

    @property
    def db(self) -> Database | None:
        """The open database, or ``None`` before start / after stop or rollback."""
        return self._db

    @property
    def bus(self) -> EventBus | None:
        """The running event bus, or ``None`` before start / after stop."""
        return self._bus

    @property
    def journal(self) -> EventJournal | None:
        """The event journal attached to the bus, if the events step completed."""
        return self._journal

    @property
    def log_setup(self) -> LoggingSetup | None:
        """The installed logging pipeline, or ``None`` before start / after flush."""
        return self._log_setup

    @property
    def audit_exporter(self) -> AuditExporter | None:
        """The running tier-2 audit exporter, or ``None`` before start / after stop.

        Failure modes: none; reads state only.
        """
        return self._audit_exporter

    def audit_health(self) -> AuditHealth | None:
        """Return the cached :class:`~unsloth_remote.ports.AuditHealth`, or ``None``.

        Inputs: none. Outputs: the exporter's cached health snapshot (rows written,
        export backlog, last rotation, degraded flag and path-free reason code) while
        the runtime is running, or ``None`` before start / after stop / rollback.

        Failure modes: none; no I/O and never raises.
        """
        exporter = self._audit_exporter
        if exporter is None:
            return None
        return exporter.health()

    @property
    def health_registry(self) -> HealthRegistry:
        """The health registry (immutable snapshots, injected probes, §4.7)."""
        return self._health

    @property
    def reconcile_report(self) -> ReconciliationReport | None:
        """The §4.6.3 startup repair report, or ``None`` before the reconcile step."""
        return self._reconcile_report

    @property
    def checkpoint_result(self) -> tuple[int, int, int] | None:
        """SQLite's ``(busy, log_frames, checkpointed_frames)`` from shutdown, if any."""
        return self._checkpoint_result

    @property
    def telegram(self) -> TelegramTransport | None:
        """The running Telegram transport, or ``None`` before start / after stop.

        It is ``None`` whenever the transport is disabled, was not built yet, or has
        been closed — including after a failed start, so nothing outside this class can
        hold a half-started poller.
        """
        return self._telegram

    @property
    def telegram_state(self) -> str:
        """The Telegram state for diagnostics: ``disabled``, ``unknown`` or a poller token.

        Returns:
            ``disabled`` when ``telegram.enabled`` is false (not an error, and not a
            health verdict); ``unknown`` when the transport is enabled but not running
            (before the telegram step, or after a failed start); otherwise the frozen
            §4.2.9 poller token ``running``/``backoff``/``stopped``.

        Failure modes: none; it never performs I/O and never raises.
        """
        if not self._settings.telegram.enabled:
            return TELEGRAM_DISABLED
        transport = self._telegram
        if transport is None:
            return TELEGRAM_UNKNOWN
        return _poller_token(transport.poller)

    @property
    def is_running(self) -> bool:
        """``True`` between a completed :meth:`start` and the beginning of :meth:`stop`."""
        return self._phase is RuntimePhase.RUNNING

    @property
    def studio_client(self) -> StudioClientPort | None:
        """The Studio HTTP client built for ``/chat``, or ``None``.

        Returns:
            ``None`` before the telegram step, when the transport is disabled, and
            after shutdown (or a rollback) closed it. Otherwise the object the injected
            :class:`StudioClientFactory` returned — the real ``StudioClient`` in
            production.

        Failure modes: none; it reads state only and cannot be used to make a request.
        """
        return self._studio_client

    @property
    def studio_chat(self) -> StudioChatClient | None:
        """The §4.2.4 chat port handed to the bot, or ``None``.

        Returns:
            ``None`` whenever :attr:`studio_client` is ``None``; otherwise the adapter
            built over it. Present only while the transport is running: it is what makes
            ``/chat`` exist, and it is dropped together with the client on shutdown.

        Failure modes: none.
        """
        return self._studio_chat

    @property
    def sessions(self) -> SessionStore | None:
        """The §4.2.7 session store handed to the bot, or ``None``.

        Returns:
            ``None`` when no chat ports were wired; otherwise the
            :class:`SessionStoreAdapter` over ``Database.sessions``.

        Failure modes: none; the port exists only while the transport is running.
        """
        return self._sessions

    @property
    def media_store(self) -> FileMediaStore | None:
        """The filesystem media store, or ``None`` before start / after stop (P5-8c).

        Built right after storage reconciliation whenever the database is open,
        independent of ``gateway.enabled`` and ``telegram.enabled``, so inbound media
        (P5-2) and the cleanup sweeper both have a store. Dropped when the runtime stops
        or rolls back.

        Failure modes: none; reads state only.
        """
        return self._media_store

    @property
    def media_uploader(self) -> TelegramFileUploader | None:
        """The Telegram file uploader over the lazy bot proxy, or ``None`` (P5-8c).

        Its provider resolves the bound bot on every upload and returns ``None`` before
        binding (or when Telegram is disabled), so the upload fails closed with
        ``telegram_unavailable`` rather than raising.

        Failure modes: none; reads state only.
        """
        return self._media_uploader

    @property
    def media_egress(self) -> MediaArtifactEgress | None:
        """The real ``send_file`` egress port, or ``None`` before start / after stop.

        Failure modes: none; reads state only.
        """
        return self._media_egress

    @property
    def workspace_ingress(self) -> WorkspaceFileIngress | None:
        """The real ``send_workspace_file`` ingress port, or ``None`` (P7-9).

        Built in the gateway step only while the media store is open and dropped when
        the gateway stops or a failed start rolls back; a disabled gateway never
        constructs it. Reads state only, performs no I/O and never logs a root path.

        Failure modes: none; reads state only.
        """
        return self._workspace_ingress

    @property
    def studio_health(self) -> StudioHealthWorker | None:
        """The Studio health monitor built for the gateway/status path, or ``None``.

        Failure modes: none; reads state only.
        """
        return self._studio_health

    @property
    def studio_catalog(self) -> StudioCatalogWorker | None:
        """The Studio catalog cache built for the gateway/status path, or ``None``.

        Failure modes: none; reads state only.
        """
        return self._studio_catalog

    @property
    def card_sender(self) -> TelegramCardSender | None:
        """The Telegram card sender handed to the approval/question services, or ``None``.

        Failure modes: none; reads state only.
        """
        return self._card_sender

    @property
    def notification_port(self) -> TelegramNotificationPort | None:
        """The ``notify_user`` Telegram transport, or ``None``.

        Failure modes: none; reads state only.
        """
        return self._notification_port

    @property
    def approval_service(self) -> ApprovalService | None:
        """The storage-backed approval service, or ``None`` before/after start.

        Failure modes: none; reads state only.
        """
        return self._approval_service

    @property
    def question_service(self) -> QuestionService | None:
        """The storage-backed question service, or ``None`` before/after start.

        Failure modes: none; reads state only.
        """
        return self._question_service

    @property
    def gateway(self) -> GatewayServerPort | None:
        """The upstream MCP gateway server, or ``None`` before start / after stop.

        Failure modes: none; reads state only.
        """
        return self._gateway

    @property
    def gateway_services(self) -> GatewayServices | None:
        """The service bundle handed to the gateway tools, or ``None``.

        Failure modes: none; reads state only.
        """
        return self._gateway_services

    @property
    def gateway_status(self) -> GatewayStatusProvider | None:
        """The cached ``get_status`` provider, or ``None``.

        Failure modes: none; reads state only.
        """
        return self._gateway_status

    @property
    def gateway_state(self) -> str:
        """The gateway state for diagnostics: ``disabled``, ``unknown``, ``running``/``stopped``.

        Failure modes: none; reads state only and never performs I/O.
        """
        if not self._settings.gateway.enabled:
            return GATEWAY_DISABLED
        server = self._gateway
        if server is None:
            return GATEWAY_UNKNOWN
        return "running" if server.running else "stopped"

    def telegram_health(self) -> TelegramHealth | None:
        """Return the frozen ``TelegramHealth`` carrier for the running transport.

        Returns:
            ``None`` when no transport is running (disabled, not started yet, or
            stopped). Otherwise ``TelegramHealth(reachable, last_ok_at, outbox,
            poller)`` of §4.2.9, built only from what this phase actually knows:
            ``poller`` is the transport's own token, ``reachable`` is
            ``poller == "running"`` (a running long poll means ``getUpdates`` is being
            served), and ``outbox``/``last_ok_at`` are ``0``/``None`` because P3-1 has
            no outbox and no last-ok source — the sender of P3-5 supplies those. No
            field is invented to look healthier than the transport reported.

        Failure modes: none; it reads state and performs no I/O.
        """
        transport = self._telegram
        if transport is None:
            return None
        poller = _poller_token(transport.poller)
        return TelegramHealth(
            reachable=poller == POLL_RUNNING,
            last_ok_at=None,
            outbox=0,
            poller=poller,
        )

    # -- startup ----------------------------------------------------------- #

    async def start(self) -> None:
        """Start the core platform in the frozen §1.4 order.

        Inputs: none.
        Outputs: ``None``. On success :attr:`phase` is ``running``, :attr:`db` and
        :attr:`bus` are set, the four required health components report ``ok``, the
        optional ``telegram`` component reflects its poller and the runtime is ready.

        Failure modes:
            * Propagates the underlying :class:`~unsloth_remote.errors.UnslothRemoteError`
              (``config_*``, ``storage_*``, ``telegram_*``) or the wiring defect it hit.
              Everything already created is rolled back first — including a
              half-started Telegram transport and an already-built Studio client — so a
              failed start leaves no open database, no bus task, no poller, no connection
              pool and no log handler. A missing ``studio.api_key`` while the transport
              is enabled is the ``config_secret_missing`` case: the bot cannot answer
              ``/chat`` without a credential, so it fails closed instead of starting
              without that command.
            * :class:`~unsloth_remote.errors.UnslothRemoteError` (``internal``) when the
              runtime is not in ``created`` — a second start after stop, or a re-entrant
              start, is refused rather than half-applied.
            * Propagates :class:`asyncio.CancelledError` after the same rollback.

        Calling it twice while already ``running`` is a no-op.
        """
        async with self._lock:
            if self._phase is RuntimePhase.RUNNING:
                return
            if self._phase is RuntimePhase.STARTING:
                raise _internal("start() is not re-entrant")
            if self._phase is not RuntimePhase.CREATED:
                raise _internal(f"start() is refused from phase {self._phase.value!r}")
            self._phase = RuntimePhase.STARTING
            try:
                self._verify_config()
                self._record(LifecycleStep.CONFIG)
                self._install_logging()
                self._record(LifecycleStep.LOGGING)
                self._verify_secrets()
                self._record(LifecycleStep.SECRETS)
                await self._open_storage()
                self._record(LifecycleStep.STORAGE)
                await self._reconcile()
                self._record(LifecycleStep.RECONCILE)
                self._open_media_store()
                await self._start_events()
                self._record(LifecycleStep.EVENTS)
                await self._start_audit()
                await self._audit_startup_revocation()
                await self._start_media_sweeper()
                self._attach_media_audit_hook()
                await self._start_health()
                self._record(LifecycleStep.HEALTH)
                if await self._start_telegram():
                    self._record(LifecycleStep.TELEGRAM)
                # Telegram disabled: still build the egress port (no limiter, unbound
                # bot provider) so the gateway's send_file fails closed cleanly.
                self._ensure_media_egress()
                if await self._start_gateway():
                    self._record(LifecycleStep.GATEWAY)
                self._record(LifecycleStep.READY)
                self._log_ready()
                self._publish_app_started()
            except BaseException as exc:
                # BaseException: a cancellation must also close what it opened.
                await self._rollback(exc)
                self._phase = RuntimePhase.FAILED
                raise
            self._phase = RuntimePhase.RUNNING

    def _verify_config(self) -> None:
        """Enforce the loopback invariant the root depends on (§1.4 step 1, §4.5.4).

        ``load_settings`` already applies every cross-field rule; this repeats the one
        that must hold even for an injected snapshot (tests, embedding), because a
        non-loopback gateway would be a public exposure.

        Failure modes:
            :class:`~unsloth_remote.config.ConfigError` (``config_loopback_refused``)
            for a non-loopback ``gateway.host``.
        """
        if self._settings.gateway.host != _LOOPBACK_HOST:
            raise ConfigError(
                CONFIG_LOOPBACK_REFUSED,
                field="gateway.host",
                message="must be the IPv4 literal 127.0.0.1; the gateway has no override",
            )

    def _install_logging(self) -> None:
        """Install the structured logging pipeline and keep its handle (§1.4 step 2).

        Failure modes:
            :class:`ValueError` for a settings-independent defect (bad level, unusable
            redaction pattern). An unusable log file is *not* a failure: it degrades to
            console-only and is visible in the ``logging`` health component.
        """
        if self._redactor is None:
            self._redactor = _build_redactor(self._settings)
        self._log_setup = configure_logging(
            self._settings, redactor=self._redactor, now=self._clock.now
        )
        _LOG.info(
            "app.starting",
            env=self._settings.app.env,
            log_level=self._settings.logging.level,
            gateway_enabled=self._settings.gateway.enabled,
        )

    def _verify_secrets(self) -> None:
        """Run the real §1.4 step 3 secret check (SR-06, SR-09).

        Two independent questions, both fail-closed and both before storage:

        1. **Is the file the provider read the file the settings name?**
           :meth:`~unsloth_remote.security.secrets.SecretFileProvider.from_environment`
           locates the file from the environment (``UNSLOTH_REMOTE_SECURITY__SECRET_FILE``
           or the ``secrets/`` default), while ``security.secret_file`` may also come
           from ``config.yaml``. The provider exposes the resolved identity of what it
           actually loaded, so :meth:`_verify_secret_identity` compares the two: both
           present must be equal, no file loaded must mean nothing exists to be read,
           and an injected snapshot with no provider keeps the unread-file refusal.
        2. **Are the effective secrets pairwise distinct?**
           :func:`~unsloth_remote.security.secrets.verify_effective_secrets` re-checks
           the merged tree, so an environment value colliding with a file value is
           caught even if the provider saw another snapshot.

        The provider has already enforced the file rules itself: one read, no link or
        traversal, size bound, owner-only ACL and pairwise distinctness of the values it
        saw. Only booleans and counts are logged — never a path and never a value.

        Failure modes:
            * ``config_secret_collision`` when two effective secrets are equal.
            * ``config_invalid`` naming ``security.secret_file`` for a path mismatch or
              for an existing file this process did not read.
            Both are value-free and path-free; startup fails closed before storage.
        """
        provider = self._provider
        matched = self._verify_secret_identity()
        verify_effective_secrets(self._settings)
        _LOG.info(
            "app.secrets_verified",
            source="secret_provider" if provider is not None else "settings",
            acl_enforced=None if provider is None else provider.acl_required,
            defined=0 if provider is None else provider.defined,
            file_keys=0 if provider is None else len(provider.names),
            file_matched=matched,
        )

    def _verify_secret_identity(self) -> bool:
        """Compare the loaded secret file with the validated settings path.

        Returns:
            ``True`` when the provider loaded exactly the file
            ``settings.security.secret_file`` names; ``False`` when no file was loaded
            (environment-only secrets) or when the snapshot was supplied by the caller
            (no provider).

        Failure modes:
            * ``config_invalid`` naming ``security.secret_file`` when the settings name
              a file the provider did not load — the case a ``config.yaml``-only path
              creates, because the bootstrap provider reads the environment.
            * ``config_invalid`` naming ``security.secret_file`` when a file exists that
              no provider read (either branch below).
            The messages carry neither the path nor a value.
        """
        provider = self._provider
        if provider is None:
            self._reject_unloaded_secret_file()
            return False

        loaded = provider.path
        configured = _canonical(self._configured_secret_file())
        if loaded is None:
            if configured.exists():
                # The provider looked and found nothing, yet the settings name an
                # existing file: it would be silently ignored, so refuse it.
                raise ConfigError(
                    CONFIG_INVALID,
                    field="security.secret_file",
                    message=(
                        "exists but was not loaded: the secret provider read a different "
                        "location; set security.secret_file in the environment or remove "
                        "it from config.yaml"
                    ),
                )
            # No file anywhere: every secret came from the environment, and ``config``
            # has already refused a missing required one.
            return False
        if loaded != configured:
            raise ConfigError(
                CONFIG_INVALID,
                field="security.secret_file",
                message=(
                    "is not the file the secret provider loaded; set "
                    "security.secret_file in the environment or remove it from "
                    "config.yaml"
                ),
            )
        return True

    def _configured_secret_file(self) -> Path:
        """Return the validated secret-file path, resolved like the provider does.

        Relative configured paths are resolved against the process working directory,
        which is what :mod:`unsloth_remote.security.secrets` uses for the file it reads;
        returning anything else would compare two different files.
        """
        configured = self._settings.security.secret_file
        return configured if configured.is_absolute() else Path.cwd() / configured

    def _reject_unloaded_secret_file(self) -> None:
        """Refuse injected settings whose configured secret file was never read.

        ``config.load_settings`` raises this guard only when *no* provider is passed;
        this runtime always passes one when it loads the configuration, so the guard
        would never fire for the production path. The remaining case is a snapshot
        supplied by an embedding caller: if it names an existing secret file, that
        file was silently ignored, which the P2-1 brief forbids.

        Paths are resolved exactly as the provider would, so the check answers "would a
        provider have read something here?".

        Failure modes:
            :class:`~unsloth_remote.config.ConfigError` ``config_invalid`` naming
            ``security.secret_file``; the message carries neither the path nor a value.
        """
        if not _canonical(self._configured_secret_file()).exists():
            return
        raise ConfigError(
            CONFIG_INVALID,
            field="security.secret_file",
            message=(
                "exists but the supplied settings were not loaded with a secret provider; "
                "let the runtime load the configuration or remove the file"
            ),
        )

    async def _open_storage(self) -> None:
        """Open, verify and migrate SQLite (§1.4 step 4).

        Failure modes: the ``storage_*`` taxonomy from
        :meth:`~unsloth_remote.storage.database.Database.open`.
        """
        self._db = await Database.open(
            self._settings,
            clock=self._clock,
            ids=self._ids,
            cwd=self._cwd,
        )

    async def _reconcile(self) -> None:
        """Run the frozen §4.6.3 repair pass before anything can serve (§1.4 step 5).

        A ``rotation_grace_s`` of ``0`` sets ``revoke_pending``: every pending approval
        and question is expired with ``token_rotated`` here, which is the last moment
        before a listener could answer a request with the previous token (H-3, §3.6).
        The report's revoked id tuples are kept so
        :meth:`_audit_startup_revocation` can audit each record once the bus exists.

        Failure modes:
            * :class:`~unsloth_remote.errors.UnslothRemoteError` (``storage_*``) when a
              step cannot run; startup then fails closed and the listener — which does
              not exist yet — is never opened.
            * ``internal`` when the storage step did not produce a database.
        """
        db = self._require_db()
        options = ReconcileOptions(
            now=db.now_epoch(),
            revoke_pending=self._settings.gateway.rotation_grace_s == 0,
            events_ttl_s=self._settings.events.journal_ttl_s,
            events_max_rows=self._settings.events.journal_max_rows,
            close_retention_s=self._settings.gateway.retention_s,
        )
        report = await reconcile(db, options)
        self._reconcile_report = report
        self._revoked_approval_ids = tuple(getattr(report, "revoked_approval_ids", ()))
        self._revoked_question_ids = tuple(getattr(report, "revoked_question_ids", ()))
        _LOG.info(
            "app.reconciled",
            approvals_expired=report.approvals_expired,
            approvals_revoked=report.approvals_revoked,
            questions_revoked=report.questions_revoked,
            cards_failed=report.approvals_card_failed + report.questions_card_failed,
            notifications_failed=report.notifications_failed,
            sends_failed=report.sends_failed,
            audit_requeued=report.audit_requeued,
            events_pruned=report.events_pruned,
            media_refs_cleared=report.media_refs_cleared,
            step_count=len(report.steps),
            revoked=options.revoke_pending,
        )

    async def _start_audit(self) -> None:
        """Construct and start the audit exporter and gateway audit sink (P8-2-B1b/B2b).

        Runs immediately after the event bus and before the startup-revocation audit,
        the Telegram transport or the gateway listener, so every audit-producing
        component writes through the exporter. The exporter is built with the runtime
        clock, ``cwd`` and the configured redactor (four secrets plus extra patterns),
        never the pattern-only default. Starting it never fails startup for an
        unwritable or unsafe audit directory: :meth:`AuditExporter.start` degrades the
        ``AuditHealth`` state with a path-free reason code and the optional ``audit``
        health component reports ``degraded``.

        No lifecycle step is recorded: the frozen §1.4 trace is unchanged.

        Failure modes:
            * ``internal`` when storage did not open (a wiring defect).
            * :class:`ValueError` from the exporter/sink constructors for invalid
              bounds (configuration validation already refuses them).
            * Propagates :class:`asyncio.CancelledError`; the caller's rollback stops
              both the sink and the exporter.
        """
        db = self._require_db()
        redactor = self._redactor
        if redactor is None:
            redactor = _build_redactor(self._settings)
            self._redactor = redactor
        exporter = self._audit_exporter
        if exporter is None:
            exporter = AuditExporter(
                db,
                self._settings.security,
                cwd=self._cwd,
                clock=self._clock,
                redactor=redactor,
            )
            self._audit_exporter = exporter
        await exporter.start()
        sink = self._gateway_audit_sink
        if sink is None:
            sink = _GatewayAuditSink(
                database=db,
                writer=as_audit_sink(exporter),
                clock=self._clock,
                redactor=redactor,
            )
            self._gateway_audit_sink = sink
        await sink.start()
        health = exporter.health()
        _LOG.info(
            "app.audit_started",
            writable=exporter.writable,
            degraded=health.degraded,
            reason_code=health.reason_code,
            backlog=health.export_backlog,
        )

    def _attach_media_audit_hook(self) -> None:
        """Attach the started tier-1 audit sink to the already-open media store (B1c-W).

        The media store is opened before the audit step (:meth:`_open_media_store` runs
        right after reconciliation), so its ``audit_hook`` property is set once the sink
        exists. It is attached right after the boot-time best-effort cleanup sweep
        (:meth:`_start_media_sweeper`) and before readiness/Telegram/gateway can start
        any other media operation, so the empty boot sweep emits no audit row (it is
        still logged as ``app.media_swept``) while every later sweep, ingest and
        workspace ingest is audited. The hook receives only ids/enums/digests/counts and
        swallows its own failures. Idempotent; a no-op when no store or sink exists.

        Failure modes: none; the setter cannot raise.
        """
        store = self._media_store
        sink = self._gateway_audit_sink
        if store is not None and sink is not None:
            store.audit_hook = sink

    def _audit_writer(self) -> AuditWriter:
        """Return the tier-1 audit sink for :class:`~unsloth_remote.security.audit.AuditTrail`.

        Returns:
            The started :class:`~unsloth_remote.security.audit.AuditExporter` when the
            audit step ran; otherwise ``database.audit`` directly (the pre-P8 fallback,
            unreachable once ``_start_audit`` has run).

        Failure modes:
            :class:`~unsloth_remote.errors.UnslothRemoteError` (``internal``) when the
            storage step did not run.
        """
        exporter = self._audit_exporter
        if exporter is not None:
            return exporter
        return self._require_db().audit

    async def _stop_audit(self) -> None:
        """Drain the gateway audit sink, then flush/fsync/close the exporter.

        Order is deliberate (P8-2-B1b/B2b): after the bus drained and before storage
        closes, so queued gateway events are appended to ``audit_logs`` while the
        database is still open and the exporter's final flush/fsync sees every row.
        Idempotent: the references are dropped before awaiting and restored only on a
        cancellation so a retry can finish.

        Failure modes:
            None surfaced — a failing sink or exporter stop is logged with an error class
            only and the remaining shutdown runs. Propagates
            :class:`asyncio.CancelledError` after restoring the reference.
        """
        sink, self._gateway_audit_sink = self._gateway_audit_sink, None
        if sink is not None:
            try:
                await sink.stop()
            except asyncio.CancelledError:
                self._gateway_audit_sink = sink
                raise
            except Exception:  # noqa: BLE001 - a stuck sink cannot block shutdown
                _LOG.error("app.audit_sink_stop_failed", step="stop")
        exporter, self._audit_exporter = self._audit_exporter, None
        if exporter is not None:
            try:
                await exporter.stop()
            except asyncio.CancelledError:
                self._audit_exporter = exporter
                raise
            except Exception:  # noqa: BLE001 - export failure is degraded, not fatal
                _LOG.error("app.audit_exporter_stop_failed", step="stop")

    async def _audit_startup_revocation(self) -> None:
        """Audit the startup emergency revocation once the audit trail and bus exist.

        Single audit owner (P7-6a): storage reconciliation expires the pending records
        before anything can serve and hands back their ids; the composition root writes
        exactly one ``gateway.approval.expired``/``gateway.question.expired`` audit row
        per expired record (``decision="expired"``, ``outcome=ok``, ids only) and one
        ``gateway.token_revoked`` audit row plus one ``gateway.token.revoked`` event
        carrying token ids (never token values). The later service
        ``revoke()``/``rehydrate()`` sees no pending rows, so it audits nothing — the
        two paths can never double-write.

        Runs only when ``gateway.rotation_grace_s == 0``, after the event bus started
        and before health/telegram/gateway can start any listener. No action text,
        question text, card body, path or token value is logged or audited.

        Failure modes:
            * :class:`~unsloth_remote.errors.AuditAppendError` from the tier-1 audit
              append; startup fails closed and the rollback closes everything.
            * ``internal`` when the reconcile step did not run (a wiring defect).
            * Mapped storage errors from the token metadata read.
        """
        if self._settings.gateway.rotation_grace_s != 0:
            return
        db = self._require_db()
        corr_id = self._ids.new(IdKind.CORRELATION)
        audit = AuditTrail(database=db, sink=self._audit_writer())
        expiry_origin = Origin(
            module="main",
            corr_id=corr_id,
            received_at=self._clock.now(),
        )
        for approval_id in self._revoked_approval_ids:
            await audit.write(
                event=APPROVAL_EXPIRED,
                origin=expiry_origin,
                outcome=Outcome.ok,
                decision="expired",
                approval_id=approval_id,
            )
        for question_id in self._revoked_question_ids:
            await audit.write(
                event=QUESTION_EXPIRED,
                origin=expiry_origin,
                outcome=Outcome.ok,
                decision="expired",
                question_id=question_id,
            )
        old_token_id, current_token_id = await self._startup_token_ids()
        recorded_token_id = old_token_id if old_token_id is not None else current_token_id
        await audit.write(
            event=_TOKEN_REVOKED_AUDIT_EVENT,
            origin=Origin(
                module="main",
                corr_id=corr_id,
                received_at=self._clock.now(),
                token_id=recorded_token_id,
            ),
            outcome=Outcome.ok,
        )
        expired_records = len(self._revoked_approval_ids) + len(self._revoked_question_ids)
        self._publish_token_revoked(
            corr_id=corr_id,
            old_token_id=(
                old_token_id
                if old_token_id is not None
                else (current_token_id if current_token_id is not None else "")
            ),
            expired_records=expired_records,
        )
        _LOG.info(
            "app.revocation_audited",
            approvals_expired=len(self._revoked_approval_ids),
            questions_expired=len(self._revoked_question_ids),
            expired_records=expired_records,
            token_id_known=recorded_token_id is not None,
        )

    async def _startup_token_ids(self) -> tuple[str | None, str | None]:
        """Return the revoked/current gateway token ids for the revocation audit.

        Inputs are the immutable ``gateway`` settings and, when the configured value is
        absent, the metadata-only ``gateway_tokens`` table. Only ``token_id`` values
        (``tok_`` + 12 hex) leave this method — never a token value.

        Returns:
            ``(old_token_id, current_token_id)``; either may be ``None`` when no token
            value or metadata row is available (for example a disabled gateway).

        Failure modes: mapped ``storage_*`` errors from the metadata read.
        """
        settings = self._settings.gateway
        old_id = (
            token_id(settings.token_previous.get_secret_value())
            if settings.token_previous is not None
            else None
        )
        current_id = (
            token_id(settings.token.get_secret_value()) if settings.token is not None else None
        )
        db = self._require_db()
        if old_id is None:
            rows = await db.tokens.list_all()
            for row in reversed(rows):
                if row.state in ("previous", "retired"):
                    old_id = row.token_id
                    break
        if current_id is None:
            current = await db.tokens.current()
            if current is not None:
                current_id = current.token_id
        return old_id, current_id

    def _publish_token_revoked(
        self, *, corr_id: str, old_token_id: str, expired_records: int
    ) -> None:
        """Publish the frozen ``gateway.token.revoked`` event (ids and counts only).

        Inputs: the correlation id of the revocation audit, the revoked token id (never
        the token) and how many pending records were expired with it.
        Outputs: ``None``; a no-op when the bus or event factory is not available.
        Failure modes: none; ``EventBus.publish`` never raises.
        """
        bus = self._bus
        factory = self._event_factory
        if bus is None or factory is None:
            return
        event = factory.new(
            "gateway.token.revoked",
            GatewayTokenRevoked(
                old_token_id=old_token_id,
                expired_records=expired_records,
            ),
            corr_id=corr_id,
            origin_module="main",
        )
        bus.publish(event)

    def _open_media_store(self) -> None:
        """Open the filesystem media store over ``Database.media`` (P5-8c).

        Built unconditionally after storage/reconciliation — not only in the gateway
        step — because inbound media (P5-2) and the cleanup sweeper need it regardless
        of ``gateway.enabled``. No lifecycle step is recorded (the frozen trace is
        unchanged). No path is logged: only the quota and the sweep interval.

        Failure modes: :class:`~unsloth_remote.errors.UnslothRemoteError`
        (``media_disk_full``) when a media directory cannot be created or is a
        link/reparse point; startup then rolls back and closes storage/logs. ``internal``
        when the database is absent (a composition-root defect).
        """
        if self._media_store is not None:
            return
        db = self._require_db()
        store = FileMediaStore(
            settings=self._settings,
            repository=db.media,
            clock=self._clock,
            ids=self._ids,
            cwd=self._cwd,
        )
        self._media_store = store
        _LOG.info(
            "app.media_store_ready",
            quota_bytes=store.quota_bytes,
            cleanup_interval_s=int(self._settings.media.cleanup_interval_s),
        )

    async def _start_media_sweeper(self) -> None:
        """Start the background cleanup sweeper after the bus (P5-8c).

        The first best-effort sweep is awaited inside the sweeper's start, so it is done
        before readiness; a failing sweep is logged with its code/class only and never
        fails startup.

        Failure modes: ``internal`` when the media store was not opened (a wiring
        defect); propagates :class:`asyncio.CancelledError`. The caller's rollback stops
        the sweeper before the database closes.
        """
        if self._media_sweeper is not None:
            return
        store = self._media_store
        if store is None:
            raise _internal("the media store must be open before the cleanup sweeper")
        sweeper = _MediaCleanupSweeper(
            store,
            clock=self._clock,
            interval_s=float(self._settings.media.cleanup_interval_s),
        )
        self._media_sweeper = sweeper
        await sweeper.start()

    async def _stop_media_sweeper(self) -> None:
        """Cancel and await the media sweeper before the bus drains / storage closes.

        Failure modes: none surfaced — a failing stop is logged without a body or path
        and the rest of shutdown still runs. Propagates :class:`asyncio.CancelledError`
        after restoring the sweeper so a cancelled shutdown stays retryable.
        """
        sweeper, self._media_sweeper = self._media_sweeper, None
        if sweeper is None:
            return
        try:
            await sweeper.stop()
        except asyncio.CancelledError:
            self._media_sweeper = sweeper
            raise
        except Exception:  # noqa: BLE001 - a stuck sweep cannot block the database close
            _LOG.error("app.media_sweeper_stop_failed", step="stop")

    def _resolve_upload_bot(self) -> UploadBot | None:
        """Resolve the Bot API surface for a file upload, or ``None`` (lazy bot, P5-8c).

        The provider is called by :class:`~unsloth_remote.telegram.files.TelegramFileUploader`
        on every upload. Before :meth:`_bind_bot_proxy` runs (Telegram disabled, proxy
        unbound, or no Telegram step yet) it returns ``None`` so the uploader fails
        closed with ``telegram_unavailable``. It also returns ``None`` when the bound
        surface has no ``send_document`` (e.g. a minimal test double), never raising.

        Inputs: none. Outputs: the bound bot surface cast to ``UploadBot``, or ``None``.
        Failure modes: none.
        """
        proxy = self._bot_proxy
        if proxy is None:
            return None
        sender = proxy.sender
        if sender is None:
            return None
        if not callable(getattr(sender, "send_document", None)):
            return None
        return cast(UploadBot, sender)

    def _ensure_media_egress(self) -> MediaArtifactEgress:
        """Build the uploader and ``MediaArtifactEgress`` over the open store (P5-8c).

        Idempotent. Called just before the Telegram transport starts (so the uploader
        can share the transport's limiter) and again after the telegram step when
        Telegram is disabled (so the gateway's ``send_file`` still gets a real port that
        fails closed with ``telegram_unavailable`` through the provider returning
        ``None``). The port never accepts a path and the uploader never touches the
        filesystem.

        Failure modes:
            * ``internal`` when the media store is not open (a wiring defect).
            * :class:`ValueError` from the uploader for an invalid limiter bound (not
              reachable with the transport's validated limiter).
            * The ``storage_*`` taxonomy from :meth:`_require_db`.
        """
        if self._media_egress is not None:
            return self._media_egress
        store = self._media_store
        if store is None:
            raise _internal("the media store must be open before the egress port")
        limiter_obj = (
            getattr(self._telegram, "limiter", None) if self._telegram is not None else None
        )
        limiter = cast(RateLimiter, limiter_obj) if limiter_obj is not None else None
        uploader = TelegramFileUploader(
            bot_provider=self._resolve_upload_bot,
            limiter=limiter,
            clock=self._clock.monotonic,
        )
        egress = MediaArtifactEgress(
            store=store,
            uploader=uploader,
            clock=self._clock,
            ids=self._ids,
            settings=self._settings,
            repository=self._require_db().media,
            audit=self._gateway_audit_sink,
        )
        self._media_uploader = uploader
        self._media_egress = egress
        _LOG.info(
            "app.media_egress_wired",
            uploader=True,
            limiter=limiter is not None,
            repository=True,
        )
        return egress

    def _ensure_workspace_ingress(self) -> WorkspaceFileIngress:
        """Build the ``send_workspace_file`` resolver over the open media store (P7-9).

        Idempotent. The ingress holds the validated root list, the open media store, the
        settings snapshot and the owner chat id; construction performs no I/O, stats no
        root and logs no root path. Empty or unusable roots are accepted here so startup
        never aborts: the resolver fails closed with ``workspace_root_not_configured``
        when the tool is called. The reference is dropped when the gateway stops, the
        runtime stops or a failed start rolls back.

        Failure modes:
            * ``internal`` when the media store is not open (a wiring defect).
            * ``config_invalid`` from :meth:`_owner_chat_id` when the owner chat is unset.
            * :class:`ValueError` only for a root shape the validated settings cannot
              produce.
        """
        if self._workspace_ingress is not None:
            return self._workspace_ingress
        store = self._media_store
        if store is None:
            raise _internal("the media store must be open before workspace ingress")
        ingress = WorkspaceFileIngress(
            roots=self._settings.media.workspace_roots,
            store=store,
            settings=self._settings,
            owner_chat_id=self._owner_chat_id(),
        )
        self._workspace_ingress = ingress
        _LOG.info(
            "app.workspace_ingress_wired",
            roots_configured=len(self._settings.media.workspace_roots),
        )
        return ingress

    async def _start_events(self) -> None:
        """Build the journal and the bus and start them as one unit (§1.4 step 6).

        The journal is attached at construction, so ``bus.stop`` also stops it and the
        two can never leak separate tasks. Subscriptions are added by the phases that
        own the consumers; ``EventBus.subscribe`` supports being called later, and a
        subscription registered before ``start`` is honoured by ``start``.

        Failure modes:
            * :class:`ValueError` from a journal/store defect (a wiring error).
            * Any exception from ``EventBus.start``; it is rolled back by the caller
              and no partial bus is left behind.
        """
        db = self._require_db()
        store = RepositoryJournalStore(db.events_journal)
        journal = EventJournal(store, clock=self._clock, settings=self._settings.events)
        bus = EventBus(self._settings.events, journal=journal)
        self._journal = journal
        self._bus = bus
        self._event_factory = EventFactory(clock=self._clock, ids=self._ids)
        await bus.start()
        _LOG.info(
            "app.events_started",
            journal_enabled=journal.enabled,
            queue_size=self._settings.events.queue_size,
        )

    async def _start_health(self) -> None:
        """Register the components, observe them once and require readiness.

        The four core components are registered first, then — only when the transport
        is enabled — the optional ``telegram`` component (``required=False``, §1.4
        step 9: Telegram may reconnect while the rest of the process serves). Its first
        observation is ``unknown`` because the bot is not built yet; the telegram step
        reports the real verdict.

        Readiness is required *before* the ``ready`` step: a required component that is
        ``down`` or ``unknown`` after one observation means this process must not serve
        anything (``ARCHITECTURE.md`` §1.4, ``INTERFACES.md`` §4.7). An optional
        component never affects it.

        Failure modes:
            * :class:`ValueError` for a duplicate/malformed component registration (a
              programming error).
            * :class:`~unsloth_remote.errors.UnslothRemoteError` (``internal``) when the
              fresh snapshot is not ready.
        """
        now = self._clock.now()
        self._health.mark_started(now)
        checks: dict[str, HealthCheck] = {
            "config": self._check_config,
            "storage": self._check_storage,
            "events": self._check_events,
            "logging": self._check_logging,
        }
        if tuple(checks) != HEALTH_COMPONENTS:  # pragma: no cover - static wiring guard
            raise _internal("the registered health components drifted from the contract")
        for name, check in checks.items():
            self._health.register(name, check, required=True, timeout_s=CHECK_TIMEOUT_S)
        if self._audit_exporter is not None:
            self._health.register(
                AUDIT_COMPONENT,
                self._check_audit,
                required=False,
                timeout_s=CHECK_TIMEOUT_S,
            )
        if self._settings.telegram.enabled:
            self._health.register(
                TELEGRAM_COMPONENT,
                self._check_telegram,
                required=False,
                timeout_s=CHECK_TIMEOUT_S,
            )
        snapshot = await self._health.run()
        if not snapshot.ready:
            failing = sorted(
                component.name
                for component in snapshot.components
                if component.required and component.status.value != "ok"
            )
            raise _internal(
                "a required component is not ready after startup: "
                + (", ".join(failing) if failing else "no observation")
            )

    def _log_ready(self) -> None:
        """Log the final aggregate once every step — including Telegram — finished.

        It is emitted after the telegram step on purpose: an operator reading
        ``app.ready`` must see the status the process actually serves with, not a
        snapshot taken while the transport was still ``unknown``. Nothing here carries
        a token, a chat id or a path.

        Failure modes: none.
        """
        snapshot = self._health.snapshot()
        _LOG.info(
            "app.ready",
            status=snapshot.status.value,
            components=len(snapshot.components),
            telegram=self.telegram_state,
            gateway=self.gateway_state,
        )

    def _publish_app_started(self) -> None:
        """Emit the frozen ``app.started`` event when the gateway is serving (P7-4a).

        Only emitted when the gateway step ran: before P7-4a the product had no
        listener/tool catalogue and claiming ``tool_count=6`` would have been false.
        The Studio fields come from the cached monitor snapshot (the background probe
        may not have completed yet), so they are honest: ``None``/``False`` until the
        first probe reports.

        Failure modes: none; ``EventBus.publish`` never raises.
        """
        bus = self._bus
        factory = self._event_factory
        if bus is None or factory is None or self._gateway is None:
            return
        studio_snapshot = (
            self._studio_health.snapshot() if self._studio_health is not None else None
        )
        payload = AppStarted(
            version=PACKAGE_VERSION,
            tool_count=len(TOOL_NAMES),
            studio_version=None if studio_snapshot is None else studio_snapshot.studio_version,
            studio_reachable=bool(studio_snapshot.reachable) if studio_snapshot else False,
        )
        event = factory.new(
            "app.started",
            payload,
            corr_id=self._ids.new(IdKind.CORRELATION),
            origin_module="main",
        )
        bus.publish(event)

    # -- Telegram and chat ports (P3-1b, P3-4b) ---------------------------- #

    async def _start_telegram(self) -> bool:
        """Build the chat/services/cards and start the long-polling transport (§1.4).

        Returns:
            ``True`` when a transport was started (the caller records the
            ``telegram`` step), ``False`` when the transport is disabled — the step is
            skipped entirely, no transport component is registered and nothing is
            reported ``down``.

        The Studio chat ports and the approval/question/card services are built before
        the transport: the bot only registers ``/chat`` and the approval/question
        handlers when it receives them, and the lazy bot proxy lets the card sender be
        constructed before the application exists (P7-4a).

        Failure modes: any exception from :meth:`_wire_chat_ports`,
        :meth:`_ensure_services` (including rehydration/revocation), the transport
        factory or ``TelegramTransport.start``. Everything stays referenced so the
        caller's rollback closes it; the exception is re-raised unchanged and never
        formatted with a value. Neither token nor key is read, logged or formatted here.
        """
        settings = self._settings.telegram
        if not settings.enabled:
            _LOG.info("app.telegram_skipped", reason="disabled", required=False)
            return False
        self._wire_chat_ports()
        await self._ensure_services()
        transport = self._telegram_factory(
            settings,
            health=self.snapshot,
            ids=self._ids,
            clock=self._clock.monotonic,
            chat=self._studio_chat,
            sessions=self._sessions,
            persona_slug=self._settings.agents.default_persona,
            chat_limits=self._chat_limits(),
            approvals=self._approval_service,
            questions=self._question_service,
            card_lookup=self._card_sender,
            audit=self._gateway_audit_sink,
        )
        self._telegram = transport
        # Built before the transport starts so the uploader shares the bot limiter and
        # the lazy provider stays None until _bind_bot_proxy runs (fail closed).
        self._ensure_media_egress()
        await transport.start()
        self._bind_bot_proxy(transport)
        self._ensure_notification_port(transport)
        self._health.report(TELEGRAM_COMPONENT, self._check_telegram())
        _LOG.info(
            "app.telegram_started",
            poller=self.telegram_state,
            chat=self._studio_chat is not None,
            approvals=self._approval_service is not None,
            questions=self._question_service is not None,
            required=False,
        )
        return True

    def _wire_chat_ports(self) -> None:
        """Build the Studio client, the chat adapter and the session-store adapter.

        Called once per start when Telegram or the gateway is enabled. The order matters
        for the rollback: the client is stored as soon as it exists, so a failing chat
        factory still leaves a client the shutdown path can close.

        Failure modes:
            * ``config_secret_missing`` from the client factory when ``studio.api_key``
              is unset — a value-free error; startup fails closed before any transport
              exists.
            * :class:`ValueError` from the chat factory (a wiring defect).
            * ``internal`` when the storage step did not produce a database (it always
              has by this point; the guard keeps the order honest).
        """
        if self._studio_client is not None:
            return
        client = self._studio_client_factory(self._settings.studio)
        self._studio_client = client
        self._studio_chat = self._studio_chat_factory(client, self._settings.studio)
        self._sessions = SessionStoreAdapter(self._require_db().sessions)
        _LOG.info("app.studio_wired", chat=True, session_store=True)

    def _owner_chat_id(self) -> int:
        """Return the configured owner Telegram chat id or refuse the wiring.

        Failure modes:
            :class:`~unsloth_remote.config.ConfigError` (``config_invalid``) naming
            ``telegram.owner_chat_id`` when the owner chat is unset/zero; no value is
            echoed.
        """
        chat_id = self._settings.telegram.owner_chat_id
        if chat_id is None or chat_id == 0:
            raise ConfigError(
                CONFIG_INVALID,
                field="telegram.owner_chat_id",
                message=(
                    "is required when the gateway or Telegram cards are enabled; "
                    "routing is configuration, never a request field"
                ),
            )
        return int(chat_id)

    async def _ensure_services(self) -> None:
        """Build cards, approval/question services and run startup rehydration/revoke.

        Called before the Telegram bot and before the gateway listener. Rehydration
        happens after storage reconciliation (the caller already recorded ``reconcile``)
        and before any listener can answer: ``rehydrate`` fails closed on unsent cards
        and expires due rows, and ``rotation_grace_s == 0`` revokes every still-pending
        record with ``token_rotated`` (H-3). For the startup revocation path
        :meth:`_audit_startup_revocation` already expired and audited those records, so
        this service ``revoke()`` sees no pending rows and writes no duplicate audit.
        Only counts are logged — never a card, action, question, answer or token.

        Failure modes: ``config_invalid`` for a missing owner chat; the ``storage_*`` or
        ``audit_append_failed`` taxonomy from rehydration/revocation; ``internal`` when
        the database is absent. A failure aborts startup and the rollback clears the
        services.
        """
        if self._approval_service is not None and self._question_service is not None:
            if not self._records_rehydrated:
                await self._rehydrate_records()
            return
        db = self._require_db()
        if self._bot_proxy is None:
            self._bot_proxy = _LazyBotProxy()
        if self._card_sender is None:
            self._card_sender = TelegramCardSender(
                self._bot_proxy, owner_chat_id=self._owner_chat_id()
            )
        latch = SingleResolutionLatch(clock=self._clock)
        audit = AuditTrail(database=db, sink=self._audit_writer())
        self._approval_service = ApprovalService(
            database=db,
            latch=latch,
            cards=self._card_sender,
            audit=audit,
            settings=self._settings.gateway,
            owner_user_id=self._settings.telegram.owner_user_id,
        )
        self._question_service = QuestionService(
            database=db,
            latch=latch,
            cards=self._card_sender,
            audit=audit,
            settings=self._settings.gateway,
            owner_user_id=self._settings.telegram.owner_user_id,
        )
        _LOG.info(
            "app.services_wired",
            approvals=True,
            questions=True,
            cards=True,
        )
        await self._rehydrate_records()

    async def _rehydrate_records(self) -> None:
        """Rehydrate approval/question records after reconcile and before listeners.

        Failure modes: propagates the service's mapped storage/audit errors; startup
        fails closed and rolls back.
        """
        approval_service = self._approval_service
        question_service = self._question_service
        if approval_service is None or question_service is None:
            raise _internal("approval/question services must be wired before rehydration")
        approvals = await approval_service.rehydrate()
        questions = await question_service.rehydrate()
        approvals_revoked = 0
        questions_revoked = 0
        if self._settings.gateway.rotation_grace_s == 0:
            approvals_revoked = await approval_service.revoke()
            questions_revoked = await question_service.revoke()
        self._records_rehydrated = True
        _LOG.info(
            "app.records_rehydrated",
            approvals_pending=len(approvals.pending),
            approvals_expired_due=approvals.expired_due,
            approvals_expired_undeliverable=approvals.expired_undeliverable,
            questions_pending=len(questions.pending),
            questions_expired_due=questions.expired_due,
            questions_expired_undeliverable=questions.expired_undeliverable,
            approvals_revoked=approvals_revoked,
            questions_revoked=questions_revoked,
            revoked=self._settings.gateway.rotation_grace_s == 0,
        )

    def _bind_bot_proxy(self, transport: TelegramTransport) -> None:
        """Bind the lazy bot proxy to the started transport's Bot API surface.

        The transport may expose the bot as ``transport.application.bot`` (the real
        ``TelegramBot``) or as a direct ``bot``/``sender`` attribute (a test fake). An
        unbound proxy stays unbound; a delivery before binding returns the typed
        ``telegram_unavailable`` failure through the card/notifier layers.

        Failure modes: none; it reads attributes only.
        """
        proxy = self._bot_proxy
        if proxy is None:
            return
        application = getattr(transport, "application", None)
        bot = getattr(application, "bot", None) if application is not None else None
        if bot is None:
            bot = getattr(transport, "bot", None)
        if bot is None:
            bot = getattr(transport, "sender", None)
        if bot is not None:
            proxy.bind(bot)

    def _ensure_notification_port(self, transport: object | None) -> TelegramNotificationPort:
        """Build the notification port over the lazy proxy and the transport limiter.

        Failure modes: ``ValueError`` for an unusable owner chat id or chunk bound
        (configuration validation already refuses these) and ``config_invalid`` for a
        missing owner chat.
        """
        if self._notification_port is not None:
            return self._notification_port
        if self._bot_proxy is None:
            self._bot_proxy = _LazyBotProxy()
        limiter_obj = getattr(transport, "limiter", None) if transport is not None else None
        limiter = cast(RateLimiter, limiter_obj) if limiter_obj is not None else None
        self._notification_port = TelegramNotificationPort(
            self._owner_chat_id(),
            self._bot_proxy,
            chunk_chars=int(self._settings.telegram.message_chunk_chars),
            limiter=limiter,
            dedupe_ttl_s=float(self._settings.gateway.notify_dedupe_window_s),
            outbox_window_s=float(self._settings.telegram.outbox_retry_window_s),
            clock=self._clock.monotonic,
            audit=self._gateway_audit_sink,
        )
        return self._notification_port

    def _wire_studio_monitoring(self) -> None:
        """Build the Studio health monitor and catalog cache over the shared client.

        Failure modes: ``ValueError`` from a monitor/catalog bound; ``internal`` when
        the Studio client was not wired (a composition-root defect).
        """
        if self._studio_health is not None and self._studio_catalog is not None:
            return
        client = self._studio_client
        if client is None:
            raise _internal("the Studio client must be wired before its monitors")
        concrete = cast(StudioClient, client)
        factory = self._event_factory
        publish = self._bus.publish if self._bus is not None else None
        if self._studio_health is None:
            monitor = StudioHealthMonitor(
                concrete,
                self._settings,
                clock=self._clock,
                ids=self._ids,
                events=factory,
                publish=publish,
            )
            self._studio_health = cast(StudioHealthWorker, monitor)
        if self._studio_catalog is None:
            catalog = StudioCatalogCache(concrete, self._settings, clock=self._clock)
            self._studio_catalog = cast(StudioCatalogWorker, catalog)
        _LOG.info("app.studio_monitoring_wired", health=True, catalog=True)

    async def _start_studio_workers(self) -> None:
        """Start the background Studio health and catalog loops (degraded, non-blocking).

        Failure modes: none expected; any exception aborts the gateway step and is
        rolled back. A Studio that is down is a snapshot value, never a raise.
        """
        if self._studio_health is not None:
            await self._studio_health.start()
        if self._studio_catalog is not None:
            await self._studio_catalog.start()

    async def _stop_studio_workers(self) -> None:
        """Cancel and await the Studio health/catalog loops; log, never raise.

        Failure modes: none surfaced — each stop is idempotent and an unexpected loop
        error is logged without a body or secret. Propagates ``CancelledError`` after
        putting the worker back so a cancelled shutdown stays retryable.
        """
        monitor, self._studio_health = self._studio_health, None
        if monitor is not None:
            try:
                await monitor.stop()
            except asyncio.CancelledError:
                self._studio_health = monitor
                raise
            except Exception:  # noqa: BLE001 - a stuck loop cannot block the database close
                _LOG.error("app.studio_monitor_stop_failed", step="stop")
        catalog, self._studio_catalog = self._studio_catalog, None
        if catalog is not None:
            try:
                await catalog.stop()
            except asyncio.CancelledError:
                self._studio_catalog = catalog
                raise
            except Exception:  # noqa: BLE001 - a stuck loop cannot block the database close
                _LOG.error("app.studio_catalog_stop_failed", step="stop")

    async def _start_gateway(self) -> bool:
        """Build and start the upstream MCP gateway after Telegram (§1.4, P7-4a, P7-9).

        Returns:
            ``True`` when the gateway started (the caller records the ``gateway``
            step), ``False`` when ``gateway.enabled`` is false — nothing is built and
            no gateway component is registered.

        The gateway binds its loopback port only after Telegram (and its services) are
        ready; a bind failure raises the typed ``GatewayBindError`` and the caller's
        rollback stops everything already built. The ``gateway`` health component is
        registered **required** so a missing listener can never look ready. The Studio
        health monitor and catalog cache are built here and started after the listener
        is serving; their failures are snapshot values, never startup failures.

        Since P7-9 the service bundle also carries the real
        :class:`~unsloth_remote.media.WorkspaceFileIngress` for ``send_workspace_file``.
        It is built over the open media store and the validated ``media.workspace_roots``;
        an empty or unusable root list is not a startup failure — the resolver answers
        ``workspace_root_not_configured`` at tool time (fail closed). Only the configured
        root count is logged, never a root path.

        Failure modes: ``config_secret_missing`` when ``gateway.token`` is unset (the
        server refuses to serve), :class:`GatewayBindError` when the port is taken, or
        any exception from the services/monitor construction; all abort startup and
        roll back. ``internal`` when the media store was not opened (a wiring defect).
        """
        settings = self._settings.gateway
        if not settings.enabled:
            _LOG.info("app.gateway_skipped", reason="disabled", required=True)
            return False
        if self._studio_client is None:
            self._wire_chat_ports()
        await self._ensure_services()
        notification = self._ensure_notification_port(self._telegram)
        self._wire_studio_monitoring()
        approval_service = self._approval_service
        question_service = self._question_service
        if approval_service is None or question_service is None:  # pragma: no cover
            raise _internal("approval/question services must exist before the gateway")
        artifact_egress = self._ensure_media_egress()
        workspace_ingress = self._ensure_workspace_ingress()
        server_holder: list[GatewayServerPort] = []
        status = GatewayStatusProvider(
            version=PACKAGE_VERSION,
            clock=self._clock,
            started_mono=self._clock.monotonic(),
            pending_approvals=lambda: _pending_counter(server_holder, "approvals"),
            pending_questions=lambda: _pending_counter(server_holder, "questions"),
            sessions=lambda: _session_count(server_holder),
            telegram=self.telegram_health,
            studio=lambda: (
                self._studio_health.snapshot() if self._studio_health is not None else None
            ),
        )
        services = GatewayServices(
            owner_chat_id=self._owner_chat_id(),
            notification=notification,
            approval=approval_service,
            question=question_service,
            artifact=artifact_egress,
            status=status,
            workspace=workspace_ingress,
        )
        self._gateway_status = status
        self._gateway_services = services
        audit_sink = self._gateway_audit_sink
        if audit_sink is None:
            raise _internal("the gateway audit sink must be started before the gateway")
        server = GatewayServer(
            settings=settings,
            services=services,
            clock=self._clock,
            ids=self._ids,
            audit=audit_sink,
        )
        self._gateway = server
        server_holder.append(server)
        await server.start()
        self._health.register(
            GATEWAY_COMPONENT,
            self._check_gateway,
            required=True,
            timeout_s=CHECK_TIMEOUT_S,
        )
        self._health.report(GATEWAY_COMPONENT, self._check_gateway())
        await self._start_studio_workers()
        _LOG.info(
            "app.gateway_started",
            host=settings.host,
            port=server.bound_port,
            tools=len(TOOL_NAMES),
            required=True,
        )
        return True

    async def _close_gateway(self) -> None:
        """Stop the gateway listener and drop the reference; log, never raise.

        Failure modes: none surfaced — a failing stop is logged and the remaining
        shutdown still runs. Propagates ``CancelledError`` after restoring the
        reference so a cancelled shutdown stays retryable.
        """
        server, self._gateway = self._gateway, None
        self._workspace_ingress = None
        if server is None:
            return
        try:
            await server.stop()
        except asyncio.CancelledError:
            self._gateway = server
            raise
        except Exception:  # noqa: BLE001 - a stuck listener cannot block shutdown
            _LOG.error("app.gateway_stop_failed", step="stop")
            return
        _LOG.info("app.gateway_stopped")

    async def _close_notification_port(self) -> None:
        """Close the notification outbox worker; log, never raise.

        Failure modes: none surfaced. Queued notifications are dropped (the restart
        rule of §4.6.3), never sent during shutdown. Propagates ``CancelledError``
        after restoring the port.
        """
        port, self._notification_port = self._notification_port, None
        if port is None:
            return
        try:
            dropped = await port.aclose()
        except asyncio.CancelledError:
            self._notification_port = port
            raise
        except Exception:  # noqa: BLE001 - a broken outbox cannot block shutdown
            _LOG.error("app.notification_close_failed", step="stop")
            return
        if dropped:
            _LOG.info("app.notifications_dropped", count=len(dropped))

    def _clear_services(self) -> None:
        """Drop the service references after their consumers stopped. Failure modes: none.

        Also detaches the tier-1 audit hook from the media store/egress before dropping
        them (P8-2-B1c-W), so an object retained by a caller after stop or rollback can
        never enqueue into a stopped audit sink.
        """
        egress = self._media_egress
        if egress is not None:
            egress.audit_hook = None
        store = self._media_store
        if store is not None:
            store.audit_hook = None
        self._card_sender = None
        self._approval_service = None
        self._question_service = None
        self._gateway_services = None
        self._gateway_status = None
        self._bot_proxy = None
        self._media_egress = None
        self._media_uploader = None
        self._workspace_ingress = None
        self._media_store = None
        self._records_rehydrated = False

    def _chat_limits(self) -> ChatLimits:
        """Build the one ``/chat`` bound set from the ``agents`` section.

        ``prompt_chars`` uses ``agents.context_max_chars``: the prompt is one turn and the
        assembly budget is the same number, so a single message can be as long as the
        context it dominates but never longer. No separate ``agents.*`` key exists for it,
        and inventing one would be a §4.5.3 change.

        Returns:
            The validated :class:`~unsloth_remote.telegram.ChatLimits`.

        Failure modes: :class:`ValueError` for a bound below 1 or a prompt budget above
        the context budget — a wiring error raised before the bot can answer anyone.
        """
        context_chars = int(self._settings.agents.context_max_chars)
        return ChatLimits(
            history_messages=int(self._settings.agents.context_max_messages),
            history_chars=context_chars,
            prompt_chars=context_chars,
        )

    async def _close_studio(self) -> bool:
        """Close the Studio client and drop the chat ports; log, never raise.

        Order inside shutdown and rollback is deliberate: the transport is already
        stopped, so no ``/chat`` handler can be mid-request when the connection pool
        closes, and the bus and the database are still open for whatever the close
        itself needs to record.

        Returns:
            ``True`` when a client existed and its ``aclose`` completed (the caller
            records the ``studio_closed`` step), ``False`` when there was nothing to
            close or the close failed.

        Failure modes: none surfaced — a failing close is logged at ERROR and the
        remaining shutdown steps still run. Propagates :class:`asyncio.CancelledError`
        after putting the client back, so a cancelled shutdown stays retryable.
        """
        client, self._studio_client = self._studio_client, None
        self._studio_chat = None
        self._sessions = None
        if client is None:
            return False
        try:
            await client.aclose()
        except asyncio.CancelledError:
            self._studio_client = client
            raise
        except Exception:  # noqa: BLE001 - a stuck pool cannot block the database close
            _LOG.error("app.studio_close_failed", step="studio_closed")
            return False
        _LOG.info("app.studio_stopped")
        return True

    async def _close_telegram(self) -> None:
        """Stop the transport and drop the reference; log, never raise.

        Order inside shutdown and rollback is deliberate: the poller goes first, so no
        handler can enqueue work into a bus or a database that is about to close.

        Failure modes: none surfaced — a failing stop is logged at ERROR and the
        remaining shutdown steps still run. Propagates :class:`asyncio.CancelledError`
        after putting the transport back, so a cancelled shutdown stays retryable.
        """
        transport, self._telegram = self._telegram, None
        if transport is None:
            return
        try:
            await transport.stop()
        except asyncio.CancelledError:
            self._telegram = transport
            raise
        except Exception:  # noqa: BLE001 - a stuck poller cannot block the database close
            _LOG.error("app.telegram_stop_failed", step="stop")
            return
        _LOG.info("app.telegram_stopped")

    # -- health probes ------------------------------------------------------ #

    def _check_telegram(self) -> CheckOutcome:
        """Probe the optional Telegram transport from its own poller token.

        Returns:
            ``ok`` while the long poll runs, ``degraded('telegram_unavailable')`` while
            PTB retries with backoff (delivery is impaired, the process still serves)
            and ``down('telegram_unavailable')`` when nothing is polling. Before the
            transport is built, and when it is disabled, the answer is ``unknown`` — no
            observation, never ``down`` (§4.7).

        Failure modes: none; it reads state only.
        """
        transport = self._telegram
        if transport is None:
            return CheckOutcome.unknown()
        poller = _poller_token(transport.poller)
        if poller == POLL_RUNNING:
            return CheckOutcome.ok()
        if poller == POLL_BACKOFF:
            return CheckOutcome.degraded(TELEGRAM_UNAVAILABLE)
        return CheckOutcome.down(TELEGRAM_UNAVAILABLE)

    def _check_gateway(self) -> CheckOutcome:
        """Probe the required gateway listener from its own running state.

        Returns:
            ``ok`` while the listener is serving and ``down('internal')`` before bind or
            after stop. The component is registered only when ``gateway.enabled`` is true
            and is **required**, so a missing listener fails readiness (§3.2.1).

        Failure modes: none; it reads state only.
        """
        server = self._gateway
        if server is not None and getattr(server, "running", False):
            return CheckOutcome.ok()
        return CheckOutcome.down("internal")

    def _check_audit(self) -> CheckOutcome:
        """Probe the optional audit exporter from its cached health (no I/O).

        Returns:
            ``ok`` while the exporter is writable and not degraded,
            ``degraded(reason_code)`` for a tier-2 dir/ACL/export/retention failure
            (path-free code) and ``unknown`` when no exporter exists. It never returns
            ``down``: the component is registered ``required=False`` so an unwritable
            audit directory degrades the process, never blocks readiness (§4.8.4).

        Failure modes: none; reads cached state only.
        """
        exporter = self._audit_exporter
        if exporter is None:
            return CheckOutcome.unknown()
        health = exporter.health()
        if health.degraded:
            return CheckOutcome.degraded(health.reason_code or AUDIT_REASON_EXPORT_FAILED)
        if not exporter.writable:
            return CheckOutcome.degraded(AUDIT_REASON_DIR_UNWRITABLE)
        return CheckOutcome.ok()

    def _check_config(self) -> CheckOutcome:
        """Probe the settings invariants the root depends on (no I/O).

        Returns:
            ``ok`` when ``gateway.host`` is the loopback literal, otherwise
            ``down('config_loopback_refused')``.

        Failure modes: none.
        """
        if self._settings.gateway.host != _LOOPBACK_HOST:
            return CheckOutcome.down(CONFIG_LOOPBACK_REFUSED)
        return CheckOutcome.ok()

    async def _check_storage(self) -> CheckOutcome:
        """Probe SQLite with a read-only ``SELECT 1`` through the single-writer queue.

        Returns:
            ``ok`` when the statement answered, ``down('storage_unavailable')`` before
            the database is open or after it closed, and ``down(code)`` for the storage
            taxonomy.

        Failure modes: none — every failure becomes a verdict; a cancellation
        propagates so an aborted probe leaves the previous observation in place.
        """
        db = self._db
        if db is None:
            return CheckOutcome.down("storage_unavailable")
        try:
            await db.read(lambda connection: connection.exec_driver_sql("SELECT 1").scalar_one())
        except asyncio.CancelledError:
            raise
        except UnslothRemoteError as exc:
            return CheckOutcome.down(exc.code)
        except Exception:  # noqa: BLE001 - a probe must never fail the registry
            return CheckOutcome.down("internal")
        return CheckOutcome.ok()

    def _check_events(self) -> CheckOutcome:
        """Probe the event bus (in-memory, no I/O).

        Returns:
            ``ok`` while the bus is running, ``down('internal')`` before ``start`` and
            after ``stop``.

        Failure modes: none.
        """
        bus = self._bus
        if bus is None or not bus.running:
            return CheckOutcome.down("internal")
        return CheckOutcome.ok()

    def _check_logging(self) -> CheckOutcome:
        """Probe the logging pipeline (in-memory, no I/O).

        Returns:
            ``ok`` when a file sink is attached, ``degraded`` when only the console sink
            survived an unusable log file (startup continues, §4.1), and
            ``down('internal')`` when no handler is attached at all.

        Failure modes: none.
        """
        setup = self._log_setup
        if setup is None or not setup.handlers:
            return CheckOutcome.down("internal")
        if setup.file_path is None:
            return CheckOutcome.degraded()
        return CheckOutcome.ok()

    async def health(self) -> HealthSnapshot:
        """Run every registered probe once and return the immutable snapshot.

        Inputs: none.
        Outputs: a :class:`~unsloth_remote.monitoring.health.HealthSnapshot` for
        ``/healthz`` and ``get_status``. Before ``start`` it reports ``live=False``,
        ``ready=False`` and no components; after ``stop`` the components are observed
        as ``down`` but readiness is already false.

        Failure modes:
            Never raises for a failing probe (it is isolated per component); propagates
            :class:`asyncio.CancelledError`.
        """
        return await self._health.run()

    def snapshot(self) -> HealthSnapshot:
        """Return the current health view without running any probe.

        Returns:
            The last observed :class:`~unsloth_remote.monitoring.health.HealthSnapshot`.

        Failure modes: none.
        """
        return self._health.snapshot()

    # -- shutdown ----------------------------------------------------------- #

    async def stop(self) -> None:
        """Stop in the reverse §1.3 order. Idempotent and never raises.

        Order: mark not ready (readiness false immediately) → stop the gateway → stop
        the media cleanup sweeper → close the notification outbox → stop the Telegram
        transport (no new handler can enqueue work) → close the Studio client (no
        ``/chat`` request can outlive the transport) → stop the Studio monitor/catalog
        tasks → drain and stop the bus (which also stops the journal) → close the
        database with a WAL checkpoint → flush and close the log handlers.

        Inputs: none. Outputs: ``None``; :attr:`phase` is ``stopped``, :attr:`telegram`,
        :attr:`studio_client`, :attr:`studio_chat` and :attr:`sessions` are ``None`` and
        no task outlives the call.

        Failure modes:
            None surfaced: a failing transport stop, client close, drain, checkpoint or
            handler close is logged at ERROR and the remaining steps still run, because a
            shutdown must not be able to lose the database close. Propagates
            :class:`asyncio.CancelledError` (a cancelled shutdown is retried by the
            caller; the transport and the client are put back so their own close can run
            again).
        """
        async with self._lock:
            if self._phase is RuntimePhase.CREATED:
                self._phase = RuntimePhase.STOPPED
                self._record(LifecycleStep.STOPPED)
                return
            if self._phase in (RuntimePhase.STOPPED, RuntimePhase.FAILED):
                return
            self._phase = RuntimePhase.STOPPING
            self._record(LifecycleStep.STOP)
            self._health.mark_shutting_down()
            _LOG.info("app.stopping", steps=len(self._steps))

            await self._close_gateway()
            await self._stop_media_sweeper()
            await self._close_notification_port()
            await self._close_telegram()
            if await self._close_studio():
                self._record(LifecycleStep.STUDIO_CLOSED)
            await self._stop_studio_workers()
            self._clear_services()
            await self._close_bus()
            self._record(LifecycleStep.DRAIN)
            await self._stop_audit()
            await self._close_storage()
            self._record(LifecycleStep.STORAGE_CLOSED)
            self._flush_logs()
            self._record(LifecycleStep.LOGS_FLUSHED)

            self._phase = RuntimePhase.STOPPED
            self._health.mark_stopped()
            self._record(LifecycleStep.STOPPED)

    async def _close_bus(self) -> None:
        """Drain and stop the bus and the journal; log, never raise."""
        bus, self._bus = self._bus, None
        journal, self._journal = self._journal, None
        grace = float(self._settings.app.shutdown_grace_s)
        if bus is not None:
            try:
                await bus.drain(grace)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a slow consumer cannot block shutdown
                _LOG.error("app.bus_drain_failed", step="drain")
            try:
                await bus.stop(grace)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - stop must reach the database close
                _LOG.error("app.bus_stop_failed", step="drain")
        if journal is not None:
            try:
                await journal.stop(grace)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - idempotent second stop, never fatal
                _LOG.error("app.journal_stop_failed", step="drain")

    async def _close_storage(self) -> None:
        """Close the database and checkpoint the WAL; log, never raise."""
        db, self._db = self._db, None
        if db is None:
            return
        try:
            self._checkpoint_result = await db.aclose(checkpoint=True)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - shutdown must not raise
            self._checkpoint_result = None
            _LOG.error("app.storage_close_failed", step="storage_closed")
            return
        busy, frames, checkpointed = self._checkpoint_result or (0, 0, 0)
        _LOG.info(
            "app.storage_closed",
            wal_busy=busy,
            wal_frames=frames,
            wal_checkpointed=checkpointed,
            schema_version=db.schema_version,
        )

    def _flush_logs(self) -> None:
        """Close the log handlers (a close flushes) and drop the handle.

        Failure modes: none; a handler that fails to close cannot fail shutdown.
        """
        setup, self._log_setup = self._log_setup, None
        if setup is None:
            return
        try:
            setup.close()
        except Exception:  # noqa: BLE001 - closing a handler cannot fail shutdown
            return

    async def _rollback(self, error: BaseException) -> None:
        """Undo a partial start: gateway, outbox, Telegram, Studio, monitors, DB, logs.

        Args:
            error: the exception that aborted startup. It is logged (redacted) before
                the log handlers are closed, so the failure survives in the record even
                though the process then fails closed.

        Steps already recorded stay recorded (they are the diagnosis of the failure);
        a final ``rollback`` step is appended. Every closer swallows its own error so
        the original exception is the one the caller sees. The gateway goes first: a
        failed start must never leave an inbound listener serving tool calls into a
        bus or a database that is closing; then the media cleanup sweeper, the
        notification outbox worker, the Telegram transport, the Studio client, the
        Studio monitor/catalog tasks and the media/approval/question services; finally
        the bus, database and log handlers. No token or body is ever logged; the failure
        record carries only the redacted code.

        Failure modes: none surfaced; propagates :class:`asyncio.CancelledError`.
        """
        await self._close_gateway()
        await self._stop_media_sweeper()
        await self._close_notification_port()
        await self._close_telegram()
        await self._close_studio()
        await self._stop_studio_workers()
        self._clear_services()
        await self._close_bus()
        await self._stop_audit()
        await self._close_storage()
        _LOG.error(
            "app.startup_failed",
            exc=error,
            step="rollback",
            completed=len(self._steps),
            error_code=getattr(error, "code", "internal"),
        )
        self._flush_logs()
        self._record(LifecycleStep.ROLLBACK)

    # -- helpers ------------------------------------------------------------ #

    def _record(self, step: LifecycleStep) -> None:
        """Append one completed step to the trace.

        Args:
            step: the step that just finished.

        Returns: ``None``. Failure modes: none.
        """
        self._steps.append(step)

    def _require_db(self) -> Database:
        """Return the open database or refuse the step.

        Returns:
            The open :class:`~unsloth_remote.storage.database.Database`.

        Failure modes:
            :class:`~unsloth_remote.errors.UnslothRemoteError` (``internal``) when the
            storage step did not run — a composition-root defect, not a runtime state.
        """
        if self._db is None:
            raise _internal("the storage step must complete before this one")
        return self._db

    # -- convenience -------------------------------------------------------- #

    async def __aenter__(self) -> Runtime:
        """Start the runtime and return it (``async with Runtime(...) as runtime``)."""
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Stop the runtime; a shutdown never replaces the exception being handled."""
        await self.stop()

    def health_summary(self) -> dict[str, object]:
        """Return the cheap diagnostic view used by the startup log and tests.

        Returns:
            ``{"phase", "ready", "live", "at", "steps", "schema_version",
            "checkpoint"}`` where ``steps`` is the names of the completed lifecycle
            steps. It contains no path, URL, id or secret.

        The key set is frozen by the accepted P2-6 integration expectations, so the
        Telegram state is **not** a key here: :attr:`telegram_state` is the accessor for
        it (``disabled``/``unknown``/a poller token) and ``main`` logs it separately.

        Failure modes: none.
        """
        snapshot = self._health.snapshot()
        return {
            "phase": self._phase.value,
            "ready": snapshot.ready,
            "live": snapshot.live,
            "at": snapshot.generated_at.isoformat(),
            "steps": [step.value for step in self._steps],
            "schema_version": None if self._db is None else self._db.schema_version,
            "checkpoint": self._checkpoint_result,
        }
