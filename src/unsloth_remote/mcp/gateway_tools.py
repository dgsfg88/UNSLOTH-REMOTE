"""The seven gateway tools: validation, blocking, pending and error mapping (P4-9/P7-8).

This is the whole of what a Studio agent can do to its owner, and it is deliberately
narrow (§1.1, §3.5, ADR-002 §3, ADR-004): notify, request an approval, wait for one, ask
a question, send a stored artifact, read a status snapshot, and — v1.1 — ask the media
resolver to ingest one regular file inside an owner-configured workspace root and send
that artifact. There is no shell, no URL, no glob, no model control and no training
control in this module, and the only outbound calls are the injected ports of
:class:`GatewayServices`. ``send_workspace_file`` forwards a path string to
``services.workspace.ingest``; this module itself never opens, resolves or lists a
file.

Contract points that are load-bearing, and where each is implemented:

* **Exact-action binding** — ``action_fingerprint = sha256(canonical_json({action,
  summary, details, risk}))`` is computed over the four sanitised strings that are
  rendered on the card, so any material change produces a new fingerprint and a new
  card (§3.7.2, TM-76).
* **Card budget (B-1)** — the rendered card is measured, never truncated; overflow is
  ``invalid_argument`` naming the field to shorten (§3.5, §3.6.3).
* **Secret-shape scan (B-2)** — every user-visible string is scanned *before* anything
  is sent or stored; a hit refuses the whole call (§3.16).
* **Blocking and pending** — ``effective_wait = max(2, clamp(timeout_s, 5, 240) - 5)``;
  a budget that runs out returns a normal ``pending`` result with the id, never an
  error and never a transport failure (§3.8, §3.11).
* **One window (H-1)** — decisions are reportable only inside
  ``terminal_at + approval_replay_window_s``; past it the answer is
  ``unknown_approval``/``unknown_question``, byte-identical to an id that never
  existed.
* **Joiners (L-6)** — a concurrent call reusing a pending fingerprint joins the same
  record (no second card) up to ``max_joiners_per_approval``; beyond it,
  ``rate_limited``.
* **Storage authority (P7-4c, P7-4g)** — approval and question records, fingerprint
  reuse, the one-window rule, first decision/answer, revocation, delivery marks and
  the durable pending/card-volume counts all live in
  ``ApprovalService``/``QuestionService`` over SQLite; this layer builds the
  sanitised draft, calls ``open``/``get``/``wait``/``claim_delivery``/``revoke`` and
  enforces the pending caps (§3.13) and rolling-hour card budget (M-2, SR-28) from
  ``pending_count``/``created_since``. :class:`GatewayState` keeps only the
  process-local request-rate windows, the blocking-wait permit, the dedupe caches
  and non-authoritative pending counters (UI hints for ``get_status``).
* **No oracle** — every error is a §3.14.2 sentence of at most 300 characters with no
  token, path, exception class, stack trace or upstream body.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import re
from collections.abc import Awaitable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, TypeVar

from unsloth_remote.config import GatewaySettings
from unsloth_remote.errors import (
    GATEWAY_CODES,
    ToolError,
    UnslothRemoteError,
    error_for,
    gateway_code_for,
    to_tool_error,
)
from unsloth_remote.monitoring.clock import SystemClock
from unsloth_remote.monitoring.ids import SystemIdGenerator
from unsloth_remote.monitoring.logging import ComponentLogger, get_logger
from unsloth_remote.ports import (
    ArtifactState,
    Clock,
    Decision,
    DeliveryStatus,
    IdGenerator,
    IdKind,
    MediaKind,
    MediaRecord,
    NotifyLevel,
    NotifyReceipt,
    NotifyRequest,
    Origin,
    RiskLevel,
)
from unsloth_remote.security import (
    ApprovalDraft,
    ApprovalOpened,
    QuestionDraft,
    QuestionOpened,
)
from unsloth_remote.storage import ApprovalRecord as ApprovalRow
from unsloth_remote.storage import QuestionRecord as QuestionRow

from . import catalog, text
from .services import GatewayServices
from .state import GatewayState

__all__ = [
    "ANSWER_TEXT_MAX",
    "GatewayArgumentError",
    "GatewayRuntime",
    "SecretShapedError",
    "ToolFailure",
    "ToolResult",
    "UnknownToolError",
    "model_facing_sentence",
]

_LOG: Final[ComponentLogger] = get_logger("mcp")

#: ``apr_``/``qst_`` shapes (§3.6.2). Validated before any lookup.
_APPROVAL_ID_RE: Final[re.Pattern[str]] = re.compile(r"^apr_[0-9a-f]{16}$")
_QUESTION_ID_RE: Final[re.Pattern[str]] = re.compile(r"^qst_[0-9a-f]{16}$")

#: ``art_`` shape (M-3, >= 128 bits). Validated with **zero** filesystem access.
_ARTIFACT_ID_RE: Final[re.Pattern[str]] = re.compile(r"^art_[A-Za-z0-9_-]{22,40}$")

_LEVELS: Final[tuple[str, ...]] = tuple(level.value for level in NotifyLevel)
_RISKS: Final[tuple[str, ...]] = tuple(risk.value for risk in RiskLevel)
_KINDS: Final[tuple[str, ...]] = tuple(kind.value for kind in MediaKind)

#: Schema maxima that §3.7 freezes independently of the settings block.
_MESSAGE_MAX: Final[int] = 4000
_ACTION_MAX: Final[int] = 120
_SUMMARY_MAX: Final[int] = 1200
_DETAILS_MAX: Final[int] = 2400
_TASK_ID_MAX: Final[int] = 64
_DEDUPE_KEY_MAX: Final[int] = 128
_QUESTION_MAX: Final[int] = 2000
_OPTION_MAX: Final[int] = 200
_CAPTION_MAX: Final[int] = 1000
_ARTIFACT_ID_MAX: Final[int] = 64
_PATH_MAX: Final[int] = 4096

#: §3.7.7 frozen table: exact model-facing messages for ``send_workspace_file``.
#: Constant sentences only — no path, token, chat id, body or exception text.
_WORKSPACE_MESSAGES: Final[dict[str, str]] = {
    "workspace_root_not_configured": (
        "Error: no workspace root is configured or usable. Ask the owner to set "
        "media.workspace_roots; do not retry."
    ),
    "workspace_path_not_found": (
        "Error: the workspace file was not found. Check the path inside the configured "
        "root; do not retry."
    ),
    "workspace_path_outside_root": (
        "Error: the path is outside the configured workspace roots. Use only files inside "
        "them; do not retry."
    ),
    "workspace_path_ambiguous": (
        "Error: a relative path is ambiguous with multiple workspace roots. Pass an "
        "absolute path; do not retry."
    ),
    "workspace_path_not_regular": (
        "Error: the workspace path is not a regular file. Pass a file, not a directory or device."
    ),
    "workspace_path_symlink": (
        "Error: the workspace path is a link or reparse point. Pass the real file path; "
        "do not retry."
    ),
    "media_too_large": (
        "Error: the file is too large for media ingress. Use a smaller file; do not retry."
    ),
    "media_type_rejected": "Error: that file type is not accepted. Use a supported media type.",
    "media_quota_exceeded": (
        "Error: the media store quota is full. Retry after 60s or free space."
    ),
    "media_disk_full": "Error: not enough disk space; nothing was stored. Retry after 60s.",
    "storage_busy": "Error: storage is busy. Retry after 5s.",
    "telegram_unavailable": (
        "Error: Telegram is not reachable; nothing was delivered. Retry after 5s."
    ),
    "telegram_rejected": (
        "Error: Telegram rejected the upload; the owner must restart the bot. Do not retry."
    ),
    "telegram_too_large": (
        "Error: the file exceeds Telegram's upload limit. Do not retry; tell the owner."
    ),
}

#: §3.7.7 frozen ``next_action`` sentences (constant, <= 300 chars, no path/token/body).
_WORKSPACE_NEXT_ACTIONS: Final[dict[str, str]] = {
    "workspace_root_not_configured": (
        "Ask the owner to create a workspace root or configure `media.workspace_roots`."
    ),
    "workspace_path_not_found": ("Check the path inside the configured workspace; do not guess."),
    "workspace_path_outside_root": (
        "Use only a regular file inside a configured workspace root; do not retry."
    ),
    "workspace_path_ambiguous": ("Pass an absolute path, or configure exactly one workspace root."),
    "workspace_path_not_regular": ("Pass a regular file path, not a directory or device."),
    "workspace_path_symlink": (
        "Pass the real file path; links, junctions and reparse points are refused."
    ),
    "media_too_large": "Use a smaller file within `media.max_upload_bytes`.",
    "media_type_rejected": "Use a supported media type detected by content.",
    "media_quota_exceeded": "Wait for cleanup or free media quota, then retry once.",
    "media_disk_full": "Free disk space, then retry once.",
    "storage_busy": "Retry after 5s; if `artifact_id` is present call `send_file` instead.",
    "telegram_unavailable": (
        "Retry `send_file` with the returned `artifact_id` after 5s; do not re-ingest."
    ),
    "telegram_rejected": (
        "Do not retry; tell the owner to restart the bot; the `artifact_id` may be sent "
        "later via `send_file`."
    ),
    "telegram_too_large": ("Do not retry this file; tell the owner it exceeds the upload limit."),
}

#: Generic gateway codes that can still surface on ``send_workspace_file`` (§3.7.7).
_GENERIC_NEXT_ACTIONS: Final[dict[str, str]] = {
    "invalid_argument": "Correct the argument and call again.",
    "rate_limited": "Wait for retry_after_s, then call again once.",
    "pending_limit_reached": "Wait for pending requests to finish, then call again.",
    "gateway_shutting_down": "Wait for the gateway to restart, then call again.",
    "internal": "Retry once; if it repeats, tell the owner.",
}

#: §3.7.7 fixed retry hints for the retryable workspace/send codes.
_WORKSPACE_RETRY_AFTER: Final[dict[str, int]] = {
    "media_quota_exceeded": 60,
    "media_disk_full": 60,
    "storage_busy": 5,
    "telegram_unavailable": 5,
}

#: Owner free text is capped at 4000 characters in the result (M-10).
ANSWER_TEXT_MAX: Final[int] = 4000

#: How much of the owner's reply is quoted in the model-facing text block (§3.6.1 rule 7).
_ANSWER_QUOTE: Final[int] = text.ANSWER_QUOTE_CHARS

#: How much of an owner's optional rejection reason travels back (§3.7.2).
_REASON_MAX: Final[int] = 500

#: Joiner refusal hint (§3.7.2): the existing record is untouched, retry later.
_JOINER_RETRY_S: Final[int] = 30

#: Pending-cap hint (§3.13).
_PENDING_RETRY_S: Final[int] = 30

#: Rolling-hour window of the shared interactive-card budget (M-2, §3.13).
_CARD_WINDOW_S: Final[int] = 3600

#: Fixed retry hint when the durable rolling-hour card budget is exhausted (M-2).
#: The services expose only ``created_since`` counts, not the oldest ``created_at``, so
#: the exact time until a slot frees is unknown; 60 s is a positive, conservative
#: estimate that stops the model looping while the next card ages out of the hour.
_CARD_BUDGET_RETRY_S: Final[int] = 60

#: ``notify_user`` is a bounded send, not a wait (§3.5).
_NOTIFY_BUDGET_S: Final[float] = 2.0

_T = TypeVar("_T")


# --------------------------------------------------------------------------- #
# Result and failure carriers
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ToolResult:
    """One tool call result, before it becomes a ``CallToolResult`` (§3.6.1).

    Attributes:
        text: the model-facing one-line summary. Its first word is one of
            ``Approved.``/``Denied.``/``Expired.``/``Pending.``/``Delivered.``/
            ``Queued.``/``Answered.``/``Status.``/``Error:``, it is under 2 KiB and it
            never contains a token, a path or a stack trace.
        structured: the machine truth (``structuredContent``). It always agrees with
            ``text``.
        is_error: ``True`` **only** when nothing was delivered and nothing can be
            concluded. ``pending``/``denied``/``expired`` are normal outcomes.

    Failure modes: none.
    """

    text: str
    structured: Mapping[str, Any] = field(default_factory=dict)
    is_error: bool = False


class UnknownToolError(Exception):
    """A ``tools/call`` named a tool outside the closed seven (§3.5, §3.16).

    The server maps it to JSON-RPC ``-32602`` and audits ``outcome=rejected``; it never
    becomes an ``isError`` result, because the model must not be able to probe for
    extra tools.
    """

    def __init__(self, name: str) -> None:
        """Store the rejected name (a name, never a body). Failure modes: none."""
        super().__init__(f"unknown tool {name!r}")
        self.name = name


class GatewayArgumentError(Exception):
    """A schema violation detected before dispatch (§3.14.2 ``invalid_argument``)."""

    def __init__(self, field_name: str, constraint: str) -> None:
        """Store the offending field and the human-readable constraint. Never raises."""
        super().__init__(f"{field_name}: {constraint}")
        self.field_name = field_name
        self.constraint = constraint


class SecretShapedError(Exception):
    """An outbound string looked like a credential (B-2)."""

    def __init__(self, field_name: str, pattern: str) -> None:
        """Store the field and the *rule name* — never the matched value. Never raises."""
        super().__init__(f"{field_name}: secret-shaped content ({pattern})")
        self.field_name = field_name
        self.pattern = pattern


class ToolFailure(Exception):
    """A mapped §3.14.2 tool-level failure that becomes ``isError: true``.

    Attributes:
        code: a §3.14.2 code.
        retry_after_s: the wait hint for the retryable codes.
        field_name / constraint: for the ``invalid_argument`` sentence.
        extra: additional top-level ``structuredContent`` fields (ids only, never
            bodies).
        error_extra: v1.1 fields merged into ``structuredContent.error`` itself
            (``send_workspace_file`` carries ``next_action`` and, after ingest,
            ``artifact_id``/``sha256``/``size_bytes`` there, never at top level).
        audit_refs: ids/digests the audit row may carry even on a failure (for an
            egress failure after ingest: ``artifact_id``/``sha256``/``size_bytes``).
        include_null_retry: emit ``retry_after_s: null`` when not retryable (§3.7.7).
        sentence: exact frozen model-facing sentence, bypassing the generic map.

    Failure modes: none.
    """

    def __init__(
        self,
        code: str,
        *,
        retry_after_s: int | None = None,
        field_name: str | None = None,
        constraint: str | None = None,
        extra: Mapping[str, Any] | None = None,
        error_extra: Mapping[str, Any] | None = None,
        audit_refs: Mapping[str, Any] | None = None,
        include_null_retry: bool = False,
        sentence: str | None = None,
    ) -> None:
        """Build the failure (see the class docstring). Never raises."""
        super().__init__(code)
        self.code = code
        self.retry_after_s = retry_after_s
        self.field_name = field_name
        self.constraint = constraint
        self.extra: dict[str, Any] = dict(extra or {})
        self.error_extra: dict[str, Any] = dict(error_extra or {})
        self.audit_refs: dict[str, Any] = dict(audit_refs or {})
        self.include_null_retry = include_null_retry
        self.sentence = sentence


# --------------------------------------------------------------------------- #
# Model-facing sentences (§3.14.2). Fixed patterns, no untrusted interpolation.
# --------------------------------------------------------------------------- #


def model_facing_sentence(
    code: str,
    *,
    retry_after_s: int | None = None,
    field_name: str | None = None,
    constraint: str | None = None,
) -> str:
    """Render the frozen §3.14.2 sentence for one tool-level code.

    Inputs: the code plus the optional retry hint and the offending field/constraint.
    Outputs: one actionable sentence starting with ``Error:`` and at most 300
    characters (it passes through the shared sanitising renderer, which also masks a
    leaked credential shape).
    Failure modes: none; an unknown code falls back to the ``internal`` sentence.
    """
    retry = f"{int(retry_after_s)}s" if retry_after_s is not None else "a few seconds"
    field_name = field_name or "the argument"
    reason = constraint or "the value does not satisfy the schema"
    sentences = {
        "invalid_argument": (
            f"Error: invalid argument '{field_name}': {reason}. Correct it and call again."
        ),
        "rate_limited": f"Error: rate limited; retry after {retry}. Do not loop.",
        "pending_limit_reached": f"Error: too many pending requests; retry after {retry}.",
        "telegram_unavailable": (
            "Error: Telegram is not reachable; nothing was delivered. "
            "Retry once, then tell the owner at the PC."
        ),
        "telegram_rejected": (
            "Error: Telegram rejected the message; the owner must start the bot again. "
            "Do not retry."
        ),
        "unknown_approval": (
            "Error: unknown or already closed approval id. Request a new approval; "
            "do not retry this id."
        ),
        "unknown_question": (
            "Error: unknown or closed question id. Ask again without question_id."
        ),
        "artifact_missing": "Error: artifact not found. Do not guess ids.",
        "artifact_not_ready": f"Error: artifact is not ready; retry after {retry}.",
        "artifact_too_large": ("Error: artifact is larger than the egress limit. Do not retry."),
        "artifact_checksum_mismatch": (
            "Error: artifact failed its integrity check and was not sent. Report this to the owner."
        ),
        "gateway_shutting_down": f"Error: the gateway is restarting; retry in {retry}.",
        "internal": ("Error: internal gateway error. Retry once; if it repeats, tell the owner."),
    }
    return sentences.get(code, sentences["internal"])


def _failure(code: str, **kwargs: Any) -> ToolResult:
    """Build the ``isError: true`` result for one §3.14.2 code.

    Inputs: the code and the optional ``retry_after_s``/``field_name``/``constraint``
    arguments of :func:`model_facing_sentence`, an optional ``extra`` mapping merged
    into ``structuredContent`` beside ``error``, an optional ``error_extra`` mapping
    merged **into** ``structuredContent.error`` (v1.1 workspace envelope), an optional
    ``sentence`` override and ``include_null_retry`` to emit ``retry_after_s: null``.
    Outputs: a :class:`ToolResult` whose text is the frozen sentence and whose
    ``structuredContent.error`` carries ``code``/``message``/``retryable`` plus
    ``retry_after_s`` when known.
    Failure modes: none; a sentence is always produced (§3.6.1 rule 2).
    """
    extra = kwargs.pop("extra", None)
    error_extra = kwargs.pop("error_extra", None)
    include_null_retry = bool(kwargs.pop("include_null_retry", False))
    sentence_override = kwargs.pop("sentence", None)
    retry_after_s = kwargs.get("retry_after_s")
    resolved = code if code in GATEWAY_CODES else (gateway_code_for(code) or "internal")
    sentence = sentence_override or model_facing_sentence(
        resolved,
        retry_after_s=retry_after_s,
        field_name=kwargs.get("field_name"),
        constraint=kwargs.get("constraint"),
    )
    error = error_for(
        resolved,
        field=kwargs.get("field_name"),
        retry_after_s=retry_after_s,
        user_message=sentence,
    )
    tool_error: ToolError = to_tool_error(error)
    payload: dict[str, Any] = {
        "code": tool_error.code,
        "message": tool_error.message,
        "retryable": tool_error.retryable,
    }
    if tool_error.retry_after_s is not None:
        payload["retry_after_s"] = int(tool_error.retry_after_s)
    elif include_null_retry:
        payload["retry_after_s"] = None
    if error_extra:
        payload.update(error_extra)
    structured: dict[str, Any] = {"error": payload}
    if extra:
        structured.update(extra)
    return ToolResult(text=tool_error.message, structured=structured, is_error=True)


def _next_action_for(code: str) -> str:
    """Return the constant v1.1 ``next_action`` for a workspace-tool error code."""
    return (
        _WORKSPACE_NEXT_ACTIONS.get(code)
        or _GENERIC_NEXT_ACTIONS.get(code)
        or _GENERIC_NEXT_ACTIONS["internal"]
    )


def _workspace_failure(
    code: str,
    *,
    artifact_id: str | None = None,
    sha256: str | None = None,
    size_bytes: int | None = None,
    retry_after_s: int | None = None,
    field_name: str | None = None,
    constraint: str | None = None,
) -> ToolFailure:
    """Build the §3.7.7 ``send_workspace_file`` error envelope as a ``ToolFailure``.

    Inputs: a §3.14.2/§3.7.7 code, optional artifact metadata only when the file was
    already ingested and ``ready``, and optional ``invalid_argument`` field/constraint.
    Outputs: a :class:`ToolFailure` whose ``error_extra`` carries ``next_action`` (and
    ``artifact_id``/``sha256``/``size_bytes`` after ingest) inside
    ``structuredContent.error``; ``include_null_retry`` makes ``retry_after_s`` explicit
    ``null`` when the code is terminal. The message and next action are fixed constants
    with no path, token, chat id, body or exception text.
    Failure modes: none.
    """
    resolved = code if code in GATEWAY_CODES else _mapped_code(code)
    message = _WORKSPACE_MESSAGES.get(resolved)
    if message is None:
        message = model_facing_sentence(
            resolved,
            retry_after_s=retry_after_s,
            field_name=field_name,
            constraint=constraint,
        )
    if resolved in _WORKSPACE_RETRY_AFTER:
        retry_after_s = _WORKSPACE_RETRY_AFTER[resolved]
    error_extra: dict[str, Any] = {"next_action": _next_action_for(resolved)}
    audit_refs: dict[str, Any] = {}
    if artifact_id is not None:
        error_extra["artifact_id"] = artifact_id
        audit_refs["artifact_id"] = artifact_id
        if sha256 is not None:
            error_extra["sha256"] = sha256
            audit_refs["sha256"] = sha256
        if size_bytes is not None:
            error_extra["size_bytes"] = int(size_bytes)
            audit_refs["size_bytes"] = int(size_bytes)
    return ToolFailure(
        resolved,
        retry_after_s=retry_after_s,
        field_name=field_name,
        constraint=constraint,
        error_extra=error_extra,
        audit_refs=audit_refs,
        include_null_retry=True,
        sentence=message,
    )


def _failure_from_tool_failure(exc: ToolFailure, *, workspace_tool: bool) -> ToolResult:
    """Render one :class:`ToolFailure` into the frozen result envelope.

    Inputs: the failure and whether the call was ``send_workspace_file`` (which adds
    the v1.1 ``next_action``/``retry_after_s: null`` extension even for generic codes).
    Outputs: the :class:`ToolResult`.
    Failure modes: none.
    """
    error_extra = dict(exc.error_extra)
    include_null = exc.include_null_retry
    if workspace_tool and not include_null:
        error_extra.setdefault("next_action", _next_action_for(exc.code))
        include_null = True
    return _failure(
        exc.code,
        retry_after_s=exc.retry_after_s,
        field_name=exc.field_name,
        constraint=exc.constraint,
        extra=exc.extra,
        error_extra=error_extra or None,
        include_null_retry=include_null,
        sentence=exc.sentence,
    )


# --------------------------------------------------------------------------- #
# Argument validation — flat schemas, strict types, every violation named
# --------------------------------------------------------------------------- #


class _Args:
    """A strict reader over one raw ``tools/call`` argument object.

    Every accessor validates the JSON type explicitly (``True`` is not an ``int``,
    ``"5"`` is not an ``int``) and raises :class:`GatewayArgumentError` naming the
    field, because §3.7.2 requires the model to be told which argument to fix.
    """

    __slots__ = ("raw",)

    def __init__(self, raw: Mapping[str, Any]) -> None:
        """Wrap the raw argument object. Failure modes: none."""
        self.raw = raw

    def has(self, field_name: str) -> bool:
        """Report whether the caller supplied ``field_name``. Never raises."""
        return field_name in self.raw

    def reject_unknown(self, allowed: frozenset[str]) -> None:
        """Refuse any field outside ``allowed`` (``additionalProperties: false``).

        Inputs: the permitted field names. Outputs: ``None`` when the object is clean.
        Failure modes: :class:`GatewayArgumentError` naming the first unknown field.
        """
        unknown = sorted(set(self.raw) - allowed)
        if unknown:
            raise GatewayArgumentError(unknown[0], "unknown field; remove it and call again")

    def string(
        self,
        field_name: str,
        *,
        required: bool,
        min_len: int = 0,
        max_len: int,
    ) -> str | None:
        """Read an optional/required string with length bounds.

        Inputs: the field name, whether it is required and its bounds.
        Outputs: the value, or ``None`` when absent and optional.
        Failure modes: :class:`GatewayArgumentError` for a wrong type or a length
        violation — never a silent coercion of a number or a bool.
        """
        if field_name not in self.raw:
            if required:
                raise GatewayArgumentError(field_name, "is required")
            return None
        value = self.raw[field_name]
        if not isinstance(value, str) or isinstance(value, bool):
            raise GatewayArgumentError(field_name, "must be a string")
        if len(value) < min_len:
            raise GatewayArgumentError(field_name, f"must be at least {min_len} characters")
        if len(value) > max_len:
            raise GatewayArgumentError(field_name, f"must be at most {max_len} characters")
        return value

    def enum(self, field_name: str, allowed: Sequence[str], *, default: str) -> str:
        """Read a closed-enum string with a default.

        Inputs: the field name, the permitted values and the default.
        Outputs: the value, or ``default`` when absent.
        Failure modes: :class:`GatewayArgumentError` naming the field for anything
        outside the enum.
        """
        if field_name not in self.raw:
            return default
        value = self.raw[field_name]
        if not isinstance(value, str) or value not in allowed:
            raise GatewayArgumentError(field_name, f"must be one of: {', '.join(allowed)}")
        return value

    def boolean(self, field_name: str, *, default: bool) -> bool:
        """Read a JSON boolean with a default.

        Inputs: the field name and the default. Outputs: the value. Failure modes:
        :class:`GatewayArgumentError` for a non-boolean (``1`` is not ``true``).
        """
        if field_name not in self.raw:
            return default
        value = self.raw[field_name]
        if not isinstance(value, bool):
            raise GatewayArgumentError(field_name, "must be a boolean")
        return value

    def timeout(self, field_name: str, *, default: int, maximum: int) -> tuple[int, bool]:
        """Read ``timeout_s``, clamping values above the maximum (§3.7.2).

        Inputs: the field name, the default and ``gateway.block_max_s``.
        Outputs: ``(seconds, clamped)``. A value above the maximum is clamped and
        flagged rather than refused, exactly as the frozen description states; a value
        below 5 is a schema violation.
        Failure modes: :class:`GatewayArgumentError` for a wrong type or a value < 5.
        """
        if field_name not in self.raw:
            return default, False
        value = self.raw[field_name]
        if isinstance(value, bool) or not isinstance(value, int):
            raise GatewayArgumentError(field_name, "must be an integer")
        if value < 5:
            raise GatewayArgumentError(field_name, "must be at least 5")
        if value > maximum:
            return int(maximum), True
        return int(value), False

    def pattern(self, field_name: str, pattern: re.Pattern[str], *, max_len: int = 64) -> str:
        """Read a required string that must match a frozen id pattern.

        Inputs: the field name, the compiled pattern and the length cap.
        Outputs: the value.
        Failure modes: :class:`GatewayArgumentError` naming the field; no lookup and no
        filesystem access happens for a value that fails here.
        """
        value = self.string(field_name, required=True, min_len=1, max_len=max_len)
        if value is None:  # pragma: no cover - required=True raises instead
            raise GatewayArgumentError(field_name, "is required")
        if pattern.match(value) is None:
            raise GatewayArgumentError(field_name, "has the wrong id format")
        return value

    def string_list(
        self,
        field_name: str,
        *,
        min_items: int,
        max_items: int,
        max_len: int,
    ) -> tuple[str, ...] | None:
        """Read an optional list of bounded strings (``ask_user.options``).

        Inputs: the field name and the item count/length bounds.
        Outputs: the tuple of values, or ``None`` when absent.
        Failure modes: :class:`GatewayArgumentError` naming the field for a wrong
        container type, an out-of-range count or a bad item.
        """
        if field_name not in self.raw:
            return None
        value = self.raw[field_name]
        if not isinstance(value, list):
            raise GatewayArgumentError(field_name, "must be an array of strings")
        if len(value) < min_items:
            raise GatewayArgumentError(field_name, f"must have at least {min_items} items")
        if len(value) > max_items:
            raise GatewayArgumentError(field_name, f"must have at most {max_items} items")
        items: list[str] = []
        for item in value:
            if not isinstance(item, str) or isinstance(item, bool):
                raise GatewayArgumentError(field_name, "must be an array of strings")
            if not 1 <= len(item) <= max_len:
                raise GatewayArgumentError(field_name, f"each item must be 1-{max_len} characters")
            items.append(item)
        return tuple(items)


# --------------------------------------------------------------------------- #
# The runtime
# --------------------------------------------------------------------------- #


class GatewayRuntime:
    """Execute the seven frozen tools against the injected ports (§3.5, §3.18).

    Args:
        settings: the ``gateway.*`` block (caps, windows, TTLs, budgets).
        services: the injected ports plus the owner chat id.
        clock: the process clock. Defaults to :class:`SystemClock`.
        ids: the shared id generator. Defaults to :class:`SystemIdGenerator`.
        state: the record/limit store. Defaults to a fresh :class:`GatewayState`.
        audit: optional audit hook ``(event, fields) -> None``. Everything it receives
            is an id, an enum, a count or a digest — never a body, a token or a path.
        logger: an optional component logger; the module logger is used by default.

    Failure modes: none at construction. :meth:`call_tool` never raises for a domain
    outcome; it raises :class:`UnknownToolError` for a name outside the closed seven
    (JSON-RPC ``-32602``) and propagates :class:`asyncio.CancelledError` untouched.
    """

    def __init__(
        self,
        *,
        settings: GatewaySettings,
        services: GatewayServices,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
        state: GatewayState | None = None,
        audit: Any = None,
        logger: ComponentLogger | None = None,
    ) -> None:
        """Build the runtime (see the class docstring). Failure modes: none."""
        self._settings = settings
        self._services = services
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._ids: IdGenerator = ids if ids is not None else SystemIdGenerator()
        self._state = state if state is not None else GatewayState(settings, self._clock)
        self._audit = audit
        self._log = logger if logger is not None else _LOG
        self._shutdown = asyncio.Event()
        #: Pending ids this process counted in ``state.counters`` (volume hints only).
        self._counted_approvals: set[str] = set()
        self._counted_questions: set[str] = set()
        #: Last observed join_count per approval id, for the audit row (L-6).
        self._join_counts: dict[str, int] = {}

    # -- lifecycle ---------------------------------------------------------- #

    @property
    def state(self) -> GatewayState:
        """The process-local store (rate windows, wait permit, UI-hint counters)."""
        return self._state

    def attach_audit(self, audit: Any) -> None:
        """Install or replace the audit hook used by every subsequent event.

        Inputs: an optional ``(event, fields) -> None`` callable, or ``None`` to detach.
        Outputs: ``None``. This is what lets a server that was handed a pre-built
        runtime still route events to its own sink; the hook never sees a token, body
        or path, and a hook failure is swallowed in :meth:`_emit`.
        Failure modes: none.
        """
        self._audit = audit

    @property
    def shutting_down(self) -> bool:
        """``True`` once shutdown began; blocked calls then return ``pending`` fast."""
        return self._shutdown.is_set()

    def begin_shutdown(self) -> None:
        """Tell every blocked call to return ``pending`` within ~2 s (§3.2.2).

        Inputs: none. Outputs: ``None``. Failure modes: none; idempotent.
        """
        self._shutdown.set()

    def reset_shutdown(self) -> None:
        """Clear the shutdown flag (tests and a hot restart). Never raises."""
        self._shutdown.clear()

    async def revoke_pending(self, *, reason: str = "token_rotated") -> int:
        """Expire every pending approval and question through the services (H-3).

        Inputs: the frozen expiry reason (``token_rotated`` or ``undeliverable``).
        Outputs: how many records were expired.
        Failure modes: propagates mapped service/storage errors; a service expires its
        rows and wakes blocked waiters before returning, so a failure cannot leave an
        answerable decision behind. Call sites must ``await`` this method (see
        ``docs/MCP_TOOLS.md`` §8.7).
        """
        expired = await self._services.approval.revoke(reason=reason)
        expired += await self._services.question.revoke(reason=reason)
        self._state.counters.approvals = 0
        self._state.counters.questions = 0
        self._counted_approvals.clear()
        self._counted_questions.clear()
        return expired

    # -- dispatch ----------------------------------------------------------- #

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any],
        *,
        session_id: str | None = None,
        token_id: str | None = None,
    ) -> ToolResult:
        """Validate, dispatch and audit one ``tools/call``.

        Args:
            name: the tool name as sent by Studio.
            arguments: the raw JSON arguments object.
            session_id: ``Mcp-Session-Id``, for audit correlation only (§3.12).
            token_id: the ``tok_`` id of the presented token, never the token.

        Returns:
            A :class:`ToolResult`; ``is_error`` is ``True`` only when nothing was
            delivered and nothing can be concluded.
        Failure modes: raises :class:`UnknownToolError` for a name outside §3.5 (the
        server turns that into ``-32602``); propagates :class:`asyncio.CancelledError`.
        Every other failure becomes a mapped ``Error:`` result.
        """
        if name not in catalog.TOOL_NAMES:
            self._emit(
                "gateway.call.rejected",
                {
                    "tool": name,
                    "token_id": token_id,
                    "outcome": "rejected",
                    "error_code": "invalid_argument",
                },
            )
            raise UnknownToolError(name)

        started = self._clock.monotonic()
        digest = _arguments_digest(arguments)
        workspace_tool = name == "send_workspace_file"
        try:
            if not isinstance(arguments, Mapping):
                raise GatewayArgumentError("arguments", "must be a JSON object")
            retry = self._state.check_tool_rate(name, started)
            if retry is not None:
                raise ToolFailure("rate_limited", retry_after_s=retry)
            handler = _HANDLERS[name]
            result = await handler(
                self, _Args(arguments), _origin=self._origin(session_id, token_id)
            )
        except GatewayArgumentError as exc:
            self._audit_call(name, token_id, "rejected", "invalid_argument", started, digest)
            if workspace_tool:
                return _failure_from_tool_failure(
                    _workspace_failure(
                        "invalid_argument",
                        field_name=exc.field_name,
                        constraint=exc.constraint,
                    ),
                    workspace_tool=True,
                )
            return _failure(
                "invalid_argument",
                field_name=exc.field_name,
                constraint=exc.constraint,
            )
        except SecretShapedError as exc:
            self._emit(
                "gateway.secret_shaped_content",
                {
                    "tool": name,
                    "token_id": token_id,
                    "outcome": "rejected",
                    "error_code": "invalid_argument",
                    "field": exc.field_name,
                    "pattern": exc.pattern,
                },
            )
            self._audit_call(name, token_id, "rejected", "invalid_argument", started, digest)
            if workspace_tool:
                return _failure_from_tool_failure(
                    _workspace_failure(
                        "invalid_argument",
                        field_name=exc.field_name,
                        constraint="that looks like a credential; remove it and call again",
                    ),
                    workspace_tool=True,
                )
            return _failure(
                "invalid_argument",
                field_name=exc.field_name,
                constraint="that looks like a credential; remove it and call again",
            )
        except ToolFailure as exc:
            self._audit_call(
                name,
                token_id,
                "rejected",
                exc.code,
                started,
                digest,
                exc.audit_refs or None,
            )
            return _failure_from_tool_failure(exc, workspace_tool=workspace_tool)
        except asyncio.CancelledError:
            self._audit_call(name, token_id, "failed", "cancelled", started, digest)
            raise
        except Exception as exc:  # the result must always exist (§3.6.1 rule 2)
            self._log.error(
                "gateway.call.failed_unexpected",
                msg="a tool call raised; only the class name is recorded",
                tool=name,
                error_class=type(exc).__name__,
            )
            self._audit_call(name, token_id, "failed", "internal", started, digest)
            if workspace_tool:
                return _failure_from_tool_failure(
                    _workspace_failure("internal"), workspace_tool=True
                )
            return _failure("internal")
        self._audit_call(name, token_id, "ok", None, started, digest, self._audit_refs(result))
        return result

    # -- tools -------------------------------------------------------------- #

    async def _notify_user(self, args: _Args, *, _origin: Origin) -> ToolResult:
        """``notify_user``: one fire-and-forget message to the owner (§3.7.1)."""
        args.reject_unknown(frozenset({"message", "level", "task_id", "dedupe_key"}))
        message = args.string("message", required=True, min_len=1, max_len=_MESSAGE_MAX)
        if message is None:  # pragma: no cover - required=True raises instead
            raise GatewayArgumentError("message", "is required")
        level = args.enum("level", _LEVELS, default=NotifyLevel.info.value)
        raw_task = args.string("task_id", required=False, max_len=_TASK_ID_MAX)
        raw_dedupe = args.string("dedupe_key", required=False, max_len=_DEDUPE_KEY_MAX)
        clean = self._prepare(
            message, field_name="message", max_chars=self._settings.max_message_chars
        )
        task_id = self._optional_text(raw_task, max_chars=_TASK_ID_MAX)
        dedupe = self._optional_text(raw_dedupe, max_chars=_DEDUPE_KEY_MAX)
        owner = self._services.owner_chat_id
        now = self._clock.monotonic()

        if dedupe is not None:
            cached = self._state.notify_dedupe.get((dedupe, str(owner)), now)
            if cached is not None:
                return self._notify_result(
                    notification_id=cached[0], status=cached[1], dedupe_key=dedupe
                )

        notification_id = self._ids.new(IdKind.NOTIFICATION)
        request = NotifyRequest(
            notification_id=notification_id,
            owner_chat_id=owner,
            level=NotifyLevel(level),
            task_id=task_id,
            text=clean,
            dedupe_key=dedupe,
            origin=_origin,
        )
        receipt = await self._submit_notification(request)
        if not receipt.ok:
            raise ToolFailure(_mapped_code(receipt.error_code), retry_after_s=receipt.retry_after_s)
        status = receipt.status if receipt.status in {"delivered", "queued"} else "queued"
        if dedupe is not None:
            self._state.notify_dedupe.put((dedupe, str(owner)), (notification_id, status), now)
        return self._notify_result(
            notification_id=notification_id, status=status, dedupe_key=dedupe
        )

    async def _submit_notification(self, request: NotifyRequest) -> NotifyReceipt:
        """Submit one notification with the frozen bounded send (§3.5).

        Inputs: the sanitised request. Outputs: the port receipt.
        Failure modes: a port that raises becomes ``telegram_unavailable`` — a delivery
        failure must not become an ``internal`` crash — and
        :class:`asyncio.CancelledError` propagates.
        """
        try:
            return await self._services.notification.submit(request, deadline_s=_NOTIFY_BUDGET_S)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise ToolFailure("telegram_unavailable", retry_after_s=2) from None

    def _notify_result(
        self, *, notification_id: str, status: str, dedupe_key: str | None
    ) -> ToolResult:
        """Build the ``notify_user`` result (§3.7.1)."""
        word = "Delivered." if status == "delivered" else "Queued."
        structured = {
            "status": status,
            "notification_id": notification_id,
            "dedupe_key": dedupe_key,
            "server_time": _iso(self._clock.now()),
        }
        return ToolResult(text=f"{word} notification_id {notification_id}.", structured=structured)

    async def _request_approval(self, args: _Args, *, _origin: Origin) -> ToolResult:
        """``request_approval``: one exact action, blocking (§3.7.2)."""
        args.reject_unknown(
            frozenset({"action", "summary", "details", "risk", "timeout_s", "task_id"})
        )
        raw_action = args.string("action", required=True, min_len=3, max_len=_ACTION_MAX)
        raw_summary = args.string("summary", required=True, min_len=1, max_len=_SUMMARY_MAX)
        raw_details = args.string("details", required=False, max_len=_DETAILS_MAX)
        risk = args.enum("risk", _RISKS, default=RiskLevel.medium.value)
        timeout_s, clamped = args.timeout(
            "timeout_s",
            default=self._settings.block_default_s,
            maximum=self._settings.block_max_s,
        )
        raw_task = args.string("task_id", required=False, max_len=_TASK_ID_MAX)
        if raw_action is None or raw_summary is None:  # pragma: no cover - required
            raise GatewayArgumentError("action", "is required")

        action = self._prepare(raw_action, field_name="action", max_chars=_ACTION_MAX)
        summary = self._prepare(raw_summary, field_name="summary", max_chars=_SUMMARY_MAX)
        details = (
            self._prepare(raw_details, field_name="details", max_chars=_DETAILS_MAX)
            if raw_details is not None
            else None
        )
        task_id = self._optional_text(raw_task, max_chars=_TASK_ID_MAX)
        fingerprint = text.action_fingerprint(
            action=action, summary=summary, details=details, risk=risk
        )
        wait_s = _effective_wait(timeout_s, self._settings.pending_margin_s)

        approval_id = self._ids.new(IdKind.APPROVAL)
        card = text.render_approval_card(
            action=action,
            summary=summary,
            details=details,
            risk=risk,
            approval_id=approval_id,
        )
        overflow = text.approval_overflow_field(
            action=action,
            summary=summary,
            details=details,
            risk=risk,
            approval_id=approval_id,
            limit=self._settings.card_max_chars,
        )
        if overflow is not None:
            raise GatewayArgumentError(
                overflow,
                f"reduce to fit {self._settings.card_max_chars} characters; "
                "the card is never truncated",
            )
        draft = ApprovalDraft(
            approval_id=approval_id,
            owner_chat_id=self._services.owner_chat_id,
            action=action,
            summary=summary,
            details=details,
            risk=RiskLevel(risk),
            action_fingerprint=fingerprint,
            card_text=card,
            card_sha256=text.card_sha256(card),
            expires_at=self._clock.now() + timedelta(seconds=self._settings.approval_ttl_s),
            origin=_with_task(_origin, task_id),
            task_id=task_id,
        )
        # The permit is taken *before* the record exists and before the card is sent: a
        # call that cannot block must not leave an answerable card behind (§3.13). The
        # storage-backed service is authoritative for creation/join/replay, the card
        # receipt and the one-window rule; a failed card fails closed inside the service.
        with self._waiting():
            await self._enforce_pending_cap()
            await self._enforce_card_budget()
            opened = await self._open_approval(draft)
            record = opened.record
            self._remember_join_count(record)
            if not opened.card.ok:
                raise ToolFailure(_mapped_code(opened.card.error_code))
            replay = opened.outcome != "created"
            if record.state == "pending":
                if opened.outcome == "created":
                    self._note_approval_created(record.approval_id)
                return await self._block_on_approval(
                    record, wait_s, timeout_clamped=clamped, replay=replay
                )
            return await self._terminal_approval_result(
                record.approval_id, record, replay=replay, timeout_clamped=clamped
            )

    async def _open_approval(self, draft: ApprovalDraft) -> ApprovalOpened:
        """Open (create/join/replay) one approval through the storage-backed service.

        Failure modes: :class:`ToolFailure` for a mapped service error (for example
        ``rate_limited`` at the joiner cap); propagates cancellation.
        """
        try:
            return await self._services.approval.open(draft)
        except UnslothRemoteError as exc:
            raise _tool_failure_for(exc) from None

    async def _open_question(self, draft: QuestionDraft) -> QuestionOpened:
        """Open one question through the storage-backed service.

        Failure modes: :class:`ToolFailure` for a mapped service error; propagates
        cancellation.
        """
        try:
            return await self._services.question.open(draft)
        except UnslothRemoteError as exc:
            raise _tool_failure_for(exc) from None

    async def _get_approval(self, approval_id: str) -> ApprovalRow | None:
        """Look one approval up through the service (resolvability window enforced)."""
        try:
            return await self._services.approval.get(approval_id)
        except UnslothRemoteError as exc:
            raise _tool_failure_for(exc) from None

    async def _get_question(self, question_id: str) -> QuestionRow | None:
        """Look one question up through the service (resolvability window enforced)."""
        try:
            return await self._services.question.get(question_id)
        except UnslothRemoteError as exc:
            raise _tool_failure_for(exc) from None

    async def _claim_approval(self, approval_id: str) -> DeliveryStatus:
        """Claim the persisted first/repeat delivery mark of one approval."""
        try:
            return await self._services.approval.claim_delivery(approval_id)
        except UnslothRemoteError as exc:
            raise _tool_failure_for(exc) from None

    async def _claim_question(self, question_id: str) -> DeliveryStatus:
        """Claim the persisted first/repeat delivery mark of one question."""
        try:
            return await self._services.question.claim_delivery(question_id)
        except UnslothRemoteError as exc:
            raise _tool_failure_for(exc) from None

    async def _wait_for_approval(self, args: _Args, *, _origin: Origin) -> ToolResult:
        """``wait_for_approval``: resume a pending approval, read-only (§3.7.3)."""
        args.reject_unknown(frozenset({"approval_id", "timeout_s"}))
        approval_id = args.pattern("approval_id", _APPROVAL_ID_RE)
        timeout_s, clamped = args.timeout(
            "timeout_s",
            default=self._settings.block_default_s,
            maximum=self._settings.block_max_s,
        )
        record = await self._get_approval(approval_id)
        if record is None:
            raise ToolFailure("unknown_approval")
        self._remember_join_count(record)
        if record.state == "pending":
            with self._waiting():
                return await self._block_on_approval(
                    record,
                    _effective_wait(timeout_s, self._settings.pending_margin_s),
                    timeout_clamped=clamped,
                    replay=True,
                )
        return await self._terminal_approval_result(
            approval_id, record, replay=True, timeout_clamped=clamped
        )

    async def _terminal_approval_result(
        self,
        approval_id: str,
        record: ApprovalRow,
        *,
        replay: bool,
        timeout_clamped: bool,
    ) -> ToolResult:
        """Claim the persisted delivery mark and build a terminal approval result."""
        delivery = await self._claim_approval(approval_id)
        self._note_approval_terminal(approval_id)
        return self._approval_result(
            record, delivery=delivery, replay=replay, timeout_clamped=timeout_clamped
        )

    async def _block_on_approval(
        self,
        record: ApprovalRow,
        wait_s: float,
        *,
        timeout_clamped: bool,
        replay: bool,
    ) -> ToolResult:
        """Block on one approval until a decision or the wait budget ends (§3.8).

        Inputs: the record, the wall-clock budget, the clamp flag and whether this call
        joined/re-used an existing record.
        Outputs: an ``approved``/``denied``/``expired`` result, or ``pending`` with the
        id when the budget ran out or shutdown began.
        Failure modes: propagates :class:`asyncio.CancelledError` (the record stays
        pending — ``aborted`` in §3.11). The caller holds the blocking permit for the
        whole call, so there is no acquire here and no lock across the wait.
        """
        approval_id = record.approval_id
        deadline = self._clock.monotonic() + wait_s
        started = self._clock.monotonic()
        decision: Decision | None
        try:
            decision = await self._race(self._services.approval.wait(approval_id, deadline))
        except UnslothRemoteError as exc:
            raise _tool_failure_for(exc) from None
        waited = max(0.0, self._clock.monotonic() - started)

        current = await self._get_approval(approval_id)
        if current is None:
            self._note_approval_terminal(approval_id)
            raise ToolFailure("unknown_approval")
        self._remember_join_count(current)
        if current.state == "pending":
            return self._pending_approval_result(
                current, replay=replay, timeout_clamped=timeout_clamped, waited_s=waited
            )
        # The service's wait claims the delivery mark on the returned Decision; a
        # terminal row observed after a shutdown race was never claimed there.
        delivery = (
            decision.delivery if decision is not None else await self._claim_approval(approval_id)
        )
        self._note_approval_terminal(approval_id)
        return self._approval_result(
            current, delivery=delivery, replay=replay, timeout_clamped=timeout_clamped
        )

    def _approval_result(
        self,
        record: ApprovalRow,
        *,
        delivery: DeliveryStatus,
        replay: bool,
        timeout_clamped: bool,
    ) -> ToolResult:
        """Build a terminal (approved/denied/expired) approval result (§3.7.2)."""
        first = delivery is DeliveryStatus.first
        delivery_value = delivery.value if isinstance(delivery, DeliveryStatus) else str(delivery)
        structured = self._approval_structured(
            record, replay=replay, delivery=delivery_value, timeout_clamped=timeout_clamped
        )
        status = record.state
        decided_at = _dt(record.decided_at)
        if status == "approved":
            text_out = f"Approved. approval_id {record.approval_id}"
            text_out += f"; decided {_iso(decided_at)}." if decided_at else "."
            if not first:
                text_out += " Already reported; do not perform the action twice."
        elif status == "denied":
            text_out = f"Denied. approval_id {record.approval_id}"
            text_out += f"; decided {_iso(decided_at)}." if decided_at else "."
            if not first:
                text_out += " Already reported; do not perform the action twice."
        else:
            text_out = (
                f"Expired. approval_id {record.approval_id}; "
                f"expires_at {_iso(_dt(record.expires_at))}."
            )
        return ToolResult(text=text_out, structured=structured)

    def _pending_approval_result(
        self,
        record: ApprovalRow,
        *,
        replay: bool,
        timeout_clamped: bool,
        waited_s: float,
    ) -> ToolResult:
        """Build the ``pending`` approval result returned at the wait budget (§3.8)."""
        structured = self._approval_structured(
            record, replay=replay, delivery="first", timeout_clamped=timeout_clamped
        )
        structured["waited_s"] = int(waited_s)
        note = (
            " This call joined an approval that was already pending; no new card was sent."
            if replay
            else ""
        )
        return ToolResult(
            text=(
                f"Pending. approval_id {record.approval_id}; the owner has not decided. "
                "Call wait_for_approval with this id." + note
            ),
            structured=structured,
        )

    def _approval_structured(
        self,
        record: ApprovalRow,
        *,
        replay: bool,
        delivery: str,
        timeout_clamped: bool,
    ) -> dict[str, Any]:
        """Assemble the ``structuredContent`` object of §3.7.2."""
        return {
            "status": record.state,
            "approval_id": record.approval_id,
            "expires_at": _iso(_dt(record.expires_at)),
            "decided_at": _iso_or_none(_dt(record.decided_at)),
            "resolvable_until": _iso_or_none(
                self._resolvable_until(record.state, record.terminal_at)
            ),
            "reason": self._optional_text(record.reason, max_chars=_REASON_MAX),
            "delivery": delivery,
            "replay": replay,
            "timeout_clamped": timeout_clamped,
        }

    async def _ask_user(self, args: _Args, *, _origin: Origin) -> ToolResult:
        """``ask_user``: one question, free text and/or options, blocking (§3.7.4)."""
        args.reject_unknown(
            frozenset(
                {
                    "question",
                    "options",
                    "allow_free_text",
                    "timeout_s",
                    "task_id",
                    "question_id",
                }
            )
        )
        raw_question = args.string("question", required=True, min_len=1, max_len=_QUESTION_MAX)
        raw_options = args.string_list("options", min_items=2, max_items=10, max_len=_OPTION_MAX)
        allow_free_text = args.boolean("allow_free_text", default=raw_options is None)
        timeout_s, clamped = args.timeout(
            "timeout_s",
            default=self._settings.block_default_s,
            maximum=self._settings.block_max_s,
        )
        raw_task = args.string("task_id", required=False, max_len=_TASK_ID_MAX)
        resume_id = (
            args.pattern("question_id", _QUESTION_ID_RE) if args.has("question_id") else None
        )
        if raw_question is None:  # pragma: no cover - required=True raises instead
            raise GatewayArgumentError("question", "is required")

        question = self._prepare(raw_question, field_name="question", max_chars=_QUESTION_MAX)
        options = self._prepare_options(raw_options)
        task_id = self._optional_text(raw_task, max_chars=_TASK_ID_MAX)
        wait_s = _effective_wait(timeout_s, self._settings.pending_margin_s)

        if resume_id is not None:
            existing = await self._get_question(resume_id)
            if existing is None:
                raise ToolFailure("unknown_question")
            if existing.state == "pending":
                with self._waiting():
                    return await self._block_on_question(
                        existing, wait_s, timeout_clamped=clamped, replay=True
                    )
            return await self._terminal_question_result(
                resume_id, existing, replay=True, timeout_clamped=clamped
            )

        question_id = self._ids.new(IdKind.QUESTION)
        card = text.render_question_card(
            question=question, options=options, question_id=question_id
        )
        overflow = text.question_overflow_field(
            question=question,
            options=options,
            question_id=question_id,
            limit=self._settings.card_max_chars,
        )
        if overflow is not None:
            raise GatewayArgumentError(
                overflow,
                f"reduce to fit {self._settings.card_max_chars} characters; "
                "options are never truncated",
            )
        draft = QuestionDraft(
            question_id=question_id,
            owner_chat_id=self._services.owner_chat_id,
            question=question,
            options=options if options else None,
            allow_free_text=allow_free_text,
            card_text=card,
            card_sha256=text.card_sha256(card),
            expires_at=self._clock.now() + timedelta(seconds=self._settings.question_ttl_s),
            origin=_with_task(_origin, task_id),
            task_id=task_id,
        )
        # The permit is taken before the record exists and before the card is sent: a
        # call that cannot block must not leave an answerable card behind (§3.13).
        with self._waiting():
            await self._enforce_pending_cap(questions=True)
            await self._enforce_card_budget()
            opened = await self._open_question(draft)
            if not opened.card.ok:
                raise ToolFailure(_mapped_code(opened.card.error_code))
            self._note_question_created(opened.record.question_id)
            return await self._block_on_question(
                opened.record, wait_s, timeout_clamped=clamped, replay=False
            )

    async def _terminal_question_result(
        self,
        question_id: str,
        record: QuestionRow,
        *,
        replay: bool,
        timeout_clamped: bool,
    ) -> ToolResult:
        """Claim the persisted delivery mark and build a terminal question result."""
        delivery = await self._claim_question(question_id)
        self._note_question_terminal(question_id)
        return self._question_result(
            record, delivery=delivery, replay=replay, timeout_clamped=timeout_clamped
        )

    async def _block_on_question(
        self,
        record: QuestionRow,
        wait_s: float,
        *,
        timeout_clamped: bool,
        replay: bool,
    ) -> ToolResult:
        """Block on one question until an answer or the wait budget ends."""
        question_id = record.question_id
        deadline = self._clock.monotonic() + wait_s
        started = self._clock.monotonic()
        answer = None
        try:
            answer = await self._race(self._services.question.wait(question_id, deadline))
        except UnslothRemoteError as exc:
            raise _tool_failure_for(exc) from None
        waited = max(0.0, self._clock.monotonic() - started)

        current = await self._get_question(question_id)
        if current is None:
            self._note_question_terminal(question_id)
            raise ToolFailure("unknown_question")
        if current.state == "pending":
            structured = self._question_structured(
                current, replay=replay, delivery="first", timeout_clamped=timeout_clamped
            )
            structured["waited_s"] = int(waited)
            return ToolResult(
                text=(
                    f"Pending. question_id {current.question_id}; the owner has not "
                    "answered. Call ask_user with this question_id."
                ),
                structured=structured,
            )
        delivery = (
            answer.delivery if answer is not None else await self._claim_question(question_id)
        )
        self._note_question_terminal(question_id)
        return self._question_result(
            current, delivery=delivery, replay=replay, timeout_clamped=timeout_clamped
        )

    def _question_result(
        self,
        record: QuestionRow,
        *,
        delivery: DeliveryStatus,
        replay: bool,
        timeout_clamped: bool,
    ) -> ToolResult:
        """Build an ``answered``/``expired`` question result (§3.7.4)."""
        first = delivery is DeliveryStatus.first
        delivery_value = delivery.value if isinstance(delivery, DeliveryStatus) else str(delivery)
        structured = self._question_structured(
            record, replay=replay, delivery=delivery_value, timeout_clamped=timeout_clamped
        )
        answer_text, choice_index, choice_text = self._answer_fields(record)
        if record.state == "answered":
            if choice_index is not None:
                choice = choice_text or f"option {choice_index + 1}"
                text_out = (
                    f"Answered. question_id {record.question_id}; the owner chose "
                    f"{choice_index + 1}: {_quote(choice)}."
                )
            else:
                quoted_text = answer_text or ""
                text_out = (
                    f"Answered. question_id {record.question_id}; the owner replied: "
                    f"{_quote(quoted_text)}"
                )
                if answer_text and len(answer_text) > _ANSWER_QUOTE:
                    text_out += " (truncated; full text in answer.text)"
                text_out += "."
        else:
            text_out = f"Expired. question_id {record.question_id}; ask again."
        if not first and record.state == "answered":
            text_out += " Already reported; do not act twice."
        return ToolResult(text=text_out, structured=structured)

    def _question_structured(
        self,
        record: QuestionRow,
        *,
        replay: bool,
        delivery: str,
        timeout_clamped: bool,
    ) -> dict[str, Any]:
        """Assemble the ``structuredContent`` object of §3.7.4."""
        answer_text, choice_index, choice_text = self._answer_fields(record)
        answered = record.state == "answered"
        answer = (
            {
                "text": answer_text,
                "choice_index": choice_index,
                "choice_text": choice_text,
            }
            if answered
            else None
        )
        return {
            "status": record.state,
            "question_id": record.question_id,
            "answer": answer,
            "answered_at": _iso_or_none(_dt(record.answered_at)),
            "expires_at": _iso(_dt(record.expires_at)),
            "resolvable_until": _iso_or_none(
                self._resolvable_until(record.state, record.terminal_at)
            ),
            "delivery": delivery,
            "replay": replay,
            "timeout_clamped": timeout_clamped,
        }

    def _answer_fields(self, record: QuestionRow) -> tuple[str | None, int | None, str | None]:
        """Return the sanitised owner answer fields read from the stored row."""
        raw_text = record.answer_text
        clean_text = (
            text.sanitise(text.strip_sentinels(raw_text), max_chars=ANSWER_TEXT_MAX) or None
            if raw_text
            else None
        )
        choice_text = self._optional_text(record.answer_choice_text, max_chars=_OPTION_MAX)
        return clean_text, record.answer_choice_index, choice_text

    def _resolvable_until(self, state: str, terminal_at: int | None) -> datetime | None:
        """Return ``terminal_at + approval_replay_window_s`` or ``None`` while pending."""
        if state == "pending" or terminal_at is None:
            return None
        return datetime.fromtimestamp(
            terminal_at + int(self._settings.approval_replay_window_s), UTC
        )

    async def _send_file(self, args: _Args, *, _origin: Origin) -> ToolResult:
        """``send_file``: deliver one already-stored artifact (§3.7.5)."""
        args.reject_unknown(frozenset({"artifact_id", "caption", "kind"}))
        artifact_id = args.pattern("artifact_id", _ARTIFACT_ID_RE, max_len=_ARTIFACT_ID_MAX)
        raw_caption = args.string("caption", required=False, max_len=_CAPTION_MAX)
        if args.has("kind"):
            # Advisory only: it never decides what is sent (§3.7.5).
            args.enum("kind", _KINDS, default="other")
        caption = (
            self._prepare(raw_caption, field_name="caption", max_chars=_CAPTION_MAX)
            if raw_caption is not None
            else None
        )
        owner = self._services.owner_chat_id
        now = self._clock.monotonic()
        key = (artifact_id, str(owner))
        cached = self._state.send_dedupe.get(key, now)
        if cached is not None:
            return self._send_file_result(send_id=cached[0], status=cached[1], structured=None)

        try:
            receipt = await self._services.artifact.send(
                artifact_id,
                owner,
                caption,
                deadline_s=float(self._settings.send_file_budget_s),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            raise ToolFailure("internal") from None
        if not receipt.ok:
            raise ToolFailure(_mapped_code(receipt.error_code), retry_after_s=receipt.retry_after_s)
        status = receipt.status if receipt.status in {"delivered", "queued"} else "queued"
        self._state.send_dedupe.put(key, (receipt.send_id, status), now)
        structured = {
            "status": status,
            "send_id": receipt.send_id,
            "size_bytes": receipt.size_bytes,
            "sha256": receipt.sha256,
            "kind": receipt.kind.value if receipt.kind is not None else None,
            "caption": caption,
        }
        return self._send_file_result(send_id=receipt.send_id, status=status, structured=structured)

    def _send_file_result(
        self, *, send_id: str, status: str, structured: Mapping[str, Any] | None
    ) -> ToolResult:
        """Build the ``send_file`` result (§3.7.5) — ``send_id`` only, never a file id."""
        word = "Delivered." if status == "delivered" else "Queued."
        payload = dict(structured) if structured is not None else {}
        payload.setdefault("send_id", send_id)
        payload.setdefault("status", status)
        return ToolResult(text=f"{word} send_id {send_id}.", structured=payload)

    async def _send_workspace_file(self, args: _Args, *, _origin: Origin) -> ToolResult:
        """``send_workspace_file``: ingest one contained workspace file and send it (§3.7.7).

        Order is load-bearing (ADR-004 §3, C3):
        1. every schema check (unknown fields, ``path`` 1..4096, ``caption`` <= 1000,
           ``kind`` enum) runs before any filesystem call;
        2. the caption is sanitised, sentinel-neutralised and secret-scanned **before**
           ingestion — a secret-shaped caption refuses the whole call with zero FS access;
        3. one bounded workspace-ingest permit is taken (C6) and the path string is
           forwarded to ``services.workspace.ingest`` (this module never opens a file);
        4. the resulting artifact id is handed to ``services.artifact.send`` with the
           shared ``send_file`` budget; the send dedupe key is ``(artifact_id, owner)``;
        5. on egress failure the already-ingested ``artifact_id`` (plus ``sha256`` and
           ``size_bytes``) is returned inside ``structuredContent.error`` so the agent
           retries ``send_file`` once instead of re-ingesting anything.
        """
        args.reject_unknown(frozenset({"path", "caption", "kind"}))
        raw_path = args.string("path", required=True, min_len=1, max_len=_PATH_MAX)
        raw_caption = args.string("caption", required=False, max_len=_CAPTION_MAX)
        if args.has("kind"):
            # Advisory only: the stored detected kind wins (§3.7.7).
            args.enum("kind", _KINDS, default="other")
        if raw_path is None:  # pragma: no cover - required=True raises instead
            raise GatewayArgumentError("path", "is required")
        caption = (
            self._prepare(raw_caption, field_name="caption", max_chars=_CAPTION_MAX)
            if raw_caption is not None
            else None
        )
        if not self._state.begin_workspace_ingest():
            raise _workspace_failure("storage_busy")
        try:
            record = await self._ingest_workspace(raw_path)
        finally:
            self._state.end_workspace_ingest()

        owner = self._services.owner_chat_id
        now = self._clock.monotonic()
        key = (record.artifact_id, str(owner))
        cached = self._state.send_dedupe.get(key, now)
        if cached is not None:
            return self._workspace_result(
                record=record,
                send_id=cached[0],
                status=cached[1],
                caption=caption,
            )
        try:
            receipt = await self._services.artifact.send(
                record.artifact_id,
                owner,
                caption,
                deadline_s=float(self._settings.send_file_budget_s),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            raise _workspace_failure(
                "internal",
                artifact_id=record.artifact_id,
                sha256=record.sha256,
                size_bytes=record.size_bytes,
            ) from None
        if not receipt.ok:
            raise _workspace_failure(
                _mapped_code(receipt.error_code),
                artifact_id=record.artifact_id,
                sha256=record.sha256,
                size_bytes=record.size_bytes,
                retry_after_s=receipt.retry_after_s,
            )
        status = receipt.status if receipt.status in {"delivered", "queued"} else "queued"
        self._state.send_dedupe.put(key, (receipt.send_id, status), now)
        return self._workspace_result(
            record=record,
            send_id=receipt.send_id,
            status=status,
            caption=caption,
        )

    def _workspace_result(
        self,
        *,
        record: MediaRecord,
        send_id: str,
        status: str,
        caption: str | None,
    ) -> ToolResult:
        """Build the ``send_workspace_file`` success result (§3.7.7, no path/filename)."""
        word = "Delivered." if status == "delivered" else "Queued."
        structured = {
            "status": status,
            "send_id": send_id,
            "artifact_id": record.artifact_id,
            "size_bytes": record.size_bytes,
            "sha256": record.sha256,
            "kind": record.kind.value,
            "caption": caption,
            "server_time": _iso(self._clock.now()),
        }
        return ToolResult(text=f"{word} send_id {send_id}.", structured=structured)

    async def _ingest_workspace(self, raw_path: str) -> MediaRecord:
        """Forward the untrusted path to the injected resolver and map its errors.

        Inputs: the schema-validated path string. Outputs: a ready ``MediaRecord``.
        Failure modes: :class:`ToolFailure` with the frozen §3.7.7 code/message/
        next_action (never the path, a filename or the exception text); propagates
        :class:`asyncio.CancelledError`.
        """
        try:
            record = await self._services.workspace.ingest(raw_path)
        except asyncio.CancelledError:
            raise
        except UnslothRemoteError as exc:
            raise _workspace_failure(exc.code) from None
        except Exception:
            raise _workspace_failure("internal") from None
        if record.state != ArtifactState.ready:
            raise _workspace_failure("storage_busy")
        return record

    async def _get_status(self, args: _Args, *, _origin: Origin) -> ToolResult:
        """``get_status``: read-only snapshot from caches, never a Studio probe (§3.7.6)."""
        args.reject_unknown(frozenset())
        try:
            snapshot = self._services.status.snapshot()
        except asyncio.CancelledError:
            raise
        except Exception:
            raise ToolFailure("internal") from None
        gateway = snapshot.gateway
        telegram = snapshot.telegram
        studio = snapshot.studio
        structured = {
            "gateway": {
                "version": gateway.version,
                "uptime_s": gateway.uptime_s,
                "pending_approvals": gateway.pending_approvals,
                "pending_questions": gateway.pending_questions,
                "sessions": gateway.sessions,
            },
            "telegram": {
                "reachable": telegram.reachable,
                "last_ok_at": _iso_or_none(telegram.last_ok_at),
                "outbox": telegram.outbox,
            },
            "studio": {
                "reachable": studio.reachable,
                "model_loaded": studio.model_loaded,
                "load_in_flight": studio.load_in_flight,
                "observed_at": _iso_or_none(studio.observed_at),
            },
            "updated_at": _iso(snapshot.updated_at),
        }
        telegram_word = "reachable" if telegram.reachable else "not reachable"
        studio_word = (
            "unknown"
            if studio.reachable is None
            else ("reachable" if studio.reachable else "not reachable")
        )
        return ToolResult(
            text=(
                f"Status. Gateway {gateway.version} up {gateway.uptime_s}s; "
                f"Telegram {telegram_word}; Studio {studio_word}; "
                f"{gateway.pending_approvals} approval(s) and "
                f"{gateway.pending_questions} question(s) pending."
            ),
            structured=structured,
        )

    # -- internals ---------------------------------------------------------- #

    @contextmanager
    def _waiting(self) -> Iterator[None]:
        """Hold one server-wide blocking-wait permit for the enclosed block (§3.13).

        Inputs: none. Outputs: a context manager; the permit is released on every exit
        path, including cancellation, so a Studio Stop can never leak one.
        Failure modes: :class:`ToolFailure` ``pending_limit_reached`` with
        ``retry_after_s: 30`` before the block, when ``gateway.max_concurrent_waits``
        blocking calls are already in flight — the refusal happens before any record is
        created or any card is sent.
        """
        if not self._state.begin_wait():
            raise ToolFailure("pending_limit_reached", retry_after_s=_PENDING_RETRY_S)
        try:
            yield
        finally:
            self._state.end_wait()

    def _origin(self, session_id: str | None, token_id: str | None) -> Origin:
        """Build the audit correlation carrier for one call (§3.12)."""
        return Origin(
            module="mcp",
            corr_id=self._ids.new(IdKind.CORRELATION),
            received_at=self._clock.now(),
            mcp_session_id=session_id,
            token_id=token_id,
        )

    def _prepare(self, value: str, *, field_name: str, max_chars: int) -> str:
        """Sanitise one outbound string and refuse a credential shape (B-2).

        Inputs: the raw value, the field name and the length cap.
        Outputs: the sanitised text.
        Failure modes: :class:`GatewayArgumentError` when nothing is left after
        sanitising; :class:`SecretShapedError` on a credential shape — in both cases
        nothing is sent and nothing is stored.
        """
        clean = text.sanitise(value, max_chars=max_chars)
        if not clean:
            raise GatewayArgumentError(field_name, "is empty after sanitising")
        if not self._settings.secret_scan_enabled:
            return clean
        hit = text.scan_secret(
            clean,
            min_length=self._settings.secret_scan_min_length,
            entropy_bits_per_char=self._settings.secret_scan_entropy_bits_per_char,
            extra_patterns=self._extra_patterns(),
        )
        if hit is not None:
            raise SecretShapedError(field_name, hit.pattern)
        return clean

    def _optional_text(self, value: str | None, *, max_chars: int) -> str | None:
        """Sanitise an optional free-form value that is **not** standalone user copy.

        Inputs: the raw value (a task label, a dedupe key, an owner reply) and its cap.
        Outputs: the sanitised value, or ``None``. Failure modes: none — an empty result
        becomes ``None`` rather than an error, because these fields are optional hints.
        """
        if value is None:
            return None
        clean = text.sanitise(value, max_chars=max_chars)
        return clean or None

    def _prepare_options(self, raw_options: tuple[str, ...] | None) -> tuple[str, ...]:
        """Sanitise every option and scan it like any other outbound string (B-2)."""
        if not raw_options:
            return ()
        return tuple(
            self._prepare(option, field_name="options", max_chars=_OPTION_MAX)
            for option in raw_options
        )

    def _extra_patterns(self) -> tuple[re.Pattern[str], ...]:
        """Compile the operator-supplied extra secret patterns.

        Inputs: none. Outputs: the compiled patterns from
        ``gateway.secret_scan_extra_patterns``; a pattern that does not compile is
        skipped rather than failing the call (configuration validation already rejected
        it at startup).
        """
        compiled: list[re.Pattern[str]] = []
        for pattern in self._settings.secret_scan_extra_patterns:
            try:
                compiled.append(re.compile(pattern))
            except re.error:
                continue
        return tuple(compiled)

    def _remember_join_count(self, record: ApprovalRow) -> None:
        """Cache the observed ``join_count`` for the audit row (L-6)."""
        self._join_counts[record.approval_id] = int(record.join_count)

    def _note_approval_created(self, approval_id: str) -> None:
        """Count a newly created pending approval in the process-local volume hint."""
        if approval_id not in self._counted_approvals:
            self._counted_approvals.add(approval_id)
            self._state.counters.approvals += 1

    def _note_approval_terminal(self, approval_id: str) -> None:
        """Release the pending-approval volume hint once the record is terminal."""
        if approval_id in self._counted_approvals:
            self._counted_approvals.discard(approval_id)
            self._state.counters.approvals = max(0, self._state.counters.approvals - 1)

    def _note_question_created(self, question_id: str) -> None:
        """Count a newly created pending question in the process-local volume hint."""
        if question_id not in self._counted_questions:
            self._counted_questions.add(question_id)
            self._state.counters.questions += 1

    def _note_question_terminal(self, question_id: str) -> None:
        """Release the pending-question volume hint once the record is terminal."""
        if question_id in self._counted_questions:
            self._counted_questions.discard(question_id)
            self._state.counters.questions = max(0, self._state.counters.questions - 1)

    async def _enforce_pending_cap(self, *, questions: bool = False) -> None:
        """Refuse a new record when the durable pending cap of §3.13 is reached.

        Inputs: ``questions`` selects the question service/cap instead of the approval
        one. Outputs: ``None`` when below the cap.
        Failure modes: :class:`ToolFailure` ``pending_limit_reached`` with
        ``retry_after_s: 30`` before any record or card exists; a mapped service/storage
        error from the durable count; propagates cancellation. Process-local counters are
        never consulted, so a restart or an out-of-band decision cannot reset the cap.
        """
        try:
            pending = (
                await self._services.question.pending_count()
                if questions
                else await self._services.approval.pending_count()
            )
        except UnslothRemoteError as exc:
            raise _tool_failure_for(exc) from None
        limit = (
            self._settings.max_pending_questions
            if questions
            else self._settings.max_pending_approvals
        )
        if pending >= limit:
            raise ToolFailure("pending_limit_reached", retry_after_s=_PENDING_RETRY_S)

    async def _enforce_card_budget(self) -> None:
        """Refuse a new interactive card above the durable rolling-hour guard (M-2).

        The budget is shared by approvals **and** questions (§3.13) and read from
        storage over the inclusive wall-clock window ``now - 3600 s``, so a restart or
        crash loop cannot reset it.
        Inputs: none. Outputs: ``None`` when a card may be created.
        Failure modes: :class:`ToolFailure` ``rate_limited`` with
        ``retry_after_s: 60`` (the services do not expose the oldest timestamp, so the
        hint is a documented estimate) before any record or card exists; a mapped
        service/storage error from the durable counts; propagates cancellation.
        """
        since = int(self._clock.now().timestamp()) - _CARD_WINDOW_S
        try:
            approvals = await self._services.approval.created_since(since)
            questions = await self._services.question.created_since(since)
        except UnslothRemoteError as exc:
            raise _tool_failure_for(exc) from None
        if approvals + questions >= self._settings.approval_cards_per_hour:
            raise ToolFailure("rate_limited", retry_after_s=_CARD_BUDGET_RETRY_S)

    async def _race(self, waiter: Awaitable[_T]) -> _T | None:
        """Await ``waiter`` or the shutdown signal, whichever comes first.

        Args:
            waiter: the port's blocking wait, already bounded by a monotonic deadline.

        Returns:
            The port's value, or ``None`` when shutdown began first — a shutdown is
            reported as ``pending``, never as a decision that was not made (§3.2.2).

        Failure modes: propagates the port's exceptions and
        :class:`asyncio.CancelledError` from the caller (a Studio Stop or a dropped
        connection), and never leaves an orphan task: both child tasks are cancelled in
        every exit path.
        """
        waiter_task: asyncio.Future[_T] = asyncio.ensure_future(waiter)
        shutdown_task: asyncio.Future[bool] = asyncio.ensure_future(self._shutdown.wait())
        tasks: set[asyncio.Future[Any]] = {waiter_task, shutdown_task}
        try:
            done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            waiter_task.cancel()
            shutdown_task.cancel()
            raise
        if waiter_task in done:
            shutdown_task.cancel()
            return waiter_task.result()
        waiter_task.cancel()
        shutdown_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await waiter_task
        return None

    def _audit_refs(self, result: ToolResult) -> dict[str, Any]:
        """Collect the ids an audit row needs from one successful result (§3.16).

        Inputs: the tool result. Outputs: ``approval_id`` plus its ``join_count`` (L-6:
        a fan-out must be reconstructable), ``question_id``, ``notification_id`` and
        ``send_id`` when the shape carries them.
        Failure modes: none; a missing or unexpected id is simply omitted.
        """
        refs: dict[str, Any] = {}
        approval_id = result.structured.get("approval_id")
        if isinstance(approval_id, str):
            refs["approval_id"] = approval_id
            refs["join_count"] = self._join_counts.get(approval_id, 0)
        for key in ("question_id", "notification_id", "send_id", "artifact_id"):
            value = result.structured.get(key)
            if isinstance(value, str):
                refs[key] = value
        sha256 = result.structured.get("sha256")
        if isinstance(sha256, str):
            refs["sha256"] = sha256
        size_bytes = result.structured.get("size_bytes")
        if isinstance(size_bytes, int) and not isinstance(size_bytes, bool):
            refs["size_bytes"] = size_bytes
        return refs

    def _audit_call(
        self,
        tool: str,
        token_id: str | None,
        outcome: str,
        error_code: str | None,
        started: float,
        args_digest: str | None,
        refs: Mapping[str, Any] | None = None,
    ) -> None:
        """Emit one ``gateway.call.audited`` row (ids, enums, counts, digest, latency)."""
        fields: dict[str, Any] = {
            "tool": tool,
            "token_id": token_id,
            "outcome": outcome,
            "error_code": error_code,
            "args_digest": args_digest,
            "latency_ms": max(0, int((self._clock.monotonic() - started) * 1000)),
        }
        if refs:
            fields.update(refs)
        self._emit("gateway.call.audited", fields)

    def _emit(self, event: str, fields: Mapping[str, Any]) -> None:
        """Send one audit event to the injected hook and a redacted log line.

        Inputs: the event name and safe fields. Outputs: ``None``.
        Failure modes: none; a hook that raises is swallowed so auditing can never break
        a tool call or an authentication decision.
        """
        hook = self._audit
        if hook is not None:
            try:
                hook(event, fields)
            except Exception:
                pass
        if event != "gateway.call.audited":
            self._log.debug(event, **dict(fields))


#: Handler table, keyed by the frozen tool names. No dynamic lookup by attribute name.
_HANDLERS: Final[dict[str, Any]] = {
    "notify_user": GatewayRuntime._notify_user,
    "request_approval": GatewayRuntime._request_approval,
    "wait_for_approval": GatewayRuntime._wait_for_approval,
    "ask_user": GatewayRuntime._ask_user,
    "send_file": GatewayRuntime._send_file,
    "get_status": GatewayRuntime._get_status,
    "send_workspace_file": GatewayRuntime._send_workspace_file,
}


# --------------------------------------------------------------------------- #
# Small pure helpers
# --------------------------------------------------------------------------- #


def _effective_wait(timeout_s: int, margin_s: int) -> float:
    """Return the wall-clock block budget of §3.8.

    Inputs: the caller's timeout (5-240) and ``gateway.pending_margin_s`` (2-10).
    Outputs: ``max(2, clamp(timeout_s, 5, 240) - margin_s)`` — always at least 2 s and
    always at least ``margin_s`` before the budget the caller advertised.
    Failure modes: none.
    """
    clamped = min(240, max(5, int(timeout_s)))
    return float(max(2, clamped - int(margin_s)))


def _with_task(origin: Origin, task_id: str | None) -> Origin:
    """Return ``origin`` with the model's ``task_id`` display hint attached."""
    if origin.task_id == task_id:
        return origin
    return replace(origin, task_id=task_id)


