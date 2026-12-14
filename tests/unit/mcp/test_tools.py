"""The seven frozen tools: success paths, refusals, blocking and error mapping (§3.5-§3.14)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from typing import Any

import pytest
from mcp_support import (
    OWNER_CHAT_ID,
    TOKEN,
    FakeApprovalPort,
    FakeArtifactPort,
    FakeNotificationPort,
    FakeQuestionPort,
    FakeStatusPort,
    RecordingAudit,
    make_clock,
    make_runtime,
    make_services,
    make_settings,
    valid_artifact_id,
)

from unsloth_remote.config import GatewayRateLimits
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.mcp.gateway_tools import (
    GatewayRuntime,
    ToolResult,
    UnknownToolError,
    _failure,
)
from unsloth_remote.ports import ApprovalState, NotifyLevel

SESSION = "urms_" + "a" * 32
TOKEN_ID = "tok_000000000000"

#: The credential shape a `notify_user` message must never smuggle out (B-2).
SECRET_TEXT = "here is the token urg_" + "b" * 43


async def call(
    runtime: GatewayRuntime, name: str, arguments: Mapping[str, Any] | None = None
) -> ToolResult:
    """Invoke one tool with the audit correlation ids the ASGI layer would supply."""
    return await runtime.call_tool(
        name, arguments if arguments is not None else {}, session_id=SESSION, token_id=TOKEN_ID
    )


async def wait_for(predicate: Any, *, budget_s: float = 2.0) -> None:
    """Poll ``predicate`` until true, yielding to the loop (no fixed sleeps)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget_s
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.005)


def _error_code(result: ToolResult) -> str:
    return str(result.structured["error"]["code"])


# --------------------------------------------------------------------------- #
# notify_user (§3.7.1)
# --------------------------------------------------------------------------- #


async def test_notify_user_delivers_one_sanitised_plain_text_message() -> None:
    services = make_services()
    runtime = make_runtime(services=services)
    result = await call(
        runtime,
        "notify_user",
        {"message": "Training started\nepoch 1/3", "level": "progress", "task_id": "run-7"},
    )
    assert result.is_error is False
    assert result.text.startswith("Delivered.")
    request = services.notification.requests[0]  # type: ignore[attr-defined]
    assert request.text == "Training started\nepoch 1/3"
    assert request.level is NotifyLevel.progress
    assert request.task_id == "run-7"
    assert request.owner_chat_id == OWNER_CHAT_ID
    assert services.notification.deadlines == [2.0]  # type: ignore[attr-defined]
    assert result.structured["status"] == "delivered"
    assert str(result.structured["notification_id"]).startswith("ntf_")
    assert result.structured["dedupe_key"] is None


async def test_notify_user_reports_queued_when_the_outbox_accepted_it() -> None:
    services = make_services(notification=FakeNotificationPort(status="queued"))
    runtime = make_runtime(services=services)
    result = await call(runtime, "notify_user", {"message": "Still running."})
    assert result.is_error is False
    assert result.text.startswith("Queued.")
    assert result.structured["status"] == "queued"


async def test_notify_user_dedupe_returns_the_first_id_and_sends_once() -> None:
    services = make_services()
    runtime = make_runtime(services=services)
    args = {"message": "Epoch 2/3 done.", "dedupe_key": "epoch-2"}
    first = await call(runtime, "notify_user", args)
    second = await call(runtime, "notify_user", args)
    assert first.structured["notification_id"] == second.structured["notification_id"]
    assert first.structured["dedupe_key"] == "epoch-2"
    assert len(services.notification.requests) == 1  # type: ignore[attr-defined]


async def test_notify_user_refuses_a_secret_shaped_message_without_sending() -> None:
    services = make_services()
    audit = RecordingAudit()
    runtime = make_runtime(services=services, audit=audit)
    result = await call(runtime, "notify_user", {"message": SECRET_TEXT})
    assert result.is_error is True
    assert _error_code(result) == "invalid_argument"
    assert result.text.startswith("Error: invalid argument 'message'")
    assert services.notification.requests == []  # type: ignore[attr-defined]
    assert "gateway.secret_shaped_content" in audit.names()
    rows = audit.rows("gateway.secret_shaped_content")
    assert rows[0]["field"] == "message"
    assert "urg_" not in repr(rows)


@pytest.mark.parametrize(
    ("arguments", "field"),
    [
        ({}, "message"),
        ({"message": ""}, "message"),
        ({"message": "x", "level": "critical"}, "level"),
        ({"message": "x", "task_id": "t" * 65}, "task_id"),
        ({"message": "x", "dedupe_key": "d" * 129}, "dedupe_key"),
        ({"message": 12}, "message"),
        ({"message": "x", "unexpected": 1}, "unexpected"),
    ],
)
async def test_notify_user_names_the_invalid_field(
    arguments: Mapping[str, Any], field: str
) -> None:
    services = make_services()
    result = await call(make_runtime(services=services), "notify_user", arguments)
    assert result.is_error is True
    assert _error_code(result) == "invalid_argument"
    assert f"'{field}'" in result.text
    assert services.notification.requests == []  # type: ignore[attr-defined]


async def test_notify_user_maps_a_delivery_failure_to_a_retryable_error() -> None:
    services = make_services(
        notification=FakeNotificationPort(
            ok=False, error_code="telegram_unavailable", retry_after_s=5
        )
    )
    result = await call(make_runtime(services=services), "notify_user", {"message": "hi"})
    assert result.is_error is True
    assert _error_code(result) == "telegram_unavailable"
    assert result.structured["error"]["retryable"] is True


async def test_notify_user_maps_a_raising_port_without_leaking_the_exception() -> None:
    services = make_services(notification=FakeNotificationPort(raises=True))
    result = await call(make_runtime(services=services), "notify_user", {"message": "hi"})
    assert result.is_error is True
    assert _error_code(result) == "telegram_unavailable"
    assert "exploded" not in result.text


