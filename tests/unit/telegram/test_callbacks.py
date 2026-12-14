"""Callback parsing, inline decisions/answers and free-text replies (P7-3)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from card_support import (
    APPROVAL_ID,
    BODY_MARKER,
    OTHER_ID,
    OWNER_CHAT_ID,
    OWNER_ID,
    QUESTION_ID,
    FakeApprovalService,
    FakeCallbackQuery,
    FakeCallbackUpdate,
    FakeCardLookup,
    FakeContext,
    FakeMessageUpdate,
    FakeQuestionRecord,
    FakeQuestionService,
    RecordingCardBot,
    RecordingLogger,
    approval_data,
    make_answer,
    make_decision,
)

from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.telegram.callbacks import (
    ANSWER_RECORDED_TEXT,
    ANSWER_TOO_LONG_TEXT,
    APPROVAL_ALREADY_APPROVED_TOAST,
    APPROVAL_APPROVED_TOAST,
    APPROVAL_CLOSED_TOAST,
    APPROVAL_DENIED_TOAST,
    APPROVAL_EXPIRED_TOAST,
    CALLBACK_INVALID_TEXT,
    GENERIC_ERROR_TEXT,
    OPTION_UNAVAILABLE_TOAST,
    QUESTION_ALREADY_ANSWERED_TEXT,
    QUESTION_ALREADY_ANSWERED_TOAST,
    QUESTION_ANSWERED_TOAST,
    QUESTION_CLOSED_REPLY_TEXT,
    QUESTION_CLOSED_TOAST,
    QUESTION_ERROR_TEXT,
    QUESTION_OPTIONS_ONLY_TEXT,
    ParsedCallback,
    approval_callback_data,
    make_callback_handler,
    make_question_reply_handler,
    parse_callback_data,
    question_callback_data,
    sanitize_answer_text,
)
from unsloth_remote.telegram.commands import REFUSAL_TEXT

pytestmark = pytest.mark.unit


def _options(*labels: str) -> str:
    return json.dumps(list(labels))


async def _run_callback(
    query: FakeCallbackQuery,
    *,
    approvals: FakeApprovalService | None = None,
    questions: FakeQuestionService | None = None,
    owner_user_id: int | None = OWNER_ID,
    log: RecordingLogger | None = None,
) -> tuple[RecordingCardBot, RecordingLogger]:
    bot = RecordingCardBot()
    logger = log if log is not None else RecordingLogger()
    handler = make_callback_handler(
        approvals=approvals,
        questions=questions,
        owner_user_id=owner_user_id,
        logger=logger,
    )
    context = FakeContext(bot)
    await handler(FakeCallbackUpdate(query), context)  # type: ignore[arg-type]
    return bot, logger


# --------------------------------------------------------------------------- #
# Callback data
# --------------------------------------------------------------------------- #


def test_callback_data_builders_and_parser_accept_only_the_frozen_shapes() -> None:
    approve = approval_callback_data(APPROVAL_ID, "approve")
    deny = approval_callback_data(APPROVAL_ID, "deny")
    assert approve == f"apr:{APPROVAL_ID}:approve"
    assert deny == f"apr:{APPROVAL_ID}:deny"
    assert parse_callback_data(approve) == ParsedCallback(
        kind="approval", record_id=APPROVAL_ID, decision="approved"
    )
    assert parse_callback_data(deny) == ParsedCallback(
        kind="approval", record_id=APPROVAL_ID, decision="denied"
    )
    option = question_callback_data(QUESTION_ID, 9)
    assert option == f"qst:{QUESTION_ID}:9"
    assert parse_callback_data(option) == ParsedCallback(
        kind="question", record_id=QUESTION_ID, choice_index=9
    )


@pytest.mark.parametrize(
    "data",
    [
        None,
        123,
        "",
        "apr",
        f"apr:{APPROVAL_ID}:maybe",
        "apr:apr_XYZ:approve",
        f"apr:{APPROVAL_ID.upper()}:approve",
        f"qst:{QUESTION_ID}:10",
        f"qst:{QUESTION_ID}:-1",
        f"qst:{QUESTION_ID}",
        f"qst:apr_{'0' * 16}:0",
        "x" * 65,
    ],
)
def test_malformed_callback_data_is_rejected(data: Any) -> None:
    assert parse_callback_data(data) is None


def test_callback_data_builders_refuse_bad_ids() -> None:
    with pytest.raises(ValueError):
        approval_callback_data("apr_short", "approve")
    with pytest.raises(ValueError):
        approval_callback_data(APPROVAL_ID, "yes")
    with pytest.raises(ValueError):
        question_callback_data("qst_short", 0)
    with pytest.raises(ValueError):
        question_callback_data(QUESTION_ID, 10)
    with pytest.raises(ValueError):
        question_callback_data(QUESTION_ID, True)


# --------------------------------------------------------------------------- #
# Approval callbacks
# --------------------------------------------------------------------------- #


async def test_approve_callback_decides_answers_and_edits_the_card() -> None:
    service = FakeApprovalService(result=make_decision("approved"))
    query = FakeCallbackQuery(data=approval_data("approve"), message_text="Original card")
    bot, log = await _run_callback(query, approvals=service)

    assert service.calls == [
        {
            "approval_id": APPROVAL_ID,
            "decision": "approved",
            "decided_by": OWNER_ID,
            "reason": None,
        }
    ]
    assert bot.answers == [{"callback_query_id": "cb_1", "text": APPROVAL_APPROVED_TOAST}]
    [edit] = bot.edits
    assert edit["chat_id"] == OWNER_CHAT_ID
    assert edit["message_id"] == 7001
    assert edit["text"].startswith("Original card\n\nOutcome: Approved at 2026-12-12T12:00:00Z.")
    assert edit["parse_mode"] is None
    assert edit["reply_markup"] is None
    fields = log.fields_for("telegram.callback_decided")
    assert fields["approval_id"] == APPROVAL_ID
    assert fields["decision"] == "approved"
    assert fields["delivery"] == "first"
    assert fields["decided_by"] == OWNER_ID


async def test_deny_callback_decides_denied() -> None:
    service = FakeApprovalService(result=make_decision("denied"))
    query = FakeCallbackQuery(data=approval_data("deny"))

    bot, _log = await _run_callback(query, approvals=service)

    assert service.calls[0]["decision"] == "denied"
    assert bot.answers[0]["text"] == APPROVAL_DENIED_TOAST
    assert "Rejected at 2026-12-12T12:00:00Z." in bot.edits[0]["text"]


async def test_double_click_is_acknowledged_and_does_not_duplicate_or_change() -> None:
    service = FakeApprovalService(result=make_decision("approved", delivery="repeat"))
    query = FakeCallbackQuery(
        data=approval_data("approve"),
        message_text=("Original card\n\nOutcome: Approved at 2026-12-12T12:00:00Z."),
    )

    bot, _log = await _run_callback(query, approvals=service)

    assert service.calls[0]["decision"] == "approved"
    assert bot.answers[0]["text"] == APPROVAL_ALREADY_APPROVED_TOAST
    text = bot.edits[0]["text"]
    assert text.count("Outcome:") == 1
    assert text == "Original card\n\nOutcome: Approved at 2026-12-12T12:00:00Z."


async def test_an_expired_approval_card_is_shown_as_expired() -> None:
    service = FakeApprovalService(result=make_decision("expired"))
    query = FakeCallbackQuery(data=approval_data("approve"))

    bot, _log = await _run_callback(query, approvals=service)

    assert bot.answers[0]["text"] == APPROVAL_EXPIRED_TOAST
    assert "nothing was approved" in bot.edits[0]["text"]


async def test_a_non_owner_callback_is_refused_without_calling_the_service() -> None:
    service = FakeApprovalService()
    query = FakeCallbackQuery(data=approval_data("approve"), user_id=OTHER_ID)

    bot, log = await _run_callback(query, approvals=service)

    assert service.calls == []
    assert bot.answers == [{"callback_query_id": "cb_1", "text": REFUSAL_TEXT}]
    assert bot.edits == []
    assert log.fields_for("telegram.callback_rejected")["reason_code"] == "forbidden_actor"


async def test_unknown_approval_id_is_rejected_without_leaking_the_exception() -> None:
    raw = "RAW-EXCEPTION-SECRET-detail"
    service = FakeApprovalService(error=UnslothRemoteError("unknown_approval", message=raw))
    query = FakeCallbackQuery(data=approval_data("approve"))

    bot, log = await _run_callback(query, approvals=service)

    assert bot.answers[0]["text"] == APPROVAL_CLOSED_TOAST
    assert bot.edits[0]["text"].endswith("This request is no longer available.")
    assert raw not in str(bot.answers)
    assert raw not in str(bot.edits)
    assert raw not in log.rendered()
    assert log.fields_for("telegram.callback_failed")["error_code"] == "unknown_approval"


async def test_a_service_failure_gets_a_fixed_toast_and_no_exception_text() -> None:
    raw = "RAW-STORAGE-SECRET-detail"
    service = FakeApprovalService(error=UnslothRemoteError("storage_unavailable", message=raw))
    query = FakeCallbackQuery(data=approval_data("approve"))

    bot, log = await _run_callback(query, approvals=service)

    assert bot.answers[0]["text"] == GENERIC_ERROR_TEXT
    assert raw not in str(bot.answers)
    assert raw not in log.rendered()
    fields = log.fields_for("telegram.callback_failed")
    assert fields["error_code"] == "storage_unavailable"
    assert fields["outcome"] == "failed"


async def test_malformed_callback_data_is_rejected_before_any_service_call() -> None:
    service = FakeApprovalService()
    query = FakeCallbackQuery(data="apr:not-an-id:approve")

    bot, log = await _run_callback(query, approvals=service)

    assert service.calls == []
    assert bot.answers == [{"callback_query_id": "cb_1", "text": CALLBACK_INVALID_TEXT}]
    assert log.fields_for("telegram.callback_rejected")["reason_code"] == "invalid_callback"


async def test_callback_answer_failure_does_not_undo_the_decision() -> None:
    service = FakeApprovalService(result=make_decision("approved"))
    bot = RecordingCardBot(fail_answer=RuntimeError("answer failed"))
    handler = make_callback_handler(
        approvals=service, owner_user_id=OWNER_ID, logger=RecordingLogger()
    )
    await handler(
        FakeCallbackUpdate(FakeCallbackQuery(data=approval_data("approve"))),  # type: ignore[arg-type]
        FakeContext(bot),
    )
    assert len(service.calls) == 1
    assert len(bot.edits) == 1


# --------------------------------------------------------------------------- #
# Question option callbacks
# --------------------------------------------------------------------------- #


async def test_option_callback_answers_with_the_text_the_owner_tapped() -> None:
    service = FakeQuestionService(
        record=FakeQuestionRecord(options_json=_options("train-a", "train-b")),
        answer_result=make_answer(choice_index=1, choice_text="train-b"),
    )
    query = FakeCallbackQuery(data=f"qst:{QUESTION_ID}:1", message_text="Which dataset?")

    bot, log = await _run_callback(query, questions=service)

    assert service.get_calls == [QUESTION_ID]
    assert service.answer_calls == [
        {
            "question_id": QUESTION_ID,
            "text": None,
            "choice_index": 1,
            "choice_text": "train-b",
            "decided_by": OWNER_ID,
        }
    ]
    assert bot.answers == [{"callback_query_id": "cb_1", "text": QUESTION_ANSWERED_TOAST}]
    assert "Answer recorded: train-b at 2026-12-12T12:00:00Z." in bot.edits[0]["text"]
    assert bot.edits[0]["reply_markup"] is None
    fields = log.fields_for("telegram.callback_answered")
    assert fields["choice_index"] == 1
    assert fields["delivery"] == "first"


async def test_a_second_option_tap_is_acknowledged_as_already_answered() -> None:
    service = FakeQuestionService(
        record=FakeQuestionRecord(options_json=_options("train-a", "train-b")),
        answer_result=make_answer(choice_index=0, choice_text="train-a", delivery="repeat"),
    )
    query = FakeCallbackQuery(data=f"qst:{QUESTION_ID}:1")

    bot, _log = await _run_callback(query, questions=service)

    assert bot.answers[0]["text"] == QUESTION_ALREADY_ANSWERED_TOAST
    # The card shows the stored answer (first answer wins), not the stale tap.
    assert "Answer recorded: train-a" in bot.edits[0]["text"]


async def test_an_out_of_range_option_is_rejected_without_calling_answer() -> None:
    service = FakeQuestionService(
        record=FakeQuestionRecord(options_json=_options("train-a", "train-b"))
    )
    query = FakeCallbackQuery(data=f"qst:{QUESTION_ID}:2")

    bot, _log = await _run_callback(query, questions=service)

    assert service.answer_calls == []
    assert bot.answers[0]["text"] == OPTION_UNAVAILABLE_TOAST
    assert bot.edits == []


async def test_an_unknown_question_callback_is_closed_and_not_answered() -> None:
    service = FakeQuestionService(record=None)
    query = FakeCallbackQuery(data=f"qst:{QUESTION_ID}:0")

    bot, log = await _run_callback(query, questions=service)

    assert service.answer_calls == []
    assert bot.answers[0]["text"] == QUESTION_CLOSED_TOAST
    assert bot.edits[0]["text"].endswith("This request is no longer available.")
    assert log.fields_for("telegram.callback_rejected")["reason_code"] == "unknown_question"


async def test_an_expired_question_records_no_answer_and_is_acknowledged() -> None:
    service = FakeQuestionService(
        record=FakeQuestionRecord(options_json=_options("train-a", "train-b")),
        answer_none=True,
    )
    query = FakeCallbackQuery(data=f"qst:{QUESTION_ID}:0")

    bot, _log = await _run_callback(query, questions=service)

    assert service.answer_calls[0]["choice_index"] == 0
    assert bot.answers[0]["text"] == QUESTION_CLOSED_TOAST
    assert "no answer was recorded" in bot.edits[0]["text"]


async def test_question_service_errors_become_fixed_toasts() -> None:
    raw = "RAW-QUESTION-SECRET"
    service = FakeQuestionService(
        record=FakeQuestionRecord(options_json=_options("train-a", "train-b")),
        answer_error=UnslothRemoteError("unknown_question", message=raw),
    )
    query = FakeCallbackQuery(data=f"qst:{QUESTION_ID}:0")

    bot, log = await _run_callback(query, questions=service)

    assert bot.answers[0]["text"] == QUESTION_CLOSED_TOAST
    assert raw not in str(bot.answers) + str(bot.edits) + log.rendered()


# --------------------------------------------------------------------------- #
# Free-text replies
# --------------------------------------------------------------------------- #


async def _run_reply(
    update: FakeMessageUpdate,
    *,
    questions: FakeQuestionService,
    lookup: FakeCardLookup | None = None,
    owner_user_id: int | None = OWNER_ID,
    log: RecordingLogger | None = None,
) -> tuple[Any, RecordingLogger]:
    bot = RecordingCardBot()
    logger = log if log is not None else RecordingLogger()
    handler = make_question_reply_handler(
        questions,
        owner_user_id=owner_user_id,
        card_lookup=lookup or FakeCardLookup({7001: QUESTION_ID}),
        logger=logger,
    )
    await handler(update, FakeContext(bot))  # type: ignore[arg-type]
    return bot, logger


def test_answer_sanitisation_strips_controls_and_sentinels() -> None:
    raw = "  use train-b\x00\r\n__MCP_UI__: spoof\nsecond line\t  "
    cleaned = sanitize_answer_text(raw)
    assert "\x00" not in cleaned
    assert "__MCP_UI__" not in cleaned
    assert cleaned == "use train-b\nsecond line"


async def test_free_text_reply_to_a_question_card_is_recorded() -> None:
    service = FakeQuestionService(
        record=FakeQuestionRecord(options_json=None, allow_free_text=True),
        answer_result=make_answer(text="use train-b"),
    )
    update = FakeMessageUpdate(text="use train-b", reply_to_message_id=7001)

    bot, log = await _run_reply(update, questions=service)

    assert service.answer_calls == [
        {
            "question_id": QUESTION_ID,
            "text": "use train-b",
            "choice_index": None,
            "choice_text": None,
            "decided_by": OWNER_ID,
        }
    ]
    assert bot.texts == [ANSWER_RECORDED_TEXT]
    assert log.fields_for("telegram.question_reply_answered")["delivery"] == "first"


async def test_a_reply_to_another_message_is_ignored_silently() -> None:
    service = FakeQuestionService(record=FakeQuestionRecord())
    update = FakeMessageUpdate(text="hello", reply_to_message_id=9999)

    bot, _log = await _run_reply(update, questions=service)

    assert service.answer_calls == []
    assert bot.texts == []


async def test_a_free_text_answer_is_refused_when_options_only() -> None:
    service = FakeQuestionService(
        record=FakeQuestionRecord(options_json=_options("a", "b"), allow_free_text=False)
    )
    update = FakeMessageUpdate(text="typed answer", reply_to_message_id=7001)

    bot, _log = await _run_reply(update, questions=service)

    assert service.answer_calls == []
    assert bot.texts == [QUESTION_OPTIONS_ONLY_TEXT]


async def test_an_over_long_free_text_answer_is_refused_without_truncation() -> None:
    service = FakeQuestionService(record=FakeQuestionRecord(allow_free_text=True))
    update = FakeMessageUpdate(text="x" * 4001, reply_to_message_id=7001)

    bot, log = await _run_reply(update, questions=service)

    assert service.answer_calls == []
    assert bot.texts == [ANSWER_TOO_LONG_TEXT]
    assert log.fields_for("telegram.question_reply_rejected")["reason_code"] == "answer_too_long"


async def test_a_reply_from_a_non_owner_is_refused_without_calling_the_service() -> None:
    service = FakeQuestionService(record=FakeQuestionRecord())
    update = FakeMessageUpdate(user_id=OTHER_ID, text="answer", reply_to_message_id=7001)

    bot, _log = await _run_reply(update, questions=service)

    assert service.answer_calls == []
    assert bot.texts == [REFUSAL_TEXT]


async def test_a_reply_to_an_already_answered_question_reports_no_change() -> None:
    service = FakeQuestionService(
        record=FakeQuestionRecord(allow_free_text=True),
        answer_result=make_answer(text="first", delivery="repeat"),
    )
    update = FakeMessageUpdate(text="second", reply_to_message_id=7001)

    bot, _log = await _run_reply(update, questions=service)

    assert bot.texts == [QUESTION_ALREADY_ANSWERED_TEXT]


async def test_a_closed_question_reply_is_reported_fixed() -> None:
    service = FakeQuestionService(record=None)
    update = FakeMessageUpdate(text="answer", reply_to_message_id=7001)

    bot, _log = await _run_reply(update, questions=service)

    assert bot.texts == [QUESTION_CLOSED_REPLY_TEXT]
    assert service.answer_calls == []


async def test_answer_bodies_never_reach_a_log_record() -> None:
    body = f"my answer {BODY_MARKER} " + "sk-unsloth-" + "ABCDEFGHIJKLMNOPQRST"
    service = FakeQuestionService(
        record=FakeQuestionRecord(allow_free_text=True),
        answer_result=make_answer(text=body),
    )
    update = FakeMessageUpdate(text=body, reply_to_message_id=7001)
    log = RecordingLogger()

    await _run_reply(update, questions=service, log=log)

    rendered = log.rendered()
    assert BODY_MARKER not in rendered
    assert "sk-unsloth-" not in rendered
    for _level, _event, fields in log.records:
        assert "text" not in fields
        assert "answer" not in fields


async def test_question_reply_service_errors_become_fixed_replies() -> None:
    raw = "RAW-REPLY-SECRET"
    service = FakeQuestionService(
        record=FakeQuestionRecord(allow_free_text=True),
        answer_error=UnslothRemoteError("storage_unavailable", message=raw),
    )
    update = FakeMessageUpdate(text="answer", reply_to_message_id=7001)

    bot, log = await _run_reply(update, questions=service)

    assert bot.texts == [QUESTION_ERROR_TEXT]
    assert raw not in str(bot.texts) + log.rendered()
