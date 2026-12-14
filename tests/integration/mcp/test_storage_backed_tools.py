"""Gateway tools against the real storage-backed approval/question services (P7-4c).

These tests wire ``GatewayRuntime`` to the real ``ApprovalService`` /
``QuestionService`` over a temporary SQLite database. Only the card transport is
faked: no Telegram, no Studio, no network. They prove that the gateway tool layer is
no longer the authority for approval/question records — creation, fingerprint join
and replay, the joiner cap, fail-closed cards, persisted first/repeat delivery, the
one-window rule, revocation and restart-safe pending ids all come from SQLite.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

import pytest
from mcp_support import (
    OWNER_CHAT_ID,
    OWNER_USER_ID,
    FakeArtifactPort,
    FakeNotificationPort,
    FakeStatusPort,
)

from unsloth_remote.config import AppSettings, DatabaseSettings, GatewaySettings, Settings
from unsloth_remote.events.latch import SingleResolutionLatch
from unsloth_remote.mcp.gateway_tools import GatewayRuntime, ToolResult
from unsloth_remote.mcp.services import GatewayServices
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import ApprovalRequest, CardReceipt, QuestionRequest
from unsloth_remote.security import ApprovalService, AuditTrail, QuestionService
from unsloth_remote.storage import Database

pytestmark = pytest.mark.integration

START = datetime(2026, 12, 12, 10, 41, 7, tzinfo=UTC)
SESSION = "urms_" + "a" * 32
TOKEN_ID = "tok_000000000000"

APPROVAL_ARGS: dict[str, Any] = {
    "action": "Delete 3 old checkpoints",
    "summary": "Frees 12 GB on the training disk.",
    "risk": "medium",
}

_T = TypeVar("_T")


class RecordingCardSender:
    """A ``CardSender`` fake that records attempts and cards; fails on demand."""

    def __init__(
        self, *, fail: bool = False, raise_on_present: bool = False, message_id_start: int = 500
    ) -> None:
        self.attempted: list[ApprovalRequest | QuestionRequest] = []
        self.presented: list[ApprovalRequest | QuestionRequest] = []
        self.cancelled: list[tuple[str, str]] = []
        self.presented_event = asyncio.Event()
        self.fail = fail
        self.raise_on_present = raise_on_present
        self._next_message_id = message_id_start

    async def present(self, request: ApprovalRequest | QuestionRequest) -> CardReceipt:
        """Record one card attempt and return a successful or failing receipt."""
        self.attempted.append(request)
        if self.raise_on_present:
            raise RuntimeError("card transport exploded")
        if self.fail:
            return CardReceipt(
                ok=False, telegram_message_id=None, error_code="telegram_unavailable"
            )
        self.presented.append(request)
        self.presented_event.set()
        self._next_message_id += 1
        return CardReceipt(ok=True, telegram_message_id=self._next_message_id, error_code=None)

    async def cancel(self, record_id: str, reason: str) -> None:
        """Record a best-effort card withdrawal."""
        self.cancelled.append((record_id, reason))


def build_settings(tmp_path: Path, **gateway_overrides: Any) -> Settings:
    """Build an immutable settings snapshot with optional gateway overrides."""
    data_dir = tmp_path / "data"
    gateway = GatewaySettings(**gateway_overrides) if gateway_overrides else GatewaySettings()
    return Settings(
        app=AppSettings(
            data_dir=data_dir,
            log_dir=tmp_path / "logs",
            secrets_dir=tmp_path / "secrets",
        ),
        database=DatabaseSettings(
            path=data_dir / "unsloth_remote.db",
            backup_on_start=False,
            integrity_check="quick",
        ),
        gateway=gateway,
    )


class StorageHarness:
    """One runtime wired to real storage-backed approval/question services."""

    def __init__(
        self,
        *,
        settings: Settings,
        clock: ManualClock,
        ids: SequenceIdGenerator,
        database: Database,
        cards: RecordingCardSender,
    ) -> None:
        self.settings = settings
        self.clock = clock
        self.ids = ids
        self.database = database
        self.cards = cards
        self.latch = SingleResolutionLatch(clock=clock)
        self.audit = AuditTrail(database=database, sink=database.audit)
        self.approvals = ApprovalService(
            database=database,
            latch=self.latch,
            cards=cards,
            audit=self.audit,
            settings=settings.gateway,
            owner_user_id=OWNER_USER_ID,
        )
        self.questions = QuestionService(
            database=database,
            latch=self.latch,
            cards=cards,
            audit=self.audit,
            settings=settings.gateway,
            owner_user_id=OWNER_USER_ID,
        )
        self.services = GatewayServices(
            owner_chat_id=OWNER_CHAT_ID,
            notification=FakeNotificationPort(),
            approval=self.approvals,
            question=self.questions,
            artifact=FakeArtifactPort(),
            status=FakeStatusPort(),
        )
        self.runtime = GatewayRuntime(
            settings=settings.gateway,
            services=self.services,
            clock=clock,
            ids=ids,
        )

    async def close(self) -> None:
        """Close the temporary database."""
        await self.database.aclose(checkpoint=False)


async def open_harness(
    tmp_path: Path,
    *,
    clock: ManualClock | None = None,
    ids: SequenceIdGenerator | None = None,
    cards: RecordingCardSender | None = None,
    **gateway_overrides: Any,
) -> StorageHarness:
    """Open a fresh temporary database and wire one runtime over it."""
    settings = build_settings(tmp_path, **gateway_overrides)
    resolved_clock = clock if clock is not None else ManualClock(START)
    resolved_ids = ids if ids is not None else SequenceIdGenerator()
    database = await Database.open(settings, clock=resolved_clock, ids=resolved_ids)
    return StorageHarness(
        settings=settings,
        clock=resolved_clock,
        ids=resolved_ids,
        database=database,
        cards=cards if cards is not None else RecordingCardSender(),
    )


async def call(
    runtime: GatewayRuntime, name: str, arguments: dict[str, Any] | None = None
) -> ToolResult:
    """Invoke one tool with the audit correlation ids the ASGI layer would supply."""
    return await runtime.call_tool(
        name,
        arguments if arguments is not None else {},
        session_id=SESSION,
        token_id=TOKEN_ID,
    )


async def wait_until(
    read: Callable[[], Awaitable[_T]], predicate: Callable[[_T], bool], *, budget_s: float = 2.0
) -> _T:
    """Poll an async reader until ``predicate`` is true (no fixed sleeps)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget_s
    while True:
        value = await read()
        if predicate(value):
            return value
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.005)