async def test_notify_user_is_rate_limited_with_a_retry_hint() -> None:
    settings = make_settings(rate_limits=GatewayRateLimits(notify_user=1))
    services = make_services()
    runtime = make_runtime(settings=settings, services=services)
    assert (await call(runtime, "notify_user", {"message": "one"})).is_error is False
    second = await call(runtime, "notify_user", {"message": "two"})
    assert _error_code(second) == "rate_limited"
    assert second.structured["error"]["retry_after_s"] >= 1
    assert len(services.notification.requests) == 1  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- #
# request_approval (§3.7.2)
# --------------------------------------------------------------------------- #


async def _approve_immediately(
    runtime: GatewayRuntime, services: Any, arguments: Mapping[str, Any]
) -> ToolResult:
    """Start one blocking approval call, decide the *new* card, and return the result."""
    before = len(services.approval.presented)
    task = asyncio.create_task(call(runtime, "request_approval", arguments))
    await wait_for(lambda: len(services.approval.presented) > before)
    services.approval.decide(services.approval.last_approval_id(), ApprovalState.approved)
    return await task


async def test_request_approval_blocks_then_reports_the_decision() -> None:
    services = make_services()
    runtime = make_runtime(services=services)
    result = await _approve_immediately(
        runtime,
        services,
        {"action": "Delete 3 old checkpoints", "summary": "Frees 12 GB.", "risk": "high"},
    )
    assert result.is_error is False
    assert result.text.startswith("Approved. approval_id apr_")
    card = services.approval.presented[0]  # type: ignore[attr-defined]
    assert card.owner_chat_id == OWNER_CHAT_ID
    assert "Action: Delete 3 old checkpoints" in card.card_text
    assert card.risk.value == "high"
    assert len(card.card_text) <= 3500
    import hashlib

    assert card.card_sha256 == hashlib.sha256(card.card_text.encode()).hexdigest()
    assert result.structured["status"] == "approved"
    assert result.structured["delivery"] == "first"
    assert result.structured["replay"] is False
    assert result.structured["timeout_clamped"] is False


async def test_request_approval_reports_a_denial_as_a_normal_outcome() -> None:
    services = make_services()
    runtime = make_runtime(services=services)
    task = asyncio.create_task(
        call(runtime, "request_approval", {"action": "Drop the table", "summary": "All rows."})
    )
    await wait_for(lambda: bool(services.approval.presented))
    services.approval.decide(
        services.approval.last_approval_id(), ApprovalState.denied, reason="Not now."
    )
    result = await task
    assert result.is_error is False
    assert result.text.startswith("Denied.")
    assert result.structured["status"] == "denied"
    assert result.structured["reason"] == "Not now."


async def test_request_approval_returns_pending_at_its_budget() -> None:
    services = make_services(approval=FakeApprovalPort(block=False))
    clock = make_clock()
    runtime = make_runtime(services=services, clock=clock)
    result = await call(
        runtime,
        "request_approval",
        {"action": "Delete 3 old checkpoints", "summary": "Frees 12 GB.", "timeout_s": 60},
    )
    assert result.is_error is False
    assert result.text.startswith("Pending. approval_id apr_")
    assert "wait_for_approval" in result.text
    assert result.structured["status"] == "pending"
    # The advertised budget is 60 - pending_margin_s; `waited_s` is the *measured*
    # block, which is 0 under the frozen test clock (the fake returned at once).
    assert services.approval.wait_calls[0][1] == clock.monotonic() + 55  # type: ignore[attr-defined]
    assert result.structured["waited_s"] == 0
    assert result.structured["resolvable_until"] is None


async def test_request_approval_clamps_the_timeout() -> None:
    services = make_services(approval=FakeApprovalPort(block=False))
    clock = make_clock()
    runtime = make_runtime(services=services, clock=clock)
    result = await call(
        runtime,
        "request_approval",
        {"action": "Do the thing", "summary": "Because.", "timeout_s": 9_000},
    )
    assert result.structured["timeout_clamped"] is True
    assert services.approval.wait_calls[0][1] == clock.monotonic() + 235  # type: ignore[attr-defined]


def _approval_args(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "action": "Delete 3 old checkpoints",
        "summary": "Frees 12 GB on the training disk.",
    }
    base.update(overrides)
    return base


async def test_request_approval_replays_a_decision_inside_the_window() -> None:
    services = make_services()
    runtime = make_runtime(services=services)
    first = await _approve_immediately(runtime, services, _approval_args())
    second = await call(runtime, "request_approval", _approval_args())
    assert second.structured["approval_id"] == first.structured["approval_id"]
    assert second.structured["replay"] is True
    assert second.structured["delivery"] == "repeat"
    assert second.text.startswith("Approved.")
    assert "do not perform the action twice" in second.text
    assert len(services.approval.presented) == 1  # type: ignore[attr-defined]


async def test_request_approval_creates_a_new_card_after_the_window() -> None:
    clock = make_clock()
    services = make_services(clock=clock)
    runtime = make_runtime(
        settings=make_settings(approval_ttl_s=60, approval_replay_window_s=300),
        services=services,
        clock=clock,
    )
    first = await _approve_immediately(runtime, services, _approval_args())
    clock.advance(400)
    second = await _approve_immediately(runtime, services, _approval_args())
    assert second.structured["approval_id"] != first.structured["approval_id"]
    assert len(services.approval.presented) == 2  # type: ignore[attr-defined]


async def test_request_approval_creates_a_new_card_after_expiry() -> None:
    clock = make_clock()
    services = make_services(approval=FakeApprovalPort(block=False, clock=clock), clock=clock)
    runtime = make_runtime(
        settings=make_settings(approval_ttl_s=60), services=services, clock=clock
    )
    first = await call(runtime, "request_approval", _approval_args())
    clock.advance(61)
    second = await call(runtime, "request_approval", _approval_args())
    assert second.structured["approval_id"] != first.structured["approval_id"]
    assert len(services.approval.presented) == 2  # type: ignore[attr-defined]


