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
import hashlib
import json
import re
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx2
from pydantic import SecretStr

from unsloth_remote.config import GatewaySettings
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.mcp.gateway_auth import TOKEN_PREFIX, GatewayTokenAuthority
from unsloth_remote.mcp.gateway_server import GatewayApp, GatewayServer
from unsloth_remote.mcp.gateway_tools import GatewayRuntime
from unsloth_remote.mcp.services import ApprovalBackend, GatewayServices, QuestionBackend
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import (
    Answer,
    ApprovalRequest,
    ApprovalState,
    ArtifactEgressPort,
    ArtifactState,
    CardReceipt,
    Decision,
    DeliveryStatus,
    GatewayStatus,
    GatewayStatusGateway,
    GatewayStatusStudio,
    GatewayStatusTelegram,
    MediaKind,
    MediaRecord,
    NotificationPort,
    NotifyReceipt,
    NotifyRequest,
    QuestionRequest,
    SendReceipt,
    StatusPort,
)
from unsloth_remote.security import (
    ApprovalDraft,
    ApprovalOpened,
    QuestionDraft,
    QuestionOpened,
)
from unsloth_remote.storage import ApprovalRecord as ApprovalRow
from unsloth_remote.storage import QuestionRecord as QuestionRow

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
    "FakeWorkspaceIngress",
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


def _epoch_seconds(clock: ManualClock) -> int:
    """Return the frozen clock's current instant as epoch seconds."""
    return int(clock.now().timestamp())


def _instant(epoch: int | None) -> datetime:
    """Convert stored epoch seconds back to an aware UTC datetime."""
    assert epoch is not None
    return datetime.fromtimestamp(int(epoch), UTC)