def error_code(result: ToolResult) -> str:
    """Return the structured error code of a failing tool result."""
    return str(result.structured["error"]["code"])


# --------------------------------------------------------------------------- #
# Created: card, storage row, decision while waiting
# --------------------------------------------------------------------------- #


async def test_request_approval_creates_storage_row_and_waits_for_decision(
    tmp_path: Path,
) -> None:
    h = await open_harness(tmp_path)
    try:
        pending = asyncio.create_task(call(h.runtime, "request_approval", dict(APPROVAL_ARGS)))
        await wait_until(lambda: h.cards.presented_event.wait(), lambda _: True)
        card = h.cards.presented[0]
        assert isinstance(card, ApprovalRequest)
        approval_id = card.approval_id
        stored = await h.database.approvals.get_row(approval_id)
        assert stored is not None
        assert stored.state == "pending"
        assert stored.action == APPROVAL_ARGS["action"]
        assert stored.summary == APPROVAL_ARGS["summary"]
        assert stored.action_fingerprint == card.action_fingerprint
        assert stored.card_sha256 == card.card_sha256
        assert stored.owner_chat_id == OWNER_CHAT_ID

        await h.approvals.decide(approval_id, decision="approved", decided_by=OWNER_USER_ID)
        result = await asyncio.wait_for(pending, timeout=5.0)

        assert result.is_error is False
        assert result.text.startswith(f"Approved. approval_id {approval_id}")
        assert result.structured["status"] == "approved"
        assert result.structured["delivery"] == "first"
        assert result.structured["replay"] is False
        assert result.structured["timeout_clamped"] is False
        assert result.structured["decided_at"] is not None

        stored = await h.database.approvals.get_row(approval_id)
        assert stored is not None
        assert stored.state == "approved"
        assert stored.decided_by == OWNER_USER_ID
        assert stored.delivered_at is not None
        assert stored.delivery_count == 1
        assert len(h.cards.presented) == 1
    finally:
        await h.close()


# --------------------------------------------------------------------------- #
# Joined / replayed fingerprint outcomes against SQLite
# --------------------------------------------------------------------------- #