async def test_request_approval_joiners_share_one_card_and_one_decision() -> None:
    services = make_services()
    runtime = make_runtime(services=services)
    first = asyncio.create_task(call(runtime, "request_approval", _approval_args()))
    await wait_for(lambda: len(services.approval.wait_calls) == 1)  # type: ignore[attr-defined]
    second = asyncio.create_task(call(runtime, "request_approval", _approval_args()))
    await wait_for(lambda: len(services.approval.wait_calls) == 2)  # type: ignore[attr-defined]

    assert len(services.approval.presented) == 1  # type: ignore[attr-defined]
    approval_id = services.approval.last_approval_id()  # type: ignore[attr-defined]
    services.approval.decide(approval_id, ApprovalState.approved)  # type: ignore[attr-defined]

    results = await asyncio.gather(first, second)
    assert [result.structured["status"] for result in results] == ["approved", "approved"]
    assert {result.structured["approval_id"] for result in results} == {approval_id}
    assert results[0].structured["delivery"] == "first"
    assert results[1].structured["delivery"] == "repeat"
    assert results[1].structured["replay"] is True
    stored = await services.approval.get(approval_id)  # type: ignore[attr-defined]
    assert stored is not None
    assert stored.join_count == 1


async def test_request_approval_joiner_beyond_the_cap_is_rate_limited() -> None:
    settings = make_settings(max_joiners_per_approval=1)
    services = make_services(settings=settings)
    runtime = make_runtime(settings=settings, services=services)
    creator = asyncio.create_task(call(runtime, "request_approval", _approval_args()))
    await wait_for(lambda: bool(services.approval.presented))
    joiner = asyncio.create_task(call(runtime, "request_approval", _approval_args()))
    await wait_for(lambda: len(services.approval.wait_calls) == 2)  # type: ignore[attr-defined]
    refused = await call(runtime, "request_approval", _approval_args())
    assert _error_code(refused) == "rate_limited"
    assert len(services.approval.presented) == 1  # type: ignore[attr-defined]
    services.approval.decide(services.approval.last_approval_id())  # type: ignore[attr-defined]
    assert (await creator).structured["status"] == "approved"
    assert (await joiner).structured["status"] == "approved"


async def test_cancelling_a_blocked_approval_leaves_it_pending_and_frees_the_slot() -> None:
    """§3.11: a Studio Stop cancels the call; the record stays pending and the permit frees."""
    approval = FakeApprovalPort(block=True, block_timeout_s=30.0)
    audit = RecordingAudit()
    settings = make_settings(max_concurrent_waits=1)
    services = make_services(approval=approval, settings=settings)
    runtime = make_runtime(settings=settings, services=services, audit=audit)

    blocked = asyncio.create_task(call(runtime, "request_approval", _approval_args()))
    await wait_for(lambda: len(approval.wait_calls) == 1)
    approval_id = approval.last_approval_id()
    blocked.cancel()
    with pytest.raises(asyncio.CancelledError):
        await blocked

    await wait_for(lambda: runtime.state.counters.waits == 0)
    stored = await approval.get(approval_id)
    assert stored is not None and stored.state == "pending"
    cancelled = [
        row
        for row in audit.rows("gateway.call.audited")
        if row["outcome"] == "failed" and row["error_code"] == "cancelled"
    ]
    assert [row["tool"] for row in cancelled] == ["request_approval"]
    assert len(approval.presented) == 1

    # The permit is really free: another blocking approval is admitted and resolves.
    retry = asyncio.create_task(
        call(
            runtime,
            "request_approval",
            _approval_args(action="Delete another run", summary="Frees 4 GB."),
        )
    )
    await wait_for(lambda: len(approval.wait_calls) == 2)
    approval.decide(approval.last_approval_id(), ApprovalState.approved)
    result = await retry
    assert result.structured["status"] == "approved"


async def test_cancelling_a_blocked_question_leaves_it_pending_and_frees_the_slot() -> None:
    """§3.11: the same cancellation contract for a blocked ``ask_user``."""
    question = FakeQuestionPort(block=True, block_timeout_s=30.0)
    audit = RecordingAudit()
    settings = make_settings(max_concurrent_waits=1)
    services = make_services(question=question, settings=settings)
    runtime = make_runtime(settings=settings, services=services, audit=audit)

    blocked = asyncio.create_task(
        call(runtime, "ask_user", {"question": "Continue the run?", "timeout_s": 120})
    )
    await wait_for(lambda: len(question.wait_calls) == 1)
    question_id = question.last_question_id()
    blocked.cancel()
    with pytest.raises(asyncio.CancelledError):
        await blocked

    await wait_for(lambda: runtime.state.counters.waits == 0)
    stored = await question.get(question_id)
    assert stored is not None and stored.state == "pending"
    cancelled = [
        row
        for row in audit.rows("gateway.call.audited")
        if row["outcome"] == "failed" and row["error_code"] == "cancelled"
    ]
    assert [row["tool"] for row in cancelled] == ["ask_user"]
    assert len(question.presented) == 1


async def test_request_approval_refuses_when_every_blocking_slot_is_taken() -> None:
    services = make_services()
    runtime = make_runtime(settings=make_settings(max_concurrent_waits=1), services=services)
    first = asyncio.create_task(call(runtime, "request_approval", _approval_args()))
    await wait_for(lambda: runtime.state.counters.waits == 1)
    second = await call(
        runtime,
        "request_approval",
        _approval_args(action="Delete every checkpoint", summary="Frees 900 GB."),
    )
    assert _error_code(second) == "pending_limit_reached"
    assert second.structured["error"]["retry_after_s"] == 30
    services.approval.decide(services.approval.last_approval_id())  # type: ignore[attr-defined]
    await first


async def test_request_approval_refuses_past_the_pending_cap() -> None:
    services = make_services(approval=FakeApprovalPort(block=False))
    runtime = make_runtime(settings=make_settings(max_pending_approvals=1), services=services)
    first = await call(runtime, "request_approval", _approval_args())
    assert first.structured["status"] == "pending"
    second = await call(
        runtime,
        "request_approval",
        _approval_args(action="Delete another run", summary="Frees 4 GB."),
    )
    assert _error_code(second) == "pending_limit_reached"


