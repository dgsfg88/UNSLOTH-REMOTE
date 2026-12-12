"""Frozen row carriers and operation results for the storage layer.

Two kinds of type live here:

* **Row carriers** — one frozen dataclass per table that a repository returns,
  mirroring §4.6.2 column for column. ``sessions`` and ``messages`` reuse the
  frozen ``ports.SessionRecord`` / ``ports.MessageRecord`` carriers instead of
  duplicating them.
* **Operation results** — small frozen dataclasses that describe the outcome of an
  atomic transition (admission, decision, answer, delivery mark, reconciliation).
  They are *not* part of the frozen §4.2 surface; they belong to ``storage`` and
  their fields are documented here.

Rules honoured by every carrier in this module: primitives only (no ``Path``, no
open handle, no ORM row, no raw body), ``@dataclass(frozen=True, slots=True)``, and
no field that could hold a secret, a rendered card, a token or file bytes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from sqlalchemy.engine import RowMapping

# --------------------------------------------------------------------------- #
# Row carriers
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class UserRecord:
    """One ``users`` row — a mirror of the configured allowlist (SR-10)."""

    user_id: int
    chat_id: int
    role: str
    first_seen_at: int
    last_seen_at: int
    is_blocked: bool
    schema_version: int

    @classmethod
    def from_row(cls, row: RowMapping) -> UserRecord:
        """Build a record from a SQLAlchemy row mapping (never raises on types)."""
        return cls(
            user_id=int(row["user_id"]),
            chat_id=int(row["chat_id"]),
            role=str(row["role"]),
            first_seen_at=int(row["first_seen_at"]),
            last_seen_at=int(row["last_seen_at"]),
            is_blocked=bool(row["is_blocked"]),
            schema_version=int(row["schema_version"]),
        )


@dataclass(frozen=True, slots=True)
class ApprovalRecord:
    """One ``gateway_approvals`` row (§3.9 field list, §4.6.2 columns).

    A decision is reported through :attr:`state`, :attr:`terminal_at` and
    :attr:`decided_by`; there is deliberately no ``consumed_at`` and no
    ``card_text`` — only :attr:`card_sha256`.
    """

    approval_id: str
    action_fingerprint: str
    action: str
    summary: str
    details: str | None
    risk: str
    task_id: str | None
    mcp_session_id: str | None
    owner_chat_id: int
    card_sha256: str
    card_chars: int
    card_state: str
    telegram_message_id: int | None
    state: str
    created_at: int
    expires_at: int
    terminal_at: int | None
    decided_at: int | None
    decided_by: int | None
    reason: str | None
    expired_reason: str | None
    delivered_at: int | None
    delivery_count: int
    join_count: int
    closed_at: int | None
    schema_version: int

    @classmethod
    def from_row(cls, row: RowMapping) -> ApprovalRecord:
        """Build a record from a SQLAlchemy row mapping."""
        return cls(
            approval_id=str(row["approval_id"]),
            action_fingerprint=str(row["action_fingerprint"]),
            action=str(row["action"]),
            summary=str(row["summary"]),
            details=None if row["details"] is None else str(row["details"]),
            risk=str(row["risk"]),
            task_id=None if row["task_id"] is None else str(row["task_id"]),
            mcp_session_id=(None if row["mcp_session_id"] is None else str(row["mcp_session_id"])),
            owner_chat_id=int(row["owner_chat_id"]),
            card_sha256=str(row["card_sha256"]),
            card_chars=int(row["card_chars"]),
            card_state=str(row["card_state"]),
            telegram_message_id=(
                None if row["telegram_message_id"] is None else int(row["telegram_message_id"])
            ),
            state=str(row["state"]),
            created_at=int(row["created_at"]),
            expires_at=int(row["expires_at"]),
            terminal_at=None if row["terminal_at"] is None else int(row["terminal_at"]),
            decided_at=None if row["decided_at"] is None else int(row["decided_at"]),
            decided_by=None if row["decided_by"] is None else int(row["decided_by"]),
            reason=None if row["reason"] is None else str(row["reason"]),
            expired_reason=(None if row["expired_reason"] is None else str(row["expired_reason"])),
            delivered_at=None if row["delivered_at"] is None else int(row["delivered_at"]),
            delivery_count=int(row["delivery_count"]),
            join_count=int(row["join_count"]),
            closed_at=None if row["closed_at"] is None else int(row["closed_at"]),
            schema_version=int(row["schema_version"]),
        )

    @property
    def is_pending(self) -> bool:
        """``True`` when the record still blocks and can be decided."""
        return self.state == "pending"

    @property
    def is_terminal(self) -> bool:
        """``True`` for ``approved``/``denied``/``expired`` (not ``closed``)."""
        return self.state in ("approved", "denied", "expired")


@dataclass(frozen=True, slots=True)
class QuestionRecord:
    """One ``gateway_questions`` row (§3.10 field list, §4.6.2 columns)."""

    question_id: str
    question: str
    question_sha256: str
    question_chars: int
    options_json: str | None
    allow_free_text: bool
    owner_chat_id: int
    mcp_session_id: str | None
    task_id: str | None
    card_sha256: str
    card_chars: int
    card_state: str
    telegram_message_id: int | None
    state: str
    answer_text: str | None
    answer_choice_index: int | None
    answer_choice_text: str | None
    answered_at: int | None
    expires_at: int | None
    terminal_at: int | None
    closed_at: int | None
    decided_by: int | None
    expired_reason: str | None
    delivered_at: int | None
    delivery_count: int
    created_at: int
    schema_version: int

    @classmethod
    def from_row(cls, row: RowMapping) -> QuestionRecord:
        """Build a record from a SQLAlchemy row mapping."""
        return cls(
            question_id=str(row["question_id"]),
            question=str(row["question"]),
            question_sha256=str(row["question_sha256"]),
            question_chars=int(row["question_chars"]),
            options_json=None if row["options_json"] is None else str(row["options_json"]),
            allow_free_text=bool(row["allow_free_text"]),
            owner_chat_id=int(row["owner_chat_id"]),
            mcp_session_id=(None if row["mcp_session_id"] is None else str(row["mcp_session_id"])),
            task_id=None if row["task_id"] is None else str(row["task_id"]),
            card_sha256=str(row["card_sha256"]),
            card_chars=int(row["card_chars"]),
            card_state=str(row["card_state"]),
            telegram_message_id=(
                None if row["telegram_message_id"] is None else int(row["telegram_message_id"])
            ),
            state=str(row["state"]),
            answer_text=None if row["answer_text"] is None else str(row["answer_text"]),
            answer_choice_index=(
                None if row["answer_choice_index"] is None else int(row["answer_choice_index"])
            ),
            answer_choice_text=(
                None if row["answer_choice_text"] is None else str(row["answer_choice_text"])
            ),
            answered_at=None if row["answered_at"] is None else int(row["answered_at"]),
            expires_at=None if row["expires_at"] is None else int(row["expires_at"]),
            terminal_at=None if row["terminal_at"] is None else int(row["terminal_at"]),
            closed_at=None if row["closed_at"] is None else int(row["closed_at"]),
            decided_by=None if row["decided_by"] is None else int(row["decided_by"]),
            expired_reason=(None if row["expired_reason"] is None else str(row["expired_reason"])),
            delivered_at=None if row["delivered_at"] is None else int(row["delivered_at"]),
            delivery_count=int(row["delivery_count"]),
            created_at=int(row["created_at"]),
            schema_version=int(row["schema_version"]),
        )


@dataclass(frozen=True, slots=True)
class NotificationRecord:
    """One ``notifications`` row — dedupe and outcome only, never a body."""

    notification_id: str
    dedupe_key: str | None
    owner_chat_id: int
    level: str
    task_id: str | None
    body_sha256: str
    body_chars: int
    status: str
    telegram_message_id: int | None
    attempts: int
    last_error_code: str | None
    created_at: int | None
    delivered_at: int | None
    expires_at: int | None

    @classmethod
    def from_row(cls, row: RowMapping) -> NotificationRecord:
        """Build a record from a SQLAlchemy row mapping."""
        return cls(
            notification_id=str(row["notification_id"]),
            dedupe_key=None if row["dedupe_key"] is None else str(row["dedupe_key"]),
            owner_chat_id=int(row["owner_chat_id"]),
            level=str(row["level"]),
            task_id=None if row["task_id"] is None else str(row["task_id"]),
            body_sha256=str(row["body_sha256"]),
            body_chars=int(row["body_chars"]),
            status=str(row["status"]),
            telegram_message_id=(
                None if row["telegram_message_id"] is None else int(row["telegram_message_id"])
            ),
            attempts=int(row["attempts"]),
            last_error_code=(
                None if row["last_error_code"] is None else str(row["last_error_code"])
            ),
            created_at=None if row["created_at"] is None else int(row["created_at"]),
            delivered_at=None if row["delivered_at"] is None else int(row["delivered_at"]),
            expires_at=None if row["expires_at"] is None else int(row["expires_at"]),
        )


@dataclass(frozen=True, slots=True)
class MediaFileRecord:
    """One ``media_files`` row — metadata only, never bytes."""

    artifact_id: str
    sha256: str
    size_bytes: int
    declared_mime: str | None
    detected_mime: str
    kind: str
    display_name: str | None
    rel_path: str
    state: str
    direction: str
    owner_chat_id: int
    source_update_id: int | None
    ref_count: int
    failure_code: str | None
    created_at: int | None
    expires_at: int | None
    last_sent_at: int | None

    @classmethod
    def from_row(cls, row: RowMapping) -> MediaFileRecord:
        """Build a record from a SQLAlchemy row mapping."""
        return cls(
            artifact_id=str(row["artifact_id"]),
            sha256=str(row["sha256"]),
            size_bytes=int(row["size_bytes"]),
            declared_mime=None if row["declared_mime"] is None else str(row["declared_mime"]),
            detected_mime=str(row["detected_mime"]),
            kind=str(row["kind"]),
            display_name=None if row["display_name"] is None else str(row["display_name"]),
            rel_path=str(row["rel_path"]),
            state=str(row["state"]),
            direction=str(row["direction"]),
            owner_chat_id=int(row["owner_chat_id"]),
            source_update_id=(
                None if row["source_update_id"] is None else int(row["source_update_id"])
            ),
            ref_count=int(row["ref_count"]),
            failure_code=None if row["failure_code"] is None else str(row["failure_code"]),
            created_at=None if row["created_at"] is None else int(row["created_at"]),
            expires_at=None if row["expires_at"] is None else int(row["expires_at"]),
            last_sent_at=None if row["last_sent_at"] is None else int(row["last_sent_at"]),
        )


@dataclass(frozen=True, slots=True)
class MediaFileDraft:
    """The fields a caller supplies to register an artifact (§4.6.2 ``media_files``).

    Validation and MIME detection belong to the media module (P5); storage only
    persists what it is given and refuses an unknown enum via the table CHECK.
    """

    artifact_id: str
    sha256: str
    size_bytes: int
    detected_mime: str
    kind: str
    rel_path: str
    owner_chat_id: int
    direction: str
    created_at: int
    state: str = "ingesting"
    declared_mime: str | None = None
    display_name: str | None = None
    source_update_id: int | None = None
    expires_at: int | None = None


@dataclass(frozen=True, slots=True)
class MediaSendRecord:
    """One ``media_sends`` row — the restart-surviving ``send_file`` dedupe row."""

    send_id: str
    artifact_id: str
    owner_chat_id: int
    status: str
    telegram_message_id: int | None
    attempts: int
    last_error_code: str | None
    caption_sha256: str | None
    caption_chars: int | None
    created_at: int | None
    delivered_at: int | None
    expires_at: int | None
    schema_version: int

    @classmethod
    def from_row(cls, row: RowMapping) -> MediaSendRecord:
        """Build a record from a SQLAlchemy row mapping."""
        return cls(
            send_id=str(row["send_id"]),
            artifact_id=str(row["artifact_id"]),
            owner_chat_id=int(row["owner_chat_id"]),
            status=str(row["status"]),
            telegram_message_id=(
                None if row["telegram_message_id"] is None else int(row["telegram_message_id"])
            ),
            attempts=int(row["attempts"]),
            last_error_code=(
                None if row["last_error_code"] is None else str(row["last_error_code"])
            ),
            caption_sha256=(None if row["caption_sha256"] is None else str(row["caption_sha256"])),
            caption_chars=None if row["caption_chars"] is None else int(row["caption_chars"]),
            created_at=None if row["created_at"] is None else int(row["created_at"]),
            delivered_at=None if row["delivered_at"] is None else int(row["delivered_at"]),
            expires_at=None if row["expires_at"] is None else int(row["expires_at"]),
            schema_version=int(row["schema_version"]),
        )


@dataclass(frozen=True, slots=True)
class PersonaRecord:
    """One ``personas`` row — configuration, not an agent runtime (Q-4.10)."""

    persona_id: str
    slug: str
    display_name: str
    system_prompt: str
    params_json: str
    model_id: str | None
    enabled: bool
    is_default: bool
    created_at: int
    updated_at: int
    schema_version: int

    @classmethod
    def from_row(cls, row: RowMapping) -> PersonaRecord:
        """Build a record from a SQLAlchemy row mapping."""
        return cls(
            persona_id=str(row["persona_id"]),
            slug=str(row["slug"]),
            display_name=str(row["display_name"]),
            system_prompt=str(row["system_prompt"]),
            params_json=str(row["params_json"]),
            model_id=None if row["model_id"] is None else str(row["model_id"]),
            enabled=bool(row["enabled"]),
            is_default=bool(row["is_default"]),
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
            schema_version=int(row["schema_version"]),
        )


@dataclass(frozen=True, slots=True)
class SettingRecord:
    """One ``settings`` row — non-secret runtime state only."""

    key: str
    value_json: str
    updated_at: int
    schema_version: int

    @classmethod
    def from_row(cls, row: RowMapping) -> SettingRecord:
        """Build a record from a SQLAlchemy row mapping."""
        return cls(
            key=str(row["key"]),
            value_json=str(row["value_json"]),
            updated_at=int(row["updated_at"]),
            schema_version=int(row["schema_version"]),
        )


@dataclass(frozen=True, slots=True)
class EventRecord:
    """One ``events`` journal row — ids, counts and a frozen payload, never a body."""

    event_id: str
    name: str
    seq: int
    occurred_at: int
    corr_id: str | None
    causation_id: str | None
    origin_module: str
    payload_json: str
    created_at: int

    @classmethod
    def from_row(cls, row: RowMapping) -> EventRecord:
        """Build a record from a SQLAlchemy row mapping."""
        return cls(
            event_id=str(row["event_id"]),
            name=str(row["name"]),
            seq=int(row["seq"]),
            occurred_at=int(row["occurred_at"]),
            corr_id=None if row["corr_id"] is None else str(row["corr_id"]),
            causation_id=None if row["causation_id"] is None else str(row["causation_id"]),
            origin_module=str(row["origin_module"]),
            payload_json=str(row["payload_json"]),
            created_at=int(row["created_at"]),
        )


@dataclass(frozen=True, slots=True)
class GatewayTokenRecord:
    """One ``gateway_tokens`` row — metadata only; no value column exists."""

    token_id: str
    generation: int
    state: str
    source: str
    issued_at: int
    retired_at: int | None
    note: str | None

    @classmethod
    def from_row(cls, row: RowMapping) -> GatewayTokenRecord:
        """Build a record from a SQLAlchemy row mapping."""
        return cls(
            token_id=str(row["token_id"]),
            generation=int(row["generation"]),
            state=str(row["state"]),
            source=str(row["source"]),
            issued_at=int(row["issued_at"]),
            retired_at=None if row["retired_at"] is None else int(row["retired_at"]),
            note=None if row["note"] is None else str(row["note"]),
        )


# --------------------------------------------------------------------------- #
# Operation results
# --------------------------------------------------------------------------- #

#: Outcomes of an approval admission attempt (§3.9 create/join/replay rules).
ADMISSION_CREATED: Final[str] = "created"
ADMISSION_JOINED: Final[str] = "joined"
ADMISSION_REPLAYED: Final[str] = "replayed"
ADMISSION_REFUSED: Final[str] = "refused"


@dataclass(frozen=True, slots=True)
class Admission:
    """Result of :meth:`ApprovalRepository.create`.

    Attributes:
        outcome: one of ``created``, ``joined``, ``replayed``, ``refused``
            (:data:`ADMISSION_CREATED` …). ``created`` and ``joined`` mean the
            record is ``pending``; ``replayed`` means an existing terminal record
            inside the resolvability window is being reported; ``refused`` means
            the joiner cap was reached and nothing changed.
        record: the record the caller must report, or ``None`` when nothing was
            created or found.
        join_count: current ``join_count`` of the record, 0 when none.
        refusal_code: ``rate_limited`` when ``outcome == "refused"``; otherwise
            ``None`` (§3.13 joiner cap).
    """

    outcome: str
    record: ApprovalRecord | None
    join_count: int = 0
    refusal_code: str | None = None

    @property
    def is_pending(self) -> bool:
        """``True`` when the caller may block on the record."""
        return self.outcome in (ADMISSION_CREATED, ADMISSION_JOINED)


@dataclass(frozen=True, slots=True)
class DecisionOutcome:
    """Result of :meth:`ApprovalRepository.decide`.

    Attributes:
        applied: ``True`` only when this call won the guarded ``UPDATE``
            (``rowcount = 1``). ``False`` means a first tap/expiry already won and
            nothing changed — the double-click case (§3.9 rule 2).
        record: the row after the attempt, or ``None`` when the id is unknown.
        previous_state: the state observed before the attempt, or ``None``.
    """

    applied: bool
    record: ApprovalRecord | None = None
    previous_state: str | None = None


@dataclass(frozen=True, slots=True)
class AnswerOutcome:
    """Result of :meth:`QuestionRepository.answer` (first answer wins, §3.10)."""

    applied: bool
    record: QuestionRecord | None = None
    previous_state: str | None = None


@dataclass(frozen=True, slots=True)
class DeliveryMark:
    """Result of a delivery marking attempt (§3.9 rule 4, §3.15 at-most-once).

    Attributes:
        first: ``True`` when this call set ``delivered_at`` (``rowcount = 1``);
            later reads inside the window report ``delivery: "repeat"``.
        known: ``False`` when the id does not exist.
    """

    first: bool
    known: bool


@dataclass(frozen=True, slots=True)
class SendReservation:
    """Result of :meth:`MediaRepository.reserve_send`.

    Attributes:
        send_id: the record to report — a new one, or the live one already present.
        deduplicated: ``True`` when an existing live row was reused and nothing may
            be uploaded again (§3.7.5, §3.15).
        attempts: attempts recorded on the row (0 for a fresh reservation).
    """

    send_id: str
    deduplicated: bool
    attempts: int


@dataclass(frozen=True, slots=True)
class NotificationReservation:
    """Result of :meth:`NotificationRepository.reserve` (Q-4.6 dedupe rule).

    Attributes:
        notification_id: the record to report.
        deduplicated: ``True`` when a live row with the same
            ``(dedupe_key, owner_chat_id)`` was found and nothing must be sent again.
        attempts: attempts recorded on the row, including the queued attempt.
    """

    notification_id: str
    deduplicated: bool
    attempts: int


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    """Counts produced by the startup repair pass (§4.6.3, frozen order 1–9).

    Every field is the number of rows changed, so ``app.started`` can audit the
    pass without reading any body. The WAL checkpoint is deliberately absent: it
    happens on shutdown, not on start (§4.6.3 row 9).
    """

    approvals_expired: int = 0
    approvals_revoked: int = 0
    questions_revoked: int = 0
    approvals_card_failed: int = 0
    questions_card_failed: int = 0
    notifications_failed: int = 0
    sends_failed: int = 0
    audit_requeued: int = 0
    events_pruned: int = 0
    media_refs_cleared: int = 0
    steps: tuple[str, ...] = field(default_factory=tuple)


__all__ = [
    "ADMISSION_CREATED",
    "ADMISSION_JOINED",
    "ADMISSION_REFUSED",
    "ADMISSION_REPLAYED",
    "Admission",
    "AnswerOutcome",
    "ApprovalRecord",
    "DecisionOutcome",
    "DeliveryMark",
    "EventRecord",
    "GatewayTokenRecord",
    "MediaFileDraft",
    "MediaFileRecord",
    "MediaSendRecord",
    "NotificationRecord",
    "NotificationReservation",
    "PersonaRecord",
    "QuestionRecord",
    "ReconciliationReport",
    "SendReservation",
    "SettingRecord",
    "UserRecord",
]