async def test_open_joined_and_replayed_use_the_same_storage_record(tmp_path: Path) -> None:
    h = await open_harness(tmp_path)
    try:
        h.runtime.begin_shutdown()
        created = await call(h.runtime, "request_approval", dict(APPROVAL_ARGS))
        approval_id = str(created.structured["approval_id"])
        assert created.structured["status"] == "pending"
        assert len(h.cards.presented) == 1
        h.runtime.reset_shutdown()

        joined_task = asyncio.create_task(call(h.runtime, "request_approval", dict(APPROVAL_ARGS)))
        await wait_until(
            lambda: h.database.approvals.get_row(approval_id),
            lambda row: row is not None and row.join_count == 1,
        )
        assert len(h.cards.presented) == 1

        await h.approvals.decide(approval_id, decision="approved", decided_by=OWNER_USER_ID)
        joined = await asyncio.wait_for(joined_task, timeout=5.0)
        assert joined.structured["approval_id"] == approval_id
        assert joined.structured["status"] == "approved"
        assert joined.structured["replay"] is True
        assert joined.structured["delivery"] == "first"

        replayed = await call(h.runtime, "request_approval", dict(APPROVAL_ARGS))
        assert replayed.structured["approval_id"] == approval_id
        assert replayed.structured["status"] == "approved"
        assert replayed.structured["replay"] is True
        assert replayed.structured["delivery"] == "repeat"
        assert replayed.text.startswith("Approved.")
        assert "do not perform the action twice" in replayed.text
        assert len(h.cards.presented) == 1

        stored = await h.database.approvals.get_row(approval_id)
        assert stored is not None
        assert stored.join_count == 1
        assert stored.delivery_count == 2
    finally:
        await h.close()


async def test_joiner_cap_returns_rate_limited_and_leaves_the_record_untouched(
    tmp_path: Path,
) -> None:
    h = await open_harness(tmp_path, max_joiners_per_approval=1)
    try:
        creator = asyncio.create_task(call(h.runtime, "request_approval", dict(APPROVAL_ARGS)))
        await wait_until(lambda: h.cards.presented_event.wait(), lambda _: True)
        card = h.cards.presented[0]
        assert isinstance(card, ApprovalRequest)
        approval_id = card.approval_id

        joiner = asyncio.create_task(call(h.runtime, "request_approval", dict(APPROVAL_ARGS)))
        await wait_until(
            lambda: h.database.approvals.get_row(approval_id),
            lambda row: row is not None and row.join_count == 1,
        )
        refused = await call(h.runtime, "request_approval", dict(APPROVAL_ARGS))
        assert refused.is_error is True
        assert error_code(refused) == "rate_limited"
        assert refused.structured["error"]["retry_after_s"] == 30
        assert len(h.cards.presented) == 1
        stored = await h.database.approvals.get_row(approval_id)
        assert stored is not None and stored.join_count == 1

        await h.approvals.decide(approval_id, decision="approved", decided_by=OWNER_USER_ID)
        assert (await asyncio.wait_for(creator, timeout=5.0)).structured["status"] == "approved"
        assert (await asyncio.wait_for(joiner, timeout=5.0)).structured["status"] == "approved"
    finally:
        await h.close()


# --------------------------------------------------------------------------- #
# Fail-closed card delivery
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("failure", ["fail", "raise"])
async def test_card_failure_fails_closed_and_expires_the_row(tmp_path: Path, failure: str) -> None:
    cards = RecordingCardSender(fail=failure == "fail", raise_on_present=failure == "raise")
    h = await open_harness(tmp_path, cards=cards)
    try:
        result = await call(h.runtime, "request_approval", dict(APPROVAL_ARGS))
        assert result.is_error is True
        assert error_code(result) == "telegram_unavailable"
        assert cards.presented == []
        attempted = cards.attempted[-1]
        assert isinstance(attempted, ApprovalRequest)
        approval_id = attempted.approval_id

        stored = await h.database.approvals.get_row(approval_id)
        assert stored is not None
        assert stored.state == "expired"
        assert stored.expired_reason == "undeliverable"
        assert stored.card_state == "failed"
        assert h.runtime.state.counters.approvals == 0

        waited = await call(h.runtime, "wait_for_approval", {"approval_id": approval_id})
        assert waited.structured["status"] == "expired"
    finally:
        await h.close()


# --------------------------------------------------------------------------- #
# Restart-safe pending ids + persisted delivery first/repeat
# --------------------------------------------------------------------------- #


