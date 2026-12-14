"""Real-listener journey harness for P7-5 (the primary Studio-agent journey).

Everything below is the production path except the Telegram seams:

* a **real** ``Database`` (temporary SQLite file under ``tmp_path``) with the real
  ``ApprovalService`` / ``QuestionService`` / ``AuditTrail``;
* the **real** ``FileMediaStore`` + ``MediaArtifactEgress`` over ``database.media``;
* a **real** ``GatewayServer`` on an ephemeral ``127.0.0.1`` port with the real
  ``GatewayRuntime`` and six frozen tools;
* the **real** official MCP SDK client (``streamable_http_client`` + ``ClientSession``)
  over TCP, the same transport Studio registers;
* **fakes only** for the three Telegram seams (``CardSender``, ``NotificationPort``,
  ``TelegramFileUploader``) so a test can assert exactly what would have left the
  machine.

No real Telegram token, Studio key, network peer or GPU is involved. The gateway
token is the P4-10 fixture assembled from the public prefix constant, never a
real credential.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2
from gateway_support import (
    FAKE_NOW,
    OWNER_CHAT_ID,
    OWNER_USER_ID,
    TOKEN,
    FakeNotificationPort,
    capture_logs,
    make_settings,
)
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

import unsloth_remote
from unsloth_remote.config import (
    AppSettings,
    DatabaseSettings,
    GatewaySettings,
    MediaSettings,
    Settings,
)
from unsloth_remote.events.latch import SingleResolutionLatch
from unsloth_remote.lifecycle import _GatewayAuditSink
from unsloth_remote.mcp.gateway_server import GatewayServer
from unsloth_remote.mcp.gateway_tools import GatewayRuntime
from unsloth_remote.mcp.services import GatewayServices
from unsloth_remote.mcp.status import GatewayStatusProvider
from unsloth_remote.media.egress import MediaArtifactEgress
from unsloth_remote.media.store import FileMediaStore
from unsloth_remote.media.workspace import WorkspaceFileIngress
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.monitoring.redaction import default_redactor
from unsloth_remote.ports import (
    ApprovalRequest,
    CardReceipt,
    EgressHandle,
    MediaRecord,
    QuestionRequest,
    TelegramHealth,
    UploadReceipt,
)
from unsloth_remote.security import ApprovalService, AuditTrail, QuestionService
from unsloth_remote.storage import Database

__all__ = [
    "OWNER_CHAT_ID",
    "OWNER_USER_ID",
    "TOKEN",
    "JourneyHarness",
    "RecordingCardSender",
    "RecordingUploader",
    "RecordedUpload",
    "audit_rows",
    "capture_product_logs",
    "journey_session",
    "open_journey",
    "seed_artifact",
    "text_and_structured",
    "wait_for_card",
    "wait_until",
]

_T = Any


# --------------------------------------------------------------------------- #
# Telegram-seam fakes (record only; nothing leaves the process)
# --------------------------------------------------------------------------- #


class RecordingCardSender:
    """Fake ``CardSender``: captures every rendered approval/question card."""

    def __init__(self, *, message_id_start: int = 500) -> None:
        self.presented: list[ApprovalRequest | QuestionRequest] = []
        self.attempted: list[ApprovalRequest | QuestionRequest] = []
        self.cancelled: list[tuple[str, str]] = []
        self._next_message_id = message_id_start

    async def present(self, request: ApprovalRequest | QuestionRequest) -> CardReceipt:
        """Record one card attempt and return a synthetic Telegram message id."""
        self.attempted.append(request)
        self.presented.append(request)
        self._next_message_id += 1
        return CardReceipt(ok=True, telegram_message_id=self._next_message_id, error_code=None)

    async def cancel(self, record_id: str, reason: str) -> None:
        """Record one best-effort card withdrawal."""
        self.cancelled.append((record_id, reason))


@dataclass(frozen=True, slots=True)
class RecordedUpload:
    """One upload the fake Telegram file uploader observed from the egress port."""

    chat_id: int
    filename: str
    mime: str
    caption: str | None
    deadline_s: float
    payload: bytes
    handle_size_bytes: int
    handle_sha256: str
    handle_detected_mime: str
    handle_filename: str
    handle_has_path: bool


class RecordingUploader:
    """Fake ``TelegramFileUploader`` that reads the verified ``EgressHandle``."""

    def __init__(self, receipts: list[UploadReceipt] | None = None) -> None:
        self.calls: list[RecordedUpload] = []
        self._receipts = list(receipts or [])

    async def upload(
        self,
        chat_id: int,
        handle: EgressHandle,
        *,
        caption: str | None,
        filename: str,
        mime: str,
        deadline_s: float,
    ) -> UploadReceipt:
        """Read the single verified descriptor and record what would be uploaded."""
        payload = handle.stream.read()
        self.calls.append(
            RecordedUpload(
                chat_id=chat_id,
                filename=filename,
                mime=mime,
                caption=caption,
                deadline_s=deadline_s,
                payload=payload,
                handle_size_bytes=handle.size_bytes,
                handle_sha256=handle.sha256,
                handle_detected_mime=handle.detected_mime,
                handle_filename=handle.filename,
                handle_has_path=hasattr(handle, "path"),
            )
        )
        if self._receipts:
            return self._receipts.pop(0)
        return UploadReceipt(
            ok=True,
            telegram_message_id=8_000 + len(self.calls),
            error_code=None,
            retry_after_s=None,
        )


# --------------------------------------------------------------------------- #
# Journey harness
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class JourneyHarness:
    """One fully wired runtime (real storage/services/media/listener) + seam fakes."""

    tmp_path: Path
    settings: Settings
    clock: ManualClock
    ids: SequenceIdGenerator
    database: Database
    cards: RecordingCardSender
    uploader: RecordingUploader
    notifications: FakeNotificationPort
    store: FileMediaStore
    egress: MediaArtifactEgress
    workspace: WorkspaceFileIngress
    audit: AuditTrail
    latch: SingleResolutionLatch
    approvals: ApprovalService
    questions: QuestionService
    status: GatewayStatusProvider
    services: GatewayServices
    runtime: GatewayRuntime
    gateway: GatewayServer

    @property
    def port(self) -> int:
        """The ephemeral loopback port the gateway bound."""
        return self.gateway.bound_port

    @property
    def base_url(self) -> str:
        """``http://127.0.0.1:<port>`` — the only origin the guards allow."""
        return f"http://127.0.0.1:{self.port}"

    @property
    def mcp_url(self) -> str:
        """The frozen registered URL ``http://127.0.0.1:<port>/mcp``."""
        return self.base_url + "/mcp"


