"""Independent fakes and a real-listener harness for the MCP gateway (task P4-10).

Everything here is deliberately self-contained: the five ports are a trimmed copy of
the unit-suite fakes, so an acceptance failure can only come from the gateway and not
from a helper another suite changed. Transport is a **real** ``uvicorn`` listener on an
ephemeral loopback port and the client is the **real** official MCP SDK, so what these
tests observe is the wire behaviour Studio's MCP client will see.

No real Telegram, Studio, media or credential is involved: the ports are in-memory
recorders, the clock is deterministic and every token is built from the public prefix
constant so no credential-shaped literal exists in the repository.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import SecretStr

from unsloth_remote.config import GatewaySettings
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.mcp.gateway_auth import TOKEN_PREFIX, GatewayTokenAuthority
from unsloth_remote.mcp.gateway_server import GatewayServer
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
    "RETIRED_TOKEN",
    "ROTATED_TOKEN",
    "SECRET_SHAPE_RE",
    "TOKEN",
    "GatewayHandle",
    "FakeApprovalPort",
    "FakeArtifactPort",
    "FakeNotificationPort",
    "FakeQuestionPort",
    "FakeStatusPort",
    "FakeWorkspaceIngress",
    "asgi_request",
    "auth_headers",
    "call_body",
    "capture_logs",
    "initialize_body",
    "json_headers",
    "make_clock",
    "make_runtime",
    "make_services",
    "make_settings",
    "mcp_session",
    "open_http",
    "record_text",
    "running_gateway",
    "valid_artifact_id",
]

#: 47 characters: the frozen gateway-token shape (§3.4.1), assembled from the prefix
#: constant so the repository holds no credential-shaped literal. A fixture, never real.
TOKEN = TOKEN_PREFIX + "0123456789abcdefghijklmnopqrstuvwxyzABCDEFG"

#: A second generation, for rotation and revocation tests.
RETIRED_TOKEN = TOKEN_PREFIX + "ZYXWVUTSRQPONMLKJIHGFEDCBA9876543210zyxwvut"

#: A third generation, for a hot-rotation test.
ROTATED_TOKEN = TOKEN_PREFIX + "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"

OWNER_CHAT_ID = 4_242_424_242
OWNER_USER_ID = 7_171_717_171

#: A frozen instant, so an ISO-8601 assertion is exact.
FAKE_NOW = datetime(2026, 12, 12, 10, 41, 7, tzinfo=UTC)

#: The gateway token must never appear in a log record, an error body or a result.
SECRET_SHAPE_RE = re.compile(r"urg_[A-Za-z0-9_-]{20,}|sk-unsloth-|-----BEGIN ")


# --------------------------------------------------------------------------- #
# Settings, clock, services
# --------------------------------------------------------------------------- #


def make_settings(**overrides: Any) -> GatewaySettings:
    """Build a ``gateway.*`` block with a valid token and test-friendly defaults."""
    base: dict[str, Any] = {"token": SecretStr(TOKEN), "rotation_grace_s": 600}
    base.update(overrides)
    return GatewaySettings(**base)


def make_clock(*, monotonic: float = 1_000.0) -> ManualClock:
    """Return a deterministic clock frozen at :data:`FAKE_NOW`."""
    return ManualClock(FAKE_NOW, monotonic=monotonic)


def valid_artifact_id(seed: str = "abcdefghijklmnopqrstuv") -> str:
    """Return a syntactically valid ``art_`` id (22 base64url characters)."""
    return "art_" + seed[:22]


# --------------------------------------------------------------------------- #
# Port fakes (in-memory recorders; no network, no filesystem)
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
            raise RuntimeError("notification transport exploded")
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

    Mirrors the observable contract of ``ApprovalService`` over storage row carriers:
    fingerprint reuse (created/joined/replayed), one card per record, fail-closed card
    delivery, the one-window rule, the joiner cap and persisted first/repeat delivery
    marks. ``records`` exposes the stored rows for assertions; ``bind_runtime`` aligns
    the fake with the runtime's clock and gateway settings.
    """

    def __init__(
        self,
        *,
        present_ok: bool = True,
        present_error: str | None = None,
        present_raises: bool = False,
        block: bool = True,
        block_timeout_s: float = 5.0,
        clock: ManualClock | None = None,
        settings: GatewaySettings | None = None,
    ) -> None:
        self.presented: list[ApprovalRequest] = []
        self.wait_calls: list[tuple[str, float]] = []
        self.cancelled: list[tuple[str, str]] = []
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

    def bind_runtime(
        self,
        *,
        settings: GatewaySettings | None = None,
        clock: ManualClock | None = None,
    ) -> None:
        """Align this fake with the runtime's clock and gateway settings."""
        if clock is not None:
            self._clock = clock
        if settings is not None:
            self._max_joiners = settings.max_joiners_per_approval
            self._replay_window_s = settings.approval_replay_window_s

    @property
    def records(self) -> tuple[ApprovalRow, ...]:
        """Return the stored rows (a snapshot tuple) for assertions."""
        return tuple(self._records.values())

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

    Mirrors the observable contract of ``QuestionService`` over storage row carriers:
    a new row and card per question, first-answer-wins, lazy expiry, the one-window
    rule and persisted first/repeat delivery marks.
    """

    def __init__(
        self,
        *,
        present_ok: bool = True,
        present_error: str | None = None,
        present_raises: bool = False,
        block: bool = True,
        block_timeout_s: float = 5.0,
        clock: ManualClock | None = None,
        settings: GatewaySettings | None = None,
    ) -> None:
        self.presented: list[QuestionRequest] = []
        self.wait_calls: list[tuple[str, float]] = []
        self.cancelled: list[tuple[str, str]] = []
        self.presented_event = asyncio.Event()
        self._records: dict[str, QuestionRow] = {}
        self._events: dict[str, asyncio.Event] = {}
        self._clock = clock if clock is not None else ManualClock(FAKE_NOW)
        self._replay_window_s = settings.approval_replay_window_s if settings is not None else 300
        self._present_ok = present_ok
        self._present_error = present_error
        self._present_raises = present_raises
        self._block = block
        self._block_timeout_s = block_timeout_s

    def bind_runtime(
        self,
        *,
        settings: GatewaySettings | None = None,
        clock: ManualClock | None = None,
    ) -> None:
        """Align this fake with the runtime's clock and gateway settings."""
        if clock is not None:
            self._clock = clock
        if settings is not None:
            self._replay_window_s = settings.approval_replay_window_s

    @property
    def records(self) -> tuple[QuestionRow, ...]:
        """Return the stored rows (a snapshot tuple) for assertions."""
        return tuple(self._records.values())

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
        self.presented_event.set()
        if self._present_raises:
            return CardReceipt(
                ok=False, telegram_message_id=None, error_code="telegram_unavailable"
            )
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
    """Records ``send_workspace_file`` ingest calls and returns a scripted record."""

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
    *,
    settings: GatewaySettings | None = None,
    clock: ManualClock | None = None,
    **overrides: Any,
) -> GatewayServices:
    """Build a :class:`GatewayServices` bundle from the fakes.

    The default approval/question fakes are constructed with the runtime
    ``settings``/``clock`` (and any explicit override with ``bind_runtime`` is
    aligned too), so expiry and replay windows match the runtime without tests
    having to wire them twice.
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
    services = GatewayServices(**base)
    _bind_services(services, settings=settings, clock=clock)
    return services


def _bind_services(
    services: GatewayServices,
    *,
    settings: GatewaySettings | None,
    clock: ManualClock | None,
) -> None:
    """Bind the runtime clock/settings into the fakes that support it."""
    for port in (services.approval, services.question):
        bind = getattr(port, "bind_runtime", None)
        if callable(bind) and (settings is not None or clock is not None):
            bind(settings=settings, clock=clock)


def make_runtime(
    *,
    settings: GatewaySettings | None = None,
    services: GatewayServices | None = None,
    clock: ManualClock | None = None,
) -> GatewayRuntime:
    """Build a :class:`GatewayRuntime` with a deterministic clock and id sequence."""
    resolved_settings = settings if settings is not None else make_settings()
    resolved_clock = clock if clock is not None else make_clock()
    resolved_services = (
        services
        if services is not None
        else make_services(settings=resolved_settings, clock=resolved_clock)
    )
    return GatewayRuntime(
        settings=resolved_settings,
        services=resolved_services,
        clock=resolved_clock,
        ids=SequenceIdGenerator(),
    )


# --------------------------------------------------------------------------- #
# The real listener
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class GatewayHandle:
    """A running gateway listener plus the fakes it was built with.

    Attributes:
        server: the running :class:`~unsloth_remote.mcp.gateway_server.GatewayServer`.
        port: the bound loopback port (ephemeral, so a developer machine never collides).
        settings: the ``gateway.*`` block the listener was built from.
        services: the five port fakes.
        clock: the deterministic clock.
        runtime: the tool runtime (its ``state`` exposes the records and counters).
        authority: the bearer-token authority the listener verifies against.

    Failure modes: none; it is a passive view of the objects above.
    """

    server: GatewayServer
    port: int
    settings: GatewaySettings
    services: GatewayServices
    clock: ManualClock
    runtime: GatewayRuntime
    authority: GatewayTokenAuthority

    @property
    def base_url(self) -> str:
        """``http://127.0.0.1:<port>`` — the only origin the guards allow."""
        return f"http://127.0.0.1:{self.port}"

    @property
    def mcp_url(self) -> str:
        """The frozen registered URL ``http://127.0.0.1:<port>/mcp``."""
        return self.base_url + "/mcp"