class FakeApprovalPort(ApprovalBackend):
    """In-memory storage-backed approval service fake (P7-4c backend protocol).

    It mirrors the observable contract of ``ApprovalService``: fingerprint reuse
    (created/joined/replayed), one card per record, fail-closed card delivery, the
    one-window rule, the joiner cap and persisted first/repeat delivery marks. The
    record rows are the same ``storage.records.ApprovalRecord`` carriers the real
    service returns.
    """

    def __init__(
        self,
        *,
        present_ok: bool = True,
        present_error: str | None = None,
        present_raises: bool = False,
        block: bool = True,
        block_timeout_s: float = 2.0,
        clock: ManualClock | None = None,
        settings: GatewaySettings | None = None,
    ) -> None:
        self.presented: list[ApprovalRequest] = []
        self.wait_calls: list[tuple[str, float]] = []
        self.cancelled: list[tuple[str, str]] = []
        #: Set on the first ``present`` so a test can await a card instead of polling.
        self.presented_event = asyncio.Event()
        self._records: dict[str, ApprovalRow] = {}
        self._by_fingerprint: dict[str, str] = {}
        self._events: dict[str, asyncio.Event] = {}
        self._clock = clock if clock is not None else ManualClock(FAKE_NOW)
        self._max_joiners = settings.max_joiners_per_approval if settings is not None else 8
        self._replay_window_s = settings.approval_replay_window_s if settings is not None else 300
        self._present_ok = present_ok
        self._present_error = present_error
        self._present_raises = present_raises
        self._block = block
        self._block_timeout_s = block_timeout_s

    async def open(self, draft: ApprovalDraft) -> ApprovalOpened:
        """Create, join or replay one approval and present the card once."""
        now = _epoch_seconds(self._clock)
        existing_id = self._by_fingerprint.get(draft.action_fingerprint)
        if existing_id is not None:
            existing = self._records.get(existing_id)
            if existing is not None:
                existing = self._expire_if_due(existing, now)
                if existing.state == "pending":
                    if existing.join_count + 1 > self._max_joiners:
                        raise UnslothRemoteError(
                            "rate_limited",
                            message="joiner cap reached",
                            retry_after_s=30,
                        )
                    updated = replace(existing, join_count=existing.join_count + 1)
                    self._records[existing_id] = updated
                    return ApprovalOpened(
                        record=updated,
                        outcome="joined",
                        card=CardReceipt(
                            ok=True,
                            telegram_message_id=updated.telegram_message_id,
                            error_code=None,
                        ),
                        resolvable_until=None,
                    )
                if existing.state in {"approved", "denied"} and self._in_window(existing, now):
                    return ApprovalOpened(
                        record=existing,
                        outcome="replayed",
                        card=CardReceipt(
                            ok=True,
                            telegram_message_id=existing.telegram_message_id,
                            error_code=None,
                        ),
                        resolvable_until=self._resolvable_until(existing),
                    )
        row = ApprovalRow(
            approval_id=draft.approval_id,
            action_fingerprint=draft.action_fingerprint,
            action=draft.action,
            summary=draft.summary,
            details=draft.details,
            risk=draft.risk.value,
            task_id=draft.task_id,
            mcp_session_id=draft.origin.mcp_session_id,
            owner_chat_id=draft.owner_chat_id,
            card_sha256=draft.card_sha256,
            card_chars=len(draft.card_text),
            card_state="sent",
            telegram_message_id=None,
            state="pending",
            created_at=now,
            expires_at=int(draft.expires_at.timestamp()),
            terminal_at=None,
            decided_at=None,
            decided_by=None,
            reason=None,
            expired_reason=None,
            delivered_at=None,
            delivery_count=0,
            join_count=0,
            closed_at=None,
            schema_version=1,
        )
        self._records[row.approval_id] = row
        self._by_fingerprint[draft.action_fingerprint] = row.approval_id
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
        receipt = await self._send_card(request)
        if receipt.ok:
            if receipt.telegram_message_id is not None:
                row = replace(row, telegram_message_id=receipt.telegram_message_id)
        else:
            row = replace(
                row,
                card_state="failed",
                state="expired",
                expired_reason="undeliverable",
                terminal_at=now,
            )
        self._records[row.approval_id] = row
        return ApprovalOpened(
            record=row,
            outcome="created",
            card=receipt,
            resolvable_until=self._resolvable_until(row),
        )

    async def present(self, req: ApprovalRequest) -> CardReceipt:
        """Record the card and return the scripted receipt (frozen port method)."""
        return await self._send_card(req)

    async def _send_card(self, req: ApprovalRequest) -> CardReceipt:
        """Record one card attempt and return a fail-closed receipt."""
        self.presented.append(req)
        self.presented_event.set()
        if self._present_raises:
            return CardReceipt(
                ok=False, telegram_message_id=None, error_code="telegram_unavailable"
            )
        if not self._present_ok:
            return CardReceipt(ok=False, telegram_message_id=None, error_code=self._present_error)
        return CardReceipt(
            ok=True, telegram_message_id=5_000 + len(self.presented), error_code=None
        )

    async def get(self, approval_id: str) -> ApprovalRow | None:
        """Return the resolvable record, expiring lazily and applying the one window."""
        row = self._records.get(approval_id)
        if row is None:
            return None
        now = _epoch_seconds(self._clock)
        row = self._expire_if_due(row, now)
        if row.state == "pending":
            return row
        if self._in_window(row, now):
            return row
        return None

    async def wait(self, approval_id: str, deadline: float) -> Decision | None:
        """Block until :meth:`decide` is called, or return the stored decision."""
        self.wait_calls.append((approval_id, deadline))
        row = await self.get(approval_id)
        if row is None:
            raise UnslothRemoteError("unknown_approval", message="unknown approval id")
        if row.state == "pending" and self._block:
            event = self._events.setdefault(approval_id, asyncio.Event())
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(event.wait(), self._block_timeout_s)
            row = await self.get(approval_id)
            if row is None:
                raise UnslothRemoteError("unknown_approval", message="unknown approval id")
        if row.state == "pending":
            return None
        return await self._decision_for(row)

    async def claim_delivery(self, approval_id: str) -> DeliveryStatus:
        """Mark the persisted first report at most once."""
        row = self._records.get(approval_id)
        if row is None:
            raise UnslothRemoteError("unknown_approval", message="unknown approval id")
        now = _epoch_seconds(self._clock)
        if row.delivered_at is None:
            updated = replace(row, delivered_at=now, delivery_count=row.delivery_count + 1)
            self._records[approval_id] = updated
            return DeliveryStatus.first
        updated = replace(row, delivery_count=row.delivery_count + 1)
        self._records[approval_id] = updated
        return DeliveryStatus.repeat

    async def cancel(self, record_id: str, reason: str) -> None:
        """Record the withdrawal request."""
        self.cancelled.append((record_id, reason))

    async def revoke(self, *, reason: str = "token_rotated") -> int:
        """Expire every pending approval and wake every waiter."""
        now = _epoch_seconds(self._clock)
        expired = 0
        for approval_id, row in list(self._records.items()):
            if row.state != "pending":
                continue
            self._records[approval_id] = replace(
                row, state="expired", expired_reason=reason, terminal_at=now
            )
            self._events.setdefault(approval_id, asyncio.Event()).set()
            expired += 1
        return expired

    async def pending_count(self) -> int:
        """Return the durable count of pending approval rows (§3.13, P7-4g).

        Mirrors the storage repository's metadata query: only ``state == 'pending'``
        rows are counted, with no lazy expiry, so the fake behaves like SQLite.
        """
        return sum(1 for row in self._records.values() if row.state == "pending")

    async def created_since(self, since_epoch: int) -> int:
        """Count approval rows created at or after ``since_epoch`` (M-2, P7-4g)."""
        return sum(1 for row in self._records.values() if row.created_at >= since_epoch)

    def decide(
        self,
        approval_id: str,
        state: ApprovalState = ApprovalState.approved,
        *,
        decided_by: int = OWNER_USER_ID,
        reason: str | None = None,
    ) -> None:
        """Apply the first decision to ``approval_id`` and wake every waiter."""
        row = self._records.get(approval_id)
        if row is None:
            return
        now = _epoch_seconds(self._clock)
        if row.state != "pending":
            return
        if row.expires_at <= now:
            self._records[approval_id] = replace(
                row, state="expired", expired_reason="timeout", terminal_at=row.expires_at
            )
            self._events.setdefault(approval_id, asyncio.Event()).set()
            return
        self._records[approval_id] = replace(
            row,
            state=state.value,
            decided_at=now,
            terminal_at=now,
            decided_by=decided_by,
            reason=reason,
        )
        self._events.setdefault(approval_id, asyncio.Event()).set()

    def last_approval_id(self) -> str:
        """Return the id of the most recent card. Failure modes: ``IndexError`` if none."""
        return self.presented[-1].approval_id

    async def _decision_for(self, row: ApprovalRow) -> Decision:
        """Claim the delivery mark and build the frozen ``Decision`` carrier."""
        delivery = await self.claim_delivery(row.approval_id)
        decided_epoch = row.decided_at or row.terminal_at or row.expires_at
        return Decision(
            state=ApprovalState(row.state),
            decided_at=_instant(decided_epoch),
            decided_by=row.decided_by or 0,
            reason=row.reason,
            delivery=delivery,
        )

    def _expire_if_due(self, row: ApprovalRow, now: int) -> ApprovalRow:
        """Expire a pending row whose deadline passed, storing the transition."""
        if row.state == "pending" and row.expires_at <= now:
            row = replace(
                row,
                state="expired",
                expired_reason="timeout",
                terminal_at=row.expires_at,
            )
            self._records[row.approval_id] = row
        return row

    def _in_window(self, row: ApprovalRow, now: int) -> bool:
        """Apply the one-window rule to a terminal row."""
        if row.state not in {"approved", "denied", "expired"} or row.terminal_at is None:
            return False
        return row.terminal_at + self._replay_window_s >= now

    def _resolvable_until(self, row: ApprovalRow) -> datetime | None:
        """Return ``terminal_at + replay_window_s`` or ``None`` while pending."""
        if row.state == "pending" or row.terminal_at is None:
            return None
        return _instant(row.terminal_at + self._replay_window_s)