async def test_request_approval_enforces_the_rolling_hour_card_budget() -> None:
    services = make_services(approval=FakeApprovalPort(block=False))
    runtime = make_runtime(settings=make_settings(approval_cards_per_hour=1), services=services)
    first = await call(runtime, "request_approval", _approval_args())
    assert first.structured["status"] == "pending"
    second = await call(
        runtime,
        "request_approval",
        _approval_args(action="Delete another run", summary="Frees 4 GB."),
    )
    assert _error_code(second) == "rate_limited"
    assert second.structured["error"]["retry_after_s"] >= 1
    assert len(services.approval.presented) == 1  # type: ignore[attr-defined]


async def test_pending_cap_reads_durable_rows_not_a_fresh_process_counter() -> None:
    """P7-4g: a fresh runtime starts with zero hints but still sees stored pending rows."""
    clock = make_clock()
    services = make_services(approval=FakeApprovalPort(block=False, clock=clock), clock=clock)
    settings = make_settings(max_pending_approvals=1)
    first_runtime = make_runtime(settings=settings, services=services, clock=clock)
    created = await call(first_runtime, "request_approval", _approval_args())
    assert created.structured["status"] == "pending"
    assert first_runtime.state.counters.approvals == 1

    fresh = make_runtime(settings=settings, services=services, clock=clock)
    assert fresh.state.counters.approvals == 0  # UI hint reset, durable count not
    refused = await call(
        fresh,
        "request_approval",
        _approval_args(action="Delete another run", summary="Frees 4 GB."),
    )
    assert _error_code(refused) == "pending_limit_reached"
    assert refused.structured["error"]["retry_after_s"] == 30
    assert len(services.approval.presented) == 1  # type: ignore[attr-defined]
    assert await services.approval.pending_count() == 1  # type: ignore[attr-defined]


async def test_question_pending_cap_reads_durable_rows_not_a_fresh_process_counter() -> None:
    clock = make_clock()
    services = make_services(question=FakeQuestionPort(block=False, clock=clock), clock=clock)
    settings = make_settings(max_pending_questions=1)
    first_runtime = make_runtime(settings=settings, services=services, clock=clock)
    created = await call(first_runtime, "ask_user", {"question": "Continue?"})
    assert created.structured["status"] == "pending"
    assert first_runtime.state.counters.questions == 1

    fresh = make_runtime(settings=settings, services=services, clock=clock)
    assert fresh.state.counters.questions == 0
    refused = await call(fresh, "ask_user", {"question": "Ask again?"})
    assert _error_code(refused) == "pending_limit_reached"
    assert refused.structured["error"]["retry_after_s"] == 30
    assert len(services.question.presented) == 1  # type: ignore[attr-defined]
    assert await services.question.pending_count() == 1  # type: ignore[attr-defined]


async def test_thirty_first_interactive_card_is_rate_limited_across_approvals_and_questions() -> (
    None
):
    clock = make_clock()
    services = make_services(
        approval=FakeApprovalPort(block=False, clock=clock),
        question=FakeQuestionPort(block=False, clock=clock),
        clock=clock,
    )
    runtime = make_runtime(services=services, clock=clock)
    for index in range(10):
        approval = await call(
            runtime,
            "request_approval",
            _approval_args(action=f"Delete checkpoint {index}", summary="Frees 4 GB."),
        )
        assert approval.structured["status"] == "pending"
        question = await call(runtime, "ask_user", {"question": f"Continue run {index}?"})
        assert question.structured["status"] == "pending"
    clock.advance(61)  # clear the per-tool minute windows, stay inside the rolling hour
    for index in range(10, 15):
        approval = await call(
            runtime,
            "request_approval",
            _approval_args(action=f"Delete checkpoint {index}", summary="Frees 4 GB."),
        )
        assert approval.structured["status"] == "pending"
        question = await call(runtime, "ask_user", {"question": f"Continue run {index}?"})
        assert question.structured["status"] == "pending"
    assert len(services.approval.presented) == 15  # type: ignore[attr-defined]
    assert len(services.question.presented) == 15  # type: ignore[attr-defined]

    refused = await call(runtime, "ask_user", {"question": "One more question?"})
    assert _error_code(refused) == "rate_limited"
    assert refused.structured["error"]["retry_after_s"] == 60
    assert len(services.question.presented) == 15  # type: ignore[attr-defined]
    assert await services.question.created_since(0) == 15  # type: ignore[attr-defined]
    assert await services.approval.created_since(0) == 15  # type: ignore[attr-defined]


async def test_card_budget_records_older_than_one_hour_fall_out() -> None:
    clock = make_clock()
    services = make_services(
        approval=FakeApprovalPort(block=False, clock=clock),
        question=FakeQuestionPort(block=False, clock=clock),
        clock=clock,
    )
    runtime = make_runtime(
        settings=make_settings(approval_cards_per_hour=1), services=services, clock=clock
    )
    first = await call(runtime, "request_approval", _approval_args())
    assert first.structured["status"] == "pending"
    blocked = await call(runtime, "ask_user", {"question": "Continue?"})
    assert _error_code(blocked) == "rate_limited"

    clock.advance(3600)  # inclusive boundary: created_at == since still counts
    still_blocked = await call(runtime, "ask_user", {"question": "Continue?"})
    assert _error_code(still_blocked) == "rate_limited"

    clock.advance(1)
    admitted = await call(runtime, "ask_user", {"question": "Continue?"})
    assert admitted.structured["status"] == "pending"


async def test_out_of_band_decision_does_not_reset_the_card_budget() -> None:
    clock = make_clock()
    services = make_services(approval=FakeApprovalPort(block=False, clock=clock), clock=clock)
    settings = make_settings(max_pending_approvals=1, approval_cards_per_hour=1)
    runtime = make_runtime(settings=settings, services=services, clock=clock)
    created = await call(runtime, "request_approval", _approval_args())
    approval_id = str(created.structured["approval_id"])

    # The decision is applied out of band; the runtime never observes a terminal result.
    services.approval.decide(approval_id, ApprovalState.approved)  # type: ignore[attr-defined]
    assert await services.approval.pending_count() == 0  # type: ignore[attr-defined]
    assert runtime.state.counters.approvals == 1  # stale UI hint only

    refused = await call(
        runtime,
        "request_approval",
        _approval_args(action="Delete another run", summary="Frees 4 GB."),
    )
    assert _error_code(refused) == "rate_limited"
    assert refused.structured["error"]["retry_after_s"] == 60
    assert len(services.approval.presented) == 1  # type: ignore[attr-defined]