async def test_a_new_runtime_over_the_same_database_resolves_pending_ids(
    tmp_path: Path,
) -> None:
    first = await open_harness(tmp_path)
    try:
        first.runtime.begin_shutdown()
        approval_pending = await call(first.runtime, "request_approval", dict(APPROVAL_ARGS))
        question_pending = await call(
            first.runtime, "ask_user", {"question": "Continue the run?", "timeout_s": 5}
        )
        assert approval_pending.structured["status"] == "pending"
        assert question_pending.structured["status"] == "pending"
        approval_id = str(approval_pending.structured["approval_id"])
        question_id = str(question_pending.structured["question_id"])
        assert len(first.cards.presented) == 2
    finally:
        await first.close()

    second = await open_harness(
        tmp_path, ids=SequenceIdGenerator(start=1000), cards=RecordingCardSender()
    )
    try:
        assert second.cards.presented == []
        await second.approvals.decide(approval_id, decision="approved", decided_by=OWNER_USER_ID)

        resumed_approval = await call(
            second.runtime, "wait_for_approval", {"approval_id": approval_id, "timeout_s": 5}
        )
        assert resumed_approval.is_error is False
        assert resumed_approval.structured["status"] == "approved"
        assert resumed_approval.structured["delivery"] == "first"
        assert resumed_approval.structured["replay"] is True
        again = await call(
            second.runtime, "wait_for_approval", {"approval_id": approval_id, "timeout_s": 5}
        )
        assert again.structured["status"] == "approved"
        assert again.structured["delivery"] == "repeat"

        waiter = asyncio.create_task(
            call(
                second.runtime,
                "ask_user",
                {
                    "question": "Continue the run?",
                    "question_id": question_id,
                    "timeout_s": 5,
                },
            )
        )
        await asyncio.sleep(0)
        await second.questions.answer(
            question_id,
            text="yes, go ahead",
            choice_index=None,
            choice_text=None,
            decided_by=OWNER_USER_ID,
        )
        answered = await asyncio.wait_for(waiter, timeout=5.0)
        assert answered.structured["status"] == "answered"
        assert answered.structured["answer"]["text"] == "yes, go ahead"
        assert answered.structured["delivery"] == "first"
        assert answered.structured["replay"] is True
        resumed_question = await call(
            second.runtime,
            "ask_user",
            {
                "question": "Continue the run?",
                "question_id": question_id,
                "timeout_s": 5,
            },
        )
        assert resumed_question.structured["status"] == "answered"
        assert resumed_question.structured["delivery"] == "repeat"

        approval_row = await second.database.approvals.get_row(approval_id)
        question_row = await second.database.questions.get_row(question_id)
        assert approval_row is not None and approval_row.delivery_count == 2
        assert question_row is not None and question_row.delivery_count == 2
        assert second.cards.presented == []
    finally:
        await second.close()


# --------------------------------------------------------------------------- #
# Expiry window and byte-identical unknown ids
# --------------------------------------------------------------------------- #


async def test_expiry_window_reports_expired_then_unknown_byte_identically(
    tmp_path: Path,
) -> None:
    h = await open_harness(
        tmp_path,
        approval_ttl_s=60,
        question_ttl_s=60,
        approval_replay_window_s=300,
    )
    try:
        h.runtime.begin_shutdown()
        approval_pending = await call(h.runtime, "request_approval", dict(APPROVAL_ARGS))
        question_pending = await call(
            h.runtime, "ask_user", {"question": "Still there?", "timeout_s": 5}
        )
        approval_id = str(approval_pending.structured["approval_id"])
        question_id = str(question_pending.structured["question_id"])
        h.runtime.reset_shutdown()

        h.clock.advance(61)
        expired = await call(h.runtime, "wait_for_approval", {"approval_id": approval_id})
        assert expired.is_error is False
        assert expired.text.startswith("Expired.")
        assert expired.structured["status"] == "expired"
        approval_row = await h.database.approvals.get_row(approval_id)
        assert approval_row is not None and approval_row.expired_reason == "timeout"

        expired_question = await call(
            h.runtime, "ask_user", {"question": "Still there?", "question_id": question_id}
        )
        assert expired_question.is_error is False
        assert expired_question.structured["status"] == "expired"

        h.clock.advance(301)
        unknown = await call(h.runtime, "wait_for_approval", {"approval_id": approval_id})
        stranger = await call(
            h.runtime, "wait_for_approval", {"approval_id": "apr_0000000000000000"}
        )
        assert error_code(unknown) == "unknown_approval"
        assert unknown.text == stranger.text
        assert unknown.structured == stranger.structured

        unknown_question = await call(
            h.runtime, "ask_user", {"question": "Still there?", "question_id": question_id}
        )
        stranger_question = await call(
            h.runtime,
            "ask_user",
            {"question": "Still there?", "question_id": "qst_0000000000000000"},
        )
        assert error_code(unknown_question) == "unknown_question"
        assert unknown_question.text == stranger_question.text
        assert unknown_question.structured == stranger_question.structured
    finally:
        await h.close()


