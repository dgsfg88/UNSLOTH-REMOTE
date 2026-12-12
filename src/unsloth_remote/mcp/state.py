"""Gateway record state: approvals, questions, caps and idempotency (§3.7-§3.13).

This module owns the *behaviour* §3 freezes for a record — fingerprint reuse, joiners,
the one-window rule, first-answer-wins, pending caps, the rolling-hour card budget and
the idempotency windows — and nothing else. Delivery stays behind the five ports
(§3.18), and durability is the storage layer's job (P2-2/P7-2): the records here are
process-local and the port is the authority on what the owner decided, which is exactly
why a restart can never duplicate a card (§3.15 "never re-send or re-create a card").

Concurrency
-----------
Every state transition in this module is a **synchronous** method: there is no
``await`` between reading a record and writing it, and the gateway runs on one event
loop, so a transition is atomic without a lock. That is deliberate. A lock held across
``port.wait`` would let one blocked approval starve ``initialize``/``tools/list``,
which is the availability failure H-4/SR-15 forbids.

The one-window rule (H-1) is implemented once, in
:meth:`GatewayState.resolvable_state`: a decision (or an expiry) is reportable only
until ``terminal_at + approval_replay_window_s``. Past it the record answers exactly
like an id that never existed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from unsloth_remote.config import GatewaySettings
from unsloth_remote.ports import Clock, RiskLevel

from .limits import ConcurrencyGate, DedupeCache, PendingCounters, RateWindow

__all__ = [
    "EXPIRED_TIMEOUT",
    "EXPIRED_TOKEN_ROTATED",
    "EXPIRED_UNDELIVERABLE",
    "ApprovalRecord",
    "GatewayState",
    "QuestionRecord",
]

#: ``expired_reason`` values (§3.9). The set is closed and not extensible.
EXPIRED_TIMEOUT = "timeout"
EXPIRED_UNDELIVERABLE = "undeliverable"
EXPIRED_TOKEN_ROTATED = "token_rotated"

#: Approval states that mean "the owner decided" (§3.9).
_DECIDED = frozenset({"approved", "denied"})


@dataclass(slots=True)
class ApprovalRecord:
    """One approval record (§3.9 persistence contract, process-local).

    It carries exactly the fields the frozen table names, minus storage-only columns.
    There is deliberately **no** ``consumed_at`` and **no** ``card_text``: a decision
    is not consumed by delivery, and the rendered card is represented by its digest so
    the display-equals-fingerprint invariant is testable without storing a body.

    Failure modes: none; the type is a passive record mutated only by the synchronous
    transitions of :class:`GatewayState`.
    """

    approval_id: str
    action_fingerprint: str
    action: str
    summary: str
    details: str | None
    risk: RiskLevel
    task_id: str | None
    mcp_session_id: str | None
    state: str
    created_at: datetime
    expires_at: datetime
    card_sha256: str
    terminal_at: datetime | None = None
    decided_at: datetime | None = None
    decided_by: int | None = None
    reason: str | None = None
    delivered_at: datetime | None = None
    delivery_count: int = 0
    join_count: int = 0
    expired_reason: str | None = None

    @property
    def pending(self) -> bool:
        """``True`` while the card is live and answerable. Failure modes: none."""
        return self.state == "pending"

    @property
    def decided(self) -> bool:
        """``True`` when the owner approved or denied this exact text. Never raises."""
        return self.state in _DECIDED


@dataclass(slots=True)
class QuestionRecord:
    """One question record (§3.10 state machine, process-local).

    ``answer_text``/``answer_choice`` hold the owner's reply; the raw text is capped at
    4000 characters on the way in (M-10) and is never logged.

    Failure modes: none.
    """

    question_id: str
    question: str
    options: tuple[str, ...]
    allow_free_text: bool
    task_id: str | None
    mcp_session_id: str | None
    state: str
    created_at: datetime
    expires_at: datetime
    card_sha256: str
    terminal_at: datetime | None = None
    answered_at: datetime | None = None
    answer_text: str | None = None
    answer_choice: int | None = None
    answer_choice_text: str | None = None
    delivered_at: datetime | None = None
    delivery_count: int = 0
    expired_reason: str | None = None

    @property
    def pending(self) -> bool:
        """``True`` while the card is live and answerable. Failure modes: none."""
        return self.state == "pending"


class GatewayState:
    """Process-local gateway state plus the §3.13 volume controls.

    Args:
        settings: the frozen ``gateway.*`` block (caps, windows, TTLs).
        clock: the process clock; monotonic readings drive windows, wall readings drive
            timestamps and expiry comparisons.

    Failure modes: :class:`ValueError` from a limiter when a cap is not positive —
    configuration validation already refuses those values, so it can only be a
    programming error.
    """

    __slots__ = (
        "_approval_by_fingerprint",
        "_cards",
        "_global",
        "_per_tool",
        "approvals",
        "clock",
        "counters",
        "notify_dedupe",
        "questions",
        "send_dedupe",
        "settings",
        "waits",
    )

    def __init__(self, settings: GatewaySettings, clock: Clock) -> None:
        """Build the state store and its limiters (see the class docstring)."""
        self.settings = settings
        self.clock = clock
        self.approvals: dict[str, ApprovalRecord] = {}
        self.questions: dict[str, QuestionRecord] = {}
        self._approval_by_fingerprint: dict[str, str] = {}
        self.counters = PendingCounters()
        self.waits = ConcurrencyGate(settings.max_concurrent_waits)
        limits = settings.rate_limits
        self._per_tool: dict[str, RateWindow] = {
            "notify_user": RateWindow(limits.notify_user),
            "request_approval": RateWindow(limits.request_approval),
            "wait_for_approval": RateWindow(limits.wait_for_approval),
            "ask_user": RateWindow(limits.ask_user),
            "send_file": RateWindow(limits.send_file),
            "get_status": RateWindow(limits.get_status),
        }
        self._global = RateWindow(limits.global_)
        self._cards = RateWindow(settings.approval_cards_per_hour, window_s=3600.0)
        self.notify_dedupe: DedupeCache[tuple[str, str]] = DedupeCache(
            window_s=float(settings.notify_dedupe_window_s)
        )
        self.send_dedupe: DedupeCache[tuple[str, str]] = DedupeCache(
            window_s=float(settings.artifact_dedupe_window_s)
        )

    # ------------------------------------------------------------------ #
    # volume controls (§3.5, §3.13)
    # ------------------------------------------------------------------ #

    def check_tool_rate(self, tool: str, now: float) -> int | None:
        """Charge one request against the per-tool and global windows.

        Args:
            tool: one of the six tool names.
            now: a monotonic reading in seconds.

        Returns:
            ``None`` when admitted, else the ``retry_after_s`` hint for
            ``rate_limited``.
        Failure modes: none. The global window is charged first so one abusive tool
        cannot spend another tool's budget.
        """
        global_retry = self._global.take(now)
        if global_retry is not None:
            return global_retry
        window = self._per_tool.get(tool)
        if window is None:
            return None
        return window.take(now)

    def check_card_budget(self, now: float) -> int | None:
        """Charge one interactive card against the rolling-hour guard (M-2).

        Args:
            now: a monotonic reading in seconds.

        Returns:
            ``None`` when a card may be rendered, else ``retry_after_s``.
        Failure modes: none. Over the cap no card is created and nothing is queued.
        """
        return self._cards.take(now)

    def begin_wait(self) -> bool:
        """Take one server-wide blocking-wait permit (§3.13).

        Returns:
            ``True`` when the caller may block, ``False`` at
            ``gateway.max_concurrent_waits`` (the caller then answers
            ``pending_limit_reached`` with ``retry_after_s: 30``).
        Failure modes: none.
        """
        acquired = self.waits.try_acquire()
        if acquired:
            self.counters.waits += 1
        return acquired

    def end_wait(self) -> None:
        """Return a blocking-wait permit. Never raises; clamps at zero."""
        self.waits.release()
        if self.counters.waits > 0:
            self.counters.waits -= 1

    # ------------------------------------------------------------------ #
    # approvals (§3.9)
    # ------------------------------------------------------------------ #

    def create_approval(
        self,
        *,
        approval_id: str,
        action: str,
        summary: str,
        details: str | None,
        risk: RiskLevel,
        fingerprint: str,
        card_sha256: str,
        task_id: str | None,
        mcp_session_id: str | None,
    ) -> ApprovalRecord:
        """Create a new ``pending`` approval record.

        Inputs: the id the caller already rendered into the card, the already-sanitised
        card fields, the fingerprint and digest, and the correlation ids. Outputs: the
        stored record, with ``expires_at = now + gateway.approval_ttl_s``.
        Failure modes: none. The caller enforces the pending cap first, so a refusal
        never creates a record. The id is supplied by the caller because the rendered
        card must carry exactly the id the record is stored under (display equals
        fingerprint, TM-76).
        """
        now = self.clock.now()
        record = ApprovalRecord(
            approval_id=approval_id,
            action_fingerprint=fingerprint,
            action=action,
            summary=summary,
            details=details,
            risk=risk,
            task_id=task_id,
            mcp_session_id=mcp_session_id,
            state="pending",
            created_at=now,
            expires_at=now + timedelta(seconds=self.settings.approval_ttl_s),
            card_sha256=card_sha256,
        )
        self.approvals[record.approval_id] = record
        self._approval_by_fingerprint[fingerprint] = record.approval_id
        self.counters.approvals += 1
        return record

    def approval(self, approval_id: str) -> ApprovalRecord | None:
        """Return one approval record, expiring it lazily first (§3.9 transition 3).

        Inputs: an ``apr_`` id from an untrusted caller. Outputs: the record, or
        ``None`` when unknown. Failure modes: none; a lookup never creates a record.
        """
        record = self.approvals.get(approval_id)
        if record is None:
            return None
        self.expire_if_due(record)
        return record

    def approval_by_fingerprint(self, fingerprint: str) -> ApprovalRecord | None:
        """Return the most recent record for ``fingerprint``, expiring it lazily.

        Inputs: a 64-hex fingerprint. Outputs: the record, or ``None``. Failure modes:
        none. The caller decides whether a record is reusable (pending, or decided
        inside the replay window) or must be replaced by a new card.
        """
        approval_id = self._approval_by_fingerprint.get(fingerprint)
        if approval_id is None:
            return None
        record = self.approvals.get(approval_id)
        if record is None:
            return None
        self.expire_if_due(record)
        return record

    def join_approval(self, record: ApprovalRecord) -> bool:
        """Attach one concurrent caller to a pending approval (L-6).

        Args:
            record: the pending record whose fingerprint matched.

        Returns:
            ``True`` when the joiner was admitted, ``False`` when
            ``gateway.max_joiners_per_approval`` would be exceeded.
        Failure modes: none. Joining never creates a card, a record or a new expiry, and
        a refused joiner leaves the existing record untouched.
        """
        if record.join_count + 1 > self.settings.max_joiners_per_approval:
            return False
        record.join_count += 1
        return True

    def decide_approval(
        self,
        record: ApprovalRecord,
        *,
        state: str,
        decided_by: int | None,
        reason: str | None,
    ) -> bool:
        """Apply the owner's decision to a pending record; the first decision wins.

        Inputs: the record, ``approved``/``denied``, the deciding user id and the
        optional reply text. Outputs: ``True`` when this call made the transition,
        ``False`` when a decision already existed (**double-click safety**, §3.9
        transition 2).
        Failure modes: none. A record that is not pending, or whose ``expires_at`` has
        passed, is never changed.
        """
        if record.state != "pending":
            return False
        now = self.clock.now()
        if record.expires_at <= now:
            self.expire_record(record, reason=EXPIRED_TIMEOUT)
            return False
        record.state = state
        record.decided_at = now
        record.terminal_at = now
        record.decided_by = decided_by
        record.reason = reason
        self.counters.approvals = max(0, self.counters.approvals - 1)
        return True

    def expire_record(self, record: ApprovalRecord, *, reason: str) -> bool:
        """Expire a pending approval, fail closed (§3.9 transition 3).

        Inputs: the record and an ``expired_reason`` from the closed set. Outputs:
        ``True`` when this call expired it, ``False`` when it was already terminal.
        Failure modes: none; expiry is monotonic and never returns to ``pending``.
        """
        if record.state != "pending":
            return False
        record.state = "expired"
        record.terminal_at = record.expires_at
        record.expired_reason = reason
        self.counters.approvals = max(0, self.counters.approvals - 1)
        return True

    def expire_if_due(self, record: ApprovalRecord) -> bool:
        """Expire a record whose ``expires_at`` has passed.

        Inputs: the record. Outputs: ``True`` when it was expired by this call.
        Failure modes: none.
        """
        if record.state != "pending" or record.expires_at > self.clock.now():
            return False
        return self.expire_record(record, reason=EXPIRED_TIMEOUT)

    def revoke_all(self) -> int:
        """Expire every pending approval and question (emergency revocation, H-3).

        Inputs: none. Outputs: how many records were expired.
        Failure modes: none; a record already decided is untouched, because revocation
        cancels authority, it does not rewrite history.
        """
        expired = 0
        for record in list(self.approvals.values()):
            if self.expire_record(record, reason=EXPIRED_TOKEN_ROTATED):
                expired += 1
        for question in list(self.questions.values()):
            if self.expire_question(question, reason=EXPIRED_TOKEN_ROTATED):
                expired += 1
        return expired

    def claim_delivery(self, record: ApprovalRecord | QuestionRecord) -> bool:
        """Mark this report as the first delivery of a decision (§3.9 transition 4).

        Inputs: a decided or expired record. Outputs: ``True`` for the first completed
        tool call that reports it, ``False`` for every later read inside the window.
        Failure modes: none; the mark is at-most-once and is written before the result
        is built.
        """
        if record.delivered_at is None:
            record.delivered_at = self.clock.now()
            record.delivery_count += 1
            return True
        record.delivery_count += 1
        return False

    def resolvable_state(self, record: ApprovalRecord | QuestionRecord) -> str | None:
        """Apply the one window rule (H-1) to any record.

        Args:
            record: an approval or question record.

        Returns:
            The reportable state — ``pending`` while live, otherwise ``approved``,
            ``denied``, ``expired`` or ``answered`` inside the resolvability window —
            or ``None`` when the record is past ``terminal_at +
            gateway.approval_replay_window_s`` and must answer exactly like an unknown
            id.
        Failure modes: none.
        """
        if record.state == "pending":
            if isinstance(record, ApprovalRecord):
                self.expire_if_due(record)
            else:
                self.expire_if_due_question(record)
            if record.state == "pending":
                return "pending"
        if record.state == "closed" or record.terminal_at is None:
            return None
        window = timedelta(seconds=self.settings.approval_replay_window_s)
        if self.clock.now() > record.terminal_at + window:
            return None
        return record.state

    def resolvable_until(self, record: ApprovalRecord | QuestionRecord) -> datetime | None:
        """Return ``terminal_at + approval_replay_window_s``, or ``None`` while pending.

        Inputs: an approval or question record. Outputs: the instant after which every
        read answers ``unknown_approval``/``unknown_question`` (H-1). Failure modes:
        none.
        """
        terminal = record.terminal_at
        if record.state == "pending" or terminal is None:
            return None
        return terminal + timedelta(seconds=self.settings.approval_replay_window_s)

    # ------------------------------------------------------------------ #
    # questions (§3.10)
    # ------------------------------------------------------------------ #

    def create_question(
        self,
        *,
        question_id: str,
        question: str,
        options: tuple[str, ...],
        allow_free_text: bool,
        card_sha256: str,
        task_id: str | None,
        mcp_session_id: str | None,
    ) -> QuestionRecord:
        """Create a new ``pending`` question record.

        Inputs: the id the caller already rendered into the card, the sanitised
        question, its complete options, the free-text flag, the card digest and the
        correlation ids. Outputs: the stored record, with
        ``expires_at = now + gateway.question_ttl_s``.
        Failure modes: none; the caller enforces the pending cap first.
        """
        now = self.clock.now()
        record = QuestionRecord(
            question_id=question_id,
            question=question,
            options=options,
            allow_free_text=allow_free_text,
            task_id=task_id,
            mcp_session_id=mcp_session_id,
            state="pending",
            created_at=now,
            expires_at=now + timedelta(seconds=self.settings.question_ttl_s),
            card_sha256=card_sha256,
        )
        self.questions[record.question_id] = record
        self.counters.questions += 1
        return record

    def question(self, question_id: str) -> QuestionRecord | None:
        """Return one question record, expiring it lazily first.

        Inputs: a ``qst_`` id from an untrusted caller. Outputs: the record, or
        ``None`` when unknown. Failure modes: none.
        """
        record = self.questions.get(question_id)
        if record is None:
            return None
        self.expire_if_due_question(record)
        return record

    def answer_question(
        self,
        record: QuestionRecord,
        *,
        text: str | None,
        choice_index: int | None,
        choice_text: str | None,
    ) -> bool:
        """Record the owner's answer; the first answer wins and is final (§3.10).

        Inputs: the record and the answer shape ``{text?, choice_index?, choice_text?}``
        with the text already sanitised and capped at 4000 characters (M-10).
        Outputs: ``True`` when this call recorded the answer, ``False`` for a tap on a
        stale card or a record that is no longer pending.
        Failure modes: none.
        """
        if record.state != "pending":
            return False
        now = self.clock.now()
        if record.expires_at <= now:
            self.expire_question(record, reason=EXPIRED_TIMEOUT)
            return False
        record.state = "answered"
        record.answered_at = now
        record.terminal_at = now
        record.answer_text = text
        record.answer_choice = choice_index
        record.answer_choice_text = choice_text
        self.counters.questions = max(0, self.counters.questions - 1)
        return True

    def expire_question(self, record: QuestionRecord, *, reason: str) -> bool:
        """Expire a pending question, fail closed.

        Inputs: the record and an ``expired_reason`` from the closed set. Outputs:
        ``True`` when this call expired it. Failure modes: none; monotonic.
        """
        if record.state != "pending":
            return False
        record.state = "expired"
        record.terminal_at = record.expires_at
        record.expired_reason = reason
        self.counters.questions = max(0, self.counters.questions - 1)
        return True

    def expire_if_due_question(self, record: QuestionRecord) -> bool:
        """Expire a question whose ``expires_at`` has passed.

        Inputs: the record. Outputs: ``True`` when it was expired here. Failure modes:
        none.
        """
        if record.state != "pending" or record.expires_at > self.clock.now():
            return False
        return self.expire_question(record, reason=EXPIRED_TIMEOUT)
