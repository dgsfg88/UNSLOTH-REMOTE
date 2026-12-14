"""P7-5 journey scenarios 2, 3, 6 and 7: approvals, denial, expiry and restart.

The approval/question records, cards, audit rows and the MCP transport are all
real; the owner's tap is the real ``ApprovalService.decide`` the Telegram callback
path calls, and the card sender is a recording fake so no message is transmitted.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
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

from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import ApprovalRequest
from unsloth_remote.security import APPROVAL_DECIDED, APPROVAL_REQUESTED

pytestmark = pytest.mark.e2e

APPROVAL_ARGS: dict[str, Any] = {
    "action": "Delete 3 old checkpoints",
    "summary": "Frees 12 GB on the model disk.",
    "details": "checkpoint-100.pt, checkpoint-200.pt, checkpoint-300.pt",
    "risk": "medium",
}


def independent_fingerprint(action: str, summary: str, details: str | None, risk: str) -> str:
    """Recompute the exact-action fingerprint independently of gateway code."""
    canonical = json.dumps(
        {"action": action, "summary": summary, "details": details, "risk": risk},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Scenario 2 — request_approval blocks and resumes (approved)
# --------------------------------------------------------------------------- #


async def test_scenario_2_request_approval_blocks_then_approved_first_and_repeat(
    tmp_path: Path,
) -> None:
    async with open_journey(tmp_path) as h:
        async with journey_session(h) as session:
            blocked = asyncio.create_task(
                session.call_tool("request_approval", {**APPROVAL_ARGS, "timeout_s": 60})
            )
            card = await wait_for_card(h, 1)
            assert isinstance(card, ApprovalRequest)
            approval_id = card.approval_id

            stored = await h.database.approvals.get_row(approval_id)
            assert stored is not None
            assert stored.state == "pending"
            assert stored.owner_chat_id == OWNER_CHAT_ID
            assert stored.card_sha256 == hashlib.sha256(card.card_text.encode("utf-8")).hexdigest()
            assert stored.action_fingerprint == card.action_fingerprint

            # The concurrent Telegram callback path calls the real service.
            decision = await h.approvals.decide(
                approval_id, decision="approved", decided_by=OWNER_USER_ID
            )
            assert decision.state == "approved"

            result = await asyncio.wait_for(blocked, timeout=5.0)
            text, structured = text_and_structured(result)
            assert result.is_error is False
            assert text.startswith(f"Approved. approval_id {approval_id}")
            assert structured["status"] == "approved"
            assert structured["approval_id"] == approval_id
            assert structured["delivery"] == "first"
            assert structured["replay"] is False
            assert structured["decided_at"] is not None

            again = await session.call_tool(
                "wait_for_approval", {"approval_id": approval_id, "timeout_s": 60}
            )
            again_text, again_structured = text_and_structured(again)
            assert again.is_error is False
            assert again_text.startswith(f"Approved. approval_id {approval_id}")
            assert "do not perform the action twice" in again_text
            assert again_structured["status"] == "approved"
            assert again_structured["approval_id"] == approval_id
            assert again_structured["delivery"] == "repeat"
            assert again_structured["replay"] is True

        row = await h.database.approvals.get_row(approval_id)
        assert row is not None
        assert row.state == "approved"
        assert row.decided_by == OWNER_USER_ID
        assert row.delivered_at is not None
        assert row.delivery_count == 2
        assert len(h.cards.presented) == 1
        assert h.cards.cancelled == []

        rows = await audit_rows(h)
        requested = [
            r for r in rows if r.event == APPROVAL_REQUESTED and r.approval_id == approval_id
        ]
        decided = [r for r in rows if r.event == APPROVAL_DECIDED and r.approval_id == approval_id]
        assert len(requested) == 1
        assert len(decided) == 1
        assert decided[0].decided_by == OWNER_USER_ID
        assert decided[0].decision == "approved"
        assert len([r for r in rows if r.approval_id == approval_id]) == 2


# --------------------------------------------------------------------------- #
# Scenario 3 — denied path with exact-action binding
# --------------------------------------------------------------------------- #


async def test_scenario_3_denied_is_bound_to_the_exact_action_fingerprint(
    tmp_path: Path,
) -> None:
    async with open_journey(tmp_path) as h:
        async with journey_session(h) as session:
            blocked = asyncio.create_task(
                session.call_tool("request_approval", {**APPROVAL_ARGS, "timeout_s": 60})
            )
            card = await wait_for_card(h, 1)
            assert isinstance(card, ApprovalRequest)
            approval_id = card.approval_id

            expected_fp = independent_fingerprint(
                APPROVAL_ARGS["action"],
                APPROVAL_ARGS["summary"],
                APPROVAL_ARGS["details"],
                APPROVAL_ARGS["risk"],
            )
            assert card.action_fingerprint == expected_fp
            stored = await h.database.approvals.get_row(approval_id)
            assert stored is not None
            assert stored.action_fingerprint == expected_fp
            assert stored.card_sha256 == hashlib.sha256(card.card_text.encode("utf-8")).hexdigest()

            await h.approvals.decide(
                approval_id,
                decision="denied",
                decided_by=OWNER_USER_ID,
                reason="Disk usage is fine",
            )
            result = await asyncio.wait_for(blocked, timeout=5.0)
            text, structured = text_and_structured(result)
            assert result.is_error is False
            assert text.startswith(f"Denied. approval_id {approval_id}")
            assert structured["status"] == "denied"
            assert structured["approval_id"] == approval_id
            assert structured["delivery"] == "first"
            assert structured["reason"] == "Disk usage is fine"

            # An identical request replays the denial with no second card.
            replay = await session.call_tool("request_approval", {**APPROVAL_ARGS, "timeout_s": 60})
            _, replay_structured = text_and_structured(replay)
            assert replay.is_error is False
            assert replay_structured["approval_id"] == approval_id
            assert replay_structured["status"] == "denied"
            assert replay_structured["delivery"] == "repeat"
            assert replay_structured["replay"] is True
            assert len(h.cards.presented) == 1

            # Any material change (different details) is a different action -> new id/card.
            changed = {**APPROVAL_ARGS, "details": "checkpoint-100.pt only", "timeout_s": 60}
            second_blocked = asyncio.create_task(session.call_tool("request_approval", changed))
            second_card = await wait_for_card(h, 2)
            assert isinstance(second_card, ApprovalRequest)
            assert second_card.approval_id != approval_id
            assert second_card.action_fingerprint != expected_fp
            await h.approvals.decide(
                second_card.approval_id, decision="denied", decided_by=OWNER_USER_ID
            )
            second_result = await asyncio.wait_for(second_blocked, timeout=5.0)
            _, second_structured = text_and_structured(second_result)
            assert second_structured["status"] == "denied"
            assert second_structured["approval_id"] == second_card.approval_id
            assert len(h.cards.presented) == 2


# --------------------------------------------------------------------------- #
# Scenario 6 — short timeout pending, expiry, fresh id/card after expiry
# --------------------------------------------------------------------------- #


@pytest.mark.slow
async def test_scenario_6_short_timeout_pending_then_expiry_then_new_card(
    tmp_path: Path,
) -> None:
    async with open_journey(
        tmp_path,
        gateway_overrides={"approval_ttl_s": 60, "approval_replay_window_s": 300},
    ) as h:
        async with journey_session(h) as session:
            # timeout_s=5 -> effective wait is 2 s; no decision -> pending + id, no error.
            result = await session.call_tool("request_approval", {**APPROVAL_ARGS, "timeout_s": 5})
            text, structured = text_and_structured(result)
            assert result.is_error is False
            assert text.startswith("Pending. approval_id ")
            assert "Call wait_for_approval with this id." in text
            assert structured["status"] == "pending"
            first_id = structured["approval_id"]
            assert structured["delivery"] == "first"
            assert structured["replay"] is False
            assert len(h.cards.presented) == 1
            first_card = h.cards.presented[0]
            assert isinstance(first_card, ApprovalRequest)
            assert first_card.approval_id == first_id
            pending_row = await h.database.approvals.get_row(first_id)
            assert pending_row is not None and pending_row.state == "pending"

            # The deadline passes: the record reports expired (not an error).
            h.clock.advance(61)
            expired = await session.call_tool(
                "wait_for_approval", {"approval_id": first_id, "timeout_s": 60}
            )
            expired_text, expired_structured = text_and_structured(expired)
            assert expired.is_error is False
            assert expired_text.startswith(f"Expired. approval_id {first_id}")
            assert expired_structured["status"] == "expired"
            assert expired_structured["approval_id"] == first_id
            assert expired_structured["delivery"] == "first"
            expired_row = await h.database.approvals.get_row(first_id)
            assert expired_row is not None
            assert expired_row.state == "expired"
            assert expired_row.expired_reason == "timeout"

            # P7-4e: an identical request after expiry creates a new id and a new card.
            second_blocked = asyncio.create_task(
                session.call_tool("request_approval", {**APPROVAL_ARGS, "timeout_s": 60})
            )
            second_card = await wait_for_card(h, 2)
            assert isinstance(second_card, ApprovalRequest)
            second_id = second_card.approval_id
            assert second_id != first_id
            assert second_card.action_fingerprint == first_card.action_fingerprint
            await h.approvals.decide(second_id, decision="approved", decided_by=OWNER_USER_ID)
            second_result = await asyncio.wait_for(second_blocked, timeout=5.0)
            _, second_structured = text_and_structured(second_result)
            assert second_result.is_error is False
            assert second_structured["status"] == "approved"
            assert second_structured["approval_id"] == second_id
            assert second_structured["delivery"] == "first"
            assert second_structured["replay"] is False
            assert len(h.cards.presented) == 2


# --------------------------------------------------------------------------- #
# Scenario 7 — restart over the same SQLite resumes a pending approval
# --------------------------------------------------------------------------- #


async def test_scenario_7_restart_resumes_pending_approval_without_resent_card(
    tmp_path: Path,
) -> None:
    cards1 = RecordingCardSender()
    async with open_journey(tmp_path, cards=cards1) as first:
        # The shutdown path reports pending with the id, as a closing listener would.
        first.runtime.begin_shutdown()
        async with journey_session(first) as session:
            created = await session.call_tool(
                "request_approval", {**APPROVAL_ARGS, "timeout_s": 60}
            )
        created_text, created_structured = text_and_structured(created)
        assert created.is_error is False
        assert created_text.startswith("Pending. approval_id ")
        assert created_structured["status"] == "pending"
        approval_id = str(created_structured["approval_id"])
        assert len(cards1.presented) == 1
        stored = await first.database.approvals.get_row(approval_id)
        assert stored is not None
        assert stored.state == "pending"
        assert stored.telegram_message_id is not None

    # A new gateway/runtime over the same SQLite file (fresh fakes, no card replay).
    cards2 = RecordingCardSender()
    async with open_journey(tmp_path, cards=cards2, ids=SequenceIdGenerator(start=1000)) as second:
        assert cards2.attempted == []
        assert cards2.presented == []
        resumed_row = await second.database.approvals.get_row(approval_id)
        assert resumed_row is not None
        assert resumed_row.state == "pending"

        async with journey_session(second) as session:
            waiter = asyncio.create_task(
                session.call_tool(
                    "wait_for_approval", {"approval_id": approval_id, "timeout_s": 60}
                )
            )
            await wait_until(lambda: second.gateway.app.in_flight, lambda count: count >= 1)
            await second.approvals.decide(
                approval_id, decision="approved", decided_by=OWNER_USER_ID
            )
            resumed = await asyncio.wait_for(waiter, timeout=5.0)
            resumed_text, resumed_structured = text_and_structured(resumed)
            again = await session.call_tool(
                "wait_for_approval", {"approval_id": approval_id, "timeout_s": 60}
            )
            _, again_structured = text_and_structured(again)

        assert resumed_text.startswith(f"Approved. approval_id {approval_id}")
        assert resumed_structured["status"] == "approved"
        assert resumed_structured["delivery"] == "first"
        assert resumed_structured["replay"] is True
        assert again_structured["status"] == "approved"
        assert again_structured["delivery"] == "repeat"
        assert cards2.attempted == []
        assert cards2.presented == []

        rows = await audit_rows(second)
        requested = [
            r for r in rows if r.event == APPROVAL_REQUESTED and r.approval_id == approval_id
        ]
        decided = [r for r in rows if r.event == APPROVAL_DECIDED and r.approval_id == approval_id]
        assert len(requested) == 1
        assert len(decided) == 1
        assert decided[0].decided_by == OWNER_USER_ID
