"""Frozen event payloads and the event-name registry (task P2-3, §4.3.2).

This module owns the **payload** dataclasses of ``docs/INTERFACES.md`` §4.3.2: one
frozen, slotted dataclass per frozen event name (38 names), plus the registry that maps
a name to its payload type. The *envelope* :class:`~unsloth_remote.ports.Event` is
declared once in ``ports.py`` (§4.3.1 clarification v1.0b) and is **not** re-declared
here: a second envelope type is the one shape bug the freeze exists to prevent.

Three invariants, enforced by ``tests/unit/events/test_types.py``:

1. **Primitives and enums only.** ``str``/``int``/``bool``/``float``/``datetime``/
   ``tuple``/closed enum. No ``Path``, no ORM row, no open handle, no nested payload
   object. A value that a consumer needs in full is read from SQLite, never from the bus.
2. **No bodies.** Payloads carry ids, digests, counts, durations and enums. The key
   names of :data:`FORBIDDEN_PAYLOAD_KEYS` may not appear as a field, so the journal
   (``payload_json``, Q-4.12/§4.6.4) and a log line can never acquire a message body,
   a card text, an answer, a caption or a free-text reason by accident.
3. **No defaults.** Every field is explicit at the call site: a payload is a value, not
   a builder, and a forgotten ``None`` is a type error instead of a silent ``None``.

Two field names are documented readings of §4.3.2 rather than literal spellings, both
because §4.3.3/§4.6.4 forbid a payload key named exactly ``reason``:

* ``media.cleanup.deleted`` — §4.3.2 writes ``reason (ttl, quota)``; the parenthetical is
  the closed vocabulary, so the field is :attr:`MediaCleanupDeleted.reason_code`.
* ``gateway.health.changed`` — §4.3.2 writes ``reason``; the value is a short code, so
  the field is :attr:`GatewayHealthChanged.reason_code`.

No I/O, no logging, no asyncio: this module is importable from anywhere in the package
(§4.1.2) and is safe to import at module scope.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from datetime import datetime
from types import MappingProxyType
from typing import Final

from unsloth_remote.ports import (
    ApprovalState,
    DeliveryStatus,
    MediaKind,
    NotifyLevel,
    Outcome,
    RiskLevel,
)

__all__ = [
    "EVENT_NAMES",
    "EVENT_PAYLOAD_TYPES",
    "FORBIDDEN_PAYLOAD_KEYS",
    "AppHealthChanged",
    "AppStarted",
    "AppStopping",
    "ChatCancelled",
    "ChatCompleted",
    "ChatFailed",
    "ChatRequested",
    "ConfigReloaded",
    "DeliveryFailed",
    "DeliverySent",
    "GatewayApprovalDecided",
    "GatewayApprovalExpired",
    "GatewayApprovalRequested",
    "GatewayArtifactSendRequested",
    "GatewayCallAudited",
    "GatewayHealthChanged",
    "GatewayNotifyRequested",
    "GatewayQuestionAnswered",
    "GatewayQuestionExpired",
    "GatewayQuestionRequested",
    "GatewayRecordRevoked",
    "GatewayTokenRevoked",
    "GatewayTokenRotated",
    "MediaCleanupDeleted",
    "MediaEgressCompleted",
    "MediaEgressFailed",
    "MediaIngested",
    "MediaRejected",
    "PersonaChanged",
    "SecurityAuditAppendFailed",
    "SecurityRateLimited",
    "SecuritySecretScanHit",
    "SessionBound",
    "StorageDegraded",
    "StudioCatalogRefreshed",
    "StudioHealthChanged",
    "TelegramCallbackRejected",
    "TelegramUnknownUser",
    "payload_field_names",
    "payload_type",
    "validate_payload",
]

#: §4.3.3 / §4.6.4: a payload may never carry one of these keys. The list is the
#: journal rule (``payload_json`` may not contain ``content``, ``text``, ``card_text``,
#: ``answer_text``, ``caption``, ``reason``) and doubles as the review grep.
FORBIDDEN_PAYLOAD_KEYS: Final[frozenset[str]] = frozenset(
    {"content", "text", "card_text", "answer_text", "caption", "reason"}
)


# --------------------------------------------------------------------------- #
# §4.3.2 gateway.* — published by ``mcp`` and ``security``
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class GatewayNotifyRequested:
    """``gateway.notify.requested`` — one ``notify_user`` call reached the notifier.

    Attributes:
        notification_id: ``ntf_`` + 16 hex (§4.8.2).
        level: the caller's declared severity (§3.7.1).
        task_id: the model's display/dedupe hint, or ``None``.
        body_sha256: digest of the sanitised body; the body itself never travels.
        body_chars: length of that body, for a size trend without the text.
        dedupe_hit: ``True`` when an identical ``dedupe_key`` was already delivered.
        delivery: ``first`` for a new body, ``repeat`` for a deduplicated re-send.

    Failure modes: none; a frozen value with no I/O.
    """

    notification_id: str
    level: NotifyLevel
    task_id: str | None
    body_sha256: str
    body_chars: int
    dedupe_hit: bool
    delivery: DeliveryStatus


@dataclass(frozen=True, slots=True)
class GatewayApprovalRequested:
    """``gateway.approval.requested`` — a card was presented (or joined).

    Attributes:
        approval_id: ``apr_`` + 16 hex.
        action_fingerprint: sha256 of the canonical action (§3.6.3); never the action.
        risk: the agent-declared label (§3.7.2); never authority.
        card_sha256: digest of the rendered card — the card text is not persisted.
        card_chars: rendered card length.
        task_id: the model's hint, or ``None``.
        replay: ``True`` when an existing terminal record inside its window was reported.
        join_count: current number of joined callers (§3.13, L-6).

    Failure modes: none.
    """

    approval_id: str
    action_fingerprint: str
    risk: RiskLevel
    card_sha256: str
    card_chars: int
    task_id: str | None
    replay: bool
    join_count: int


@dataclass(frozen=True, slots=True)
class GatewayApprovalDecided:
    """``gateway.approval.decided`` — the owner decided a pending approval.

    Attributes:
        approval_id: ``apr_`` + 16 hex.
        state: ``approved``, ``denied``, ``expired`` or ``closed`` — never ``pending``.
        decided_by: the owner's Telegram user id (the audit identity, M-9).
        decided_at: UTC instant of the decision.
        delivery: ``first`` for the resolving call, ``repeat`` for joined callers.
        join_count: how many blocked calls the decision released.
        latency_ms: ``decided_at`` minus the record's ``created_at``, in milliseconds.

    Failure modes: none.
    """

    approval_id: str
    state: ApprovalState
    decided_by: int
    decided_at: datetime
    delivery: DeliveryStatus
    join_count: int
    latency_ms: int


@dataclass(frozen=True, slots=True)
class GatewayApprovalExpired:
    """``gateway.approval.expired`` — an approval reached a terminal non-decision.

    Attributes:
        approval_id: ``apr_`` + 16 hex.
        expired_reason: ``timeout``, ``undeliverable`` or ``token_rotated`` (§3.9).
        terminal_at: UTC instant the record became terminal.

    Failure modes: none.
    """

    approval_id: str
    expired_reason: str
    terminal_at: datetime


@dataclass(frozen=True, slots=True)
class GatewayQuestionRequested:
    """``gateway.question.requested`` — a question card was presented.

    Attributes:
        question_id: ``qst_`` + 16 hex.
        question_sha256: digest of the rendered question card; the text never travels.
        question_chars: rendered card length.
        option_count: number of buttons, ``0`` for free text.
        task_id: the model's hint, or ``None``.

    Failure modes: none.
    """

    question_id: str
    question_sha256: str
    question_chars: int
    option_count: int
    task_id: str | None


@dataclass(frozen=True, slots=True)
class GatewayQuestionAnswered:
    """``gateway.question.answered`` — the owner answered a pending question.

    Attributes:
        question_id: ``qst_`` + 16 hex.
        has_text: ``True`` when free text was supplied (the text itself is not carried).
        choice_index: zero-based button index, or ``None`` for free text.
        answered_at: UTC instant of the answer.
        delivery: ``first`` or ``repeat`` (§3.10).

    Failure modes: none.
    """

    question_id: str
    has_text: bool
    choice_index: int | None
    answered_at: datetime
    delivery: DeliveryStatus


@dataclass(frozen=True, slots=True)
class GatewayQuestionExpired:
    """``gateway.question.expired`` — a question reached a terminal non-answer.

    Attributes:
        question_id: ``qst_`` + 16 hex.
        expired_reason: ``timeout``, ``undeliverable`` or ``token_rotated`` (§3.10).
        terminal_at: UTC instant the record became terminal.

    Failure modes: none.
    """

    question_id: str
    expired_reason: str
    terminal_at: datetime


@dataclass(frozen=True, slots=True)
class GatewayArtifactSendRequested:
    """``gateway.artifact.send_requested`` — a ``send_file`` call resolved an artifact.

    Attributes:
        send_id: ``snd_`` + 16 hex.
        artifact_id: ``art_`` + at least 22 base64url chars (§3.6.2, M-3).
        sha256: digest re-verified before upload.
        size_bytes: verified size.
        kind: detected media family (detection decides, MC-02).
        status: ``delivered`` or ``queued`` — the §3.7.5 receipt status, never a reason.

    Failure modes: none.
    """

    send_id: str
    artifact_id: str
    sha256: str
    size_bytes: int
    kind: MediaKind
    status: str


@dataclass(frozen=True, slots=True)
class GatewayRecordRevoked:
    """``gateway.record.revoked`` — emergency revocation expired one record (H-3).

    Attributes:
        record_kind: ``approval`` or ``question``.
        record_id: the ``apr_``/``qst_`` id.
        expired_reason: ``token_rotated`` in the emergency path (§3.4.3).

    Failure modes: none.
    """

    record_kind: str
    record_id: str
    expired_reason: str


@dataclass(frozen=True, slots=True)
class GatewayTokenRotated:
    """``gateway.token.rotated`` — planned rotation installed a new gateway token.

    Attributes:
        old_token_id: ``tok_`` + 12 hex — the id, never the token.
        new_token_id: the replacement id.
        grace_s: seconds the previous token stays valid (``gateway.rotation_grace_s``).

    Failure modes: none.
    """

    old_token_id: str
    new_token_id: str
    grace_s: int


@dataclass(frozen=True, slots=True)
class GatewayTokenRevoked:
    """``gateway.token.revoked`` — emergency revocation (grace ``0``) completed (H-3).

    Attributes:
        old_token_id: the revoked id, never the token.
        expired_records: number of pending approvals/questions expired with it.

    Failure modes: none.
    """

    old_token_id: str
    expired_records: int


@dataclass(frozen=True, slots=True)
class GatewayCallAudited:
    """``gateway.call.audited`` — one audited tool call (the audit row is authoritative).

    Attributes:
        tool: the gateway tool name (``notify_user`` …), never a model-supplied string.
        outcome: ``ok``, ``rejected``, ``failed`` or ``dropped`` (§4.6.2 ``outcome``).
        error_code: the §3.14.2 code on a failure, else ``None``.
        latency_ms: wall-clock duration of the call.
        args_digest: sha256 of the canonical arguments — never the arguments.

    Failure modes: none.
    """

    tool: str
    outcome: Outcome
    error_code: str | None
    latency_ms: int
    args_digest: str | None


@dataclass(frozen=True, slots=True)
class GatewayHealthChanged:
    """``gateway.health.changed`` — gateway readiness flipped.

    Attributes:
        healthy: ``True`` when ``/healthz`` would answer ready (§3.2.3).
        reason_code: a short code for the unhealthy side, or ``None`` when healthy. It
            is a code, never a sentence: §4.3.3 forbids a payload key named ``reason``.

    Failure modes: none.
    """

    healthy: bool
    reason_code: str | None


# --------------------------------------------------------------------------- #
# §4.3.2 delivery.* / media.* — published by ``telegram`` and ``media``
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class DeliverySent:
    """``delivery.sent`` — one report or card was accepted by Telegram.

    Attributes:
        kind: ``notification``, ``approval``, ``question`` or ``artifact``.
        record_id: the corresponding ``ntf_``/``apr_``/``qst_``/``snd_`` id.
        telegram_message_id: the Bot API message id, or ``None`` when unknown.
        attempts: delivery attempts spent, ``1`` on the first success.

    Failure modes: none.
    """

    kind: str
    record_id: str
    telegram_message_id: int | None
    attempts: int


@dataclass(frozen=True, slots=True)
class DeliveryFailed:
    """``delivery.failed`` — one report or card could not be delivered.

    Attributes:
        kind: ``notification``, ``approval``, ``question`` or ``artifact``.
        record_id: the corresponding id.
        error_code: a §4.4.2 code (``telegram_unavailable``, ``telegram_rejected`` …).
        attempts: attempts spent before giving up.
        terminal: ``True`` when no retry may follow.

    Failure modes: none.
    """

    kind: str
    record_id: str
    error_code: str
    attempts: int
    terminal: bool


@dataclass(frozen=True, slots=True)
class MediaIngested:
    """``media.ingested`` — an inbound file was stored and typed.

    Attributes:
        artifact_id: ``art_`` + entropy (§4.8.2).
        sha256: digest of the stored bytes.
        size_bytes: verified size.
        kind: detected family (never the declared one, MC-02).
        detected_mime: detected MIME for the record.

    Failure modes: none.
    """

    artifact_id: str
    sha256: str
    size_bytes: int
    kind: MediaKind
    detected_mime: str


@dataclass(frozen=True, slots=True)
class MediaRejected:
    """``media.rejected`` — an inbound file was refused before storage.

    Attributes:
        reason_code: ``too_large``, ``type_rejected``, ``quarantined``, ``quota`` … —
            a code from the §4.4.2 media family, never a sentence.
        declared_size: the untrusted declared size, or ``None`` when absent.
        detected_mime: detected MIME when detection ran, else ``None``.

    Failure modes: none.
    """

    reason_code: str
    declared_size: int | None
    detected_mime: str | None


@dataclass(frozen=True, slots=True)
class MediaEgressCompleted:
    """``media.egress.completed`` — an artifact finished uploading.

    Attributes:
        artifact_id: the ``art_`` id.
        send_id: the ``snd_`` id.
        sha256: the verified digest.
        size_bytes: the verified size.

    Failure modes: none.
    """

    artifact_id: str
    send_id: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class MediaEgressFailed:
    """``media.egress.failed`` — an artifact upload failed.

    Attributes:
        artifact_id: the ``art_`` id.
        send_id: the ``snd_`` id.
        error_code: a §4.4.2 code (``artifact_missing``, ``artifact_checksum_mismatch`` …).

    Failure modes: none.
    """

    artifact_id: str
    send_id: str
    error_code: str


@dataclass(frozen=True, slots=True)
class MediaCleanupDeleted:
    """``media.cleanup.deleted`` — one artifact was evicted by the retention sweep.

    Attributes:
        artifact_id: the ``art_`` id.
        reason_code: ``ttl`` or ``quota`` — the §4.3.2 vocabulary, named ``reason_code``
            because §4.3.3 forbids a payload key named ``reason``.
        size_bytes: bytes freed.

    Failure modes: none.
    """

    artifact_id: str
    reason_code: str
    size_bytes: int


# --------------------------------------------------------------------------- #
# §4.3.2 studio.* — published by ``studio``
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class StudioHealthChanged:
    """``studio.health.changed`` — the cached Studio view changed materially.

    Attributes:
        reachable: ``GET /api/health`` answered.
        auth_ok: the API key was accepted.
        model_loaded: a model is resident.
        load_in_flight: a load is in progress.
        studio_version: the observed Studio version, or ``None`` when unknown.
        degraded_reason: a short code (``unreachable``, ``auth_rejected`` …), never a body.

    Failure modes: none.
    """

    reachable: bool
    auth_ok: bool
    model_loaded: bool
    load_in_flight: bool
    studio_version: str | None
    degraded_reason: str | None


@dataclass(frozen=True, slots=True)
class StudioCatalogRefreshed:
    """``studio.catalog.refreshed`` — the model catalog was refreshed.

    Attributes:
        model_count: number of model ids in the new snapshot.
        stale: ``True`` when the refresh failed and the previous snapshot is kept.
        latency_ms: duration of the refresh attempt.

    Failure modes: none.
    """

    model_count: int
    stale: bool
    latency_ms: int


# --------------------------------------------------------------------------- #
# §4.3.2 chat.* / session.* / persona.* — published by ``telegram`` and ``agents``
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ChatRequested:
    """``chat.requested`` — a phone-initiated turn was sent to Studio.

    Attributes:
        session_id: ``ses_`` + 16 hex.
        persona_id: ``per_`` + 16 hex, or ``None`` when no persona is bound.
        message_count: messages in the assembled context.
        corr_id: repeated from the envelope so a consumer that only keeps the payload
            can still join logs, audit and journal (§4.3.2 lists it explicitly).

    Failure modes: none.
    """

    session_id: str
    persona_id: str | None
    message_count: int
    corr_id: str


@dataclass(frozen=True, slots=True)
class ChatCompleted:
    """``chat.completed`` — a Studio turn completed.

    Attributes:
        session_id: ``ses_`` + 16 hex.
        finish_reason: the OpenAI-compatible finish reason, or ``None``.
        latency_ms: duration of the turn.
        tokens_in: prompt tokens from ``usage``, or ``None`` when not reported.
        tokens_out: completion tokens from ``usage``, or ``None``.

    Failure modes: none.
    """

    session_id: str
    finish_reason: str | None
    latency_ms: int
    tokens_in: int | None
    tokens_out: int | None


@dataclass(frozen=True, slots=True)
class ChatFailed:
    """``chat.failed`` — a Studio turn failed.

    Attributes:
        session_id: ``ses_`` + 16 hex.
        error_code: a §4.4.2 code.
        retryable: the taxonomy's retryability for that code.

    Failure modes: none.
    """

    session_id: str
    error_code: str
    retryable: bool


@dataclass(frozen=True, slots=True)
class ChatCancelled:
    """``chat.cancelled`` — a streamed turn was cancelled by the owner.

    Attributes:
        session_id: ``ses_`` + 16 hex.
        after_chunks: deltas received before the cancellation.

    Failure modes: none.
    """

    session_id: str
    after_chunks: int


@dataclass(frozen=True, slots=True)
class SessionBound:
    """``session.bound`` — a Telegram conversation was mapped to a session.

    Attributes:
        session_id: ``ses_`` + 16 hex.
        chat_id: the owning Telegram chat (internal, never model-facing, §3.12).
        persona_id: ``per_`` + 16 hex, or ``None``.

    Failure modes: none.
    """

    session_id: str
    chat_id: int
    persona_id: str | None


@dataclass(frozen=True, slots=True)
class PersonaChanged:
    """``persona.changed`` — a persona configuration changed.

    Attributes:
        persona_id: ``per_`` + 16 hex.
        slug: the persona slug.
        enabled: whether the persona may be selected.

    Failure modes: none.
    """

    persona_id: str
    slug: str
    enabled: bool


# --------------------------------------------------------------------------- #
# §4.3.2 telegram.* / security.* / storage.* — published by ``telegram``,
# ``security`` and ``storage``
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class TelegramUnknownUser:
    """``telegram.unknown_user`` — an update arrived from a non-allowlisted user.

    Attributes:
        user_id: the Telegram user id. It is internal allowlist scope (§4.3.2) and is
            used to detect repeated attempts; it is never shown to the model.

    Failure modes: none.
    """

    user_id: int


@dataclass(frozen=True, slots=True)
class TelegramCallbackRejected:
    """``telegram.callback.rejected`` — a button press failed validation (SR-11).

    Attributes:
        reason_code: ``unknown_record``, ``expired``, ``replay``, ``bad_shape`` …
        record_id: the referenced record id, or ``None`` when the data was malformed.

    Failure modes: none.
    """

    reason_code: str
    record_id: str | None


@dataclass(frozen=True, slots=True)
class SecurityRateLimited:
    """``security.rate_limited`` — a rate-limit window refused a request.

    Attributes:
        scope: the §4.8.6 scope (``tool``, ``gateway``, ``telegram``, ``media`` …).
        identity: the scope's identity key — a ``tok_`` id, a Telegram user id as text,
            or a synthetic client key. Never a secret and never a chat body.
        retry_after_s: whole seconds until the window frees a slot.

    Failure modes: none.
    """

    scope: str
    identity: str
    retry_after_s: int


@dataclass(frozen=True, slots=True)
class SecuritySecretScanHit:
    """``security.secret_scan.hit`` — a secret-shaped value was found and blocked.

    Attributes:
        field: the *name* of the offending field, never its value.
        pattern_class: the matched pattern family (``sentry_token``, ``studio_key``,
            ``bot_token``, ``bearer``, ``private_key`` …).

    Failure modes: none.
    """

    field: str
    pattern_class: str


@dataclass(frozen=True, slots=True)
class SecurityAuditAppendFailed:
    """``security.audit.append_failed`` — the tier-1 audit append failed (ERROR-worthy).

    Attributes:
        corr_id: ``corr_`` + 16 hex, or ``None`` when the trigger had no correlation.
        reason_class: the failure class (``disk``, ``locked``, ``schema`` …), never a body.

    Failure modes: none.
    """

    corr_id: str | None
    reason_class: str


@dataclass(frozen=True, slots=True)
class StorageDegraded:
    """``storage.degraded`` — a write or read exceeded the busy budget.

    Attributes:
        reason_code: ``busy``, ``unavailable`` or ``corrupt``.
        busy_ms: milliseconds the operation spent waiting for the writer.

    Failure modes: none.
    """

    reason_code: str
    busy_ms: int


# --------------------------------------------------------------------------- #
# §4.3.2 app.* / config.* — published by ``main``, ``monitoring`` and ``config``
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class AppStarted:
    """``app.started`` — the composition root finished starting.

    Attributes:
        version: ``unsloth-remote`` version from the package metadata.
        tool_count: gateway tools offered (6 for FROZEN-1.2).
        studio_version: the observed Studio version, or ``None``.
        studio_reachable: the first health probe's result.

    Failure modes: none.
    """

    version: str
    tool_count: int
    studio_version: str | None
    studio_reachable: bool


@dataclass(frozen=True, slots=True)
class AppStopping:
    """``app.stopping`` — a graceful shutdown began (§3.2.2).

    Attributes:
        version: ``unsloth-remote`` version.
        tool_count: gateway tools that were offered.
        studio_version: the last observed Studio version, or ``None``.
        studio_reachable: the last health observation.

    Failure modes: none.
    """

    version: str
    tool_count: int
    studio_version: str | None
    studio_reachable: bool


@dataclass(frozen=True, slots=True)
class AppHealthChanged:
    """``app.health.changed`` — the aggregate health view changed.

    Attributes:
        healthy: ``True`` when no component is degraded.
        degraded_reasons: short codes for the degraded components (``telegram``,
            ``studio``, ``storage`` …) — codes, never sentences.

    Failure modes: none.
    """

    healthy: bool
    degraded_reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ConfigReloaded:
    """``config.reloaded`` — a hot reload swapped the immutable settings snapshot.

    Attributes:
        changed_sections: section names that actually changed (``logging``,
            ``events.journal_ttl_s`` …).
        rejected_keys: keys refused by validation or immutability and left unchanged.

    Failure modes: none.
    """

    changed_sections: tuple[str, ...]
    rejected_keys: tuple[str, ...]


# --------------------------------------------------------------------------- #
# The registry — 38 frozen names, one payload type each
# --------------------------------------------------------------------------- #

#: Frozen name → payload type. Order mirrors §4.3.2 so a diff against the table is easy.
EVENT_PAYLOAD_TYPES: Final[Mapping[str, type]] = MappingProxyType(
    {
        # gateway.* (13)
        "gateway.notify.requested": GatewayNotifyRequested,
        "gateway.approval.requested": GatewayApprovalRequested,
        "gateway.approval.decided": GatewayApprovalDecided,
        "gateway.approval.expired": GatewayApprovalExpired,
        "gateway.question.requested": GatewayQuestionRequested,
        "gateway.question.answered": GatewayQuestionAnswered,
        "gateway.question.expired": GatewayQuestionExpired,
        "gateway.artifact.send_requested": GatewayArtifactSendRequested,
        "gateway.record.revoked": GatewayRecordRevoked,
        "gateway.token.rotated": GatewayTokenRotated,
        "gateway.token.revoked": GatewayTokenRevoked,
        "gateway.call.audited": GatewayCallAudited,
        "gateway.health.changed": GatewayHealthChanged,
        # delivery.* / media.* (7)
        "delivery.sent": DeliverySent,
        "delivery.failed": DeliveryFailed,
        "media.ingested": MediaIngested,
        "media.rejected": MediaRejected,
        "media.egress.completed": MediaEgressCompleted,
        "media.egress.failed": MediaEgressFailed,
        "media.cleanup.deleted": MediaCleanupDeleted,
        # studio.* (2)
        "studio.health.changed": StudioHealthChanged,
        "studio.catalog.refreshed": StudioCatalogRefreshed,
        # chat.* / session.* / persona.* (7)
        "chat.requested": ChatRequested,
        "chat.completed": ChatCompleted,
        "chat.failed": ChatFailed,
        "chat.cancelled": ChatCancelled,
        "session.bound": SessionBound,
        "persona.changed": PersonaChanged,
        # telegram.* (2)
        "telegram.unknown_user": TelegramUnknownUser,
        "telegram.callback.rejected": TelegramCallbackRejected,
        # security.* (3)
        "security.rate_limited": SecurityRateLimited,
        "security.secret_scan.hit": SecuritySecretScanHit,
        "security.audit.append_failed": SecurityAuditAppendFailed,
        # storage.* (1)
        "storage.degraded": StorageDegraded,
        # app.* (3)
        "app.started": AppStarted,
        "app.stopping": AppStopping,
        "app.health.changed": AppHealthChanged,
        # config.* (1)
        "config.reloaded": ConfigReloaded,
    }
)

#: The 38 frozen event names of §4.3.2. A name outside this set is a programming error.
EVENT_NAMES: Final[frozenset[str]] = frozenset(EVENT_PAYLOAD_TYPES)


def payload_type(name: str) -> type:
    """Return the frozen payload type for one event name.

    Args:
        name: an event name such as ``gateway.notify.requested``.

    Returns:
        The payload dataclass that carries this event's fields.

    Failure modes:
        * :class:`ValueError` when ``name`` is not one of :data:`EVENT_NAMES` — event
          names are frozen in §4.3.2, so an unknown name can only be a code defect.
    """
    try:
        return EVENT_PAYLOAD_TYPES[name]
    except KeyError:
        raise ValueError(f"{name!r} is not a docs/INTERFACES.md 4.3.2 event name") from None


def validate_payload(name: str, payload: object) -> None:
    """Check that ``payload`` is the exact frozen type for ``name``.

    Args:
        name: an event name from §4.3.2.
        payload: the object carried by :attr:`ports.Event.payload`.

    Returns:
        ``None`` when the pairing is correct.

    Failure modes:
        * :class:`ValueError` for an unknown name, or when ``payload`` is not an
          instance of the registered type (a subclass is accepted so a test double can
          extend a payload, but a *different* payload is refused).
    """
    expected = payload_type(name)
    if not isinstance(payload, expected):
        raise ValueError(
            f"event {name!r} requires a {expected.__name__} payload, not {type(payload).__name__}"
        )


def payload_field_names(payload: object) -> tuple[str, ...]:
    """Return the declared field names of a payload dataclass.

    Args:
        payload: any frozen payload instance.

    Returns:
        The field names in declaration order — used by the journal serialiser and by
        the "no bodies in events" test that greps for forbidden keys.

    Failure modes:
        * :class:`TypeError` when ``payload`` is not a dataclass instance (a payload is
          always a payload dataclass, so this is a programming error).
    """
    return tuple(field.name for field in fields(payload))  # type: ignore[arg-type]