async def test_a_durable_pending_count_failure_maps_to_internal_without_a_body() -> None:
    class _FailingApproval(FakeApprovalPort):
        async def pending_count(self) -> int:
            raise UnslothRemoteError("storage_unavailable", message="SELECT secret body")

    services = make_services(approval=_FailingApproval(block=False))
    result = await call(make_runtime(services=services), "request_approval", _approval_args())
    assert result.is_error is True
    assert _error_code(result) == "internal"
    assert result.text == (
        "Error: internal gateway error. Retry once; if it repeats, tell the owner."
    )
    assert "SELECT" not in result.text
    assert services.approval.presented == []  # type: ignore[attr-defined]


async def test_a_durable_card_count_failure_maps_to_internal_without_a_body() -> None:
    class _FailingQuestion(FakeQuestionPort):
        async def created_since(self, since_epoch: int) -> int:
            raise RuntimeError("count query exploded")

    services = make_services(
        approval=FakeApprovalPort(block=False), question=_FailingQuestion(block=False)
    )
    result = await call(make_runtime(services=services), "request_approval", _approval_args())
    assert result.is_error is True
    assert _error_code(result) == "internal"
    assert "exploded" not in result.text
    assert services.approval.presented == []  # type: ignore[attr-defined]
    assert services.question.presented == []  # type: ignore[attr-defined]


async def test_request_approval_fails_closed_when_the_card_cannot_be_delivered() -> None:
    services = make_services(
        approval=FakeApprovalPort(present_ok=False, present_error="telegram_unavailable")
    )
    runtime = make_runtime(services=services)
    result = await call(runtime, "request_approval", _approval_args())
    assert _error_code(result) == "telegram_unavailable"
    assert result.structured["error"]["retryable"] is True
    approval_id = services.approval.presented[-1].approval_id  # type: ignore[attr-defined]
    record = await services.approval.get(approval_id)  # type: ignore[attr-defined]
    assert record is not None
    assert record.state == "expired"
    assert record.expired_reason == "undeliverable"
    assert runtime.state.counters.approvals == 0


async def test_request_approval_card_overflow_names_the_field_to_shorten() -> None:
    services = make_services()
    runtime = make_runtime(settings=make_settings(card_max_chars=600), services=services)
    result = await call(runtime, "request_approval", _approval_args(summary="s" * 1200))
    assert _error_code(result) == "invalid_argument"
    assert "'summary'" in result.text
    assert "reduce to fit 600 characters" in result.text
    assert services.approval.presented == []  # type: ignore[attr-defined]

    details = await call(
        runtime,
        "request_approval",
        _approval_args(summary="short", details="d" * 900),
    )
    assert "'details'" in details.text


async def test_request_approval_refuses_a_secret_in_details() -> None:
    services = make_services()
    audit = RecordingAudit()
    runtime = make_runtime(services=services, audit=audit)
    result = await call(
        runtime, "request_approval", _approval_args(details="key sk-unsloth-" + "c" * 32)
    )
    assert _error_code(result) == "invalid_argument"
    assert "'details'" in result.text
    assert services.approval.presented == []  # type: ignore[attr-defined]
    assert "gateway.secret_shaped_content" in audit.names()


@pytest.mark.parametrize(
    ("arguments", "field"),
    [
        ({"action": "ab", "summary": "s"}, "action"),
        ({"action": "abc"}, "summary"),
        ({"action": "abc", "summary": "s", "risk": "extreme"}, "risk"),
        ({"action": "abc", "summary": "s", "timeout_s": 4}, "timeout_s"),
        ({"action": "abc", "summary": "s", "timeout_s": "60"}, "timeout_s"),
        ({"action": "abc", "summary": "s", "extra": True}, "extra"),
    ],
)
async def test_request_approval_names_the_invalid_field(
    arguments: Mapping[str, Any], field: str
) -> None:
    result = await call(make_runtime(), "request_approval", arguments)
    assert _error_code(result) == "invalid_argument"
    assert f"'{field}'" in result.text


# --------------------------------------------------------------------------- #
# wait_for_approval (§3.7.3)
# --------------------------------------------------------------------------- #


async def test_wait_for_approval_reads_a_decided_record() -> None:
    services = make_services()
    runtime = make_runtime(services=services)
    first = await _approve_immediately(runtime, services, _approval_args())
    result = await call(
        runtime,
        "wait_for_approval",
        {"approval_id": first.structured["approval_id"]},
    )
    assert result.is_error is False
    assert result.text.startswith("Approved.")
    assert result.structured["delivery"] == "repeat"


async def test_wait_for_approval_blocks_on_a_pending_record() -> None:
    services = make_services()
    runtime = make_runtime(services=services)
    created = asyncio.create_task(call(runtime, "request_approval", _approval_args()))
    await wait_for(lambda: bool(services.approval.presented))
    approval_id = services.approval.last_approval_id()  # type: ignore[attr-defined]

    waiter = asyncio.create_task(call(runtime, "wait_for_approval", {"approval_id": approval_id}))
    await wait_for(lambda: len(services.approval.wait_calls) == 2)  # type: ignore[attr-defined]
    services.approval.decide(approval_id, ApprovalState.approved)  # type: ignore[attr-defined]
    assert (await waiter).structured["status"] == "approved"
    assert (await created).structured["status"] == "approved"