@asynccontextmanager
async def running_gateway(
    *,
    settings: GatewaySettings | None = None,
    services: GatewayServices | None = None,
    clock: ManualClock | None = None,
    authority: GatewayTokenAuthority | None = None,
    with_authority: bool = False,
    readiness: Any = None,
    audit: Any = None,
) -> AsyncIterator[GatewayHandle]:
    """Start the real gateway on ``127.0.0.1:0`` and yield a handle.

    Args:
        settings: a ``gateway.*`` block; a valid test one is built when omitted.
        services: the port fakes; fresh in-memory ones are built when omitted.
        clock: the deterministic clock; a frozen one is built when omitted.
        authority: an explicit token authority. When omitted and ``with_authority`` is
            false, the server builds its own from ``gateway.token`` (the real path, which
            also wires the audit hook).
        with_authority: build a dedicated authority so a test can call ``revoke()``.
        readiness: the optional ``/healthz`` persistence probe.

    Outputs: a :class:`GatewayHandle` for the lifetime of the context.
    Failure modes: :class:`~unsloth_remote.errors.GatewayBindError` from ``start`` —
    never a fallback port; the context always stops the listener.
    """
    resolved = settings if settings is not None else make_settings()
    resolved_clock = clock if clock is not None else make_clock()
    ports = (
        services if services is not None else make_services(settings=resolved, clock=resolved_clock)
    )
    _bind_services(ports, settings=resolved, clock=resolved_clock)
    runtime = make_runtime(settings=resolved, services=ports, clock=resolved_clock)
    if authority is None and with_authority:
        token = resolved.token
        assert token is not None
        authority = GatewayTokenAuthority(
            token.get_secret_value(),
            previous=(
                resolved.token_previous.get_secret_value()
                if resolved.token_previous is not None
                else None
            ),
            rotation_grace_s=resolved.rotation_grace_s,
        )
    server = GatewayServer(
        settings=resolved,
        services=ports,
        runtime=runtime,
        authority=authority,
        clock=resolved_clock,
        host="127.0.0.1",
        port=0,
        readiness=readiness,
        audit=audit,
    )
    port = await server.start()
    try:
        yield GatewayHandle(
            server=server,
            port=port,
            settings=resolved,
            services=ports,
            clock=resolved_clock,
            runtime=runtime,
            authority=authority if authority is not None else _built_authority(server),
        )
    finally:
        await server.stop()