# --------------------------------------------------------------------------- #
# Revocation through the services
# --------------------------------------------------------------------------- #


async def test_revoke_pending_expires_records_through_the_services(tmp_path: Path) -> None:
    h = await open_harness(tmp_path)
    try:
        h.runtime.begin_shutdown()
        approval_pending = await call(h.runtime, "request_approval", dict(APPROVAL_ARGS))
        question_pending = await call(
            h.runtime, "ask_user", {"question": "Continue?", "timeout_s": 5}
        )
        approval_id = str(approval_pending.structured["approval_id"])
        question_id = str(question_pending.structured["question_id"])
        h.runtime.reset_shutdown()

        assert await h.runtime.revoke_pending(reason="token_rotated") == 2
        approval_row = await h.database.approvals.get_row(approval_id)
        question_row = await h.database.questions.get_row(question_id)
        assert approval_row is not None
        assert approval_row.state == "expired"
        assert approval_row.expired_reason == "token_rotated"
        assert question_row is not None
        assert question_row.state == "expired"
        assert question_row.expired_reason == "token_rotated"
        assert h.runtime.state.counters.approvals == 0
        assert h.runtime.state.counters.questions == 0

        waited = await call(h.runtime, "wait_for_approval", {"approval_id": approval_id})
        assert waited.is_error is False
        assert waited.structured["status"] == "expired"
        waited_question = await call(
            h.runtime, "ask_user", {"question": "Continue?", "question_id": question_id}
        )
        assert waited_question.is_error is False
        assert waited_question.structured["status"] == "expired"
    finally:
        await h.close()


# --------------------------------------------------------------------------- #
# Durable pending caps and rolling-hour card budget (P7-4g, §3.13, M-2, SR-28)
# --------------------------------------------------------------------------- #


async def test_pending_caps_count_durable_rows_after_a_restart(tmp_path: Path) -> None:
    """A fresh runtime sees the stored pending rows; process-local hints are zero."""
    first = await open_harness(tmp_path, max_pending_approvals=2, max_pending_questions=1)
    try:
        first.runtime.begin_shutdown()
        for index in range(2):
            created = await call(
                first.runtime,
                "request_approval",
                {**APPROVAL_ARGS, "action": f"Delete checkpoint {index}"},
            )
            assert created.structured["status"] == "pending"
        question = await call(first.runtime, "ask_user", {"question": "Continue?", "timeout_s": 5})
        assert question.structured["status"] == "pending"
        assert await first.approvals.pending_count() == 2
        assert await first.questions.pending_count() == 1
    finally:
        await first.close()

    second = await open_harness(
        tmp_path,
        ids=SequenceIdGenerator(start=1000),
        cards=RecordingCardSender(),
        max_pending_approvals=2,
        max_pending_questions=1,
    )
    try:
        assert second.runtime.state.counters.approvals == 0
        assert second.runtime.state.counters.questions == 0
        refused_approval = await call(
            second.runtime,
            "request_approval",
            {**APPROVAL_ARGS, "action": "Delete checkpoint 99"},
        )
        assert error_code(refused_approval) == "pending_limit_reached"
        assert refused_approval.structured["error"]["retry_after_s"] == 30
        refused_question = await call(second.runtime, "ask_user", {"question": "Still there?"})
        assert error_code(refused_question) == "pending_limit_reached"
        assert refused_question.structured["error"]["retry_after_s"] == 30
        assert second.cards.presented == []
        assert await second.approvals.pending_count() == 2
        assert await second.questions.pending_count() == 1
    finally:
        await second.close()