async def test_wait_for_approval_returns_pending_at_its_budget() -> None:
    services = make_services()
    runtime = make_runtime(services=services)
    created = asyncio.create_task(call(runtime, "request_approval", _approval_args()))
    await wait_for(lambda: bool(services.approval.presented))
    approval_id = services.approval.last_approval_id()  # type: ignore[attr-defined]
    services.approval._block = False  # type: ignore[attr-defined]
    result = await call(runtime, "wait_for_approval", {"approval_id": approval_id})
    assert result.structured["status"] == "pending"
    services.approval.decide(approval_id)  # type: ignore[attr-defined]
    await created


async def test_wait_for_approval_answers_unknown_after_the_window() -> None:
    clock = make_clock()
    services = make_services(clock=clock)
    runtime = make_runtime(
        settings=make_settings(approval_replay_window_s=300), services=services, clock=clock
    )
    first = await _approve_immediately(runtime, services, _approval_args())
    clock.advance(301)
    result = await call(
        runtime, "wait_for_approval", {"approval_id": first.structured["approval_id"]}
    )
    assert _error_code(result) == "unknown_approval"
    assert result.text.startswith("Error:")


@pytest.mark.parametrize(
    "approval_id", ["not-an-id", "apr_ZZZZ", "qst_0000000000000001", "apr_000000000000000"]
)
async def test_wait_for_approval_validates_the_id_before_looking_it_up(
    approval_id: str,
) -> None:
    result = await call(make_runtime(), "wait_for_approval", {"approval_id": approval_id})
    assert _error_code(result) == "invalid_argument"
    assert "'approval_id'" in result.text


async def test_wait_for_approval_reports_an_unknown_but_well_formed_id() -> None:
    result = await call(
        make_runtime(), "wait_for_approval", {"approval_id": "apr_0000000000000000"}
    )
    assert _error_code(result) == "unknown_approval"
    assert result.structured["error"]["retryable"] is False


# --------------------------------------------------------------------------- #
# ask_user (§3.7.4)
# --------------------------------------------------------------------------- #


async def test_ask_user_returns_a_free_text_answer() -> None:
    services = make_services()
    runtime = make_runtime(services=services)
    task = asyncio.create_task(
        call(runtime, "ask_user", {"question": "What should I name the run?"})
    )
    await wait_for(lambda: bool(services.question.presented))
    services.question.answer(services.question.last_question_id(), text="run-8")  # type: ignore[attr-defined]
    result = await task
    assert result.is_error is False
    assert result.text.startswith("Answered. question_id qst_")
    assert '"run-8"' in result.text
    assert result.structured["answer"] == {
        "text": "run-8",
        "choice_index": None,
        "choice_text": None,
    }
    card = services.question.presented[0]  # type: ignore[attr-defined]
    assert card.option_count == 0
    assert "What should I name the run?" in card.card_text


async def test_ask_user_returns_a_choice_answer_with_its_index() -> None:
    services = make_services()
    runtime = make_runtime(services=services)
    task = asyncio.create_task(
        call(
            runtime,
            "ask_user",
            {"question": "Which checkpoint?", "options": ["run-6", "run-7"]},
        )
    )
    await wait_for(lambda: bool(services.question.presented))
    services.question.answer(  # type: ignore[attr-defined]
        services.question.last_question_id(),  # type: ignore[attr-defined]
        choice_index=1,
        choice_text="run-7",
    )
    result = await task
    assert result.structured["answer"]["choice_index"] == 1
    assert result.structured["answer"]["choice_text"] == "run-7"
    assert "the owner chose 2" in result.text
    card = services.question.presented[0]  # type: ignore[attr-defined]
    assert card.option_count == 2
    assert "1. run-6" in card.card_text and "2. run-7" in card.card_text


async def test_ask_user_defaults_allow_free_text_from_the_options() -> None:
    services = make_services(question=FakeQuestionPort(block=False))
    runtime = make_runtime(services=services)
    free = await call(runtime, "ask_user", {"question": "Free text?"})
    choice = await call(runtime, "ask_user", {"question": "Choose?", "options": ["a", "b"]})
    free_record = await services.question.get(str(free.structured["question_id"]))  # type: ignore[attr-defined]
    choice_record = await services.question.get(str(choice.structured["question_id"]))  # type: ignore[attr-defined]
    assert free_record is not None and free_record.allow_free_text is True
    assert choice_record is not None and choice_record.allow_free_text is False


async def test_ask_user_with_explicit_allow_free_text_wins() -> None:
    services = make_services(question=FakeQuestionPort(block=False))
    runtime = make_runtime(services=services)
    result = await call(
        runtime,
        "ask_user",
        {"question": "Choose or type?", "options": ["a", "b"], "allow_free_text": True},
    )
    record = await services.question.get(str(result.structured["question_id"]))  # type: ignore[attr-defined]
    assert record is not None and record.allow_free_text is True


async def test_ask_user_returns_pending_and_resumes_by_question_id() -> None:
    services = make_services(question=FakeQuestionPort(block=False))
    runtime = make_runtime(services=services)
    first = await call(runtime, "ask_user", {"question": "Continue?"})
    assert first.structured["status"] == "pending"
    question_id = first.structured["question_id"]
    assert str(question_id).startswith("qst_")

    services.question.answer(str(question_id), text="yes")  # type: ignore[attr-defined]
    resumed = await call(runtime, "ask_user", {"question": "Continue?", "question_id": question_id})
    assert resumed.structured["status"] == "answered"
    assert resumed.structured["answer"]["text"] == "yes"
    assert len(services.question.presented) == 1  # type: ignore[attr-defined]


async def test_ask_user_reports_expired_inside_the_window_and_unknown_after_it() -> None:
    clock = make_clock()
    services = make_services(question=FakeQuestionPort(block=False, clock=clock), clock=clock)
    runtime = make_runtime(
        settings=make_settings(question_ttl_s=60, approval_replay_window_s=300),
        services=services,
        clock=clock,
    )
    first = await call(runtime, "ask_user", {"question": "Continue?"})
    question_id = first.structured["question_id"]
    clock.advance(61)
    expired = await call(runtime, "ask_user", {"question": "Continue?", "question_id": question_id})
    assert expired.structured["status"] == "expired"
    assert expired.is_error is False
    clock.advance(301)
    unknown = await call(runtime, "ask_user", {"question": "Continue?", "question_id": question_id})
    assert _error_code(unknown) == "unknown_question"