def _built_authority(server: GatewayServer) -> GatewayTokenAuthority:
    """Return the authority the server built lazily (after ``start`` it exists)."""
    authority = getattr(server, "_authority", None)
    if not isinstance(authority, GatewayTokenAuthority):  # pragma: no cover - defensive
        raise AssertionError("the gateway did not build a token authority")
    return authority


# --------------------------------------------------------------------------- #
# Clients
# --------------------------------------------------------------------------- #


def auth_headers(token: str | None = TOKEN) -> dict[str, str]:
    """Return the ``Authorization`` header for ``token`` (none when ``token`` is None)."""
    return {} if token is None else {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def open_http(
    handle: GatewayHandle,
    *,
    token: str | None = TOKEN,
    read_timeout: float = 30.0,
) -> AsyncIterator[httpx2.AsyncClient]:
    """Yield a plain HTTP client for raw JSON-RPC / transport probes."""
    async with httpx2.AsyncClient(
        base_url=handle.base_url,
        headers=auth_headers(token),
        timeout=read_timeout,
    ) as client:
        yield client


@asynccontextmanager
async def mcp_session(
    handle: GatewayHandle,
    *,
    token: str = TOKEN,
    read_timeout: float = 30.0,
) -> AsyncIterator[ClientSession]:
    """Yield an initialized **real** MCP client session against the listener.

    This is the official MCP SDK client over a real TCP connection: the same
    streamable-HTTP transport Studio uses, so ``initialize``/``tools/list``/``tools/call``
    are exercised on the wire and not through the ASGI shortcut.
    """
    async with open_http(handle, token=token, read_timeout=read_timeout) as http:
        async with streamable_http_client(handle.mcp_url, http_client=http) as streams:
            read_stream, write_stream = streams[0], streams[1]
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                yield session


# --------------------------------------------------------------------------- #
# Raw JSON-RPC helpers
# --------------------------------------------------------------------------- #


def initialize_body(request_id: int = 1) -> dict[str, Any]:
    """Return one ``initialize`` request body."""
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "p4-10-acceptance", "version": "0"},
        },
    }


