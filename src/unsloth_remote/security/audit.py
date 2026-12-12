"""Tier-1 audit rows for the approval and question services (task P7-2).

The gateway's audit trail is not a log: it is a row per security-relevant event, written
transactionally and allowed to **fail the operation it belongs to** (``SR-32``/``M-9``:
"an unaudited decision is not allowed"). This module is the small seam the P7-2 services
use for that, so the event vocabulary and the field mapping live in one place.

What a row may carry (``docs/INTERFACES.md`` §3.16, §4.2.9):

* ids (``apr_``/``qst_``/``aud_``), the owner's Telegram user id on a decision, the
  ``tok_`` token **id** (never the token), correlation and session ids, the model's
  ``task_id`` hint, the card **digest** and its length, counts and enums.
* It can never carry a card body, an answer text, an action text, a summary, a token or
  a chat id in a model-facing field: :class:`~unsloth_remote.ports.AuditRecord` has no
  field for them, and every call site here passes digests and ids only.

Two known contract gaps are recorded in the task report instead of being worked around
here: ``audit_logs`` has no ``join_count`` column (L-6 asks for it on every
approval-related row; the record itself carries ``join_count`` and is reachable by
``approval_id``), and there is no per-record ``expired_reason`` column (the row names
``expired`` and the reason lives on the record).
"""

from __future__ import annotations

from typing import Final, Protocol

from unsloth_remote.ports import AuditRecord, IdKind, Origin, Outcome
from unsloth_remote.storage import Database

__all__ = [
    "APPROVAL_DECIDED",
    "APPROVAL_EXPIRED",
    "APPROVAL_REJECTED",
    "APPROVAL_REQUESTED",
    "QUESTION_ANSWERED",
    "QUESTION_EXPIRED",
    "QUESTION_REJECTED",
    "QUESTION_REQUESTED",
    "AuditTrail",
    "AuditWriter",
]

#: Event names, aligned with the ``events/types.py`` taxonomy (§4.3) so an audit row
#: and its event can be correlated by name.
APPROVAL_REQUESTED: Final[str] = "gateway.approval.requested"
APPROVAL_DECIDED: Final[str] = "gateway.approval.decided"
APPROVAL_REJECTED: Final[str] = "gateway.approval.callback_rejected"
APPROVAL_EXPIRED: Final[str] = "gateway.approval.expired"
QUESTION_REQUESTED: Final[str] = "gateway.question.requested"
QUESTION_ANSWERED: Final[str] = "gateway.question.answered"
QUESTION_REJECTED: Final[str] = "gateway.question.callback_rejected"
QUESTION_EXPIRED: Final[str] = "gateway.question.expired"

#: Severity vocabulary of ``audit_logs.severity``.
SEVERITIES: Final[frozenset[str]] = frozenset({"info", "warning", "error"})


class AuditWriter(Protocol):
    """The one method the services need from a tier-1 audit sink (§4.2.9).

    ``storage.repositories.audit.AuditRepository`` satisfies this structurally, so the
    composition root passes ``database.audit``; a full :class:`~unsloth_remote.ports.AuditSink`
    (rotation, export, health) is a separate concern and is not required here.
    """

    async def append(self, record: AuditRecord) -> None:
        """Append one row.

        Inputs: a frozen :class:`~unsloth_remote.ports.AuditRecord` (no body field exists).
        Outputs: ``None``.
        Failure modes: raises :class:`~unsloth_remote.errors.AuditAppendError`, which the
        caller must let fail the operation it belongs to.
        """
        ...


class AuditTrail:
    """Build and append the audit rows of the approval/question lifecycle.

    Inputs: the open :class:`~unsloth_remote.storage.Database` (for the id generator, the
    injected clock and the schema version) and an :class:`AuditWriter`.

    Outputs: nothing of its own; :meth:`write` appends one row per call.

    Failure modes: :class:`~unsloth_remote.errors.AuditAppendError` propagates — an
    unaudited decision is not allowed (§3.16). Nothing here reads a card body or a
    secret, and nothing here swallows an error.
    """

    def __init__(self, *, database: Database, sink: AuditWriter) -> None:
        """Bind the trail to one database and one sink.

        Args:
            database: the open database; used for ``new_id``, the clock and
                ``schema_version``.
            sink: the append target, normally ``database.audit``.
        """
        self._database = database
        self._sink = sink

    async def write(
        self,
        *,
        event: str,
        origin: Origin,
        tool: str | None = None,
        outcome: Outcome = Outcome.ok,
        severity: str = "info",
        decision: str | None = None,
        decided_by: int | None = None,
        error_code: str | None = None,
        approval_id: str | None = None,
        question_id: str | None = None,
        sha256: str | None = None,
        size_bytes: int | None = None,
        latency_ms: int | None = None,
    ) -> None:
        """Append one audit row built from ids, enums and digests only.

        Args:
            event: a name from this module's constants.
            origin: the trigger's origin; contributes ``module``, ``corr_id``,
                ``token_id``, ``mcp_session_id`` and ``task_id``.
            tool: the MCP tool that caused the row, when one did.
            outcome: ``ok``/``rejected``/``failed``/``dropped``.
            severity: ``info``/``warning``/``error``.
            decision: ``approved``/``denied``/``expired``/``answered`` when the row is
                about a terminal outcome.
            decided_by: the owner's Telegram user id; mandatory on a decision (M-9).
            error_code: a §4.4.2 code when the row records a refusal or failure.
            approval_id: the ``apr_`` id, when the row is about an approval.
            question_id: the ``qst_`` id, when the row is about a question.
            sha256: the card digest (never the card text).
            size_bytes: the rendered card length.
            latency_ms: a duration when the caller measured one.

        Returns:
            ``None`` after the row is committed.

        Failure modes:
            * :class:`ValueError` for a severity outside the frozen enum (a programming
              error, §4.2.1).
            * :class:`~unsloth_remote.errors.AuditAppendError` from the sink.
        """
        if severity not in SEVERITIES:
            raise ValueError("severity must be one of 'info', 'warning', 'error'")
        record = AuditRecord(
            audit_id=self._database.new_id(IdKind.AUDIT),
            ts_ms=int(self._database.clock.now().timestamp() * 1000),
            event=event,
            severity=severity,
            origin_module=origin.module,
            corr_id=origin.corr_id,
            tool=tool,
            token_id=origin.token_id,
            mcp_session_id=origin.mcp_session_id,
            task_id=origin.task_id,
            approval_id=approval_id,
            question_id=question_id,
            notification_id=None,
            artifact_id=None,
            send_id=None,
            decision=decision,
            decided_by=decided_by,
            outcome=outcome,
            error_code=error_code,
            latency_ms=latency_ms,
            args_digest=None,
            sha256=sha256,
            size_bytes=size_bytes,
            schema_version=self._database.schema_version,
        )
        await self._sink.append(record)