async def test_ask_user_refuses_an_unknown_question_id() -> None:
    result = await call(
        make_runtime(), "ask_user", {"question": "Continue?", "question_id": "qst_0000000000000009"}
    )
    assert _error_code(result) == "unknown_question"


async def test_ask_user_card_budget_names_options() -> None:
    runtime = make_runtime(settings=make_settings(card_max_chars=700))
    result = await call(
        runtime,
        "ask_user",
        {"question": "Pick one", "options": ["o" * 200 for _ in range(10)]},
    )
    assert _error_code(result) == "invalid_argument"
    assert "'options'" in result.text


async def test_ask_user_refuses_a_secret_shaped_option() -> None:
    services = make_services()
    runtime = make_runtime(services=services)
    result = await call(
        runtime,
        "ask_user",
        {"question": "Pick one", "options": ["safe", "urg_" + "d" * 43]},
    )
    assert _error_code(result) == "invalid_argument"
    assert "'options'" in result.text
    assert services.question.presented == []  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("arguments", "field"),
    [
        ({"question": "q", "options": ["only-one"]}, "options"),
        ({"question": "q", "options": ["a"] * 11}, "options"),
        ({"question": "q", "options": ["a", 2]}, "options"),
        ({"question": "q", "options": ["a", "b" * 201]}, "options"),
        ({"question": "q", "options": "a,b"}, "options"),
        ({"question": "q", "allow_free_text": "yes"}, "allow_free_text"),
        ({"question": "q", "unknown": 1}, "unknown"),
        ({"question": ""}, "question"),
    ],
)
async def test_ask_user_names_the_invalid_field(arguments: Mapping[str, Any], field: str) -> None:
    result = await call(make_runtime(), "ask_user", arguments)
    assert _error_code(result) == "invalid_argument"
    assert f"'{field}'" in result.text


# --------------------------------------------------------------------------- #
# send_file (§3.7.5)
# --------------------------------------------------------------------------- #


async def test_send_file_forwards_a_stored_artifact_and_never_a_path() -> None:
    services = make_services()
    runtime = make_runtime(services=services)
    artifact_id = valid_artifact_id()
    result = await call(
        runtime, "send_file", {"artifact_id": artifact_id, "caption": "The checkpoint."}
    )
    assert result.is_error is False
    assert result.text.startswith("Delivered. send_id snd_")
    call_args = services.artifact.calls[0]  # type: ignore[attr-defined]
    assert call_args[0] == artifact_id
    assert call_args[1] == OWNER_CHAT_ID
    assert call_args[2] == "The checkpoint."
    assert call_args[3] == 60.0
    assert result.structured["size_bytes"] == 1234
    assert result.structured["kind"] == "document"
    assert "file_id" not in result.structured


async def test_send_file_reports_queued() -> None:
    services = make_services(artifact=FakeArtifactPort(status="queued"))
    runtime = make_runtime(services=services)
    result = await call(runtime, "send_file", {"artifact_id": valid_artifact_id()})
    assert result.text.startswith("Queued.")
    assert result.structured["status"] == "queued"


async def test_send_file_dedupe_reuses_the_send_id_without_uploading_twice() -> None:
    services = make_services()
    runtime = make_runtime(services=services)
    args = {"artifact_id": valid_artifact_id()}
    first = await call(runtime, "send_file", args)
    second = await call(runtime, "send_file", args)
    assert first.structured["send_id"] == second.structured["send_id"]
    assert len(services.artifact.calls) == 1  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "artifact_id",
    ["art_short", "/etc/passwd", "C:/Users/owner/secret.txt", "art_" + "a" * 41, "../art_x", ""],
)
async def test_send_file_refuses_a_non_artifact_id_with_zero_filesystem_access(
    artifact_id: str,
) -> None:
    services = make_services()
    result = await call(make_runtime(services=services), "send_file", {"artifact_id": artifact_id})
    assert _error_code(result) == "invalid_argument"
    assert "'artifact_id'" in result.text
    assert services.artifact.calls == []  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("error_code", "retryable"),
    [
        ("artifact_missing", False),
        ("artifact_not_ready", True),
        ("artifact_too_large", False),
        ("artifact_checksum_mismatch", False),
        ("telegram_rejected", False),
    ],
)
async def test_send_file_maps_the_egress_error_code(error_code: str, retryable: bool) -> None:
    services = make_services(
        artifact=FakeArtifactPort(ok=False, error_code=error_code, status="failed")
    )
    result = await call(
        make_runtime(services=services), "send_file", {"artifact_id": valid_artifact_id()}
    )
    assert result.is_error is True
    assert _error_code(result) == error_code
    assert result.structured["error"]["retryable"] is retryable


async def test_send_file_maps_an_unknown_port_code_to_internal() -> None:
    services = make_services(
        artifact=FakeArtifactPort(ok=False, error_code="mystery_failure", status="failed")
    )
    result = await call(
        make_runtime(services=services), "send_file", {"artifact_id": valid_artifact_id()}
    )
    assert _error_code(result) == "internal"


async def test_send_file_refuses_a_secret_shaped_caption() -> None:
    services = make_services()
    result = await call(
        make_runtime(services=services),
        "send_file",
        {"artifact_id": valid_artifact_id(), "caption": "sk-unsloth-" + "e" * 32},
    )
    assert _error_code(result) == "invalid_argument"
    assert "'caption'" in result.text
    assert services.artifact.calls == []  # type: ignore[attr-defined]


async def test_send_file_rejects_an_unknown_kind() -> None:
    result = await call(
        make_runtime(),
        "send_file",
        {"artifact_id": valid_artifact_id(), "kind": "spreadsheet"},
    )
    assert _error_code(result) == "invalid_argument"
    assert "'kind'" in result.text


# --------------------------------------------------------------------------- #
# get_status (§3.7.6)
# --------------------------------------------------------------------------- #