def call_body(name: str, arguments: dict[str, Any], request_id: int = 2) -> dict[str, Any]:
    """Return one ``tools/call`` request body."""
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def json_headers(token: str | None = TOKEN, **extra: str) -> dict[str, str]:
    """Return the headers a real MCP client sends on ``POST /mcp``.

    Studio's MCP client offers both response shapes (JSON and SSE), and the SDK inside
    our listener refuses a request that accepts neither, so a raw probe must offer them
    too or it would be testing a shape Studio never sends.
    """
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **auth_headers(token),
    }
    headers.update(extra)
    return headers


# --------------------------------------------------------------------------- #
# ASGI driver (for the guards a loopback socket cannot produce)
# --------------------------------------------------------------------------- #


async def asgi_request(
    app: Any,
    *,
    method: str = "POST",
    path: str = "/mcp",
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
    client: tuple[str, int] = ("127.0.0.1", 55_555),
    server: tuple[str, int] = ("127.0.0.1", 8790),
    host: str | None = None,
    include_host: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    """Drive one ASGI request through ``app`` and return ``(status, headers, body)``.

    Used only for the peer and absent-``Host`` guards, which a real socket on a
    loopback-only listener cannot produce (the listener can never *have* a non-loopback
    peer). Everything else in this suite goes over TCP. ``Host`` is derived from
    ``server`` exactly as uvicorn does; ``include_host=False`` omits it, which is the
    HTTP/1.0 case §3.4.2 rule 3 refuses.
    """
    if not include_host:
        host = None
    elif host is None and not any(key.lower() == "host" for key in (headers or {})):
        host = f"{server[0]}:{server[1]}"
    raw_headers = [
        (key.lower().encode("latin-1"), value.encode("latin-1"))
        for key, value in (headers or {}).items()
    ]
    # A real HTTP/1.1 request always carries ``Host``; uvicorn supplies it from the
    # socket. The driver mimics that, so "absent Host" stays an explicit test case.
    if not any(key == b"host" for key, _value in raw_headers):
        if host is not None:
            raw_headers.append((b"host", host.encode("latin-1")))
    elif host is not None:  # pragma: no cover - a caller passing both is a test bug
        raise AssertionError("pass either a Host header or host=, not both")
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": raw_headers,
        "client": client,
        "server": server,
    }
    messages: list[dict[str, Any]] = [{"type": "http.request", "body": body, "more_body": False}]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        if messages:
            return messages.pop(0)
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(scope, receive, send)
    status = int(sent[0]["status"])
    response_headers = {
        key.decode("latin-1").lower(): value.decode("latin-1") for key, value in sent[0]["headers"]
    }
    payload = b"".join(message.get("body", b"") for message in sent[1:])
    return status, response_headers, payload


# --------------------------------------------------------------------------- #
# Log capture
# --------------------------------------------------------------------------- #


@contextlib.contextmanager
def capture_logs(level: int = 5) -> Iterator[list[logging.LogRecord]]:
    """Capture every stdlib log record emitted while the block runs.

    Two loggers get the handler: the root logger (third-party components) **and**
    ``unsloth_remote``, because the real logging pipeline sets ``propagate = False`` on
    our own tree. When no pipeline has been configured (a targeted
    ``pytest tests/e2e/mcp`` run) our records do not reach stdlib at all — structlog's
    default prints to the console — so the log tests read the captured stdout/stderr
    too (``capfd``) and assert over both sources.
    """
    records: list[logging.LogRecord] = []

    class _Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Handler()
    targets = [logging.getLogger(), logging.getLogger("unsloth_remote")]
    previous = [(logger, logger.level) for logger in targets]
    for logger in targets:
        logger.setLevel(level)
        logger.addHandler(handler)
    try:
        yield records
    finally:
        for logger, previous_level in previous:
            logger.removeHandler(handler)
            logger.setLevel(previous_level)


def record_text(record: logging.LogRecord) -> str:
    """Render one record as everything a handler could print (message, args, extras)."""
    rendered = [record.getMessage()]
    rendered.extend(str(value) for value in record.args or ())
    rendered.extend(f"{key}={value}" for key, value in record.__dict__.items())
    return " ".join(rendered)
