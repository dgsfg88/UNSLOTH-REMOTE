"""``/approve <id>`` and ``/reject <id>`` fallback commands (P7-3)."""

from __future__ import annotations

import pytest
from card_support import (
    APPROVAL_ID,
    OTHER_ID,
    OWNER_ID,
    FakeApprovalService,
    FakeBot,
    FakeContext,
    FakeMessageUpdate,
    RecordingLogger,
    make_decision,
)

from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.telegram.commands import (
    APPROVAL_ALREADY_APPROVED_TEXT,
    APPROVAL_ALREADY_DENIED_TEXT,
    APPROVAL_ALREADY_EXPIRED_TEXT,
    APPROVAL_APPROVED_TEXT,
    APPROVAL_DENIED_TEXT,
    APPROVAL_ERROR_TEXT,
    APPROVAL_EXPIRED_TEXT,
    APPROVAL_UNKNOWN_TEXT,
    APPROVE_USAGE_TEXT,
    REFUSAL_TEXT,
    REJECT_USAGE_TEXT,
    make_approval_command_handler,
)

pytestmark = pytest.mark.unit


async def _run_command(
    text: str | None,
    *,
    decision: str = "approved",
    service: FakeApprovalService | None = None,
    owner_user_id: int | None = OWNER_ID,
    user_id: int = OWNER_ID,
    args: list[str] | None = None,
    log: RecordingLogger | None = None,
) -> tuple[FakeBot, FakeApprovalService, RecordingLogger]:
    svc = service if service is not None else FakeApprovalService()
    logger = log if log is not None else RecordingLogger()
    handler = make_approval_command_handler(
        svc,
        decision=decision,
        owner_user_id=owner_user_id,
        logger=logger,
    )
    bot = FakeBot()
    update = FakeMessageUpdate(text=text, user_id=user_id)
    context = FakeContext(bot, args=args)
    await handler(update, context)  # type: ignore[arg-type]
    return bot, svc, logger


async def test_approve_command_calls_the_same_decide_with_the_owner() -> None:
    service = FakeApprovalService(result=make_decision("approved"))
    bot, svc, log = await _run_command(
        f"/approve {APPROVAL_ID}", decision="approved", service=service
    )

    assert svc.calls == [
        {
            "approval_id": APPROVAL_ID,
            "decision": "approved",
            "decided_by": OWNER_ID,
            "reason": None,
        }
    ]
    assert bot.texts == [APPROVAL_APPROVED_TEXT]
    fields = log.fields_for("telegram.approval_command_decided")
    assert fields["decision"] == "approved"
    assert fields["delivery"] == "first"


async def test_reject_command_calls_decide_denied() -> None:
    service = FakeApprovalService(result=make_decision("denied"))
    bot, svc, _log = await _run_command(
        f"/reject {APPROVAL_ID}", decision="denied", service=service
    )

    assert svc.calls[0]["decision"] == "denied"
    assert bot.texts == [APPROVAL_DENIED_TEXT]


async def test_the_argument_may_come_from_context_args() -> None:
    bot, svc, _log = await _run_command("/approve", args=[APPROVAL_ID])
    assert svc.calls[0]["approval_id"] == APPROVAL_ID
    assert bot.texts == [APPROVAL_APPROVED_TEXT]


async def test_a_non_owner_command_is_refused_before_the_service() -> None:
    bot, svc, log = await _run_command(f"/approve {APPROVAL_ID}", user_id=OTHER_ID)
    assert svc.calls == []
    assert bot.texts == [REFUSAL_TEXT]
    assert log.fields_for("telegram.approval_command_rejected")["reason_code"] == "forbidden_actor"


async def test_a_missing_argument_replies_with_usage() -> None:
    bot, svc, _log = await _run_command("/approve")
    assert svc.calls == []
    assert bot.texts == [APPROVE_USAGE_TEXT]

    bot, svc, _log = await _run_command(None, decision="denied")
    assert svc.calls == []
    assert bot.texts == [REJECT_USAGE_TEXT]


async def test_a_malformed_id_is_rejected_before_the_service() -> None:
    bot, svc, _log = await _run_command("/approve not-an-id")
    assert svc.calls == []
    assert bot.texts == [APPROVAL_UNKNOWN_TEXT]


async def test_a_repeat_decision_reports_that_nothing_changed() -> None:
    service = FakeApprovalService(result=make_decision("approved", delivery="repeat"))
    bot, _svc, _log = await _run_command(f"/approve {APPROVAL_ID}", service=service)
    assert bot.texts == [APPROVAL_ALREADY_APPROVED_TEXT]

    service = FakeApprovalService(result=make_decision("denied", delivery="repeat"))
    bot, _svc, _log = await _run_command(
        f"/reject {APPROVAL_ID}", decision="denied", service=service
    )
    assert bot.texts == [APPROVAL_ALREADY_DENIED_TEXT]

    service = FakeApprovalService(result=make_decision("expired", delivery="repeat"))
    bot, _svc, _log = await _run_command(f"/approve {APPROVAL_ID}", service=service)
    assert bot.texts == [APPROVAL_ALREADY_EXPIRED_TEXT]


async def test_an_expired_decision_reports_that_nothing_was_approved() -> None:
    service = FakeApprovalService(result=make_decision("expired"))
    bot, _svc, _log = await _run_command(f"/approve {APPROVAL_ID}", service=service)
    assert bot.texts == [APPROVAL_EXPIRED_TEXT]


async def test_unknown_id_and_forbidden_actor_map_to_fixed_replies() -> None:
    raw = "RAW-APPROVAL-SECRET"
    service = FakeApprovalService(error=UnslothRemoteError("unknown_approval", message=raw))
    bot, _svc, _log = await _run_command(f"/approve {APPROVAL_ID}", service=service)
    assert bot.texts == [APPROVAL_UNKNOWN_TEXT]
    assert raw not in str(bot.texts)

    service = FakeApprovalService(error=UnslothRemoteError("forbidden_actor", message=raw))
    bot, _svc, _log = await _run_command(f"/approve {APPROVAL_ID}", service=service)
    assert bot.texts == [REFUSAL_TEXT]


async def test_service_failures_never_leak_exception_text_to_user_or_log() -> None:
    raw = "RAW-COMMAND-SECRET-detail"
    service = FakeApprovalService(error=UnslothRemoteError("storage_unavailable", message=raw))
    log = RecordingLogger()
    bot, _svc, _log = await _run_command(f"/approve {APPROVAL_ID}", service=service, log=log)
    assert bot.texts == [APPROVAL_ERROR_TEXT]
    assert raw not in str(bot.texts)
    assert raw not in log.rendered()
    assert log.fields_for("telegram.approval_command_failed")["error_code"] == "storage_unavailable"


async def test_an_unexpected_exception_becomes_a_fixed_reply() -> None:
    raw = "RAW-UNEXPECTED-SECRET"
    service = FakeApprovalService(error=RuntimeError(raw))
    log = RecordingLogger()
    bot, _svc, _log = await _run_command(f"/approve {APPROVAL_ID}", service=service, log=log)
    assert bot.texts == [APPROVAL_ERROR_TEXT]
    assert raw not in str(bot.texts)
    assert raw not in log.rendered()


def test_the_factory_refuses_an_unknown_decision() -> None:
    with pytest.raises(ValueError):
        make_approval_command_handler(
            FakeApprovalService(), decision="maybe", owner_user_id=OWNER_ID
        )