async def test_thirty_first_interactive_card_is_rate_limited_across_both_kinds(
    tmp_path: Path,
) -> None:
    """The shared M-2 budget counts approvals and questions over SQLite."""
    h = await open_harness(tmp_path)
    try:
        h.runtime.begin_shutdown()
        for index in range(10):
            approval = await call(
                h.runtime,
                "request_approval",
                {**APPROVAL_ARGS, "action": f"Delete checkpoint {index}"},
            )
            assert approval.structured["status"] == "pending"
            question = await call(
                h.runtime,
                "ask_user",
                {"question": f"Continue run {index}?", "timeout_s": 5},
            )
            assert question.structured["status"] == "pending"
        h.clock.advance(61)  # clear the per-tool minute windows, stay inside the rolling hour
        for index in range(10, 15):
            approval = await call(
                h.runtime,
                "request_approval",
                {**APPROVAL_ARGS, "action": f"Delete checkpoint {index}"},
            )
            assert approval.structured["status"] == "pending"
            question = await call(
                h.runtime,
                "ask_user",
                {"question": f"Continue run {index}?", "timeout_s": 5},
            )
            assert question.structured["status"] == "pending"
        assert len(h.cards.presented) == 30
        assert await h.approvals.created_since(0) == 15
        assert await h.questions.created_since(0) == 15

        refused = await call(
            h.runtime,
            "request_approval",
            {**APPROVAL_ARGS, "action": "Delete checkpoint 31"},
        )
        assert error_code(refused) == "rate_limited"
        assert refused.structured["error"]["retry_after_s"] == 60
        refused_question = await call(
            h.runtime, "ask_user", {"question": "One more question?", "timeout_s": 5}
        )
        assert error_code(refused_question) == "rate_limited"
        assert refused_question.structured["error"]["retry_after_s"] == 60

        assert len(h.cards.presented) == 30
        assert await h.approvals.created_since(0) == 15
        assert await h.questions.created_since(0) == 15
        assert await h.approvals.pending_count() == 15
        assert await h.questions.pending_count() == 15
    finally:
        await h.close()


async def test_records_older_than_one_hour_fall_out_of_the_card_budget(tmp_path: Path) -> None:
    h = await open_harness(tmp_path, approval_cards_per_hour=1)
    try:
        h.runtime.begin_shutdown()
        first = await call(h.runtime, "request_approval", dict(APPROVAL_ARGS))
        assert first.structured["status"] == "pending"
        blocked = await call(h.runtime, "ask_user", {"question": "Continue?", "timeout_s": 5})
        assert error_code(blocked) == "rate_limited"

        h.clock.advance(3600)  # inclusive boundary still counts the row created at START
        still_blocked = await call(h.runtime, "ask_user", {"question": "Continue?", "timeout_s": 5})
        assert error_code(still_blocked) == "rate_limited"

        h.clock.advance(1)
        admitted = await call(h.runtime, "ask_user", {"question": "Continue?", "timeout_s": 5})
        assert admitted.structured["status"] == "pending"
        since_after = int(START.timestamp()) + 1
        assert await h.approvals.created_since(since_after) == 0
        assert await h.questions.created_since(since_after) == 1
    finally:
        await h.close()


async def test_out_of_band_decision_and_restart_do_not_reset_the_card_budget(
    tmp_path: Path,
) -> None:
    first = await open_harness(tmp_path, max_pending_approvals=1, approval_cards_per_hour=1)
    try:
        first.runtime.begin_shutdown()
        created = await call(first.runtime, "request_approval", dict(APPROVAL_ARGS))
        approval_id = str(created.structured["approval_id"])
        await first.approvals.decide(approval_id, decision="approved", decided_by=OWNER_USER_ID)
        assert await first.approvals.pending_count() == 0
        assert first.runtime.state.counters.approvals == 1  # stale UI hint only
        assert await first.approvals.created_since(0) == 1
    finally:
        await first.close()

    second = await open_harness(
        tmp_path,
        ids=SequenceIdGenerator(start=1000),
        cards=RecordingCardSender(),
        max_pending_approvals=1,
        approval_cards_per_hour=1,
    )
    try:
        assert second.runtime.state.counters.approvals == 0
        refused = await call(
            second.runtime,
            "request_approval",
            {**APPROVAL_ARGS, "action": "Delete another run"},
        )
        assert error_code(refused) == "rate_limited"
        assert refused.structured["error"]["retry_after_s"] == 60
        assert second.cards.presented == []
        assert await second.approvals.created_since(0) == 1
    finally:
        await second.close()