class FakeQuestionPort(QuestionBackend):
    """In-memory storage-backed question service fake (P7-4c backend protocol).

    It mirrors the observable contract of ``QuestionService``: a new row and card per
    question, first-answer-wins, lazy expiry, the one-window rule and persisted
    first/repeat delivery marks, using ``storage.records.QuestionRecord`` rows.
    """

    def __init__(
        self,
        *,
        present_ok: bool = True,
        present_error: str | None = None,
        block: bool = True,
        block_timeout_s: float = 2.0,
        clock: ManualClock | None = None,
        settings: GatewaySettings | None = None,
    ) -> None:
        self.presented: list[QuestionRequest] = []
        self.wait_calls: list[tuple[str, float]] = []
        self.cancelled: list[tuple[str, str]] = []
        self._records: dict[str, QuestionRow] = {}
        self._events: dict[str, asyncio.Event] = {}
        self._clock = clock if clock is not None else ManualClock(FAKE_NOW)
        self._replay_window_s = settings.approval_replay_window_s if settings is not None else 300
        self._present_ok = present_ok
        self._present_error = present_error
        self._block = block
        self._block_timeout_s = block_timeout_s

    async def open(self, draft: QuestionDraft) -> QuestionOpened:
        """Store a new pending question and present its card once."""
        now = _epoch_seconds(self._clock)
        options = draft.options
        row = QuestionRow(
            question_id=draft.question_id,
            question=draft.question,
            question_sha256=hashlib.sha256(draft.question.encode("utf-8")).hexdigest(),
            question_chars=len(draft.question),
            options_json=(
                None
                if options is None
                else json.dumps(list(options), separators=(",", ":"), ensure_ascii=False)
            ),
            allow_free_text=draft.allow_free_text,
            owner_chat_id=draft.owner_chat_id,
            mcp_session_id=draft.origin.mcp_session_id,
            task_id=draft.task_id,
            card_sha256=draft.card_sha256,
            card_chars=len(draft.card_text),
            card_state="sent",
            telegram_message_id=None,
            state="pending",
            answer_text=None,
            answer_choice_index=None,
            answer_choice_text=None,
            answered_at=None,
            expires_at=int(draft.expires_at.timestamp()),
            terminal_at=None,
            closed_at=None,
            decided_by=None,
            expired_reason=None,
            delivered_at=None,
            delivery_count=0,
            created_at=now,
            schema_version=1,
        )
        self._records[row.question_id] = row
        request = QuestionRequest(
            question_id=draft.question_id,
            owner_chat_id=draft.owner_chat_id,
            card_text=draft.card_text,
            card_sha256=draft.card_sha256,
            option_count=len(options or ()),
            expires_at=draft.expires_at,
            origin=draft.origin,
        )
        receipt = await self._send_card(request)
        if receipt.ok:
            if receipt.telegram_message_id is not None:
                row = replace(row, telegram_message_id=receipt.telegram_message_id)
        else:
            row = replace(
                row,
                card_state="failed",
                state="expired",
                expired_reason="undeliverable",
                terminal_at=now,
            )
        self._records[row.question_id] = row
        return QuestionOpened(record=row, card=receipt)

    async def present(self, req: QuestionRequest) -> CardReceipt:
        """Record the card and return the scripted receipt (frozen port method)."""
        return await self._send_card(req)

    async def _send_card(self, req: QuestionRequest) -> CardReceipt:
        """Record one card attempt and return a fail-closed receipt."""
        self.presented.append(req)
        if not self._present_ok:
            return CardReceipt(ok=False, telegram_message_id=None, error_code=self._present_error)
        return CardReceipt(
            ok=True, telegram_message_id=9_000 + len(self.presented), error_code=None
        )

    async def get(self, question_id: str) -> QuestionRow | None:
        """Return the resolvable record, expiring lazily and applying the one window."""
        row = self._records.get(question_id)
        if row is None:
            return None
        now = _epoch_seconds(self._clock)
        row = self._expire_if_due(row, now)
        if row.state == "pending":
            return row
        if self._in_window(row, now):
            return row
        return None

    async def wait(self, question_id: str, deadline: float) -> Answer | None:
        """Block until :meth:`answer` is called, or return the stored answer."""
        self.wait_calls.append((question_id, deadline))
        row = await self.get(question_id)
        if row is None:
            raise UnslothRemoteError("unknown_question", message="unknown question id")
        if row.state == "pending" and self._block:
            event = self._events.setdefault(question_id, asyncio.Event())
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(event.wait(), self._block_timeout_s)
            row = await self.get(question_id)
            if row is None:
                raise UnslothRemoteError("unknown_question", message="unknown question id")
        if row.state == "pending":
            return None
        if row.state != "answered":
            if row.state == "expired" and row.expired_reason == "timeout":
                if row.delivered_at is None:
                    await self.claim_delivery(question_id)
            return None
        return await self._answer_for(row)

    async def claim_delivery(self, question_id: str) -> DeliveryStatus:
        """Mark the persisted first report at most once."""
        row = self._records.get(question_id)
        if row is None:
            raise UnslothRemoteError("unknown_question", message="unknown question id")
        now = _epoch_seconds(self._clock)
        if row.delivered_at is None:
            updated = replace(row, delivered_at=now, delivery_count=row.delivery_count + 1)
            self._records[question_id] = updated
            return DeliveryStatus.first
        updated = replace(row, delivery_count=row.delivery_count + 1)
        self._records[question_id] = updated
        return DeliveryStatus.repeat

    async def cancel(self, record_id: str, reason: str) -> None:
        """Record the withdrawal request."""
        self.cancelled.append((record_id, reason))

    async def revoke(self, *, reason: str = "token_rotated") -> int:
        """Expire every pending question and wake every waiter."""
        now = _epoch_seconds(self._clock)
        expired = 0
        for question_id, row in list(self._records.items()):
            if row.state != "pending":
                continue
            self._records[question_id] = replace(
                row, state="expired", expired_reason=reason, terminal_at=now
            )
            self._events.setdefault(question_id, asyncio.Event()).set()
            expired += 1
        return expired

    async def pending_count(self) -> int:
        """Return the durable count of pending question rows (§3.13, P7-4g).

        Mirrors the storage repository's metadata query: only ``state == 'pending'``
        rows are counted, with no lazy expiry, so the fake behaves like SQLite.
        """
        return sum(1 for row in self._records.values() if row.state == "pending")

    async def created_since(self, since_epoch: int) -> int:
        """Count question rows created at or after ``since_epoch`` (M-2, P7-4g)."""
        return sum(1 for row in self._records.values() if row.created_at >= since_epoch)

    def answer(
        self,
        question_id: str,
        *,
        text: str = "",
        choice_index: int | None = None,
        choice_text: str | None = None,
    ) -> None:
        """Apply the first answer to ``question_id`` and wake every waiter."""
        row = self._records.get(question_id)
        if row is None:
            return
        now = _epoch_seconds(self._clock)
        if row.state != "pending":
            return
        if row.expires_at is not None and row.expires_at <= now:
            self._records[question_id] = replace(
                row, state="expired", expired_reason="timeout", terminal_at=row.expires_at
            )
            self._events.setdefault(question_id, asyncio.Event()).set()
            return
        self._records[question_id] = replace(
            row,
            state="answered",
            answer_text=text or None,
            answer_choice_index=choice_index,
            answer_choice_text=choice_text,
            answered_at=now,
            terminal_at=now,
            decided_by=OWNER_USER_ID,
        )
        self._events.setdefault(question_id, asyncio.Event()).set()

    def last_question_id(self) -> str:
        """Return the id of the most recent card. Failure modes: ``IndexError``."""
        return self.presented[-1].question_id

    async def _answer_for(self, row: QuestionRow) -> Answer:
        """Claim the delivery mark and build the frozen ``Answer`` carrier."""
        delivery = await self.claim_delivery(row.question_id)
        answered_epoch = row.answered_at or row.terminal_at or row.expires_at or row.created_at
        return Answer(
            text=row.answer_text or "",
            choice_index=row.answer_choice_index,
            choice_text=row.answer_choice_text,
            answered_at=_instant(answered_epoch),
            delivery=delivery,
        )

    def _expire_if_due(self, row: QuestionRow, now: int) -> QuestionRow:
        """Expire a pending row whose deadline passed, storing the transition."""
        if row.state == "pending" and row.expires_at is not None and row.expires_at <= now:
            row = replace(
                row, state="expired", expired_reason="timeout", terminal_at=row.expires_at
            )
            self._records[row.question_id] = row
        return row

    def _in_window(self, row: QuestionRow, now: int) -> bool:
        """Apply the one-window rule to a terminal row."""
        if row.state not in {"answered", "expired"} or row.terminal_at is None:
            return False
        return row.terminal_at + self._replay_window_s >= now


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


