"""Fakes and harnesses for the gateway tests (no real Telegram, Studio or media).

Every test in this package builds its gateway from these objects, so a failure can only
come from the gateway code: the five ports are plain in-memory recorders, the clock is
:class:`~unsloth_remote.monitoring.clock.ManualClock` (so a TTL or a budget is asserted
instead of slept through) and the id generator is deterministic.

The fakes are deliberately honest about the frozen port contracts: a delivery failure is
``ok=False`` + ``error_code``, never an exception, and ``wait`` returns ``None`` when the
owner has not decided.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx2
from pydantic import SecretStr

from unsloth_remote.config import GatewaySettings
from unsloth_remote.mcp.gateway_auth import TOKEN_PREFIX, GatewayTokenAuthority
from unsloth_remote.mcp.gateway_server import GatewayApp, GatewayServer
from unsloth_remote.mcp.gateway_tools import GatewayRuntime
from unsloth_remote.mcp.services import GatewayServices
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import (
    Answer,
    ApprovalPort,
    ApprovalRequest,
    ApprovalState,
    ArtifactEgressPort,
    CardReceipt,
    Decision,
    DeliveryStatus,
    GatewayStatus,
    GatewayStatusGateway,
    GatewayStatusStudio,
    GatewayStatusTelegram,
    MediaKind,
    NotificationPort,
    NotifyReceipt,
    NotifyRequest,
    QuestionPort,
    QuestionRequest,
    SendReceipt,
    StatusPort,
)

__all__ = [
    "FAKE_NOW",
    "OWNER_CHAT_ID",
    "OWNER_USER_ID",
    "TOKEN",
    "FakeApprovalPort",
    "FakeArtifactPort",
    "FakeNotificationPort",
    "FakeQuestionPort",
    "FakeStatusPort",
    "RecordingAudit",
    "app_from_runtime",
    "captured_logs",
    "client_for",
    "gateway_app",
    "make_runtime",
    "make_services",
    "make_settings",
    "status_snapshot",
    "valid_artifact_id",
]

#: 47 characters: the frozen shape of a gateway token (§3.4.1). Built from the prefix
#: constant so no credential-shaped literal exists in the repository for a secret scan
#: to (correctly) flag; it is a fixture value, never a real secret.
TOKEN = TOKEN_PREFIX + "0123456789abcdefghijklmnopqrstuvwxyzABCDEFG"

#: A second, distinct generation for rotation tests.
TOKEN_PREVIOUS = TOKEN_PREFIX + "ZYXWVUTSRQPONMLKJIHGFEDCBA9876543210zyxwvut"

OWNER_CHAT_ID = 4_242_424_242
OWNER_USER_ID = 7_171_717_171

#: A frozen instant so iso-8601 assertions are exact.
FAKE_NOW = datetime(2026, 12, 12, 10, 41, 7, tzinfo=UTC)


def make_settings(**overrides: Any) -> GatewaySettings:
    """Build a ``gateway.*`` block with a valid token and test-friendly defaults.

    Inputs: any :class:`GatewaySettings` field overrides.
    Outputs: the settings object. Failure modes: pydantic ``ValidationError`` for an
    invalid override, which is what the configuration tests rely on.
    """
    base: dict[str, Any] = {
        "token": SecretStr(TOKEN),
        "rotation_grace_s": 600,
    }
    base.update(overrides)
    return GatewaySettings(**base)


def make_clock(*, monotonic: float = 1_000.0) -> ManualClock:
    """Return a deterministic clock frozen at :data:`FAKE_NOW`."""
    return ManualClock(FAKE_NOW, monotonic=monotonic)


def valid_artifact_id(seed: str = "abcdefghijklmnopqrstuv") -> str:
    """Return a syntactically valid ``art_`` id (22 base64url characters)."""
    return "art_" + seed[:22]


# --------------------------------------------------------------------------- #
# Port fakes
# --------------------------------------------------------------------------- #


class FakeNotificationPort(NotificationPort):
    """Records ``notify_user`` submissions and returns a scripted receipt."""

    def __init__(
        self,
        *,
        status: str = "delivered",
        ok: bool = True,
        error_code: str | None = None,
        raises: bool = False,
        retry_after_s: int | None = None,
    ) -> None:
        self.requests: list[NotifyRequest] = []
        self.deadlines: list[float] = []
        self._status = status
        self._ok = ok
        self._error_code = error_code
        self._raises = raises
        self._retry_after_s = retry_after_s

    async def submit(self, req: NotifyRequest, deadline_s: float) -> NotifyReceipt:
        """Record the request and return the scripted receipt."""
        self.requests.append(req)
        self.deadlines.append(deadline_s)
        if self._raises:
            raise RuntimeError("telegram exploded")
        return NotifyReceipt(
            ok=self._ok,
            notification_id=req.notification_id,
            status=self._status if self._ok else "failed",
            telegram_message_id=1 if self._ok else None,
            error_code=self._error_code,
            retry_after_s=self._retry_after_s,
        )


class FakeApprovalPort(ApprovalPort):
    """Records approval cards, blocks on a per-id event and resolves on demand."""

    def __init__(
        self,
        *,
        present_ok: bool = True,
        present_error: str | None = None,
        present_raises: bool = False,
        block: bool = True,
        block_timeout_s: float = 2.0,
    ) -> None:
        self.presented: list[ApprovalRequest] = []
        self.wait_calls: list[tuple[str, float]] = []
        self.cancelled: list[tuple[str, str]] = []
        #: Set on the first ``present`` so a test can await a card instead of polling.
        self.presented_event = asyncio.Event()
        self._decisions: dict[str, Decision] = {}
        self._events: dict[str, Any] = {}
        self._present_ok = present_ok
        self._present_error = present_error
        self._present_raises = present_raises
        self._block = block
        self._block_timeout_s = block_timeout_s

    async def present(self, req: ApprovalRequest) -> CardReceipt:
        """Record the card and return the scripted receipt (never raises by contract)."""
        self.presented.append(req)
        self.presented_event.set()
        if self._present_raises:
            raise RuntimeError("card transport exploded")
        if not self._present_ok:
            return CardReceipt(ok=False, telegram_message_id=None, error_code=self._present_error)
        return CardReceipt(
            ok=True, telegram_message_id=5_000 + len(self.presented), error_code=None
        )

    async def wait(self, approval_id: str, deadline: float) -> Decision | None:
        """Block until :meth:`decide` is called, or return the scripted state."""
        self.wait_calls.append((approval_id, deadline))
        if not self._block:
            return self._decisions.get(approval_id)
        event = self._events.setdefault(approval_id, asyncio.Event())
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(event.wait(), self._block_timeout_s)
        return self._decisions.get(approval_id)

    async def cancel(self, record_id: str, reason: str) -> None:
        """Record the withdrawal request."""
        self.cancelled.append((record_id, reason))

    def decide(
        self,
        approval_id: str,
        state: ApprovalState = ApprovalState.approved,
        *,
        decided_by: int = OWNER_USER_ID,
        reason: str | None = None,
    ) -> None:
        """Resolve ``approval_id`` with one decision and wake every waiter."""
        self._decisions[approval_id] = Decision(
            state=state,
            decided_at=FAKE_NOW,
            decided_by=decided_by,
            reason=reason,
            delivery=DeliveryStatus.first,
        )
        self._events.setdefault(approval_id, asyncio.Event()).set()

    def last_approval_id(self) -> str:
        """Return the id of the most recent card. Failure modes: ``IndexError`` if none."""
        return self.presented[-1].approval_id


class FakeQuestionPort(QuestionPort):
    """Records question cards, blocks on a per-id event and resolves on demand."""

    def __init__(
        self,
        *,
        present_ok: bool = True,
        present_error: str | None = None,
        block: bool = True,
        block_timeout_s: float = 2.0,
    ) -> None:
        self.presented: list[QuestionRequest] = []
        self.wait_calls: list[tuple[str, float]] = []
        self.cancelled: list[tuple[str, str]] = []
        self._answers: dict[str, Answer] = {}
        self._events: dict[str, Any] = {}
        self._present_ok = present_ok
        self._present_error = present_error
        self._block = block
        self._block_timeout_s = block_timeout_s

    async def present(self, req: QuestionRequest) -> CardReceipt:
        """Record the card and return the scripted receipt."""
        self.presented.append(req)
        if not self._present_ok:
            return CardReceipt(ok=False, telegram_message_id=None, error_code=self._present_error)
        return CardReceipt(
            ok=True, telegram_message_id=9_000 + len(self.presented), error_code=None
        )

    async def wait(self, question_id: str, deadline: float) -> Answer | None:
        """Block until :meth:`answer` is called, or return the scripted state."""
        import asyncio

        self.wait_calls.append((question_id, deadline))
        if not self._block:
            return self._answers.get(question_id)
        event = self._events.setdefault(question_id, asyncio.Event())
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(event.wait(), self._block_timeout_s)
        return self._answers.get(question_id)

    async def cancel(self, record_id: str, reason: str) -> None:
        """Record the withdrawal request."""
        self.cancelled.append((record_id, reason))

    def answer(
        self,
        question_id: str,
        *,
        text: str = "",
        choice_index: int | None = None,
        choice_text: str | None = None,
    ) -> None:
        """Resolve ``question_id`` with one answer and wake every waiter."""
        import asyncio

        self._answers[question_id] = Answer(
            text=text,
            choice_index=choice_index,
            choice_text=choice_text,
            answered_at=FAKE_NOW,
            delivery=DeliveryStatus.first,
        )
        self._events.setdefault(question_id, asyncio.Event()).set()

    def last_question_id(self) -> str:
        """Return the id of the most recent card. Failure modes: ``IndexError``."""
        return self.presented[-1].question_id


class FakeArtifactPort(ArtifactEgressPort):
    """Records ``send_file`` calls and returns a scripted receipt."""

    def __init__(
        self,
        *,
        ok: bool = True,
        status: str = "delivered",
        error_code: str | None = None,
        size_bytes: int | None = 1_234,
        sha256: str | None = "a" * 64,
        kind: MediaKind = MediaKind.document,
        raises: bool = False,
    ) -> None:
        self.calls: list[tuple[str, int, str | None, float]] = []
        self._ok = ok
        self._status = status
        self._error_code = error_code
        self._size = size_bytes
        self._sha = sha256
        self._kind = kind
        self._raises = raises

    async def send(
        self, artifact_id: str, owner_chat_id: int, caption: str | None, deadline_s: float
    ) -> SendReceipt:
        """Record the send and return the scripted receipt."""
        self.calls.append((artifact_id, owner_chat_id, caption, deadline_s))
        if self._raises:
            raise RuntimeError("egress exploded")
        return SendReceipt(
            ok=self._ok,
            status=self._status,
            send_id="snd_00000000000000aa",
            telegram_message_id=7_000,
            error_code=self._error_code,
            retry_after_s=None,
            size_bytes=self._size,
            sha256=self._sha,
            kind=self._kind,
        )


class FakeStatusPort(StatusPort):
    """Returns a fixed snapshot, optionally raising to prove ``get_status`` degrades."""

    def __init__(self, *, raises: bool = False) -> None:
        self.calls = 0
        self._raises = raises

    def snapshot(self) -> GatewayStatus:
        """Return the fixed snapshot (or raise, when scripted)."""
        self.calls += 1
        if self._raises:
            raise RuntimeError("status unavailable")
        return status_snapshot()


def status_snapshot() -> GatewayStatus:
    """Build one complete :class:`GatewayStatus` for the fakes."""
    return GatewayStatus(
        gateway=GatewayStatusGateway(
            version="0.1.0a0",
            uptime_s=42,
            pending_approvals=1,
            pending_questions=0,
            sessions=3,
        ),
        telegram=GatewayStatusTelegram(reachable=True, last_ok_at=FAKE_NOW, outbox=2),
        studio=GatewayStatusStudio(
            reachable=True, model_loaded=True, load_in_flight=False, observed_at=FAKE_NOW
        ),
        updated_at=FAKE_NOW,
    )


def make_services(**overrides: Any) -> GatewayServices:
    """Build a :class:`GatewayServices` bundle from the fakes.

    Inputs: any field overrides (``notification``, ``approval``, ``question``,
    ``artifact``, ``status``, ``owner_chat_id``).
    Outputs: the bundle. Failure modes: none.
    """
    base: dict[str, Any] = {
        "owner_chat_id": OWNER_CHAT_ID,
        "notification": FakeNotificationPort(),
        "approval": FakeApprovalPort(),
        "question": FakeQuestionPort(),
        "artifact": FakeArtifactPort(),
        "status": FakeStatusPort(),
    }
    base.update(overrides)
    return GatewayServices(**base)


def make_runtime(
    *,
    settings: GatewaySettings | None = None,
    services: GatewayServices | None = None,
    clock: ManualClock | None = None,
    audit: Any = None,
    ids: SequenceIdGenerator | None = None,
) -> GatewayRuntime:
    """Build a :class:`GatewayRuntime` with deterministic clock and ids."""
    return GatewayRuntime(
        settings=settings if settings is not None else make_settings(),
        services=services if services is not None else make_services(),
        clock=clock if clock is not None else make_clock(),
        ids=ids if ids is not None else SequenceIdGenerator(),
        audit=audit,
    )


# --------------------------------------------------------------------------- #
# Audit and log capture
# --------------------------------------------------------------------------- #


class RecordingAudit:
    """An audit hook that keeps every ``(event, fields)`` pair in memory."""

    def __init__(self) -> None:
        self.events: list[tuple[str, Mapping[str, Any]]] = []

    def __call__(self, event: str, fields: Mapping[str, Any]) -> None:
        """Record one audit event."""
        self.events.append((event, dict(fields)))

    def names(self) -> list[str]:
        """Return the event names in order. Never raises."""
        return [name for name, _fields in self.events]

    def rows(self, name: str) -> list[Mapping[str, Any]]:
        """Return the field mappings of every event called ``name``."""
        return [fields for event, fields in self.events if event == name]


@contextlib.contextmanager
def captured_logs(level: int = 10, *, logger_prefix: str = "unsloth_remote") -> Iterator[list[str]]:
    """Capture what the gateway logs, as ``repr`` strings.

    Inputs: the minimum level and the logger-name prefix to keep. Records from the SDK,
    uvicorn or the test client are excluded: the assertion is about *our* log lines.
    Outputs: a context manager yielding the list that fills as records are emitted,
    including every field of each record (so a secret in a ``kwargs`` value is caught,
    not just in the message).
    """
    import logging

    records: list[str] = []

    class _Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.name.startswith(logger_prefix):
                records.append(repr(record.__dict__) + " " + record.getMessage())

    handler = _Handler()
    root = logging.getLogger()
    previous_level = root.level
    root.setLevel(level)
    for name in ("unsloth_remote", "unsloth_remote.mcp"):
        logging.getLogger(name).setLevel(level)
    root.addHandler(handler)
    try:
        yield records
    finally:
        root.removeHandler(handler)
        root.setLevel(previous_level)


# --------------------------------------------------------------------------- #
# ASGI harness
# --------------------------------------------------------------------------- #


def app_from_runtime(
    runtime: GatewayRuntime,
    *,
    settings: GatewaySettings | None = None,
    authority: GatewayTokenAuthority | None = None,
    port: int = 8790,
    readiness: Any = None,
    services: GatewayServices | None = None,
) -> GatewayApp:
    """Build a :class:`GatewayApp` without a socket.

    Inputs: the runtime plus optional settings/authority/port/readiness.
    Outputs: the ASGI application; the caller must enter :meth:`GatewayApp.lifespan`
    before using it, because the SDK session manager starts there.
    """
    resolved_settings = settings if settings is not None else runtime_settings(runtime)
    server = GatewayServer(
        settings=resolved_settings,
        services=services if services is not None else make_services(),
        runtime=runtime,
        # When no authority is supplied, let the server build it from
        # `gateway.token`: that is the path that also wires the audit hook, so the
        # "no secret in a log line" assertions cover real auth events.
        authority=authority,
        port=port,
        readiness=readiness,
        clock=runtime_clock(runtime),
    )
    return server.app


def runtime_settings(runtime: GatewayRuntime) -> GatewaySettings:
    """Return the settings a runtime was built with (via its state)."""
    return runtime.state.settings


def runtime_clock(runtime: GatewayRuntime) -> Any:
    """Return the clock a runtime was built with (via its state)."""
    return runtime.state.clock


def default_authority(settings: GatewaySettings) -> GatewayTokenAuthority:
    """Build an authority for ``settings.gateway.token`` with no audit hook."""
    token = settings.token
    assert token is not None
    return GatewayTokenAuthority(
        token.get_secret_value(), rotation_grace_s=settings.rotation_grace_s
    )


@asynccontextmanager
async def gateway_app(
    *,
    runtime: GatewayRuntime,
    settings: GatewaySettings | None = None,
    authority: GatewayTokenAuthority | None = None,
    port: int = 8790,
    readiness: Any = None,
    client: tuple[str, int] = ("127.0.0.1", 54_321),
    base_url: str = "http://127.0.0.1:8790",
    token: str | None = None,
) -> AsyncIterator[tuple[httpx2.AsyncClient, GatewayApp]]:
    """Yield an ``httpx2`` client bound to the gateway ASGI app, lifespan included.

    Inputs: the runtime, optional settings/authority/port/readiness, the simulated peer
    address and the base URL. A ``token`` adds the default ``Authorization`` header.
    Outputs: ``(client, app)``. Failure modes: none; the lifespan is always closed.
    """
    app = app_from_runtime(
        runtime,
        settings=settings,
        authority=authority,
        port=port,
        readiness=readiness,
    )
    headers = {"Authorization": f"Bearer {token}"} if token is not None else None
    transport = httpx2.ASGITransport(app=app, client=client)
    async with app.lifespan():
        async with httpx2.AsyncClient(
            transport=transport, base_url=base_url, headers=headers
        ) as http:
            yield http, app


def client_for(
    app: GatewayApp,
    *,
    client: tuple[str, int] = ("127.0.0.1", 54_321),
    base_url: str = "http://127.0.0.1:8790",
    token: str | None = None,
) -> httpx2.AsyncClient:
    """Build an ``httpx2`` client for ``app`` without entering the lifespan."""
    headers = {"Authorization": f"Bearer {token}"} if token is not None else None
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app, client=client),
        base_url=base_url,
        headers=headers,
    )


#: The credential shapes a tool result must never contain (§3.16, B-2).
LEAK_RE = re.compile(r"urg_[A-Za-z0-9_-]{20,}|sk-unsloth-|-----BEGIN ")