def build_settings(
    tmp_path: Path,
    gateway: GatewaySettings,
    *,
    workspace_roots: Sequence[Path] | None = None,
) -> Settings:
    """Build a settings snapshot rooted entirely under ``tmp_path``.

    ``workspace_roots`` defaults to an explicit empty list so no journey test ever
    resolves the machine's real home sandbox; P7-9 tests pass a temporary root.
    """
    data_dir = tmp_path / "data"
    return Settings(
        app=AppSettings(
            data_dir=data_dir,
            log_dir=tmp_path / "logs",
            secrets_dir=tmp_path / "secrets",
        ),
        database=DatabaseSettings(
            path=data_dir / "unsloth_remote.db",
            backup_on_start=False,
            integrity_check="quick",
        ),
        media=MediaSettings(
            root=data_dir / "media",
            tmp_root=data_dir / "tmp",
            workspace_roots=list(workspace_roots or []),
        ),
        gateway=gateway,
    )


def _pending_counter(servers: list[GatewayServer], field: str) -> int:
    """Read one live pending counter from the gateway runtime state (never raises)."""
    if not servers:
        return 0
    runtime_obj = getattr(servers[0], "runtime", None)
    state = getattr(runtime_obj, "state", None)
    counters = getattr(state, "counters", None)
    value = getattr(counters, field, 0)
    return max(0, int(value)) if isinstance(value, int) else 0


def _session_count(servers: list[GatewayServer]) -> int:
    """Read the live MCP session count from the gateway session registry."""
    if not servers:
        return 0
    registry = getattr(servers[0], "registry", None)
    count = getattr(registry, "count", None)
    callable_count: Callable[[], Any] | None = count if callable(count) else None
    if callable_count is None:
        return 0
    try:
        return max(0, int(callable_count()))
    except Exception:  # noqa: BLE001 - status degrades to 0, never fails the call
        return 0