class FakeWorkspaceIngress:
    """Records ``send_workspace_file`` ingest calls and returns a scripted record.

    It mirrors the media resolver's observable contract: an optional scripted error
    code or exception, and a ready :class:`~unsloth_remote.ports.MediaRecord` whose
    metadata is exposed to the handler. ``calls`` proves zero filesystem access on
    every schema/caption/caption-secret failure (``calls == []``).
    """

    def __init__(
        self,
        *,
        error_code: str | None = None,
        raises: bool = False,
        artifact_id: str | None = None,
        sha256: str = "b" * 64,
        size_bytes: int = 2_048,
        kind: MediaKind = MediaKind.image,
        state: ArtifactState = ArtifactState.ready,
        display_name: str | None = None,
    ) -> None:
        self.calls: list[str] = []
        self._error_code = error_code
        self._raises = raises
        self._artifact_id = artifact_id or valid_artifact_id("workspaceartifact00001")
        self._sha256 = sha256
        self._size_bytes = size_bytes
        self._kind = kind
        self._state = state
        self._display_name = display_name

    async def ingest(self, path: str) -> MediaRecord:
        """Record the path and return the scripted record or raise."""
        self.calls.append(path)
        if self._raises:
            raise RuntimeError("workspace resolver exploded")
        if self._error_code is not None:
            raise UnslothRemoteError(self._error_code, message="scripted workspace refusal")
        return MediaRecord(
            artifact_id=self._artifact_id,
            sha256=self._sha256,
            size_bytes=self._size_bytes,
            detected_mime="image/png",
            declared_mime=None,
            kind=self._kind,
            state=self._state,
            display_name=self._display_name,
            created_at=FAKE_NOW,
            expires_at=None,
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


def make_services(
    *, settings: GatewaySettings | None = None, clock: ManualClock | None = None, **overrides: Any
) -> GatewayServices:
    """Build a :class:`GatewayServices` bundle from the fakes.

    Inputs: optional ``settings``/``clock`` for the default approval/question fakes
    (so their one-window/joiner-cap behaviour matches the runtime settings), plus any
    field overrides (``notification``, ``approval``, ``question``, ``artifact``,
    ``status``, ``owner_chat_id``).
    Outputs: the bundle. Failure modes: none.
    """
    base: dict[str, Any] = {
        "owner_chat_id": OWNER_CHAT_ID,
        "notification": FakeNotificationPort(),
        "approval": FakeApprovalPort(clock=clock, settings=settings),
        "question": FakeQuestionPort(clock=clock, settings=settings),
        "artifact": FakeArtifactPort(),
        "status": FakeStatusPort(),
        "workspace": FakeWorkspaceIngress(),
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
