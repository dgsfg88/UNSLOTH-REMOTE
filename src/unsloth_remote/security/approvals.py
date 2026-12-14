"""Storage-backed approvals behind the frozen ``ApprovalPort`` (task P7-2, §3.9).

The gateway never invents approvals and never executes them: it keeps one row per exact
action, hands the owner a card, and reports the owner's decision inside a short window.
This module is that record keeper — the replacement for the process-local
``GatewayState`` approval dict, so a restart no longer loses a pending decision (§3.15)
and the one-window rule (H-1) is enforced by the storage predicate rather than by two
independently written checks.

What the service guarantees
---------------------------

* **Exact-action binding.** A request is identified by ``action_fingerprint``; the same
  fingerprint re-attaches to the same record (``joined`` while pending, ``replayed``
  inside the decision's window) and **never** creates a second card (ADR-003 §3).
* **One card per action.** ``open`` presents the card only for a freshly created record;
  a joiner and a replay never send. ``present`` is idempotent on the stored
  ``telegram_message_id``.
* **Fail closed on delivery.** If the card cannot be delivered the row is expired with
  ``expired_reason='undeliverable'`` and the receipt says ``ok=False`` — an approval the
  owner never saw must never look answerable (ADR-003 §6).
* **One window, one meaning (H-1).** Resolvability is the repository's ``get`` (window
  anchored on ``terminal_at``); this module only *displays* ``resolvable_until`` from the
  same ``terminal_at``. Past the window every path answers ``unknown_approval``.
* **Single use and double-click safety.** Every transition is the repository's guarded
  ``UPDATE`` and ``rowcount`` is the only authority; a second tap returns the existing
  decision with ``delivery: repeat`` and changes nothing.
* **Owner authority.** Only ``telegram.owner_user_id`` may decide; anyone else is
  refused with ``forbidden_actor`` and audited. A service built without an owner refuses
  every decision (fail closed).
* **Revocation (H-3).** ``revoke`` expires every pending approval with
  ``expired_reason='token_rotated'``, wakes blocked callers with an ``expired`` decision
  and audits one row per record.
* **Durable counts.** ``pending_count`` and ``created_since`` read the repository's
  metadata counts (§3.13 pending cap, M-2 card budget) with no caching.

Persistence and restart
-----------------------

``rehydrate`` is the service's start-up pass: it fails closed on cards whose send never
committed, expires rows past their deadline, and returns the ids that are still
answerable. It is safe after the storage-level ``reconcile`` pass (both are idempotent)
and it never re-sends a card (§3.15).

Deliberately **not** here: card rendering and measurement (``mcp/text.py``, B-1), the
pending/card-rate caps and the blocking-wait permit (§3.13, owned by the gateway tools),
event publication, and the retention sweeper (``storage.reconcile``).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from unsloth_remote.config import GatewaySettings
from unsloth_remote.errors import error_for
from unsloth_remote.ports import (
    ApprovalRequest,
    ApprovalState,
    CardReceipt,
    Decision,
    DeliveryStatus,
    IdKind,
    Origin,
    Outcome,
    ResolutionLatch,
    RiskLevel,
)
from unsloth_remote.security.audit import (
    APPROVAL_DECIDED,
    APPROVAL_EXPIRED,
    APPROVAL_REJECTED,
    APPROVAL_REQUESTED,
    AuditTrail,
)
from unsloth_remote.security.cards import CardSender, require_card, ttl_seconds
from unsloth_remote.storage import ApprovalRecord, Database
from unsloth_remote.storage.identifiers import require_short_id
from unsloth_remote.storage.records import (
    ADMISSION_CREATED,
    ADMISSION_REFUSED,
)

__all__ = [
    "ApprovalDraft",
    "ApprovalOpened",
    "ApprovalRehydrated",
    "ApprovalService",
    "ApprovalText",
    "approval_resolvable_until",
]

_LOG: Final[logging.Logger] = logging.getLogger("unsloth_remote.security")

#: Retry hint returned with ``rate_limited`` when the joiner cap is reached (§3.13).
_JOINER_RETRY_S: Final[int] = 30

#: The only two decisions an owner can make (§3.9).
_DECISIONS: Final[frozenset[str]] = frozenset({"approved", "denied"})

#: Terminal states whose decision/expiry is reportable inside the window (§3.9).
_RESOLVABLE_STATES: Final[frozenset[str]] = frozenset({"approved", "denied", "expired"})


@dataclass(frozen=True, slots=True)
class ApprovalText:
    """The binding text of an approval card that the frozen request carrier omits.

    ``ports.ApprovalRequest`` is transport-only (§4.2.3), so a caller using the
    storage-backed ``present`` path for a **new** record supplies ``action``/``summary``/
    ``details`` here. It deliberately carries no card text (the request owns it) and no
    ids (the request owns them).
    """

    action: str
    summary: str
    details: str | None = None


@dataclass(frozen=True, slots=True)
class ApprovalDraft:
    """Everything one approval needs before the card is stored and sent (§3.6.3).

    The draft exists because the record must persist ``action`` and ``summary`` so a
    replay is byte-identical (§3.9 field list), while the frozen port carrier does not
    include them. The gateway tool layer builds a draft from the model's arguments after
    sanitisation, the secret scan and the card measurement.

    Attributes:
        approval_id: ``apr_`` + 16 hex, minted by the caller before rendering.
        owner_chat_id: the single owner chat (§3.12).
        action: the sanitised action text, byte-identical to the fingerprinted value.
        summary: the sanitised summary.
        details: the sanitised details, or ``None``.
        risk: the agent-declared label; never authority.
        action_fingerprint: sha256 of the canonical ``{action, summary, details, risk}``.
        card_text: the rendered card, transmitted byte-for-byte.
        card_sha256: ``sha256(card_text)``; the only persisted form of the text.
        expires_at: the decision deadline, UTC-aware.
        origin: trigger correlation (§4.2.3); never identity.
        task_id: display/dedupe hint only (§3.12).
    """

    approval_id: str
    owner_chat_id: int
    action: str
    summary: str
    details: str | None
    risk: RiskLevel
    action_fingerprint: str
    card_text: str
    card_sha256: str
    expires_at: datetime
    origin: Origin
    task_id: str | None = None


@dataclass(frozen=True, slots=True)
class ApprovalOpened:
    """Result of :meth:`ApprovalService.open` (§3.7.2 fingerprint-reuse table).

    Attributes:
        record: the stored record after the attempt (``created``/``joined`` are pending,
            ``replayed`` is terminal inside its window).
        outcome: ``created``, ``joined`` or ``replayed``.
        card: the outcome of presenting the card. For ``joined``/``replayed`` this is a
            synthetic ``ok=True`` receipt carrying the stored message id, because no
            second card was sent.
        resolvable_until: ``terminal_at + approval_replay_window_s``, or ``None`` while
            pending (§3.9).

    Failure modes: none; a frozen value.
    """

    record: ApprovalRecord
    outcome: str
    card: CardReceipt
    resolvable_until: datetime | None

    @property
    def is_pending(self) -> bool:
        """``True`` when the caller may block on this record (§3.7.2)."""
        return self.record.state == "pending"


@dataclass(frozen=True, slots=True)
class ApprovalRehydrated:
    """Counts produced by :meth:`ApprovalService.rehydrate` (§3.15 recovery queries).

    Attributes:
        pending: the ids still answerable after the pass, oldest first — the caller may
            audit or log the number, never a decision.
        expired_due: rows expired because their deadline had passed.
        expired_undeliverable: rows expired because their card commit never happened.
    """

    pending: tuple[str, ...]
    expired_due: int
    expired_undeliverable: int


def approval_resolvable_until(record: ApprovalRecord, *, replay_window_s: int) -> datetime | None:
    """Return ``terminal_at + approval_replay_window_s`` or ``None`` while pending.

    This is the only place the *displayed* resolvability instant is computed; whether a
    record is resolvable at all is decided by the repository's ``get`` (one predicate,
    ADR-003 compliance check), so the two can never drift.

    Args:
        record: the row to describe.
        replay_window_s: ``gateway.approval_replay_window_s``.

    Returns:
        The UTC instant after which every read answers ``unknown_approval``, or ``None``
        while the record is ``pending``.

    Failure modes: none; a pure function over the row.
    """
    if record.state == "pending" or record.terminal_at is None:
        return None
    return datetime.fromtimestamp(record.terminal_at + replay_window_s, UTC)


def _instant(epoch: int | None) -> datetime | None:
    """Convert stored epoch seconds to an aware UTC instant (``None`` passes through)."""
    return None if epoch is None else datetime.fromtimestamp(epoch, UTC)


class ApprovalService:
    """The §3.9 approval state machine over real storage, plus the frozen port.

    Inputs: the open database, the resolution latch, the card sender, the audit trail,
    the gateway settings and the owner's Telegram user id.

    Outputs: implements ``ports.ApprovalPort`` (``present``, ``wait``, ``cancel``) and
    adds the record-keeping methods the gateway tools need (``open``, ``get``,
    ``claim_delivery``, ``decide``, ``revoke``, ``rehydrate``).

    Failure modes: raises the §4.4.2 taxonomy errors ``unknown_approval``,
    ``rate_limited``, ``forbidden_actor``, ``invalid_argument``, ``storage_corrupt`` and
    the mapped storage errors; propagates :class:`asyncio.CancelledError` from a wait and
    leaves the record pending (§3.11 ``aborted``). No method logs or returns a card body,
    an action text, a reason or a token.
    """

    def __init__(
        self,
        *,
        database: Database,
        latch: ResolutionLatch,
        cards: CardSender,
        audit: AuditTrail,
        settings: GatewaySettings,
        owner_user_id: int | None,
    ) -> None:
        """Bind the service to its collaborators.

        Args:
            database: the open database (approvals repository, clock, ids, schema).
            latch: the resolve-once waiter seam (``events/latch.py``).
            cards: the card transport (P7-3).
            audit: the tier-1 audit trail; a failing append fails the operation.
            settings: the frozen gateway settings.
            owner_user_id: ``telegram.owner_user_id``; ``None`` refuses every decision.
        """
        self._database = database
        self._approvals = database.approvals
        self._latch = latch
        self._cards = cards
        self._audit = audit
        self._settings = settings
        self._owner_user_id = owner_user_id

    # ------------------------------------------------------------------ #
    # Record keeping (§3.9 transitions 1 and 6, §3.7.2 replay table)
    # ------------------------------------------------------------------ #

    async def open(self, draft: ApprovalDraft) -> ApprovalOpened:
        """Create, join or replay the record for one exact action, then present the card.

        Args:
            draft: the sanitised, rendered request.

        Returns:
            An :class:`ApprovalOpened`. ``created`` means a new row and a card was sent;
            ``joined`` means an existing pending row was reused (``join_count`` grew, no
            card); ``replayed`` means a terminal row inside its window is reported (no
            card). A delivery failure is returned in ``opened.card.ok`` so the caller can
            shape the tool result; the record is already expired in that case.

        Raises:
            UnslothRemoteError: ``rate_limited`` when the joiner cap is reached (the
                existing record and card are untouched); ``invalid_argument`` when the
                card exceeds the budget.
            ValueError: a malformed id or fingerprint, a digest that does not match the
                card, or a deadline that is naive or already past (programming errors,
                §4.2.1).
            AuditAppendError: an unaudited present is not allowed (§3.16).
        """
        self._require_draft(draft)
        now = self._database.now_epoch()
        admission = await self._approvals.create(
            action_fingerprint=draft.action_fingerprint,
            action=draft.action,
            summary=draft.summary,
            details=draft.details,
            risk=draft.risk.value,
            owner_chat_id=draft.owner_chat_id,
            card_sha256=draft.card_sha256,
            card_chars=len(draft.card_text),
            now=now,
            ttl_s=ttl_seconds(draft.expires_at, now=now),
            replay_window_s=self._settings.approval_replay_window_s,
            max_joiners=self._settings.max_joiners_per_approval,
            task_id=draft.task_id,
            mcp_session_id=draft.origin.mcp_session_id,
            approval_id=draft.approval_id,
            card_state="sent",
        )
        if admission.outcome == ADMISSION_REFUSED or admission.record is None:
            await self._audit.write(
                event=APPROVAL_REJECTED,
                origin=draft.origin,
                tool="request_approval",
                outcome=Outcome.rejected,
                error_code="rate_limited",
                approval_id=draft.approval_id,
            )
            raise error_for("rate_limited", retry_after_s=_JOINER_RETRY_S)

        record = admission.record
        card = await self._present_card(draft, record, send=admission.outcome == ADMISSION_CREATED)
        await self._audit.write(
            event=APPROVAL_REQUESTED,
            origin=draft.origin,
            tool="request_approval",
            outcome=Outcome.ok if card.ok else Outcome.failed,
            error_code=None if card.ok else (card.error_code or "telegram_unavailable"),
            approval_id=record.approval_id,
            sha256=record.card_sha256,
            size_bytes=record.card_chars,
        )
        fresh = await self._approvals.get_row(record.approval_id) or record
        _LOG.debug(
            "approval opened: outcome=%s state=%s joined=%d",
            admission.outcome,
            fresh.state,
            fresh.join_count,
        )
        return ApprovalOpened(
            record=fresh,
            outcome=admission.outcome,
            card=card,
            resolvable_until=approval_resolvable_until(
                fresh, replay_window_s=self._settings.approval_replay_window_s
            ),
        )

    async def present(
        self, request: ApprovalRequest, *, text: ApprovalText | None = None
    ) -> CardReceipt:
        """Present the card of an approval record, at most once (§3.15, frozen port).

        Args:
            request: the rendered card and ids. Its ``card_sha256`` must match the record
                it belongs to, or ``text`` must supply the binding fields of a new one.
            text: the sanitised ``action``/``summary``/``details``. Required only when
                the record does not exist yet, because ``ports.ApprovalRequest`` carries
                no binding text by design; the service refuses to invent it.

        Returns:
            The :class:`~unsloth_remote.ports.CardReceipt`. A record that already has a
            ``telegram_message_id`` returns ``ok=True`` with that id and sends nothing.

        Raises:
            ValueError: the record is unknown and ``text`` was not supplied, the stored
                digest differs from the request's, or the deadline is past.
            UnslothRemoteError: the same codes as :meth:`open`.
        """
        existing = await self._approvals.get_row(request.approval_id)
        if existing is None:
            if text is None:
                raise ValueError(
                    "present() needs the binding action/summary for a new record; "
                    "use open(ApprovalDraft(...)) or pass text=ApprovalText(...)"
                )
            opened = await self.open(
                ApprovalDraft(
                    approval_id=request.approval_id,
                    owner_chat_id=request.owner_chat_id,
                    action=text.action,
                    summary=text.summary,
                    details=text.details,
                    risk=request.risk,
                    action_fingerprint=request.action_fingerprint,
                    card_text=request.card_text,
                    card_sha256=request.card_sha256,
                    expires_at=request.expires_at,
                    origin=request.origin,
                )
            )
            return opened.card
        if existing.card_sha256 != request.card_sha256:
            raise ValueError("the presented card is not the card bound to this approval_id")
        if existing.telegram_message_id is not None:
            return CardReceipt(
                ok=True, telegram_message_id=existing.telegram_message_id, error_code=None
            )
        if existing.state != "pending":
            return CardReceipt(ok=False, telegram_message_id=None, error_code="unknown_approval")
        draft = ApprovalDraft(
            approval_id=existing.approval_id,
            owner_chat_id=existing.owner_chat_id,
            action=existing.action,
            summary=existing.summary,
            details=existing.details,
            risk=RiskLevel(existing.risk),
            action_fingerprint=existing.action_fingerprint,
            card_text=request.card_text,
            card_sha256=request.card_sha256,
            expires_at=datetime.fromtimestamp(existing.expires_at, UTC),
            origin=request.origin,
            task_id=existing.task_id,
        )
        return await self._present_card(draft, existing, send=True)

    # ------------------------------------------------------------------ #
    # Resolution (§3.7.3, §3.9 transitions 2–4)
    # ------------------------------------------------------------------ #

    async def get(self, approval_id: str) -> ApprovalRecord | None:
        """Return the record only while it is resolvable (H-1), expiring lazily.

        Args:
            approval_id: the ``apr_`` id from an untrusted caller.

        Returns:
            ``pending`` and unexpired, or terminal inside its window; ``None`` for an
            unknown/closed/out-of-window id — which every caller must report as
            ``unknown_approval``, byte-identical to an id that never existed.
        """
        return await self._approvals.get(
            approval_id,
            now=self._database.now_epoch(),
            replay_window_s=self._settings.approval_replay_window_s,
        )

    async def claim_delivery(self, approval_id: str) -> DeliveryStatus:
        """Mark this report as the first delivery of the decision, at most once.

        A lazily expired ``timeout`` approval has no decision to deliver, so the first
        delivery claim also writes its single ``APPROVAL_EXPIRED`` audit row: the mark
        is at-most-once, so exactly one reader records the expiry, and repeats audit
        nothing. ``undeliverable`` is audited by the failed present and
        ``token_rotated`` by revocation, so those reasons are never audited here.

        Args:
            approval_id: the record id.

        Returns:
            ``first`` for the one call that set ``delivered_at``, ``repeat`` for every
            later read inside the window (§3.9 transition 4, ADR-003).

        Raises:
            UnslothRemoteError: ``unknown_approval`` when the id does not exist.
            AuditAppendError: an unaudited expiry is not allowed (§3.16).
        """
        mark = await self._approvals.mark_delivered(approval_id, now=self._database.now_epoch())
        if not mark.known:
            raise error_for("unknown_approval")
        if mark.first:
            record = await self._approvals.get_row(approval_id)
            if (
                record is not None
                and record.state == "expired"
                and record.expired_reason == "timeout"
            ):
                # A lazy expiry is a transition no caller performed explicitly (the
                # storage read did), so the first report records it. `undeliverable`
                # is audited by the failed present and `token_rotated` by revoke;
                # auditing again here would duplicate the same fact.
                await self._audit.write(
                    event=APPROVAL_EXPIRED,
                    origin=self._system_origin("mcp"),
                    outcome=Outcome.ok,
                    decision="expired",
                    approval_id=approval_id,
                )
        return DeliveryStatus.first if mark.first else DeliveryStatus.repeat

    async def wait(self, approval_id: str, deadline: float) -> Decision | None:
        """Await the owner's decision for one approval (§3.7.3, frozen port).

        Storage is authoritative: the row is read first, so a decision made before the
        wait started is still returned; a decision made while blocked wakes the latch and
        is then re-read. ``None`` means "still pending at the deadline" and is never an
        error.

        Args:
            approval_id: the ``apr_`` id.
            deadline: a **monotonic** deadline in ``Clock.monotonic`` seconds.

        Returns:
            The :class:`~unsloth_remote.ports.Decision` (``approved``/``denied``/
            ``expired``) with its ``delivery`` mark, or ``None`` while pending.

        Raises:
            UnslothRemoteError: ``unknown_approval`` when the id is unknown, closed or
                past its resolvability window.
            asyncio.CancelledError: the caller went away; the record stays pending.
        """
        record = await self.get(approval_id)
        if record is None:
            await self._audit_unknown(approval_id)
            raise error_for("unknown_approval")
        if record.state == "pending":
            await self._latch.wait(approval_id, deadline)
            record = await self.get(approval_id)
            if record is None:  # the window elapsed while this call was blocked
                await self._audit_unknown(approval_id)
                raise error_for("unknown_approval")
            if record.state == "pending":
                return None
        return await self._decision(record)

    async def decide(
        self,
        approval_id: str,
        *,
        decision: str,
        decided_by: int,
        reason: str | None = None,
    ) -> Decision:
        """Apply the owner's decision; the first tap wins (callback path, §3.9 rule 2).

        Args:
            approval_id: the record id from the tapped button.
            decision: ``approved`` or ``denied``.
            decided_by: the tapping Telegram user id; only the configured owner is
                accepted (ADR-003 compliance check).
            reason: the owner's optional, already-sanitised reply text.

        Returns:
            The resulting :class:`~unsloth_remote.ports.Decision`. When this call lost the
            race (a double tap, or a lazy expiry), the record is returned unchanged with
            ``delivery: repeat`` and nothing is written.

        Raises:
            ValueError: ``decision`` is outside the frozen vocabulary, or ``decided_by``
                is not a positive id.
            UnslothRemoteError: ``forbidden_actor`` for a non-owner tap,
                ``unknown_approval`` for an unknown or out-of-window id.
        """
        if decision not in _DECISIONS:
            raise ValueError("decision must be 'approved' or 'denied'")
        if decided_by <= 0:
            raise ValueError("decided_by is mandatory on a decision (M-9)")
        origin = self._system_origin("telegram")
        if self._owner_user_id is None or decided_by != self._owner_user_id:
            await self._audit.write(
                event=APPROVAL_REJECTED,
                origin=origin,
                outcome=Outcome.rejected,
                error_code="forbidden_actor",
                approval_id=approval_id,
            )
            raise error_for("forbidden_actor")

        outcome = await self._approvals.decide(
            approval_id,
            decision=decision,
            decided_by=decided_by,
            now=self._database.now_epoch(),
            reason=reason,
        )
        if outcome.record is None:
            raise error_for("unknown_approval")
        if not outcome.applied:
            await self._audit.write(
                event=APPROVAL_REJECTED,
                origin=origin,
                outcome=Outcome.rejected,
                error_code="callback_rejected",
                approval_id=approval_id,
                decision=outcome.record.state,
            )
            return self._build_decision(outcome.record, DeliveryStatus.repeat)

        carrier = self._build_decision(outcome.record, DeliveryStatus.first)
        await self._audit.write(
            event=APPROVAL_DECIDED,
            origin=origin,
            outcome=Outcome.ok,
            decision=outcome.record.state,
            decided_by=decided_by,
            approval_id=approval_id,
        )
        self._latch.resolve(approval_id, carrier)
        return carrier

    async def cancel(self, record_id: str, reason: str) -> None:
        """Best-effort withdrawal of a card (frozen port, H-3). Never raises.

        Args:
            record_id: the ``apr_`` id.
            reason: a short reason code (``token_rotated``).

        Returns:
            ``None``. A failed edit is audited; the record has already expired, so the
            card can no longer authorise anything.
        """
        try:
            await self._cards.cancel(record_id, reason)
        except Exception:  # best effort: a failed edit must not break revocation
            await self._audit.write(
                event=APPROVAL_REJECTED,
                origin=self._system_origin("telegram"),
                outcome=Outcome.failed,
                error_code="telegram_unavailable",
                approval_id=record_id,
            )

    # ------------------------------------------------------------------ #
    # Revocation and restart (§3.9 rule 5, §3.15)
    # ------------------------------------------------------------------ #

    async def revoke(self, *, reason: str = "token_rotated") -> int:
        """Expire every pending approval with an explicit reason (H-3).

        Args:
            reason: ``token_rotated`` (emergency revocation) or ``undeliverable``.

        Returns:
            The number of rows expired. Each one is audited and its blocked waiters are
            woken with an ``expired`` decision, so a leaked token cannot keep a decision
            alive (ADR-003 §7).

        Raises:
            ValueError: ``reason`` is outside the frozen enum.
        """
        now = self._database.now_epoch()
        pending = await self._approvals.list_pending(now=now)
        expired = await self._approvals.expire_pending(now=now, reason=reason)
        origin = self._system_origin("main")
        for record in pending:
            row = await self._approvals.get_row(record.approval_id)
            if (
                row is None or row.state != "expired" or row.expired_reason != reason
            ):  # pragma: no cover - raced row (decided, or expired by another reason)
                continue
            await self._audit.write(
                event=APPROVAL_EXPIRED,
                origin=origin,
                outcome=Outcome.ok,
                decision="expired",
                approval_id=row.approval_id,
            )
            self._latch.resolve(row.approval_id, self._build_decision(row, DeliveryStatus.first))
        _LOG.warning("approvals revoked: expired=%d reason=%s", expired, reason)
        return expired

    # ------------------------------------------------------------------ #
    # Durable volume counts (§3.13, M-2; P7-4f)
    # ------------------------------------------------------------------ #

    async def pending_count(self) -> int:
        """Return the number of durably pending approval records (§3.13 pending cap).

        Delegates to the repository's metadata query, so the count survives a restart,
        crash loop or out-of-band decision/expiry. No caching and no secrets are
        involved; only the stored state is counted.

        Returns:
            The count of rows in state ``pending``.

        Failure modes: mapped storage errors only.
        """
        return await self._approvals.count_pending()

    async def created_since(self, since_epoch: int) -> int:
        """Count approval records created at or after a wall-clock instant (M-2).

        Args:
            since_epoch: inclusive lower bound on ``created_at`` in **wall-clock epoch
                seconds** (not a monotonic clock reading), matching the stored column.

        Returns:
            The durable count of rows with ``created_at >= since_epoch``; derived from
            storage so the rolling-hour card budget cannot be reset by a restart.

        Failure modes: mapped storage errors only.
        """
        return await self._approvals.count_created_since(since_epoch)

    async def rehydrate(self) -> ApprovalRehydrated:
        """Fail closed after a restart and report what is still answerable (§3.15).

        Runs the §3.15 recovery queries in order: cards whose send never committed are
        expired as ``undeliverable`` (including a ``pending`` row with no committed
        ``telegram_message_id``, which is the crash-between-commit-and-send or
        send-and-commit case of TM-87), rows past their deadline are expired as
        ``timeout``, and the remaining pending ids are returned. No card is ever re-sent,
        no decided row is touched, and nothing is resurrected.

        Returns:
            An :class:`ApprovalRehydrated`; the caller audits the counts (reconciliation
            owns the global pass, so this method writes no summary row itself).

        Failure modes: mapped storage errors only.
        """
        now = self._database.now_epoch()
        undeliverable = await self._approvals.fail_unsent_cards(now=now)
        for record in await self._approvals.list_pending(now=now):
            if record.telegram_message_id is None:
                if await self._approvals.mark_card_failed(record.approval_id, now=now):
                    undeliverable += 1
        due = await self._approvals.expire_due(now=now)
        pending = await self._approvals.list_pending(now=now)
        _LOG.info(
            "approvals rehydrated: pending=%d expired_due=%d undeliverable=%d",
            len(pending),
            due,
            undeliverable,
        )
        return ApprovalRehydrated(
            pending=tuple(record.approval_id for record in pending),
            expired_due=due,
            expired_undeliverable=undeliverable,
        )

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #

    def _require_draft(self, draft: ApprovalDraft) -> None:
        """Validate a draft before anything is stored or sent.

        Raises:
            ValueError: malformed id/fingerprint, an unsafe owner chat id, a digest that
                does not match the card, or a naive/past deadline.
            UnslothRemoteError: ``invalid_argument`` when the card exceeds the budget.
        """
        require_short_id(draft.approval_id, field="approval_id")
        if not draft.approval_id.startswith("apr_"):
            raise ValueError("approval_id must be an 'apr_' id")
        if draft.owner_chat_id == 0:
            raise ValueError("owner_chat_id must not be 0")
        if len(draft.action_fingerprint) != 64:
            raise ValueError("action_fingerprint must be a sha256 hex digest")
        require_card(
            card_text=draft.card_text,
            card_sha256=draft.card_sha256,
            settings=self._settings,
        )
        ttl_seconds(draft.expires_at, now=self._database.now_epoch())

    async def _present_card(
        self, draft: ApprovalDraft, record: ApprovalRecord, *, send: bool
    ) -> CardReceipt:
        """Send the card for a record at most once, failing closed on delivery failure.

        Args:
            draft: the request the card was rendered for.
            record: the stored row.
            send: ``False`` for a joiner/replay (no second card, §3.7.2).

        Returns:
            ``ok=True`` with the stored message id when nothing was sent, otherwise the
            sender's receipt. ``ok=False`` means the row is now ``expired`` with
            ``expired_reason='undeliverable'``.

        Failure modes: propagates :class:`asyncio.CancelledError` (the row stays pending
        and expires by deadline); any other sender exception is treated as a delivery
        failure, never as success.
        """
        if not send:
            return CardReceipt(
                ok=True, telegram_message_id=record.telegram_message_id, error_code=None
            )
        request = ApprovalRequest(
            approval_id=draft.approval_id,
            owner_chat_id=draft.owner_chat_id,
            card_text=draft.card_text,
            card_sha256=draft.card_sha256,
            action_fingerprint=draft.action_fingerprint,
            risk=draft.risk,
            expires_at=draft.expires_at,
            origin=draft.origin,
        )
        try:
            receipt = await self._cards.present(request)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a broken transport must not look like a sent card
            _LOG.error("approval card send raised: error_class=%s", type(exc).__name__)
            receipt = CardReceipt(
                ok=False, telegram_message_id=None, error_code="telegram_unavailable"
            )
        if not receipt.ok:
            await self._approvals.mark_card_failed(
                draft.approval_id, now=self._database.now_epoch()
            )
            return receipt
        if receipt.telegram_message_id is not None:
            await self._approvals.attach_card(
                draft.approval_id, telegram_message_id=receipt.telegram_message_id
            )
        return receipt

    async def _decision(self, record: ApprovalRecord) -> Decision:
        """Build the decision for a terminal, resolvable record and claim its delivery.

        The single lazy-timeout expiry audit row is written by :meth:`claim_delivery`
        when the delivery mark flips ``first`` (the one place both the blocking ``wait``
        and the ``get`` + ``claim_delivery`` resume paths converge), so the two report
        paths can never disagree or double-audit.
        """
        delivery = await self.claim_delivery(record.approval_id)
        return self._build_decision(record, delivery)

    def _build_decision(self, record: ApprovalRecord, delivery: DeliveryStatus) -> Decision:
        """Build the frozen ``Decision`` carrier from one terminal row.

        ``decided_at`` is the decision instant for ``approved``/``denied`` and the
        ``terminal_at`` (i.e. ``expires_at``) for ``expired``; ``decided_by`` is ``0`` for
        an expiry because nobody decided it, and the delivery flag describes *this*
        report.
        """
        if record.state not in _RESOLVABLE_STATES:
            raise error_for("storage_corrupt")
        decided_at = _instant(record.decided_at or record.terminal_at or record.expires_at)
        if decided_at is None:  # pragma: no cover - expires_at is NOT NULL in the schema
            raise error_for("storage_corrupt")
        return Decision(
            state=ApprovalState(record.state),
            decided_at=decided_at,
            decided_by=record.decided_by or 0,
            reason=record.reason,
            delivery=delivery,
        )

    async def _audit_unknown(self, approval_id: str) -> None:
        """Audit a read of an unknown/closed/expired-window approval id (no decision)."""
        await self._audit.write(
            event=APPROVAL_REJECTED,
            origin=self._system_origin("mcp"),
            outcome=Outcome.rejected,
            error_code="unknown_approval",
            approval_id=approval_id,
        )

    def _system_origin(self, module: str) -> Origin:
        """Origin for an event that did not come from one MCP tool call (§4.2.3).

        ``module`` is ``telegram`` for a tap or an answer, ``mcp`` for a read whose origin
        the frozen port does not carry (a wait), and ``main`` for a start-up action such
        as revocation. The correlation id is minted from the injected generator so the
        row is still traceable; it is never identity and never authorisation.
        """
        return Origin(
            module=module,
            corr_id=self._database.new_id(IdKind.CORRELATION),
            received_at=self._database.clock.now(),
        )
