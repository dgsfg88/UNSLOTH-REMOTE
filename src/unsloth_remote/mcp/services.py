"""Injected service bundle for the gateway tools (§3.18, §4.2.3).

The gateway never sends anything itself: it resolves a tool call into a request
against one of its injected ports and awaits a receipt (§3.18). This module is that
bundle, plus the small amount of glue the composition root needs to wire it.

The bundle is deliberately **one object**: a handler cannot reach a Telegram client,
a model, a database or the filesystem from here — only the six communication seams
(including the workspace ingress resolver) and the owner chat id. That is the
structural half of "no shell, no model control, no arbitrary path" (§1.1, §3.16), and
it is why the tool tests can run with fakes only. The workspace seam is the single
controlled exception of v1.1: ``send_workspace_file`` may ask it to read a regular file
inside an owner-configured root, and the resolver — never the gateway — performs the
containment and read (§3.7.7, ADR-004).

Task P7-4c adds two structural backend protocols (:class:`ApprovalBackend` and
:class:`QuestionBackend`). They extend the frozen ``ApprovalPort``/``QuestionPort``
methods (``present``/``wait``/``cancel``) with the record-keeping methods the P7-2
services expose (``open``/``get``/``claim_delivery``/``revoke``), so the gateway tool
layer talks to the storage-backed ``ApprovalService``/``QuestionService`` as the
authoritative record store without depending on their concrete classes. Task P7-4g
adds the durable volume counts (``pending_count``/``created_since``) that back the
pending caps and the rolling-hour card budget (§3.13, M-2, SR-28): a restart or an
out-of-band decision cannot reset either control because the counts are read from
storage, never from process memory. The protocols are structural: the real services
satisfy them without an explicit base class, and the unit-suite fakes implement the
same surface.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from unsloth_remote.errors import error_for
from unsloth_remote.ports import (
    ApprovalPort,
    ArtifactEgressPort,
    DeliveryStatus,
    MediaRecord,
    NotificationPort,
    QuestionPort,
    StatusPort,
)

if TYPE_CHECKING:  # pragma: no cover - typing only; the services are injected at runtime
    from unsloth_remote.security.approvals import ApprovalDraft, ApprovalOpened
    from unsloth_remote.security.questions import QuestionDraft, QuestionOpened
    from unsloth_remote.storage import ApprovalRecord, QuestionRecord

__all__ = ["ApprovalBackend", "GatewayServices", "QuestionBackend", "WorkspaceIngressPort"]


class ApprovalBackend(ApprovalPort, Protocol):
    """The approval service slice the gateway tools rely on (P7-2, §3.9, §3.7.2).

    ``ApprovalService`` satisfies this structurally. The frozen ``present``/``wait``/
    ``cancel`` methods are inherited from :class:`~unsloth_remote.ports.ApprovalPort`;
    the four additional methods are the record-keeping operations of P7-2.
    """

    async def open(self, draft: ApprovalDraft) -> ApprovalOpened:
        """Create, join or replay the record for one exact action and present its card.

        Inputs: the sanitised, rendered draft (id minted before rendering).
        Outputs: the :class:`~unsloth_remote.security.approvals.ApprovalOpened` outcome.
        Failure modes: ``rate_limited`` when the joiner cap is reached; ``invalid_argument``
        for an over-budget card; mapped storage/audit errors.
        """
        ...

    async def get(self, approval_id: str) -> ApprovalRecord | None:
        """Return the resolvable record (``pending`` or terminal inside the window).

        Inputs: the ``apr_`` id from an untrusted caller.
        Outputs: the stored row, or ``None`` for unknown/closed/out-of-window ids.
        Failure modes: mapped storage errors only.
        """
        ...

    async def claim_delivery(self, approval_id: str) -> DeliveryStatus:
        """Mark this report as the first delivery at most once.

        Inputs: the record id. Outputs: ``first`` or ``repeat``.
        Failure modes: ``unknown_approval`` when the id does not exist.
        """
        ...

    async def revoke(self, *, reason: str = "token_rotated") -> int:
        """Expire every pending approval with an explicit reason (H-3).

        Inputs: the frozen expiry reason. Outputs: how many rows were expired.
        Failure modes: ``ValueError`` for a reason outside the closed enum.
        """
        ...

    async def pending_count(self) -> int:
        """Return the durable count of pending approval records (§3.13, P7-4g).

        Inputs: none. Outputs: the number of stored rows in state ``pending``, read from
        storage so a restart or out-of-band decision cannot reset the pending cap.
        Failure modes: mapped storage errors only.
        """
        ...

    async def created_since(self, since_epoch: int) -> int:
        """Count approval records created at or after a wall-clock instant (M-2, P7-4g).

        Inputs: ``since_epoch`` — inclusive lower bound on ``created_at`` in epoch
        seconds (wall clock, not monotonic). Outputs: the durable count backing the
        shared rolling-hour interactive-card budget. Failure modes: mapped storage
        errors only.
        """
        ...


class QuestionBackend(QuestionPort, Protocol):
    """The question service slice the gateway tools rely on (P7-2, §3.10, §3.7.4).

    ``QuestionService`` satisfies this structurally. The frozen ``present``/``wait``/
    ``cancel`` methods are inherited from :class:`~unsloth_remote.ports.QuestionPort`.
    """

    async def open(self, draft: QuestionDraft) -> QuestionOpened:
        """Store a new pending question and present its card.

        Inputs: the sanitised, rendered draft (id minted before rendering).
        Outputs: the :class:`~unsloth_remote.security.questions.QuestionOpened` outcome.
        Failure modes: ``invalid_argument`` for an over-budget card; mapped storage/audit
        errors.
        """
        ...

    async def get(self, question_id: str) -> QuestionRecord | None:
        """Return the resolvable record (``pending`` or terminal inside the window).

        Inputs: the ``qst_`` id from an untrusted caller.
        Outputs: the stored row, or ``None`` for unknown/closed/out-of-window ids.
        Failure modes: mapped storage errors only.
        """
        ...

    async def claim_delivery(self, question_id: str) -> DeliveryStatus:
        """Mark this report as the first delivery of the answer at most once.

        Inputs: the record id. Outputs: ``first`` or ``repeat``.
        Failure modes: ``unknown_question`` when the id does not exist.
        """
        ...

    async def revoke(self, *, reason: str = "token_rotated") -> int:
        """Expire every pending question with an explicit reason (H-3).

        Inputs: the frozen expiry reason. Outputs: how many rows were expired.
        Failure modes: ``ValueError`` for a reason outside the closed enum.
        """
        ...

    async def pending_count(self) -> int:
        """Return the durable count of pending question records (§3.13, P7-4g).

        Inputs: none. Outputs: the number of stored rows in state ``pending``, read from
        storage so a restart or out-of-band answer cannot reset the pending cap.
        Failure modes: mapped storage errors only.
        """
        ...

    async def created_since(self, since_epoch: int) -> int:
        """Count question records created at or after a wall-clock instant (M-2, P7-4g).

        Inputs: ``since_epoch`` — inclusive lower bound on ``created_at`` in epoch
        seconds (wall clock, not monotonic). Outputs: the durable count backing the
        shared rolling-hour interactive-card budget. Failure modes: mapped storage
        errors only.
        """
        ...


class WorkspaceIngressPort(Protocol):
    """The workspace resolver/ingest slice ``send_workspace_file`` relies on (§3.7.7).

    ``media.workspace.WorkspaceFileIngress`` satisfies this structurally: the gateway
    forwards the untrusted path string and never opens, resolves or lists a file
    itself. The resolver validates roots, containment, links and type, reads one
    descriptor with a hard cap, and commits a ready artifact (ADR-004 §3).
    """

    async def ingest(self, path: str) -> MediaRecord:
        """Resolve, validate and store one file inside an owner-configured root.

        Inputs: the model-supplied path (absolute, or relative with exactly one root).
        Outputs: the stored :class:`~unsloth_remote.ports.MediaRecord` (``ready``).
        Failure modes: raises :class:`~unsloth_remote.errors.UnslothRemoteError` with
        one of the frozen workspace/media ingest codes; never echoes a path or bytes.
        """
        ...


class _UnavailableWorkspaceIngress:
    """Fail-closed default used until P7-9 injects the real resolver.

    Construction of :class:`GatewayServices` without an explicit workspace port still
    succeeds (existing callers in earlier phases keep working), but
    ``send_workspace_file`` then answers ``workspace_root_not_configured`` and never
    touches the filesystem.
    """

    async def ingest(self, path: str) -> MediaRecord:
        """Always fail closed with the frozen pre-ingest code. Never touches a file."""
        raise error_for(
            "workspace_root_not_configured",
            message="workspace ingress is not wired",
        )


@dataclass(frozen=True, slots=True)
class GatewayServices:
    """Everything the seven tools may talk to (§3.12, §3.18).

    Attributes:
        owner_chat_id: the single owner Telegram chat every delivery targets. Studio
            transmits nothing that identifies a chat, thread or persona (P1-3 §7.1),
            so routing is a configuration value, never an argument (``task_id`` is a
            display hint and is explicitly **not** a routing key, §3.12).
        notification: ``notify_user`` transport (``telegram/notifier.py``, P7-1).
        approval: ``request_approval``/``wait_for_approval`` backend
            (``security.approvals.ApprovalService``, P7-2).
        question: ``ask_user`` backend (``security.questions.QuestionService``, P7-2).
        artifact: ``send_file``/``send_workspace_file`` egress (``media/egress.py``, P5-8).
        status: ``get_status`` snapshot (``mcp/status.py`` by default).
        workspace: ``send_workspace_file`` resolver/ingest seam
            (``media.workspace.WorkspaceFileIngress``, P7-9). The default fails closed
            with ``workspace_root_not_configured`` so an unwired gateway never reads a
            file.

    Failure modes: none; the bundle is a frozen value and performs no I/O. A port that
    is missing is a construction error (``TypeError``), never a late ``AttributeError``
    inside a tool call; the workspace seam has a fail-closed default only to keep the
    pre-P7-9 composition root bootable.
    """

    owner_chat_id: int
    notification: NotificationPort
    approval: ApprovalBackend
    question: QuestionBackend
    artifact: ArtifactEgressPort
    status: StatusPort
    workspace: WorkspaceIngressPort = field(default_factory=_UnavailableWorkspaceIngress)