@asynccontextmanager
async def open_journey(
    tmp_path: Path,
    *,
    clock: ManualClock | None = None,
    ids: SequenceIdGenerator | None = None,
    cards: RecordingCardSender | None = None,
    uploader: RecordingUploader | None = None,
    notifications: FakeNotificationPort | None = None,
    gateway_overrides: Mapping[str, Any] | None = None,
    workspace_roots: Sequence[Path] | None = None,
    record_gateway_audit: bool = False,
    rehydrate: bool = True,
) -> AsyncIterator[JourneyHarness]:
    """Open SQLite, wire the real services/media/listener, and yield the harness.

    The listener binds an ephemeral loopback port and is always stopped; the
    database is always closed (without a checkpoint, like the P7-4c storage tests).
    ``workspace_roots`` configures the real ``WorkspaceFileIngress`` (P7-9) and
    ``record_gateway_audit`` attaches the production gateway audit sink over the
    real SQLite ``audit`` repository, so tests can assert persisted audit rows.
    """
    gateway = make_settings(**dict(gateway_overrides or {}))
    settings = build_settings(tmp_path, gateway, workspace_roots=workspace_roots)
    resolved_clock = clock if clock is not None else ManualClock(FAKE_NOW)
    resolved_ids = ids if ids is not None else SequenceIdGenerator()
    database = await Database.open(
        settings,
        clock=resolved_clock,
        ids=resolved_ids,
        cwd=tmp_path,
        backup=False,
        integrity="quick",
    )
    server: GatewayServer | None = None
    gateway_audit_sink: _GatewayAuditSink | None = None
    try:
        store = FileMediaStore(
            settings=settings,
            repository=database.media,
            clock=resolved_clock,
            ids=resolved_ids,
            cwd=tmp_path,
        )
        workspace = WorkspaceFileIngress(
            roots=settings.media.workspace_roots,
            store=store,
            settings=settings,
            owner_chat_id=OWNER_CHAT_ID,
        )
        resolved_uploader = uploader if uploader is not None else RecordingUploader()
        egress = MediaArtifactEgress(
            store=store,
            uploader=resolved_uploader,
            clock=resolved_clock,
            ids=resolved_ids,
            settings=settings,
            repository=database.media,
        )
        resolved_cards = cards if cards is not None else RecordingCardSender()
        resolved_notifications = (
            notifications if notifications is not None else FakeNotificationPort()
        )
        latch = SingleResolutionLatch(clock=resolved_clock)
        audit = AuditTrail(database=database, sink=database.audit)
        approvals = ApprovalService(
            database=database,
            latch=latch,
            cards=resolved_cards,
            audit=audit,
            settings=gateway,
            owner_user_id=OWNER_USER_ID,
        )
        questions = QuestionService(
            database=database,
            latch=latch,
            cards=resolved_cards,
            audit=audit,
            settings=gateway,
            owner_user_id=OWNER_USER_ID,
        )
        if rehydrate:
            await approvals.rehydrate()
            await questions.rehydrate()
        holder: list[GatewayServer] = []
        status = GatewayStatusProvider(
            version=unsloth_remote.__version__,
            clock=resolved_clock,
            started_mono=resolved_clock.monotonic(),
            pending_approvals=lambda: _pending_counter(holder, "approvals"),
            pending_questions=lambda: _pending_counter(holder, "questions"),
            sessions=lambda: _session_count(holder),
            telegram=lambda: TelegramHealth(
                reachable=True,
                last_ok_at=resolved_clock.now(),
                outbox=0,
                poller="running",
            ),
            studio=lambda: None,
        )
        services = GatewayServices(
            owner_chat_id=OWNER_CHAT_ID,
            notification=resolved_notifications,
            approval=approvals,
            question=questions,
            artifact=egress,
            status=status,
            workspace=workspace,
        )
        runtime = GatewayRuntime(
            settings=gateway,
            services=services,
            clock=resolved_clock,
            ids=resolved_ids,
        )
        if record_gateway_audit:
            gateway_audit_sink = _GatewayAuditSink(
                database=database,
                writer=database.audit,
                clock=resolved_clock,
                redactor=default_redactor(),
            )
            await gateway_audit_sink.start()
        server = GatewayServer(
            settings=gateway,
            services=services,
            runtime=runtime,
            audit=gateway_audit_sink,
            clock=resolved_clock,
            ids=resolved_ids,
            host="127.0.0.1",
            port=0,
        )
        holder.append(server)
        await server.start()
        yield JourneyHarness(
            tmp_path=tmp_path,
            settings=settings,
            clock=resolved_clock,
            ids=resolved_ids,
            database=database,
            cards=resolved_cards,
            uploader=resolved_uploader,
            notifications=resolved_notifications,
            store=store,
            egress=egress,
            workspace=workspace,
            audit=audit,
            latch=latch,
            approvals=approvals,
            questions=questions,
            status=status,
            services=services,
            runtime=runtime,
            gateway=server,
        )
    finally:
        if server is not None:
            await server.stop()
        if gateway_audit_sink is not None:
            await gateway_audit_sink.stop()
        await database.aclose(checkpoint=False)


