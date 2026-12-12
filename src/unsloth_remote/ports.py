"""Cross-module protocols and carrier dataclasses (task P2-1c, ``docs/INTERFACES.md`` §4.2).

This file is the *contract* every module codes against: the five gateway port seams of
§3.18, the Studio, media, Telegram and core-service protocols of §4.2.4–§4.2.7, the
closed enums of §4.2.2 and every carrier dataclass of §4.2.3/§4.2.9. It contains **no
implementation, no I/O and no business logic**; the composition root injects concrete
adapters (``docs/INTERFACES.md`` §4.1.1).

Three rules are load-bearing and are enforced by tests:

1. **No package imports (Q-4.1).** This module imports the standard library only, so
   it is the second of the two files that every module may import without creating a
   cycle. That is also why :class:`Event` — the bus envelope — is declared here: the
   alternative was a package import from ``events/types.py``, which Q-4.1 forbids.
   ``events/types.py`` owns the frozen *payload* dataclasses (P2-3).
2. **Names are frozen.** Port names and method names are FROZEN-2.0 (§4.2.3 discharges
   the historical DRAFT marker in §3.18); carrier field names are the field lists of
   §4.2.3/§4.2.9, in the documented order. Nothing here may be renamed without a change
   note (§6) and orchestrator approval.
3. **Carriers carry primitives only.** ``str``/``int``/``bool``/``float``/``datetime``/
   ``enum``/tuples and other carriers — no ``Path``, no open handle, no ORM row, no raw
   body. Two deliberate exceptions exist and both are documented in §4.2.3: the
   sanitised ``text`` of :class:`NotifyRequest` (plus the ``send_file`` caption, which
   travels as a plain argument) and :class:`MediaIngestRequest`'s download stream.
   :class:`MessageRecord.content` is the archived-transcript exception of Q-4.7.

Port failure semantics (§4.2.8), restated because every implementation must honour it:

* a delivery failure is ``ok=False`` + ``error_code`` — a port does **not** raise;
* every ``await`` propagates :class:`asyncio.CancelledError`;
* deadlines are monotonic (``Clock.monotonic``), never wall clock;
* a port never calls back into the gateway; the only inbound direction is the
  Telegram callback path.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import BinaryIO, Protocol, TypeAlias

__all__ = [
    "Answer",
    "ApprovalPort",
    "ApprovalRequest",
    "ApprovalState",
    "ArtifactEgressPort",
    "ArtifactState",
    "AuditHealth",
    "AuditRecord",
    "AuditSink",
    "CardReceipt",
    "CatalogSnapshot",
    "ChatChunk",
    "ChatMessage",
    "ChatRequest",
    "ChatResult",
    "CleanupReport",
    "Clock",
    "Decision",
    "DeliveryStatus",
    "EgressHandle",
    "Event",
    "EventBus",
    "EventHandler",
    "GatewayStatus",
    "GatewayStatusGateway",
    "GatewayStatusStudio",
    "GatewayStatusTelegram",
    "IdGenerator",
    "IdKind",
    "InlineKeyboard",
    "LoadedModel",
    "MediaIngestRequest",
    "MediaKind",
    "MediaRecord",
    "MediaStore",
    "MessageRecord",
    "NotificationPort",
    "NotifyLevel",
    "NotifyReceipt",
    "NotifyRequest",
    "Origin",
    "Outcome",
    "Persona",
    "PersonaRegistry",
    "QuestionPort",
    "QuestionRequest",
    "QuestionState",
    "ResolutionLatch",
    "RiskLevel",
    "SendReceipt",
    "SessionKey",
    "SessionRecord",
    "SessionStore",
    "StatusPort",
    "StudioCatalog",
    "StudioChatClient",
    "StudioHealth",
    "StudioSnapshot",
    "Subscription",
    "TelegramFileUploader",
    "TelegramHealth",
    "TelegramSender",
    "TokenUsage",
    "UploadReceipt",
]


# --------------------------------------------------------------------------- #
# §4.2.2 — closed value types
# --------------------------------------------------------------------------- #


class NotifyLevel(StrEnum):
    """Severity of a ``notify_user`` message (§3.7.1). Closed: unknown is a schema error."""

    info = "info"
    progress = "progress"
    warning = "warning"
    error = "error"


class RiskLevel(StrEnum):
    """Agent-declared risk of an approval (§3.7.2).

    It is a *label*: the owner sees "agent-declared" next to it and the gateway never
    derives authority from it (§3.6.3). Closed.
    """

    low = "low"
    medium = "medium"
    high = "high"


class ApprovalState(StrEnum):
    """Approval lifecycle state (§3.9). Closed; there is no transition back to pending."""

    pending = "pending"
    approved = "approved"
    denied = "denied"
    expired = "expired"
    closed = "closed"


class QuestionState(StrEnum):
    """Question lifecycle state (§3.10). Closed."""

    pending = "pending"
    answered = "answered"
    expired = "expired"
    closed = "closed"


class DeliveryStatus(StrEnum):
    """Whether a report to the owner is the first delivery or a repeat (§3.9 step 6)."""

    first = "first"
    repeat = "repeat"


class ArtifactState(StrEnum):
    """Media artifact state (§4.2.5). Closed; a quarantined artifact is never sent."""

    ingesting = "ingesting"
    ready = "ready"
    quarantined = "quarantined"
    deleted = "deleted"


class MediaKind(StrEnum):
    """Detected media family. Detection decides, never the declared metadata (MC-02)."""

    image = "image"
    document = "document"
    audio = "audio"
    video = "video"
    other = "other"


class Outcome(StrEnum):
    """Audit outcome (§4.6.2 ``audit_logs.outcome``). Closed: ``ok|rejected|failed|dropped``."""

    ok = "ok"
    rejected = "rejected"
    failed = "failed"
    dropped = "dropped"


class IdKind(StrEnum):
    """Every kind of identifier an :class:`IdGenerator` may mint (§4.8.2).

    Members are frozen. The *value* is the lower-case snake-case token the kind is
    stored/serialised as; the id format per kind (prefix plus entropy) is fixed by
    §4.8.2 and implemented once in ``monitoring/clock.py`` (Q-4.5). Migration versions
    are zero-padded integers and are **not** minted through this generator.
    """

    TOKEN = "token"
    APPROVAL = "approval"
    QUESTION = "question"
    NOTIFICATION = "notification"
    SEND = "send"
    ARTIFACT = "artifact"
    MCP_SESSION = "mcp_session"
    CORRELATION = "correlation"
    EVENT = "event"
    AUDIT = "audit"
    SESSION = "session"
    MESSAGE = "message"
    PERSONA = "persona"


@dataclass(frozen=True, slots=True)
class Origin:
    """Who triggered this work. Never identity, never authorisation (§3.12).

    Attributes:
        module: the emitting module — ``"mcp"``, ``"telegram"``, ``"media"``, ``"main"``.
        corr_id: ``corr_`` + 16 hex (§4.4.3); propagated to logs, audit and events.
        received_at: UTC ``datetime`` with ``tzinfo=timezone.utc``.
        mcp_session_id: audit correlation only (``urms_`` + 32 hex); it is *not* an
            authorisation token and an unknown session never fails a request (H-2).
        token_id: ``tok_`` + 12 hex, MCP calls only — the token **id**, never the token.
        task_id: display/dedupe hint only, as supplied by the model.
        chat_id: the Telegram chat that triggered the work, when there was one.
        update_id: the Telegram update id, used for dedupe.

    Failure modes: none; the type is frozen and performs no I/O.
    """

    module: str
    corr_id: str
    received_at: datetime
    mcp_session_id: str | None = None
    token_id: str | None = None
    task_id: str | None = None
    chat_id: int | None = None
    update_id: int | None = None


@dataclass(frozen=True, slots=True)
class Event:
    """The bus envelope every event shares (§4.3.1).

    It lives here because :class:`EventBus` is a cross-module port and this file may
    not import the package (Q-4.1); the frozen *payloads* are dataclasses in
    ``events/types.py`` (§4.3.1) and carry ids, digests, counts and enums only — never
    a message body, card text, answer text, token, chat id in a model-facing field or
    file bytes.

    Attributes:
        event_id: ``evt_`` + 16 hex (§4.8.2).
        name: ``namespace.entity.action``, ASCII, ``^[a-z][a-z0-9_]*$`` per segment.
        occurred_at: UTC ``datetime``.
        seq: per-process monotonic tie-breaker for equal timestamps.
        corr_id: ``corr_`` + 16 hex, taken from the triggering :class:`Origin`.
        causation_id: the event or request that caused this one, or ``None``.
        origin_module: the publishing module.
        payload: one frozen payload dataclass from ``events/types.py``.
        schema_version: payload schema version, starts at ``1``.

    Failure modes: none.
    """

    event_id: str
    name: str
    occurred_at: datetime
    seq: int
    corr_id: str
    causation_id: str | None
    origin_module: str
    payload: object
    schema_version: int = 1


# --------------------------------------------------------------------------- #
# §4.2.3 — gateway carriers (§3.18 shapes; carrier fields fixed here)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class NotifyRequest:
    """One sanitised notification for the owner (§3.7.1).

    ``text`` is the single deliberate message-text exception of §4.2.3: already
    sanitised, sentinel-neutralised and secret-scanned by the gateway, rendered by the
    notifier without adding markup, and never written to SQLite, the audit, the event
    bus or a log line (Q-4.6/Q-4.7). It is named ``text`` so a reviewer can grep for it.

    ``level``, ``task_id`` and ``dedupe_key`` are optional in the §3.7.1 schema, so
    ``task_id``/``dedupe_key`` are ``None`` when the model omitted them (``None`` means
    "no dedupe key": the call always sends, which is the caller's choice, §3.7.1).
    """

    notification_id: str
    owner_chat_id: int
    level: NotifyLevel
    task_id: str | None
    text: str
    dedupe_key: str | None
    origin: Origin


@dataclass(frozen=True, slots=True)
class NotifyReceipt:
    """Outcome of :meth:`NotificationPort.submit`. ``ok=False`` + ``error_code`` on failure.

    ``status`` is ``delivered`` (Telegram accepted it within 2 s) or ``queued`` (accepted
    into the process-local outbox, bounded at 120 s) per §3.7.1.
    """

    ok: bool
    notification_id: str
    status: str
    telegram_message_id: int | None
    error_code: str | None
    retry_after_s: int | None


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """One already-rendered approval card (§3.7.2, §3.6.3).

    ``card_text`` is rendered, measured and secret-scanned by the gateway, and
    ``present`` must transmit it byte-for-byte: display equals the fingerprint or the
    binding invariant (TM-76) is unverifiable. ``card_sha256`` is the digest of exactly
    that text and is the only form the card is persisted in (§3.6.3(6)).
    """

    approval_id: str
    owner_chat_id: int
    card_text: str
    card_sha256: str
    action_fingerprint: str
    risk: RiskLevel
    expires_at: datetime
    origin: Origin


@dataclass(frozen=True, slots=True)
class QuestionRequest:
    """One already-rendered free-text/choice question card (§3.7.4)."""

    question_id: str
    owner_chat_id: int
    card_text: str
    card_sha256: str
    option_count: int
    expires_at: datetime
    origin: Origin


@dataclass(frozen=True, slots=True)
class CardReceipt:
    """Result of ``present``. ``ok=False`` makes the gateway close the record (fail closed)."""

    ok: bool
    telegram_message_id: int | None
    error_code: str | None


@dataclass(frozen=True, slots=True)
class Decision:
    """The owner's decision on one approval (§3.9).

    ``state`` is ``approved``, ``denied`` or ``expired`` — never ``pending``. A decided
    record is single-use and binds to ``action_fingerprint``; nothing here is a grant
    for different text.
    """

    state: ApprovalState
    decided_at: datetime
    decided_by: int
    reason: str | None
    delivery: DeliveryStatus


@dataclass(frozen=True, slots=True)
class Answer:
    """The owner's answer to one question (§3.10): free text, a choice, or both."""

    text: str
    choice_index: int | None
    choice_text: str | None
    answered_at: datetime
    delivery: DeliveryStatus


@dataclass(frozen=True, slots=True)
class SendReceipt:
    """Outcome of :meth:`ArtifactEgressPort.send` (§3.7.5).

    ``status`` is ``delivered`` or ``queued`` (§3.7.5). The metadata fields are filled
    when the artifact was resolved; on a failure before resolution they are ``None`` and
    ``error_code`` carries the §3.14.2 code.
    """

    ok: bool
    status: str
    send_id: str
    telegram_message_id: int | None
    error_code: str | None
    retry_after_s: int | None
    size_bytes: int | None
    sha256: str | None
    kind: MediaKind | None


@dataclass(frozen=True, slots=True)
class GatewayStatusGateway:
    """The ``gateway`` block of :class:`GatewayStatus` (§3.7.6)."""

    version: str
    uptime_s: int
    pending_approvals: int
    pending_questions: int
    sessions: int


@dataclass(frozen=True, slots=True)
class GatewayStatusTelegram:
    """The ``telegram`` block of :class:`GatewayStatus` (§3.7.6). ``outbox`` is a depth."""

    reachable: bool
    last_ok_at: datetime | None
    outbox: int


@dataclass(frozen=True, slots=True)
class GatewayStatusStudio:
    """The ``studio`` block of :class:`GatewayStatus`; cached, never probed in the call."""

    reachable: bool | None
    model_loaded: bool | None
    load_in_flight: bool | None
    observed_at: datetime | None


@dataclass(frozen=True, slots=True)
class GatewayStatus:
    """Read-only status snapshot returned by :class:`StatusPort` (§3.7.6).

    It reports pending **counts** only — never a decision and never a decided record —
    so ``get_status`` cannot become the side channel that defeats the one-window rule
    (H-1). It carries no token id and no chat id.
    """

    gateway: GatewayStatusGateway
    telegram: GatewayStatusTelegram
    studio: GatewayStatusStudio
    updated_at: datetime


# --------------------------------------------------------------------------- #
# §4.2.4 — Studio carriers
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Token counts from a Studio ``usage`` object (E11 non-streaming, E14 streaming)."""

    prompt: int
    completion: int
    total: int


@dataclass(frozen=True, slots=True)
class LoadedModel:
    """One row of the ``/v1/models`` + ``/api/inference/loaded-models`` join (STUDIO_API §5).

    ``loaded`` is the only field the launcher owns; the capability flags are ``None``
    when Studio did not report them, never a guessed ``False``.
    """

    model_id: str
    loaded: bool
    context_length: int | None
    supports_tools: bool | None
    is_vision: bool | None


@dataclass(frozen=True, slots=True)
class StudioSnapshot:
    """Cached Studio health view (§4.2.4). Never raises; ``data: []`` means no model loaded.

    ``degraded_reason`` is a short code, never an upstream body or a stack trace.
    """

    reachable: bool
    auth_ok: bool
    model_loaded: bool
    load_in_flight: bool
    active_model: str | None
    loaded_models: tuple[LoadedModel, ...]
    context_length: int | None
    supports_tools: bool | None
    is_vision: bool | None
    studio_version: str | None
    unsloth_version: str | None
    load_progress_fraction: float | None
    observed_at: datetime | None
    degraded_reason: str | None


@dataclass(frozen=True, slots=True)
class CatalogSnapshot:
    """Last good model catalog (§4.2.4). Refreshed in the background only; may be stale."""

    model_ids: tuple[str, ...]
    models: tuple[LoadedModel, ...]
    stale: bool
    reason: str | None
    observed_at: datetime | None


@dataclass(frozen=True, slots=True)
class ChatMessage:
    """One chat message sent to Studio.

    ``role`` is ``system``, ``user``, ``assistant`` or ``tool``. ``image_base64`` stays
    **UNVERIFIED** (STUDIO_API §8, A-3/P5-4) and is never sent by default; a caller that
    sets it is opting into an unverified path.
    """

    role: str
    content: str
    artifact_ids: tuple[str, ...] = ()
    image_base64: str | None = None


@dataclass(frozen=True, slots=True)
class ChatRequest:
    """One OpenAI-compatible chat request (§4.2.4, STUDIO_API §4.1).

    ``model_id`` is informational: the resident model answers (E10, Q-4.10).
    ``mcp_enabled`` is frozen ``False`` for the phone-chat path (Q-4.8): that path is
    transport, not a tool loop. ``permission_mode`` must never be ``"full"`` (SR-39).
    """

    messages: tuple[ChatMessage, ...]
    model_id: str
    thread_id: str | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    top_p: float | None = None
    stop: tuple[str, ...] = ()
    stream: bool = False
    include_usage: bool = False
    mcp_enabled: bool = False
    permission_mode: str | None = None


@dataclass(frozen=True, slots=True)
class ChatResult:
    """One non-streaming completion (E11). ``monitor_id`` is ``x-unsloth-monitor-id``."""

    content: str
    finish_reason: str | None
    usage: TokenUsage | None
    model_id: str
    monitor_id: str | None
    created_id: str | None


@dataclass(frozen=True, slots=True)
class ChatChunk:
    """One streamed delta (E13/E14). ``usage`` appears only with ``include_usage``."""

    delta_text: str
    finish_reason: str | None
    usage: TokenUsage | None
    monitor_id: str | None


# --------------------------------------------------------------------------- #
# §4.2.5 — media carriers
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class MediaRecord:
    """Stored artifact metadata (§4.2.5). ``display_name`` is metadata, never a path.

    ``artifact_id`` carries at least 128 bits of CSPRNG entropy (``art_`` + >= 22
    base64url chars, M-3). ``declared_mime`` is untrusted input and is recorded only so
    a reviewer can see what detection overrode.
    """

    artifact_id: str
    sha256: str
    size_bytes: int
    detected_mime: str
    declared_mime: str | None
    kind: MediaKind
    state: ArtifactState
    display_name: str | None
    created_at: datetime
    expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class MediaIngestRequest:
    """One inbound Telegram file (§4.2.9).

    ``stream`` is a Telegram download stream, never a path and never an open file this
    process picked. Every ``declared_*`` field is untrusted metadata (MC-02): detection
    decides the type, size and kind.
    """

    owner_chat_id: int
    declared_name: str | None
    declared_mime: str | None
    declared_size_bytes: int | None
    source_update_id: int | None
    stream: object
    origin: Origin


@dataclass(frozen=True, slots=True)
class CleanupReport:
    """Result of one media sweep (§4.2.9). ``skipped_referenced`` counts pending sends."""

    deleted: int
    freed_bytes: int
    skipped_referenced: int
    failures: int


@dataclass(frozen=True, slots=True)
class UploadReceipt:
    """Result of :meth:`TelegramFileUploader.upload`. Never raised for a delivery failure."""

    ok: bool
    telegram_message_id: int | None
    error_code: str | None
    retry_after_s: int | None


# --------------------------------------------------------------------------- #
# §4.2.6 — Telegram carriers
# --------------------------------------------------------------------------- #

#: Rows of ``(button_text, callback_data)``. ``callback_data`` is
#: ``<kind>:<id>:<decision>`` with ``^apr_[0-9a-f]{16}$`` / ``^qst_[0-9a-f]{16}$`` (SR-11).
InlineKeyboard: TypeAlias = tuple[tuple[tuple[str, str], ...], ...]


@dataclass(frozen=True, slots=True)
class TelegramHealth:
    """Telegram transport health (§4.2.9). ``outbox`` is a process-local queue depth."""

    reachable: bool
    last_ok_at: datetime | None
    outbox: int
    poller: str


# --------------------------------------------------------------------------- #
# §4.2.7 / §4.2.9 — core-service carriers
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Subscription:
    """One event-bus subscription (§4.3.2, §4.2.9).

    ``names`` is the closed set of event names it receives; ``dropped`` and ``errors``
    are counter reads taken from the bus (a drop is never a raise, §4.3.3).

    The concrete subscription is created by ``events.events`` (P2-3), which subclasses
    this frozen carrier to override :meth:`close`; the base method exists so the
    contract is complete and a missing implementation fails loudly instead of silently
    leaking a queue.
    """

    names: tuple[str, ...]
    dropped: int
    errors: int

    def close(self) -> None:
        """Detach the subscription.

        Inputs: none. Outputs: ``None``. Failure modes: raises
        :class:`NotImplementedError` here because only the events implementation can
        detach a queue; that implementation overrides this method and never raises.
        """
        raise NotImplementedError(
            "Subscription.close is implemented by events.events (P2-3); "
            "ports.py declares the contract only"
        )


@dataclass(frozen=True, slots=True)
class AuditRecord:
    """One tier-1 audit row (§4.8.4, §4.6.2 ``audit_logs``).

    There is no body field and no value field: ``args_digest`` is the sha256 of the
    canonical arguments, ``decided_by`` is the owner's Telegram user id (mandatory on a
    decision, M-9), and ``token_id`` is the id, never the token.
    """

    audit_id: str
    ts_ms: int
    event: str
    severity: str
    origin_module: str
    corr_id: str | None
    tool: str | None
    token_id: str | None
    mcp_session_id: str | None
    task_id: str | None
    approval_id: str | None
    question_id: str | None
    notification_id: str | None
    artifact_id: str | None
    send_id: str | None
    decision: str | None
    decided_by: int | None
    outcome: Outcome
    error_code: str | None
    latency_ms: int | None
    args_digest: str | None
    sha256: str | None
    size_bytes: int | None
    schema_version: int


@dataclass(frozen=True, slots=True)
class AuditHealth:
    """Audit sink health (§4.2.9). A tier-2 export failure degrades, it never raises (Q-4.4)."""

    rows_written: int
    export_backlog: int
    last_rotation_at: datetime | None
    degraded: bool
    reason_code: str | None


@dataclass(frozen=True, slots=True)
class SessionKey:
    """Unique session identity (§4.6.2 ``ux_sessions_key``): chat, topic and persona."""

    chat_id: int
    thread_id: int
    persona_slug: str


@dataclass(frozen=True, slots=True)
class SessionRecord:
    """One row of the ``sessions`` table (§4.6.2), mirrored for transport code.

    ``thread_id`` 0 means "no topic"; ``state`` is ``active`` or ``archived``.
    """

    session_id: str
    chat_id: int
    thread_id: int
    persona_id: str | None
    studio_thread_id: str | None
    state: str
    message_count: int
    created_at: datetime
    last_used_at: datetime


@dataclass(frozen=True, slots=True)
class MessageRecord:
    """One row of the ``messages`` table (§4.6.2).

    ``content`` is the Q-4.7 exception: the chat body is allowed here and nowhere else
    (never in the audit, an event payload, or a log line above DEBUG-with-bodies).
    """

    message_id: str
    session_id: str
    role: str
    content: str
    content_chars: int
    artifact_ids: tuple[str, ...]
    model_id: str | None
    studio_monitor_id: str | None
    tokens_in: int | None
    tokens_out: int | None
    telegram_message_id: int | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class Persona:
    """A persona: a system prompt plus sampling parameters (Q-4.10).

    ``model_id`` is advisory display only — a persona never pins or loads a Studio
    model, and nothing branches on this field.
    """

    persona_id: str
    slug: str
    display_name: str
    system_prompt: str
    temperature: float | None
    top_p: float | None
    max_tokens: int | None
    model_id: str | None
    enabled: bool
    is_default: bool


# --------------------------------------------------------------------------- #
# §4.2.9 — callable signature types
# --------------------------------------------------------------------------- #


class EventHandler(Protocol):
    """Handler signature for :meth:`EventBus.subscribe` (§4.2.9).

    Inputs: one :class:`Event`. Outputs: an awaitable that completes when the handler
    is done with the event. Failure modes: a handler that raises is caught and counted
    by the bus (``events_handler_errors_total``); it never stops the subscription and
    never reaches the publisher (§4.3.3).
    """

    def __call__(self, event: Event) -> Awaitable[None]: ...


# --------------------------------------------------------------------------- #
# §3.18 / §4.2.3 — the five gateway ports (the only path to a human)
# --------------------------------------------------------------------------- #


class NotificationPort(Protocol):
    """``notify_user`` transport seam (§3.18). Implemented by ``telegram/notifier.py``."""

    async def submit(self, req: NotifyRequest, deadline_s: float) -> NotifyReceipt:
        """Deliver one sanitised notification.

        Inputs: ``req`` — already sanitised, secret-scanned text plus ids; ``deadline_s``
        — a monotonic budget for this call.
        Outputs: a :class:`NotifyReceipt`; ``status`` is ``delivered`` or ``queued`` and
        a repeated ``dedupe_key`` returns the first receipt.
        Failure modes: **never raises for a delivery failure** — it returns
        ``ok=False`` + ``error_code`` (§3.6.1 rule 2, §4.2.8). Propagates
        :class:`asyncio.CancelledError`. It must not add markup and must not send a body
        to storage or a log line.
        """
        ...


class ApprovalPort(Protocol):
    """Approval transport seam (§3.18, §4.2.3). ``present``/``cancel``: ``telegram/cards.py``."""

    async def present(self, req: ApprovalRequest) -> CardReceipt:
        """Send the approval card and its inline keyboard.

        Inputs: ``req`` — the rendered card, its digest, the fingerprint and the origin.
        Outputs: a :class:`CardReceipt`; ``ok=False`` makes the gateway close the record
        (fail closed).
        Failure modes: never raises for a delivery failure. ``present`` must transmit
        ``req.card_text`` **byte-for-byte** (no re-format, truncation or localisation) or
        display no longer equals the fingerprint (§3.6.3, TM-76). Presenting an
        already-presented record must not send a second card (§3.15).
        """
        ...

    async def wait(self, approval_id: str, deadline: float) -> Decision | None:
        """Await the owner's decision for one approval.

        Inputs: ``approval_id`` (``apr_`` + 16 hex) and a **monotonic** deadline.
        Outputs: the :class:`Decision`, or ``None`` when the deadline was reached while
        the record is still pending — ``None`` is never an error.
        Failure modes: never raises for "not decided yet"; propagates
        :class:`asyncio.CancelledError`, and a cancelled wait leaves the record
        ``pending`` (§3.11 ``aborted``). A decision made before the wait started is
        still returned (storage-first, §4.2.3).
        """
        ...

    async def cancel(self, record_id: str, reason: str) -> None:
        """Best-effort withdrawal of a card, used by emergency revocation (H-3).

        Inputs: the record id and a short reason code.
        Outputs: ``None``.
        Failure modes: **never raises** — a failed edit is audited while the record has
        already expired (§3.4.3, §4.2.8).
        """
        ...


class QuestionPort(Protocol):
    """Question transport seam (§3.18). Implemented by ``telegram/cards.py``."""

    async def present(self, req: QuestionRequest) -> CardReceipt:
        """Send the question card and any option buttons.

        Inputs: ``req`` — the rendered card, its digest and the option count.
        Outputs: a :class:`CardReceipt`; ``ok=False`` closes the record (fail closed).
        Failure modes: never raises for a delivery failure; transmits ``card_text``
        verbatim and never presents the same record twice.
        """
        ...

    async def wait(self, question_id: str, deadline: float) -> Answer | None:
        """Await the owner's answer for one question.

        Inputs: ``question_id`` (``qst_`` + 16 hex) and a **monotonic** deadline.
        Outputs: the :class:`Answer`, or ``None`` when the deadline was reached while
        still pending.
        Failure modes: never raises for "not answered yet"; propagates
        :class:`asyncio.CancelledError` and leaves the record ``pending``.
        """
        ...

    async def cancel(self, record_id: str, reason: str) -> None:
        """Best-effort withdrawal of a question card.

        Inputs: record id and reason code. Outputs: ``None``.
        Failure modes: never raises; a failed edit is audited.
        """
        ...


class ArtifactEgressPort(Protocol):
    """``send_file`` transport seam (§3.18, §4.2.5). Implemented by ``media/egress.py``."""

    async def send(
        self, artifact_id: str, owner_chat_id: int, caption: str | None, deadline_s: float
    ) -> SendReceipt:
        """Verify and upload one stored artifact to the owner.

        Inputs: an ``artifact_id`` (never a path, glob, URL or Studio gallery id), the
        owner chat, an optional already-sanitised caption and a monotonic budget.
        Outputs: a :class:`SendReceipt`; ``ok=False`` + ``error_code`` on failure.
        Failure modes: never raises for a delivery failure. Resolution happens **only**
        through the media store's owner-scoped lookup, one descriptor start to finish
        (re-hash on the same handle, M-3/TM-88); a schema failure on the id triggers
        **zero** filesystem access; a checksum mismatch sends nothing. A repeated
        ``(artifact_id, owner_chat)`` inside its window returns the first ``send_id`` and
        uploads nothing (§3.7.5).
        """
        ...


class StatusPort(Protocol):
    """``get_status`` seam (§3.18). Implemented by ``mcp/status.py`` from cached snapshots."""

    def snapshot(self) -> GatewayStatus:
        """Return the cached status snapshot.

        Inputs: none. Outputs: a :class:`GatewayStatus`; never performs I/O and never
        probes Studio synchronously inside a tool call (§3.7.6).
        Failure modes: never raises, even when Telegram or Studio is down — it reports
        ``False``/``None`` instead.
        """
        ...


# --------------------------------------------------------------------------- #
# §4.2.4 — Studio ports
# --------------------------------------------------------------------------- #


class StudioHealth(Protocol):
    """Cached Studio health + on-demand probe (§4.2.4). Implemented by ``studio/health.py``."""

    def snapshot(self) -> StudioSnapshot:
        """Return the cached view without I/O.

        Inputs: none. Outputs: the last :class:`StudioSnapshot`, at most
        ``monitoring.health_ttl_s`` stale.
        Failure modes: never raises.
        """
        ...

    async def probe(self, *, force: bool = False) -> StudioSnapshot:
        """Probe Studio over REST and refresh the cache.

        Inputs: ``force`` — bypass the TTL and probe now.
        Outputs: a :class:`StudioSnapshot` with reachability, auth state, the loaded
        model and its capabilities, versions, load progress and observation time
        (sources: ``GET /api/health``, ``GET /api/inference/loaded-models``,
        ``GET /v1/status``, 2 s each — STUDIO_API §5.4).
        Failure modes: never raises; unreachable/timeout yields ``reachable=False`` with
        ``degraded_reason`` set, and an empty model list yields ``model_loaded=False`` (a
        normal state, not an error).
        """
        ...


class StudioChatClient(Protocol):
    """OpenAI-compatible chat transport (§4.2.4). Never callable from ``mcp`` (§1.1)."""

    async def complete(self, req: ChatRequest, *, origin: Origin) -> ChatResult:
        """Send one non-streaming completion.

        Inputs: ``req`` and the triggering :class:`Origin`.
        Outputs: a :class:`ChatResult` carrying content, finish reason, usage and the
        ``x-unsloth-monitor-id``.
        Failure modes: raises the §4.4 taxonomy only — ``401`` →
        :class:`unsloth_remote.errors.UnslothRemoteError` ``studio_auth_rejected``,
        ``404`` → ``studio_route_missing``/``studio_no_model``, ``400``/``422`` →
        ``studio_validation`` (our bug, never retried), ``409``/``429``/``503`` →
        ``studio_conflict``/``studio_busy`` (retryable, honour ``Retry-After``), a
        slow first token → ``studio_timeout``. Propagates
        :class:`asyncio.CancelledError`.
        """
        ...

    def stream(self, req: ChatRequest, *, origin: Origin) -> AsyncIterator[ChatChunk]:
        """Stream one completion as deltas.

        Inputs: ``req`` (``stream=True``) and the triggering :class:`Origin`.
        Outputs: an async iterator of :class:`ChatChunk`.
        Failure modes: a mid-stream failure raises ``studio_stream_error`` — terminal
        for that turn and never auto-retried; cancellation must **close the
        connection** and must not call ``/api/inference/cancel`` (unverified, E15).
        """
        ...

    async def cancel(self, thread_id: str) -> None:
        """Stop work associated with a chat thread, if Studio supports it.

        Inputs: ``thread_id``. Outputs: ``None``.
        Failure modes: never raises for "nothing to cancel"; propagates
        :class:`asyncio.CancelledError`.
        """
        ...

    async def loaded_models(self) -> tuple[LoadedModel, ...]:
        """Return the models Studio currently reports as loaded.

        Inputs: none. Outputs: a tuple of :class:`LoadedModel` (empty when nothing is
        loaded).
        Failure modes: raises the Studio taxonomy (``studio_unavailable`` when Studio
        cannot be reached); it never returns ``None`` to mean an error.
        """
        ...


class StudioCatalog(Protocol):
    """Model catalog cache (§4.2.4). Background refresher only — never a request path."""

    def snapshot(self) -> CatalogSnapshot:
        """Return the last good catalog without I/O.

        Inputs: none. Outputs: a :class:`CatalogSnapshot` that may be stale.
        Failure modes: never raises.
        """
        ...

    async def refresh(self, *, force: bool = False) -> CatalogSnapshot:
        """Refresh the catalog from ``GET /v1/models`` (join ``/api/models/local``).

        Inputs: ``force`` — refresh even if the interval has not elapsed.
        Outputs: the :class:`CatalogSnapshot` in force after the attempt.
        Failure modes: never raises to a request path; on failure it keeps the previous
        snapshot and sets ``stale=True`` with ``reason`` (cold scans were observed at
        7 s and 156 s, hence ``studio.catalog_read_timeout_s``).
        """
        ...


# --------------------------------------------------------------------------- #
# §4.2.5 — media ports
# --------------------------------------------------------------------------- #


class EgressHandle(Protocol):
    """A validated, single-descriptor handle for one artifact (§4.2.5, §4.2.9).

    It exposes **no** ``path`` attribute, so no caller can turn an artifact into a
    filesystem path (TM-88). It is produced by :meth:`MediaStore.open_for_egress`, used
    as a context manager, and its ``stream``/``fileno`` are the one descriptor that is
    verified and uploaded (M-3).
    """

    artifact_id: str
    size_bytes: int
    sha256: str
    filename: str
    detected_mime: str
    stream: BinaryIO

    def fileno(self) -> int:
        """Return the underlying file descriptor.

        Inputs: none. Outputs: the descriptor number. Failure modes: raises
        :class:`OSError` if the handle was already closed — a programming error.
        """
        ...

    def __enter__(self) -> EgressHandle:
        """Enter the context and return this handle. Never raises for a normal open."""
        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        """Close the descriptor. Never raises; a close failure is audited."""
        ...


class MediaStore(Protocol):
    """Artifact store seam (§4.2.5). Implemented by ``media/store.py``."""

    async def ingest(self, req: MediaIngestRequest, *, origin: Origin) -> MediaRecord:
        """Store one inbound file.

        Inputs: ``req`` (download stream plus untrusted declared metadata) and the
        triggering :class:`Origin`.
        Outputs: the stored :class:`MediaRecord` with ``state=ready`` and its digest.
        Failure modes: raises ``media_too_large``, ``media_type_rejected``,
        ``media_quarantined``, ``media_quota_exceeded`` or ``media_disk_full`` — each
        terminal for that upload and each audited once. Streams to a private temp file
        with a hard cap, hashes it, types it by magic bytes, then atomic-writes and
        inserts metadata.
        """
        ...

    async def get(self, artifact_id: str, owner_chat_id: int) -> MediaRecord | None:
        """Look up an artifact for one owner.

        Inputs: ``artifact_id`` and the owner chat.
        Outputs: the :class:`MediaRecord`, or ``None`` for an unknown **or foreign** id —
        the two cases are deliberately indistinguishable.
        Failure modes: never raises for a missing/foreign id.
        """
        ...

    def open_for_egress(self, artifact_id: str, owner_chat_id: int) -> EgressHandle:
        """Open the artifact for upload after verifying it.

        Inputs: an id and the owner chat.
        Outputs: an :class:`EgressHandle` (context manager) carrying identity
        (``st_dev``/``st_ino``, no symlink/reparse point), size and a re-hashed digest.
        Failure modes: raises before opening anything when the id fails the §3.6.2
        regex (M-3, TM-56), then ``artifact_missing``/``artifact_not_ready``/
        ``artifact_checksum_mismatch`` per §4.4.2.
        """
        ...

    async def quarantine(self, artifact_id: str, reason: str) -> None:
        """Mark an artifact unusable and keep it out of every egress path.

        Inputs: the id and a short reason code (never a body). Outputs: ``None``.
        Failure modes: raises ``artifact_missing`` for an unknown id; never deletes bytes
        synchronously.
        """
        ...

    async def sweep(self, now: datetime) -> CleanupReport:
        """Apply TTL and quota eviction.

        Inputs: the current UTC time. Outputs: a :class:`CleanupReport`.
        Failure modes: never raises for an individual file (counted in ``failures``);
        never evicts an artifact referenced by a pending ``send_file`` (MC-11).
        """
        ...


class TelegramFileUploader(Protocol):
    """The only code that touches the Bot API for files (§4.2.5, Q-4.3)."""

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
        """Upload an already-verified descriptor.

        Inputs: the target chat, an :class:`EgressHandle` (never a path), an optional
        sanitised caption, the generated filename, the detected MIME and a monotonic
        budget.
        Outputs: an :class:`UploadReceipt`; ``ok=False`` + ``error_code`` on failure.
        Failure modes: never raises for a delivery failure — ``telegram_rejected``
        (terminal, e.g. chat not found), ``telegram_unavailable`` (retryable) and
        ``telegram_too_large`` (terminal) are reported as codes; it never retries past
        ``deadline_s``.
        """
        ...


# --------------------------------------------------------------------------- #
# §4.2.6 — Telegram transport ports
# --------------------------------------------------------------------------- #


class TelegramSender(Protocol):
    """Plain-text Telegram transport (§4.2.6). Implemented by ``telegram/sender.py``."""

    async def send_text(
        self, chat_id: int, text: str, *, reply_markup: InlineKeyboard | None = None
    ) -> int:
        """Send one plain-text message.

        Inputs: chat id, sanitised text and optional inline keyboard.
        Outputs: the Telegram ``message_id``.
        Failure modes: raises only the taxonomy — ``telegram_unavailable`` (retryable,
        bounded), ``telegram_rejected`` (terminal) or ``telegram_payload_invalid`` (our
        bug, terminal, audited). No ``parse_mode`` is ever used and previews are disabled
        (L-4).
        """
        ...

    async def edit_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        reply_markup: InlineKeyboard | None = None,
    ) -> None:
        """Edit a message in place (Q-4.9 streaming).

        Inputs: chat id, message id, new text and optional keyboard. Outputs: ``None``.
        Failure modes: a ``400`` "message is not modified" is **success**, not an error;
        other failures raise the Telegram taxonomy.
        """
        ...

    async def answer_callback(self, callback_id: str, text: str | None = None) -> None:
        """Answer a callback query exactly once and idempotently (SR-11).

        Inputs: the callback id and optional toast text. Outputs: ``None``.
        Failure modes: a repeated answer is a no-op; transport failures raise the
        Telegram taxonomy.
        """
        ...

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        """Best-effort delete.

        Inputs: chat id and message id. Outputs: ``None``.
        Failure modes: never raises — a failure is audited.
        """
        ...

    def reachability(self) -> TelegramHealth:
        """Return last-known transport health without performing I/O.

        Inputs: none. Outputs: :class:`TelegramHealth` from the last successful poll or
        send. Failure modes: never raises.
        """
        ...


# --------------------------------------------------------------------------- #
# §4.2.7 — core services
# --------------------------------------------------------------------------- #


class EventBus(Protocol):
    """In-process at-most-once event bus (§4.3). Implemented by ``events/events.py``."""

    def subscribe(
        self,
        names: Sequence[str] | str,
        handler: EventHandler,
        *,
        queue_size: int | None = None,
    ) -> Subscription:
        """Register a subscriber with its **own** bounded queue.

        Inputs: one name, several names, the handler and an optional queue size
        (default ``events.queue_size``).
        Outputs: a :class:`Subscription` whose ``close()`` detaches it.
        Failure modes: raises :class:`ValueError` for an unknown event name (a
        programming error — names are frozen in §4.3.2); never raises for a full queue.
        """
        ...

    def publish(self, event: Event) -> None:
        """Publish one event without blocking.

        Inputs: a frozen :class:`Event`. Outputs: ``None``.
        Failure modes: never raises and never blocks — a full queue drops the event and
        increments ``events_dropped_total{name, subscriber}`` with a WARNING past
        ``events.drop_warn_threshold`` (§4.3.3). The bus is never the source of truth.
        """
        ...

    async def drain(self, timeout_s: float) -> None:
        """Flush queued events on shutdown.

        Inputs: a best-effort budget in seconds. Outputs: ``None``.
        Failure modes: a timeout is logged, never fatal and never raised.
        """
        ...


class AuditSink(Protocol):
    """Tier-1 audit append (§4.8.4, Q-4.4). Implemented by ``security/audit.py``."""

    async def append(self, record: AuditRecord) -> None:
        """Append one transactional audit row.

        Inputs: an :class:`AuditRecord` (no body, no value, no token).
        Outputs: ``None``.
        Failure modes: raises
        :class:`unsloth_remote.errors.AuditAppendError`, which **must** fail the
        operation it belongs to (an unaudited decision is not allowed, SR-32/M-9). A
        tier-2 JSONL export failure never raises here: it spills and degrades health
        (Q-4.4).
        """
        ...

    def health(self) -> AuditHealth:
        """Report sink health without performing I/O.

        Inputs: none. Outputs: :class:`AuditHealth`. Failure modes: never raises.
        """
        ...


class Clock(Protocol):
    """Time source, declared here and implemented in ``monitoring/clock.py`` (Q-4.5)."""

    def now(self) -> datetime:
        """Return the current UTC time (``tzinfo=timezone.utc``, never naive).

        Inputs: none. Outputs: an aware UTC ``datetime``. Failure modes: none.
        """
        ...

    def monotonic(self) -> float:
        """Return monotonic seconds for deadlines (never wall clock).

        Inputs: none. Outputs: a monotonically non-decreasing float. Failure modes: none.
        """
        ...

    def sleep_until(self, deadline: float) -> Awaitable[None]:
        """Await until a monotonic deadline.

        Inputs: ``deadline`` in :meth:`monotonic` seconds. Outputs: an awaitable that
        completes at or after the deadline.
        Failure modes: propagates :class:`asyncio.CancelledError`; a past deadline
        returns immediately.
        """
        ...


class IdGenerator(Protocol):
    """Identifier minting, declared here and implemented in ``monitoring/clock.py`` (Q-4.5)."""

    def new(self, kind: IdKind) -> str:
        """Mint one fresh identifier of the requested kind.

        Inputs: an :class:`IdKind`. Outputs: an id in the §4.8.2 format for that kind
        (e.g. ``apr_`` + 16 hex), never derived from a filename, a hash of user text, a
        counter or a timestamp.
        Failure modes: raises :class:`ValueError` for a kind that is not an
        :class:`IdKind` (a programming error); never raises for a valid kind.
        """
        ...


class SessionStore(Protocol):
    """Chat session persistence (§4.2.7). Implemented by ``agents/sessions.py``."""

    async def get_or_create(self, key: SessionKey) -> SessionRecord:
        """Return the session for ``key``, creating it on first use.

        Inputs: a :class:`SessionKey`. Outputs: the active :class:`SessionRecord`.
        Failure modes: raises ``storage_unavailable``/``storage_busy`` (retryable);
        idempotent for concurrent callers.
        """
        ...

    async def bind_persona(self, session_id: str, persona_slug: str) -> None:
        """Bind a session to a persona.

        Inputs: session id and persona slug. Outputs: ``None``.
        Failure modes: raises ``storage_constraint`` for an unknown persona.
        """
        ...

    async def append_message(self, msg: MessageRecord) -> None:
        """Append one message to the transcript.

        Inputs: a :class:`MessageRecord` (``content`` is the Q-4.7 exception). Outputs:
        ``None``. Failure modes: raises the storage taxonomy; never overwrites.
        """
        ...

    async def history(self, session_id: str, limit: int) -> tuple[MessageRecord, ...]:
        """Return the most recent messages of a session, oldest first.

        Inputs: session id and a positive limit. Outputs: up to ``limit`` records.
        Failure modes: raises the storage taxonomy; an unknown session yields an empty
        tuple, never an error.
        """
        ...

    async def reset(self, session_id: str) -> None:
        """Archive a session so the next message starts a new one.

        Inputs: session id. Outputs: ``None``.
        Failure modes: raises the storage taxonomy; **never deletes** messages.
        """
        ...


class PersonaRegistry(Protocol):
    """Persona lookup (§4.2.7). Implemented by ``agents/personas.py``."""

    def list(self) -> tuple[Persona, ...]:
        """Return every configured persona, default first.

        Inputs: none. Outputs: a tuple of :class:`Persona`. Failure modes: never raises.
        """
        ...

    def get(self, key: str) -> Persona | None:
        """Resolve a persona by slug or ``per_`` id.

        Inputs: a slug or id. Outputs: the :class:`Persona`, or ``None`` when unknown —
        never a raise.
        """
        ...

    def default(self) -> Persona:
        """Return the single default persona (§4.6.2 enforces exactly one).

        Inputs: none. Outputs: the default :class:`Persona`.
        Failure modes: raises ``storage_corrupt`` when the invariant is violated, which
        is a startup-reconciled defect, not a user error.
        """
        ...


class ResolutionLatch(Protocol):
    """Storage-first, resolve-once waiter (§4.2.7). Implemented by ``events/latch.py``."""

    def wait(self, key: str, deadline: float) -> Awaitable[Decision | Answer | None]:
        """Await a value for ``key`` until a monotonic deadline.

        Inputs: the record id (``apr_``/``qst_`` only — never a fingerprint, never a
        session id) and a monotonic deadline.
        Outputs: an awaitable resolving to the delivered :class:`Decision` or
        :class:`Answer`, or ``None`` when the deadline was reached.
        Failure modes: propagates :class:`asyncio.CancelledError` and leaves the record
        pending; a value resolved before the wait started is still returned, so the
        caller must check storage first.
        """
        ...

    def resolve(self, key: str, value: Decision | Answer) -> None:
        """Deliver a value to every current and late waiter.

        Inputs: the record id and the decision/answer. Outputs: ``None``.
        Failure modes: never raises; resolving twice keeps the first value.
        """
        ...

    def forget(self, key: str) -> None:
        """Drop a retained value after the record's resolvability window.

        Inputs: the record id. Outputs: ``None``. Failure modes: never raises, including
        for an unknown key.
        """
        ...