def _tool_failure_for(exc: UnslothRemoteError) -> ToolFailure:
    """Map a service/storage application error onto the frozen §3.14.2 failure."""
    code = _mapped_code(exc.code)
    retry_after_s = exc.retry_after_s
    if code == "rate_limited" and retry_after_s is None:
        retry_after_s = _JOINER_RETRY_S
    return ToolFailure(
        code,
        retry_after_s=retry_after_s,
        field_name=exc.field if code == "invalid_argument" else None,
    )


def _dt(epoch: int | None) -> datetime | None:
    """Convert stored epoch seconds to an aware UTC datetime (``None`` passes through)."""
    return None if epoch is None else datetime.fromtimestamp(int(epoch), UTC)


def _mapped_code(error_code: str | None) -> str:
    """Map a port's error code onto the §3.14.2 vocabulary.

    Inputs: the code a port returned (an application code or a gateway code).
    Outputs: a §3.14.2 code; ``internal`` when the code is unknown, so an unmapped port
    failure can never invent a new model-facing code.
    Failure modes: none.
    """
    if error_code is None:
        return "internal"
    if error_code in GATEWAY_CODES:
        return error_code
    mapped = gateway_code_for(error_code)
    return mapped if mapped is not None else "internal"


def _quote(value: str) -> str:
    """Quote a capped owner reply as inert data (§3.6.1 rule 7).

    Inputs: sanitised owner text. Outputs: a quoted excerpt of at most
    :data:`_ANSWER_QUOTE` characters with the sentinels already stripped.
    Failure modes: none.
    """
    cleaned = text.strip_sentinels(value)
    if len(cleaned) > _ANSWER_QUOTE:
        cleaned = cleaned[:_ANSWER_QUOTE]
    return f'"{cleaned}"'


def _arguments_digest(arguments: Mapping[str, Any]) -> str | None:
    """Return ``sha256`` of the canonical arguments (audit only).

    Inputs: the raw argument object. Outputs: a hex digest, or ``None`` when the object
    is not JSON-serialisable. Failure modes: none; the digest is a correlation aid, not
    a value store, so a failure degrades to ``None``.
    """
    try:
        encoded = text.canonical_json(dict(arguments))
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _iso(moment: datetime | None) -> str:
    """Render a UTC datetime as ``...Z``.

    Inputs: an aware datetime or ``None``. Outputs: the ISO-8601 string with a ``Z``
    suffix, or an empty string for ``None`` (callers use :func:`_iso_or_none` when
    ``null`` is meaningful). Failure modes: none.
    """
    if moment is None:
        return ""
    return moment.isoformat().replace("+00:00", "Z")


def _iso_or_none(moment: datetime | None) -> str | None:
    """Render a UTC datetime as ``...Z`` or ``None``. Never raises."""
    return None if moment is None else _iso(moment)
