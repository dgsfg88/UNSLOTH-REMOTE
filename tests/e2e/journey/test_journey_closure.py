"""P7-6 closure journeys: pending fallback, expiry window, restart, revocation, double taps.

Every test drives the real loopback MCP gateway, the real storage-backed
``ApprovalService``/``QuestionService`` and a real SQLite database through the real
official MCP client; only the Telegram card/notification/upload seams are recording
fakes. Buckets already proven elsewhere are cited in ``docs/TEST_REPORT.md``; these
tests close the lifecycle/server-level gaps that were still missing.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from gateway_support import make_clock
from journey_support import (
    OWNER_CHAT_ID,
    OWNER_USER_ID,
    RecordingCardSender,
    audit_rows,
    journey_session,
    open_journey,
    text_and_structured,
    wait_for_card,
    wait_until,
)

from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import (
    ApprovalRequest,
    ApprovalState,
    DeliveryStatus,
    QuestionRequest,
)
from unsloth_remote.security import (
    APPROVAL_DECIDED,
    APPROVAL_EXPIRED,
    APPROVAL_REJECTED,
    APPROVAL_REQUESTED,
    QUESTION_ANSWERED,
    QUESTION_EXPIRED,
    QUESTION_REJECTED,
    QUESTION_REQUESTED,
)

pytestmark = pytest.mark.e2e

APPROVAL_ARGS: dict[str, Any] = {
    "action": "Delete 3 old checkpoints",
    "summary": "Frees 12 GB on the model disk.",
    "details": "checkpoint-100.pt, checkpoint-200.pt, checkpoint-300.pt",
    "risk": "medium",
}
PENDING_QUESTION = "Keep the training run?"
PENDING_OPTIONS = ["Keep", "Discard"]


def _rows_for(rows: tuple[Any, ...], *, event: str, **fields: Any) -> list[Any]:
    """Return audit rows matching ``event`` and every given id/field equality."""
    matched: list[Any] = []
    for row in rows:
        if row.event != event:
            continue
        if all(getattr(row, name) == value for name, value in fields.items()):
            matched.append(row)
    return matched


# --------------------------------------------------------------------------- #
# 1. Pending fallback and resume (budget ends -> pending + id; same record)
# --------------------------------------------------------------------------- #


@pytest.mark.slow
async def test_pending_fallback_resumes_approval_and_question_on_the_same_record(
    tmp_path: Path,
) -> None:
    """Real 2 s wait budgets end in ``pending`` + id; resume delivers once, no second card.

    The timeout-budget fallback itself is shared with ``test_scenario_6`` (approval);
    this test closes the missing half: resuming both record kinds while still pending
    and proving the decision/answer is delivered once with exactly one card each.
    """
    async with open_journey(tmp_path) as h:
        async with (
            journey_session(h) as approval_session,
            journey_session(h) as question_session,
        ):
            approval_task = asyncio.create_task(
                approval_session.call_tool("request_approval", {**APPROVAL_ARGS, "timeout_s": 5})
            )
            question_task = asyncio.create_task(
                question_session.call_tool(
                    "ask_user",
                    {
                        "question": PENDING_QUESTION,
                        "options": PENDING_OPTIONS,
                        "timeout_s": 5,
                    },
                )
            )
            approval_result = await asyncio.wait_for(approval_task, timeout=10.0)
            question_result = await asyncio.wait_for(question_task, timeout=10.0)

            approval_text, approval_structured = text_and_structured(approval_result)
            question_text, question_structured = text_and_structured(question_result)
            assert approval_result.is_error is False
            assert question_result.is_error is False
            assert approval_text.startswith("Pending. approval_id ")
            assert "Call wait_for_approval with this id." in approval_text
            assert approval_structured["status"] == "pending"
            assert question_text.startswith("Pending. question_id ")
            assert "Call ask_user with this question_id." in question_text
            assert question_structured["status"] == "pending"
            approval_id = str(approval_structured["approval_id"])
            question_id = str(question_structured["question_id"])

            cards = list(h.cards.presented)
            assert len(cards) == 2
            approval_cards = [card for card in cards if isinstance(card, ApprovalRequest)]
            question_cards = [card for card in cards if isinstance(card, QuestionRequest)]
            assert [card.approval_id for card in approval_cards] == [approval_id]
            assert [card.question_id for card in question_cards] == [question_id]

            approval_row = await h.database.approvals.get_row(approval_id)
            question_row = await h.database.questions.get_row(question_id)
            assert approval_row is not None and approval_row.state == "pending"
            assert question_row is not None and question_row.state == "pending"

            await h.approvals.decide(approval_id, decision="approved", decided_by=OWNER_USER_ID)
            await h.questions.answer(
                question_id,
                text=None,
                choice_index=0,
                choice_text="Keep",
                decided_by=OWNER_USER_ID,
            )

            resumed_approval = await approval_session.call_tool(
                "wait_for_approval", {"approval_id": approval_id, "timeout_s": 60}
            )
            resumed_question = await question_session.call_tool(
                "ask_user",
                {
                    "question": PENDING_QUESTION,
                    "question_id": question_id,
                    "timeout_s": 60,
                },
            )
            _, resumed_approval_structured = text_and_structured(resumed_approval)
            _, resumed_question_structured = text_and_structured(resumed_question)
            assert resumed_approval.is_error is False
            assert resumed_approval_structured["status"] == "approved"
            assert resumed_approval_structured["approval_id"] == approval_id
            assert resumed_approval_structured["delivery"] == "first"
            assert resumed_question.is_error is False
            assert resumed_question_structured["status"] == "answered"
            assert resumed_question_structured["question_id"] == question_id
            assert resumed_question_structured["delivery"] == "first"
            assert resumed_question_structured["answer"]["choice_index"] == 0
            assert resumed_question_structured["answer"]["choice_text"] == "Keep"

            repeat_approval = await approval_session.call_tool(
                "wait_for_approval", {"approval_id": approval_id, "timeout_s": 60}
            )
            repeat_question = await question_session.call_tool(
                "ask_user",
                {
                    "question": PENDING_QUESTION,
                    "question_id": question_id,
                    "timeout_s": 60,
                },
            )
            _, repeat_approval_structured = text_and_structured(repeat_approval)
            _, repeat_question_structured = text_and_structured(repeat_question)
            assert repeat_approval_structured["delivery"] == "repeat"
            assert repeat_question_structured["delivery"] == "repeat"
            assert len(h.cards.presented) == 2
            assert len(h.cards.attempted) == 2

        rows = await audit_rows(h)
        assert len(_rows_for(rows, event=APPROVAL_REQUESTED, approval_id=approval_id)) == 1
        assert len(_rows_for(rows, event=APPROVAL_DECIDED, approval_id=approval_id)) == 1
        assert len(_rows_for(rows, event=QUESTION_REQUESTED, question_id=question_id)) == 1
        assert len(_rows_for(rows, event=QUESTION_ANSWERED, question_id=question_id)) == 1


# --------------------------------------------------------------------------- #
# 2. Expiry window: one audit, unknown after window, fresh card after expiry
# --------------------------------------------------------------------------- #


async def test_expiry_window_audits_once_turns_unknown_and_allows_a_new_card(
    tmp_path: Path,
) -> None:
    async with open_journey(
        tmp_path,
        gateway_overrides={
            "approval_ttl_s": 60,
            "question_ttl_s": 60,
            "approval_replay_window_s": 300,
        },
    ) as h:
        async with journey_session(h) as session:
            h.runtime.begin_shutdown()
            created_approval = await session.call_tool(
                "request_approval", {**APPROVAL_ARGS, "timeout_s": 60}
            )
            created_question = await session.call_tool(
                "ask_user", {"question": PENDING_QUESTION, "timeout_s": 60}
            )
            h.runtime.reset_shutdown()
            _, created_approval_structured = text_and_structured(created_approval)
            _, created_question_structured = text_and_structured(created_question)
            approval_id = str(created_approval_structured["approval_id"])
            question_id = str(created_question_structured["question_id"])
            assert created_approval_structured["status"] == "pending"
            assert created_question_structured["status"] == "pending"
            assert len(h.cards.presented) == 2

            h.clock.advance(61)
            expired_approval = await session.call_tool(
                "wait_for_approval", {"approval_id": approval_id, "timeout_s": 60}
            )
            expired_text, expired_structured = text_and_structured(expired_approval)
            assert expired_approval.is_error is False
            assert expired_text.startswith(f"Expired. approval_id {approval_id}")
            assert expired_structured["status"] == "expired"
            assert expired_structured["delivery"] == "first"
            repeat_approval = await session.call_tool(
                "wait_for_approval", {"approval_id": approval_id, "timeout_s": 60}
            )
            _, repeat_structured = text_and_structured(repeat_approval)
            assert repeat_structured["status"] == "expired"
            assert repeat_structured["delivery"] == "repeat"

            expired_question = await session.call_tool(
                "ask_user",
                {
                    "question": PENDING_QUESTION,
                    "question_id": question_id,
                    "timeout_s": 60,
                },
            )
            question_text, question_structured = text_and_structured(expired_question)
            assert expired_question.is_error is False
            assert question_text.startswith("Expired.")
            assert question_structured["status"] == "expired"
            assert question_structured["delivery"] == "first"
            repeat_question = await session.call_tool(
                "ask_user",
                {
                    "question": PENDING_QUESTION,
                    "question_id": question_id,
                    "timeout_s": 60,
                },
            )
            _, repeat_question_structured = text_and_structured(repeat_question)
            assert repeat_question_structured["status"] == "expired"
            assert repeat_question_structured["delivery"] == "repeat"

            rows = await audit_rows(h)
            assert len(_rows_for(rows, event=APPROVAL_EXPIRED, approval_id=approval_id)) == 1
            assert len(_rows_for(rows, event=APPROVAL_REQUESTED, approval_id=approval_id)) == 1
            assert len(_rows_for(rows, event=QUESTION_EXPIRED, question_id=question_id)) == 1
            assert len(_rows_for(rows, event=QUESTION_REQUESTED, question_id=question_id)) == 1

            approval_row = await h.database.approvals.get_row(approval_id)
            question_row = await h.database.questions.get_row(question_id)
            assert approval_row is not None
            assert approval_row.state == "expired"
            assert approval_row.expired_reason == "timeout"
            assert approval_row.terminal_at == approval_row.expires_at
            assert question_row is not None
            assert question_row.state == "expired"
            assert question_row.expired_reason == "timeout"
            assert question_row.terminal_at == question_row.expires_at

            h.clock.advance(301)
            unknown_approval = await session.call_tool(
                "wait_for_approval", {"approval_id": approval_id}
            )
            unknown_question = await session.call_tool(
                "ask_user",
                {"question": PENDING_QUESTION, "question_id": question_id},
            )
            stranger_approval = await session.call_tool(
                "wait_for_approval", {"approval_id": "apr_" + "0" * 16}
            )
            stranger_question = await session.call_tool(
                "ask_user",
                {"question": PENDING_QUESTION, "question_id": "qst_" + "0" * 16},
            )
            unknown_approval_text, unknown_approval_structured = text_and_structured(
                unknown_approval
            )
            stranger_approval_text, stranger_approval_structured = text_and_structured(
                stranger_approval
            )
            unknown_question_text, unknown_question_structured = text_and_structured(
                unknown_question
            )
            stranger_question_text, stranger_question_structured = text_and_structured(
                stranger_question
            )
            assert unknown_approval.is_error is True
            assert unknown_approval_structured["error"]["code"] == "unknown_approval"
            assert unknown_approval_text == stranger_approval_text
            assert unknown_approval_structured == stranger_approval_structured
            assert unknown_question.is_error is True
            assert unknown_question_structured["error"]["code"] == "unknown_question"
            assert unknown_question_text == stranger_question_text
            assert unknown_question_structured == stranger_question_structured

            h.runtime.begin_shutdown()
            fresh = await session.call_tool("request_approval", {**APPROVAL_ARGS, "timeout_s": 60})
            h.runtime.reset_shutdown()
            _, fresh_structured = text_and_structured(fresh)
            assert fresh.is_error is False
            assert fresh_structured["status"] == "pending"
            assert fresh_structured["approval_id"] != approval_id
            assert len(h.cards.presented) == 3
            fresh_row = await h.database.approvals.get_row(fresh_structured["approval_id"])
            assert fresh_row is not None and fresh_row.state == "pending"
            rows_after = await audit_rows(h)
            assert len(_rows_for(rows_after, event=APPROVAL_EXPIRED, approval_id=approval_id)) == 1
            assert (
                len(
                    _rows_for(
                        rows_after,
                        event=APPROVAL_REQUESTED,
                        approval_id=fresh_structured["approval_id"],
                    )
                )
                == 1
            )


@pytest.mark.slow
async def test_expiry_observed_by_blocking_wait_audits_once_for_both_kinds(
    tmp_path: Path,
) -> None:
    """The blocking wait path observes the lazy expiry and audits exactly once per record."""
    async with open_journey(
        tmp_path,
        gateway_overrides={
            "approval_ttl_s": 60,
            "question_ttl_s": 60,
            "approval_replay_window_s": 300,
        },
    ) as h:
        async with (
            journey_session(h) as approval_session,
            journey_session(h) as question_session,
        ):
            approval_task = asyncio.create_task(
                approval_session.call_tool("request_approval", {**APPROVAL_ARGS, "timeout_s": 5})
            )
            question_task = asyncio.create_task(
                question_session.call_tool(
                    "ask_user",
                    {
                        "question": PENDING_QUESTION,
                        "options": PENDING_OPTIONS,
                        "timeout_s": 5,
                    },
                )
            )
            await wait_until(lambda: len(h.cards.presented), lambda count: count >= 2)
            cards = list(h.cards.presented)
            approval_card = next(card for card in cards if isinstance(card, ApprovalRequest))
            question_card = next(card for card in cards if isinstance(card, QuestionRequest))
            approval_id = approval_card.approval_id
            question_id = question_card.question_id

            h.clock.advance(61)
            approval_result = await asyncio.wait_for(approval_task, timeout=10.0)
            question_result = await asyncio.wait_for(question_task, timeout=10.0)
            _, approval_structured = text_and_structured(approval_result)
            _, question_structured = text_and_structured(question_result)
            assert approval_result.is_error is False
            assert approval_structured["status"] == "expired"
            assert approval_structured["delivery"] == "first"
            assert question_result.is_error is False
            assert question_structured["status"] == "expired"
            assert question_structured["delivery"] == "first"

            repeat_approval = await approval_session.call_tool(
                "wait_for_approval", {"approval_id": approval_id, "timeout_s": 60}
            )
            repeat_question = await question_session.call_tool(
                "ask_user",
                {
                    "question": PENDING_QUESTION,
                    "question_id": question_id,
                    "timeout_s": 60,
                },
            )
            _, repeat_approval_structured = text_and_structured(repeat_approval)
            _, repeat_question_structured = text_and_structured(repeat_question)
            assert repeat_approval_structured["delivery"] == "repeat"
            assert repeat_question_structured["delivery"] == "repeat"

            rows = await audit_rows(h)
            assert len(_rows_for(rows, event=APPROVAL_EXPIRED, approval_id=approval_id)) == 1
            assert len(_rows_for(rows, event=QUESTION_EXPIRED, question_id=question_id)) == 1
            approval_row = await h.database.approvals.get_row(approval_id)
            question_row = await h.database.questions.get_row(question_id)
            assert approval_row is not None and approval_row.expired_reason == "timeout"
            assert question_row is not None and question_row.expired_reason == "timeout"


# --------------------------------------------------------------------------- #
# 3. Restart/rehydration over the same SQLite
# --------------------------------------------------------------------------- #


async def test_restart_rehydration_fails_closed_due_and_unsent_cards_without_resend(
    tmp_path: Path,
) -> None:
    clock = make_clock()
    cards1 = RecordingCardSender()
    async with open_journey(tmp_path, clock=clock, cards=cards1) as first:
        async with journey_session(first) as session:
            first.runtime.begin_shutdown()
            created_approval = await session.call_tool(
                "request_approval", {**APPROVAL_ARGS, "timeout_s": 60}
            )
            created_question = await session.call_tool(
                "ask_user", {"question": PENDING_QUESTION, "timeout_s": 60}
            )
            first.runtime.reset_shutdown()
            _, approval_structured = text_and_structured(created_approval)
            _, question_structured = text_and_structured(created_question)
            approval_id = str(approval_structured["approval_id"])
            question_id = str(question_structured["question_id"])
            assert approval_structured["status"] == "pending"
            assert question_structured["status"] == "pending"
        assert len(cards1.presented) == 2

        now = first.database.now_epoch()
        due_approval = await first.database.approvals.create(
            action_fingerprint="d" * 64,
            action="Due approval",
            summary="Past its deadline before the restart.",
            details=None,
            risk="low",
            owner_chat_id=OWNER_CHAT_ID,
            card_sha256="1" * 64,
            card_chars=50,
            now=now,
            ttl_s=60,
            replay_window_s=300,
            max_joiners=8,
        )
        assert due_approval.record is not None
        due_approval_id = due_approval.record.approval_id
        due_question = await first.database.questions.create(
            question="Due question?",
            options=None,
            allow_free_text=True,
            owner_chat_id=OWNER_CHAT_ID,
            card_sha256="2" * 64,
            card_chars=40,
            now=now,
            ttl_s=60,
        )
        due_question_id = due_question.question_id
        unsent_approval = await first.database.approvals.create(
            action_fingerprint="e" * 64,
            action="Unsent approval",
            summary="The card send never committed.",
            details=None,
            risk="low",
            owner_chat_id=OWNER_CHAT_ID,
            card_sha256="3" * 64,
            card_chars=50,
            now=now,
            ttl_s=900,
            replay_window_s=300,
            max_joiners=8,
            card_state="failed",
        )
        assert unsent_approval.record is not None
        unsent_approval_id = unsent_approval.record.approval_id
        unsent_question = await first.database.questions.create(
            question="Unsent question?",
            options=None,
            allow_free_text=True,
            owner_chat_id=OWNER_CHAT_ID,
            card_sha256="4" * 64,
            card_chars=40,
            now=now,
            ttl_s=900,
            card_state="failed",
        )
        unsent_question_id = unsent_question.question_id
        assert await first.approvals.pending_count() == 3
        assert await first.questions.pending_count() == 3
        assert await first.approvals.created_since(0) == 3
        assert await first.questions.created_since(0) == 3

    clock.advance(61)
    cards2 = RecordingCardSender()
    second_clock = ManualClock(clock.now(), monotonic=clock.monotonic())
    async with open_journey(
        tmp_path,
        clock=second_clock,
        ids=SequenceIdGenerator(start=1000),
        cards=cards2,
    ) as second:
        assert cards2.attempted == []
        assert cards2.presented == []

        due_approval_row = await second.database.approvals.get_row(due_approval_id)
        due_question_row = await second.database.questions.get_row(due_question_id)
        unsent_approval_row = await second.database.approvals.get_row(unsent_approval_id)
        unsent_question_row = await second.database.questions.get_row(unsent_question_id)
        assert due_approval_row is not None
        assert due_approval_row.state == "expired"
        assert due_approval_row.expired_reason == "timeout"
        assert due_approval_row.terminal_at == due_approval_row.expires_at
        assert due_question_row is not None
        assert due_question_row.state == "expired"
        assert due_question_row.expired_reason == "timeout"
        assert unsent_approval_row is not None
        assert unsent_approval_row.state == "expired"
        assert unsent_approval_row.expired_reason == "undeliverable"
        assert unsent_question_row is not None
        assert unsent_question_row.state == "expired"
        assert unsent_question_row.expired_reason == "undeliverable"

        surviving_approval = await second.database.approvals.get_row(approval_id)
        surviving_question = await second.database.questions.get_row(question_id)
        assert surviving_approval is not None and surviving_approval.state == "pending"
        assert surviving_question is not None and surviving_question.state == "pending"
        assert await second.approvals.pending_count() == 1
        assert await second.questions.pending_count() == 1
        assert await second.approvals.created_since(0) == 3
        assert await second.questions.created_since(0) == 3
        assert second.runtime.state.counters.approvals == 0
        assert second.runtime.state.counters.questions == 0

        async with journey_session(second) as session:
            # The question is answered BEFORE the new runtime waits; the approval is
            # decided WHILE the new runtime waits.
            await second.questions.answer(
                question_id,
                text="resume yes",
                choice_index=None,
                choice_text=None,
                decided_by=OWNER_USER_ID,
            )
            resumed_question = await session.call_tool(
                "ask_user",
                {
                    "question": PENDING_QUESTION,
                    "question_id": question_id,
                    "timeout_s": 60,
                },
            )
            repeat_question = await session.call_tool(
                "ask_user",
                {
                    "question": PENDING_QUESTION,
                    "question_id": question_id,
                    "timeout_s": 60,
                },
            )

            waiter = asyncio.create_task(
                session.call_tool(
                    "wait_for_approval", {"approval_id": approval_id, "timeout_s": 60}
                )
            )
            await wait_until(lambda: second.gateway.app.in_flight, lambda count: count >= 1)
            await second.approvals.decide(
                approval_id, decision="approved", decided_by=OWNER_USER_ID
            )
            resumed_approval = await asyncio.wait_for(waiter, timeout=5.0)
            repeat_approval = await session.call_tool(
                "wait_for_approval", {"approval_id": approval_id, "timeout_s": 60}
            )

        _, resumed_approval_structured = text_and_structured(resumed_approval)
        _, repeat_approval_structured = text_and_structured(repeat_approval)
        _, resumed_question_structured = text_and_structured(resumed_question)
        _, repeat_question_structured = text_and_structured(repeat_question)
        assert resumed_approval.is_error is False
        assert resumed_approval_structured["status"] == "approved"
        assert resumed_approval_structured["delivery"] == "first"
        assert repeat_approval_structured["delivery"] == "repeat"
        assert resumed_question.is_error is False
        assert resumed_question_structured["status"] == "answered"
        assert resumed_question_structured["delivery"] == "first"
        assert resumed_question_structured["answer"]["text"] == "resume yes"
        assert repeat_question_structured["delivery"] == "repeat"
        assert cards2.attempted == []
        assert cards2.presented == []

        rows = await audit_rows(second)
        assert len(_rows_for(rows, event=APPROVAL_REQUESTED, approval_id=approval_id)) == 1
        assert len(_rows_for(rows, event=APPROVAL_DECIDED, approval_id=approval_id)) == 1
        assert len(_rows_for(rows, event=QUESTION_REQUESTED, question_id=question_id)) == 1
        assert len(_rows_for(rows, event=QUESTION_ANSWERED, question_id=question_id)) == 1


# --------------------------------------------------------------------------- #
# 4. Emergency revocation while callers are blocked; stale card answerability
# --------------------------------------------------------------------------- #


async def test_revoke_pending_wakes_a_blocked_approval_and_a_stale_tap_changes_nothing(
    tmp_path: Path,
) -> None:
    async with open_journey(tmp_path) as h:
        async with journey_session(h) as session:
            blocked = asyncio.create_task(
                session.call_tool("request_approval", {**APPROVAL_ARGS, "timeout_s": 120})
            )
            card = await wait_for_card(h, 1)
            assert isinstance(card, ApprovalRequest)
            approval_id = card.approval_id
            await wait_until(lambda: h.latch.pending, lambda count: count >= 1)

            assert await h.runtime.revoke_pending() == 1
            result = await asyncio.wait_for(blocked, timeout=5.0)
            text, structured = text_and_structured(result)
            assert result.is_error is False
            assert text.startswith(f"Expired. approval_id {approval_id}")
            assert structured["status"] == "expired"
            assert structured["approval_id"] == approval_id
            assert structured["delivery"] == "first"

            again = await session.call_tool(
                "wait_for_approval", {"approval_id": approval_id, "timeout_s": 60}
            )
            _, again_structured = text_and_structured(again)
            assert again_structured["status"] == "expired"
            assert again_structured["delivery"] == "repeat"

            assert await h.runtime.revoke_pending() == 0
            stale = await h.approvals.decide(
                approval_id, decision="approved", decided_by=OWNER_USER_ID
            )
            assert stale.state is ApprovalState.expired
            assert stale.delivery is DeliveryStatus.repeat
            row = await h.database.approvals.get_row(approval_id)
            assert row is not None
            assert row.state == "expired"
            assert row.expired_reason == "token_rotated"
            assert row.decided_by is None
            assert row.decided_at is None

        rows = await audit_rows(h)
        assert len(_rows_for(rows, event=APPROVAL_EXPIRED, approval_id=approval_id)) == 1
        assert len(_rows_for(rows, event=APPROVAL_DECIDED, approval_id=approval_id)) == 0
        rejected = _rows_for(rows, event=APPROVAL_REJECTED, approval_id=approval_id)
        assert len(rejected) == 1
        assert rejected[0].error_code == "callback_rejected"
        assert len(h.cards.presented) == 1


async def test_revoke_pending_expires_a_pending_question_and_a_stale_answer_changes_nothing(
    tmp_path: Path,
) -> None:
    async with open_journey(tmp_path) as h:
        async with journey_session(h) as session:
            h.runtime.begin_shutdown()
            created = await session.call_tool(
                "ask_user", {"question": PENDING_QUESTION, "timeout_s": 60}
            )
            h.runtime.reset_shutdown()
            _, created_structured = text_and_structured(created)
            question_id = str(created_structured["question_id"])
            assert created_structured["status"] == "pending"

            assert await h.runtime.revoke_pending() == 1
            stale = await h.questions.answer(
                question_id,
                text="late answer",
                choice_index=None,
                choice_text=None,
                decided_by=OWNER_USER_ID,
            )
            assert stale is None
            row = await h.database.questions.get_row(question_id)
            assert row is not None
            assert row.state == "expired"
            assert row.expired_reason == "token_rotated"
            assert row.answer_text is None
            assert row.answered_at is None

            resumed = await session.call_tool(
                "ask_user",
                {
                    "question": PENDING_QUESTION,
                    "question_id": question_id,
                    "timeout_s": 60,
                },
            )
            _, resumed_structured = text_and_structured(resumed)
            assert resumed.is_error is False
            assert resumed_structured["status"] == "expired"
            assert resumed_structured["delivery"] == "first"
            repeat = await session.call_tool(
                "ask_user",
                {
                    "question": PENDING_QUESTION,
                    "question_id": question_id,
                    "timeout_s": 60,
                },
            )
            _, repeat_structured = text_and_structured(repeat)
            assert repeat_structured["status"] == "expired"
            assert repeat_structured["delivery"] == "repeat"

        rows = await audit_rows(h)
        assert len(_rows_for(rows, event=QUESTION_EXPIRED, question_id=question_id)) == 1
        assert len(_rows_for(rows, event=QUESTION_ANSWERED, question_id=question_id)) == 0
        assert len(h.cards.presented) == 1


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P7-6 D-2: QuestionService.revoke does not resolve the latch, so a blocked "
        "ask_user is not woken with 'expired' (owner: security-engineer)"
    ),
)
async def test_revoke_pending_wakes_a_blocked_question_with_expired(tmp_path: Path) -> None:
    async with open_journey(tmp_path) as h:
        async with journey_session(h) as session:
            blocked = asyncio.create_task(
                session.call_tool("ask_user", {"question": PENDING_QUESTION, "timeout_s": 120})
            )
            card = await wait_for_card(h, 1)
            assert isinstance(card, QuestionRequest)
            question_id = card.question_id
            await wait_until(lambda: h.latch.pending, lambda count: count >= 1)

            assert await h.runtime.revoke_pending() == 1
            result = await asyncio.wait_for(blocked, timeout=1.0)
            text, structured = text_and_structured(result)
            assert result.is_error is False
            assert text.startswith(f"Expired. question_id {question_id}")
            assert structured["status"] == "expired"
            assert structured["question_id"] == question_id
            row = await h.database.questions.get_row(question_id)
            assert row is not None
            assert row.state == "expired"
            assert row.expired_reason == "token_rotated"


# --------------------------------------------------------------------------- #
# 5. No double execution: second tap/answer, repeated calls, one audit per transition
# --------------------------------------------------------------------------- #


async def test_second_tap_and_repeated_calls_change_nothing_and_audit_once(tmp_path: Path) -> None:
    async with open_journey(tmp_path) as h:
        async with journey_session(h) as session:
            blocked_approval = asyncio.create_task(
                session.call_tool("request_approval", {**APPROVAL_ARGS, "timeout_s": 60})
            )
            approval_card = await wait_for_card(h, 1)
            assert isinstance(approval_card, ApprovalRequest)
            approval_id = approval_card.approval_id

            first = await h.approvals.decide(
                approval_id, decision="approved", decided_by=OWNER_USER_ID
            )
            second = await h.approvals.decide(
                approval_id,
                decision="denied",
                decided_by=OWNER_USER_ID,
                reason="second tap",
            )
            approval_result = await asyncio.wait_for(blocked_approval, timeout=5.0)
            _, approval_structured = text_and_structured(approval_result)
            assert first.state is ApprovalState.approved
            assert second.state is ApprovalState.approved
            assert second.delivery is DeliveryStatus.repeat
            assert approval_result.is_error is False
            assert approval_structured["status"] == "approved"
            assert approval_structured["delivery"] == "first"
            assert approval_structured["replay"] is False

            replay = await session.call_tool("request_approval", {**APPROVAL_ARGS, "timeout_s": 60})
            _, replay_structured = text_and_structured(replay)
            assert replay_structured["approval_id"] == approval_id
            assert replay_structured["status"] == "approved"
            assert replay_structured["delivery"] == "repeat"
            assert replay_structured["replay"] is True
            repeat_wait = await session.call_tool(
                "wait_for_approval", {"approval_id": approval_id, "timeout_s": 60}
            )
            _, repeat_wait_structured = text_and_structured(repeat_wait)
            assert repeat_wait_structured["status"] == "approved"
            assert repeat_wait_structured["delivery"] == "repeat"

            blocked_question = asyncio.create_task(
                session.call_tool(
                    "ask_user",
                    {
                        "question": "Choose one",
                        "options": ["A", "B"],
                        "timeout_s": 60,
                    },
                )
            )
            question_card = await wait_for_card(h, 2)
            assert isinstance(question_card, QuestionRequest)
            question_id = question_card.question_id
            first_answer = await h.questions.answer(
                question_id,
                text=None,
                choice_index=0,
                choice_text="A",
                decided_by=OWNER_USER_ID,
            )
            second_answer = await h.questions.answer(
                question_id,
                text=None,
                choice_index=1,
                choice_text="B",
                decided_by=OWNER_USER_ID,
            )
            question_result = await asyncio.wait_for(blocked_question, timeout=5.0)
            _, question_structured = text_and_structured(question_result)
            assert first_answer is not None
            assert first_answer.choice_index == 0
            assert first_answer.delivery is DeliveryStatus.first
            assert second_answer is not None
            assert second_answer.choice_index == 0
            assert second_answer.delivery is DeliveryStatus.repeat
            assert question_result.is_error is False
            assert question_structured["status"] == "answered"
            assert question_structured["answer"]["choice_index"] == 0
            assert question_structured["answer"]["choice_text"] == "A"
            assert question_structured["delivery"] == "first"

            question_replay = await session.call_tool(
                "ask_user",
                {
                    "question": "Choose one",
                    "question_id": question_id,
                    "timeout_s": 60,
                },
            )
            _, question_replay_structured = text_and_structured(question_replay)
            assert question_replay_structured["status"] == "answered"
            assert question_replay_structured["delivery"] == "repeat"
            assert question_replay_structured["answer"]["choice_index"] == 0

            first_notify = await session.call_tool(
                "notify_user", {"message": "Progress 1/2", "dedupe_key": "dup-key"}
            )
            second_notify = await session.call_tool(
                "notify_user", {"message": "Progress 1/2", "dedupe_key": "dup-key"}
            )
            _, first_notify_structured = text_and_structured(first_notify)
            _, second_notify_structured = text_and_structured(second_notify)
            assert (
                second_notify_structured["notification_id"]
                == first_notify_structured["notification_id"]
            )
            assert len(h.notifications.requests) == 1
            assert len(h.cards.presented) == 2
            assert len(h.cards.attempted) == 2

        rows = await audit_rows(h)
        # One request audit row per call: the initial request and the replay call.
        assert len(_rows_for(rows, event=APPROVAL_REQUESTED, approval_id=approval_id)) == 2
        # State transitions are audited exactly once even with a second tap.
        assert len(_rows_for(rows, event=APPROVAL_DECIDED, approval_id=approval_id)) == 1
        rejected_approval = _rows_for(rows, event=APPROVAL_REJECTED, approval_id=approval_id)
        assert len(rejected_approval) == 1
        assert rejected_approval[0].error_code == "callback_rejected"
        assert len(_rows_for(rows, event=QUESTION_REQUESTED, question_id=question_id)) == 1
        assert len(_rows_for(rows, event=QUESTION_ANSWERED, question_id=question_id)) == 1
        rejected_question = _rows_for(rows, event=QUESTION_REJECTED, question_id=question_id)
        assert len(rejected_question) == 1
        assert rejected_question[0].error_code == "callback_rejected"