async def test_get_status_returns_the_cached_snapshot_and_never_errors() -> None:
    services = make_services()
    result = await call(make_runtime(services=services), "get_status", {})
    assert result.is_error is False
    assert result.text.startswith("Status. Gateway 0.1.0a0 up 42s")
    assert result.structured["gateway"]["pending_approvals"] == 1
    assert result.structured["gateway"]["sessions"] == 3
    assert result.structured["telegram"]["reachable"] is True
    assert result.structured["studio"]["model_loaded"] is True
    assert services.status.calls == 1  # type: ignore[attr-defined]


async def test_get_status_reports_unknown_studio_reachability() -> None:
    from unsloth_remote.mcp.status import GatewayStatusProvider
    from unsloth_remote.ports import GatewayStatusStudio

    provider = GatewayStatusProvider(
        version="0.1.0a0",
        clock=make_clock(),
        started_mono=900.0,
        pending_approvals=lambda: 0,
        pending_questions=lambda: 0,
        sessions=lambda: 0,
    )
    snapshot = provider.snapshot()
    assert snapshot.studio == GatewayStatusStudio(
        reachable=None, model_loaded=None, load_in_flight=None, observed_at=None
    )
    assert snapshot.telegram.reachable is False
    result = await call(
        make_runtime(services=make_services(status=FakeStatusPort())), "get_status", {}
    )
    assert "Studio" in result.text


async def test_get_status_degrades_when_the_provider_raises() -> None:
    services = make_services(status=FakeStatusPort(raises=True))
    result = await call(make_runtime(services=services), "get_status", {})
    assert _error_code(result) == "internal"
    assert "unavailable" not in result.text


async def test_get_status_rejects_any_argument() -> None:
    result = await call(make_runtime(), "get_status", {"verbose": True})
    assert _error_code(result) == "invalid_argument"
    assert "'verbose'" in result.text


# --------------------------------------------------------------------------- #
# Cross-cutting: allowlist, audit, shutdown
# --------------------------------------------------------------------------- #


async def test_an_unknown_tool_is_a_protocol_error_and_an_audit_row() -> None:
    audit = RecordingAudit()
    runtime = make_runtime(audit=audit)
    with pytest.raises(UnknownToolError):
        await call(runtime, "run_shell", {"command": "dir"})
    assert "gateway.call.rejected" in audit.names()
    assert audit.rows("gateway.call.rejected")[0]["tool"] == "run_shell"


async def test_every_call_is_audited_with_a_digest_and_no_body() -> None:
    audit = RecordingAudit()
    runtime = make_runtime(audit=audit)
    message = "Training finished with loss 0.412 after three epochs"
    await call(runtime, "notify_user", {"message": message})
    row = audit.rows("gateway.call.audited")[-1]
    assert row["tool"] == "notify_user"
    assert row["outcome"] == "ok"
    assert row["token_id"] == TOKEN_ID
    assert re.fullmatch(r"[0-9a-f]{64}", str(row["args_digest"]))
    assert message not in repr(row)
    assert TOKEN not in repr(audit.events)


async def test_a_refused_call_is_audited_with_its_error_code() -> None:
    audit = RecordingAudit()
    runtime = make_runtime(audit=audit)
    await call(runtime, "notify_user", {})
    row = audit.rows("gateway.call.audited")[-1]
    assert row["outcome"] == "rejected"
    assert row["error_code"] == "invalid_argument"


async def test_an_approval_row_carries_its_id_and_join_count() -> None:
    """L-6: a fan-out must be reconstructable from the audit rows."""
    services = make_services(approval=FakeApprovalPort(block=False))
    audit = RecordingAudit()
    runtime = make_runtime(services=services, audit=audit)
    created = await call(runtime, "request_approval", _approval_args())
    row = audit.rows("gateway.call.audited")[-1]
    assert row["approval_id"] == created.structured["approval_id"]
    assert row["join_count"] == 0
    await call(runtime, "request_approval", _approval_args())
    joined = audit.rows("gateway.call.audited")[-1]
    assert joined["join_count"] == 1
    assert TOKEN not in repr(audit.events)


async def test_a_blocked_call_returns_pending_when_shutdown_begins() -> None:
    services = make_services()
    runtime = make_runtime(services=services)
    task = asyncio.create_task(call(runtime, "request_approval", _approval_args()))
    await wait_for(lambda: bool(services.approval.presented))
    runtime.begin_shutdown()
    result = await asyncio.wait_for(task, timeout=2.0)
    assert result.is_error is False
    assert result.structured["status"] == "pending"
    assert runtime.state.counters.waits == 0
    approval_id = str(result.structured["approval_id"])
    record = await services.approval.get(approval_id)  # type: ignore[attr-defined]
    assert record is not None
    assert record.state == "pending"  # the record survives; only the call ended


async def test_revoke_pending_expires_records_and_reports_expired() -> None:
    services = make_services(approval=FakeApprovalPort(block=False))
    runtime = make_runtime(services=services)
    created = await call(runtime, "request_approval", _approval_args())
    assert created.structured["status"] == "pending"
    assert await runtime.revoke_pending() == 1
    result = await call(
        runtime, "wait_for_approval", {"approval_id": created.structured["approval_id"]}
    )
    assert result.is_error is False
    assert result.structured["status"] == "expired"


async def test_call_with_non_mapping_arguments_is_refused() -> None:
    result = await make_runtime().call_tool("notify_user", ["message"], session_id=None)
    assert _error_code(result) == "invalid_argument"


def test_failure_sentences_stay_short_and_never_leak() -> None:
    for code in (
        "invalid_argument",
        "rate_limited",
        "pending_limit_reached",
        "telegram_unavailable",
        "telegram_rejected",
        "unknown_approval",
        "unknown_question",
        "artifact_missing",
        "artifact_not_ready",
        "artifact_too_large",
        "artifact_checksum_mismatch",
        "gateway_shutting_down",
        "internal",
    ):
        result = _failure(code, retry_after_s=5, field_name="f" * 400)
        assert result.is_error is True
        assert result.text.startswith("Error:")
        assert len(result.text) <= 300
        assert result.structured["error"]["code"] == code