# --------------------------------------------------------------------------- #
# Clients and helpers
# --------------------------------------------------------------------------- #


@asynccontextmanager
async def journey_session(
    handle: JourneyHarness,
    *,
    token: str = TOKEN,
    read_timeout: float = 30.0,
) -> AsyncIterator[ClientSession]:
    """Yield a real initialized MCP client session against the journey listener.

    Uses the official MCP SDK over streamable HTTP + a real loopback TCP socket,
    exactly as Studio's external MCP client does.
    """
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx2.AsyncClient(
        base_url=handle.base_url, headers=headers, timeout=read_timeout
    ) as http:
        async with streamable_http_client(handle.mcp_url, http_client=http) as streams:
            read_stream, write_stream = streams[0], streams[1]
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                yield session


def text_and_structured(result: Any) -> tuple[str, dict[str, Any]]:
    """Return the single model-facing text block and ``structuredContent``."""
    assert len(result.content) == 1
    assert result.structured_content is not None
    return result.content[0].text, dict(result.structured_content)


async def wait_until(
    read: Callable[[], Any],
    predicate: Callable[[Any], bool],
    *,
    budget_s: float = 5.0,
) -> Any:
    """Poll ``read`` (sync or async) until ``predicate`` is true (no fixed sleep)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget_s
    while True:
        value = read()
        if asyncio.iscoroutine(value):
            value = await value
        if predicate(value):
            return value
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.005)


async def wait_for_card(
    harness: JourneyHarness,
    count: int = 1,
    *,
    budget_s: float = 5.0,
) -> ApprovalRequest | QuestionRequest:
    """Wait until the fake card sender has captured at least ``count`` cards."""
    value = await wait_until(
        lambda: harness.cards.presented,
        lambda presented: len(presented) >= count,
        budget_s=budget_s,
    )
    return value[count - 1]


async def seed_artifact(
    harness: JourneyHarness,
    data: bytes,
    *,
    owner_chat_id: int = OWNER_CHAT_ID,
    declared_name: str | None = None,
) -> MediaRecord:
    """Store one real artifact through the production media pipeline."""
    return await harness.store.save_artifact(
        data,
        owner_chat_id=owner_chat_id,
        declared_name=declared_name,
    )


async def audit_rows(harness: JourneyHarness) -> tuple[Any, ...]:
    """Return every tier-1 audit row written so far (none are exported)."""
    return await harness.database.audit.pending_export(limit=1000)


@contextmanager
def capture_product_logs() -> Iterator[list[logging.LogRecord]]:
    """Capture DEBUG product/server logs while muting the fake MCP client's own echo.

    The official MCP SDK client logs each outbound JSON-RPC message (including
    arguments) at DEBUG on ``mcp.client.streamable_http``. That is the fake Studio
    client living in the test process, not product output, so its transport loggers
    are raised to WARNING; the product and gateway/server logs are still captured at
    DEBUG and checked for secrets and bodies.
    """
    client_loggers = [logging.getLogger(name) for name in ("mcp.client", "httpx2", "httpcore2")]
    previous = [(logger, logger.level) for logger in client_loggers]
    for client_logger in client_loggers:
        client_logger.setLevel(logging.WARNING)
    try:
        with capture_logs(level=logging.DEBUG) as records:
            yield records
    finally:
        for client_logger, level in previous:
            client_logger.setLevel(level)
