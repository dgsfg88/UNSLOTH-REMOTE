"""``TelegramCardSender``: exact card bytes, keyboards, failure and cancel (P7-3)."""

from __future__ import annotations

import pytest
from card_support import (
    APPROVAL_ID,
    BODY_MARKER,
    OWNER_CHAT_ID,
    QUESTION_ID,
    RecordingCardBot,
    RecordingLogger,
    make_approval_request,
    make_question_request,
)
from telegram.error import Forbidden, NetworkError

from unsloth_remote.telegram.cards import (
    CANCELLED_CARD_TEXT,
    TelegramCardSender,
)

pytestmark = pytest.mark.unit


def make_sender(
    bot: RecordingCardBot | None = None,
    *,
    logger: RecordingLogger | None = None,
    owner_chat_id: int = OWNER_CHAT_ID,
) -> tuple[TelegramCardSender, RecordingCardBot, RecordingLogger]:
    """Build the sender over a recording bot and logger."""
    recording = bot if bot is not None else RecordingCardBot()
    log = logger if logger is not None else RecordingLogger()
    sender = TelegramCardSender(recording, owner_chat_id=owner_chat_id, logger=log)  # type: ignore[arg-type]
    return sender, recording, log


async def test_approval_card_is_sent_byte_for_byte_with_approve_reject_buttons() -> None:
    sender, bot, _log = make_sender()
    text = "  Studio agent request \u2014 exact bytes\r\n  trailing spaces  \n\n"
    request = make_approval_request(card_text=text)

    receipt = await sender.present(request)

    assert receipt.ok is True
    assert receipt.telegram_message_id == 7001
    assert receipt.error_code is None
    [call] = bot.sent
    assert call["chat_id"] == OWNER_CHAT_ID
    assert call["text"] == text  # byte-for-byte, no normalisation or chunking
    assert call["parse_mode"] is None
    assert call["disable_web_page_preview"] is True
    keyboard = call["reply_markup"]
    assert keyboard is not None
    [row] = keyboard.inline_keyboard
    assert [button.callback_data for button in row] == [
        f"apr:{APPROVAL_ID}:approve",
        f"apr:{APPROVAL_ID}:deny",
    ]
    assert [button.text for button in row] == ["Approve", "Reject"]


async def test_question_card_has_one_button_per_option_and_none_for_free_text() -> None:
    sender, bot, _log = make_sender()
    request = make_question_request(option_count=3)

    receipt = await sender.present(request)

    assert receipt.ok is True
    [call] = bot.sent
    assert call["text"] == request.card_text
    assert call["parse_mode"] is None
    assert call["disable_web_page_preview"] is True
    rows = call["reply_markup"].inline_keyboard
    assert len(rows) == 3
    assert [row[0].callback_data for row in rows] == [
        f"qst:{QUESTION_ID}:0",
        f"qst:{QUESTION_ID}:1",
        f"qst:{QUESTION_ID}:2",
    ]
    assert all(len(row) == 1 for row in rows)

    free = make_question_request(option_count=0, question_id="qst_fedcba9876543210")
    receipt = await sender.present(free)
    assert receipt.ok is True
    assert bot.sent[-1]["reply_markup"] is None
    assert bot.sent[-1]["text"] == free.card_text


async def test_presenting_the_same_record_twice_sends_only_one_card() -> None:
    sender, bot, _log = make_sender()
    request = make_approval_request()

    first = await sender.present(request)
    second = await sender.present(request)

    assert len(bot.sent) == 1
    assert first.ok and second.ok
    assert second.telegram_message_id == first.telegram_message_id
    assert sender.message_id_for(APPROVAL_ID) == 7001


async def test_a_delivery_failure_is_a_receipt_and_never_raises() -> None:
    sender, bot, log = make_sender(RecordingCardBot(fail_send=Forbidden("blocked")))
    request = make_approval_request()

    receipt = await sender.present(request)

    assert receipt.ok is False
    assert receipt.telegram_message_id is None
    assert receipt.error_code == "telegram_rejected"
    assert log.fields_for("telegram.card_send_failed")["error_code"] == "telegram_rejected"
    assert sender.message_id_for(APPROVAL_ID) is None
    # No card body reached a log record.
    assert BODY_MARKER not in log.rendered()
    assert bot.sent  # attempted, then failed


async def test_a_network_failure_maps_to_telegram_unavailable() -> None:
    sender, _bot, _log = make_sender(RecordingCardBot(fail_send=NetworkError("connection reset")))
    receipt = await sender.present(make_question_request())
    assert receipt.ok is False
    assert receipt.error_code == "telegram_unavailable"


async def test_the_configured_owner_chat_wins_and_mismatch_is_logged() -> None:
    sender, bot, log = make_sender()
    request = make_approval_request(owner_chat_id=999999)

    receipt = await sender.present(request)

    assert receipt.ok is True
    assert [call["chat_id"] for call in bot.sent] == [OWNER_CHAT_ID]
    assert "telegram.card_chat_mismatch" in log.events


async def test_cancel_removes_the_keyboard_and_never_raises() -> None:
    sender, bot, log = make_sender()
    await sender.present(make_approval_request())

    await sender.cancel(APPROVAL_ID, "token_rotated")

    assert bot.markup_edits == [
        {"chat_id": OWNER_CHAT_ID, "message_id": 7001, "reply_markup": None}
    ]
    assert log.fields_for("telegram.card_cancelled")["reason"] == "token_rotated"
    # A second cancel for the same record is a quiet no-op.
    await sender.cancel(APPROVAL_ID, "token_rotated")
    assert len(bot.markup_edits) == 1


async def test_cancel_failure_is_swallowed_and_logged() -> None:
    sender, _bot, log = make_sender(
        RecordingCardBot(fail_markup_edit=Forbidden("message to edit not found"))
    )
    await sender.present(make_approval_request())

    await sender.cancel(APPROVAL_ID, "token_rotated")  # must not raise

    fields = log.fields_for("telegram.card_cancel_failed")
    assert fields["record_id"] == APPROVAL_ID
    assert fields["reason"] == "token_rotated"
    assert BODY_MARKER not in log.rendered()


async def test_cancel_falls_back_to_a_text_edit_when_markup_edit_is_absent() -> None:
    sender, bot, _log = make_sender(RecordingCardBot(has_markup_edit=False))
    await sender.present(make_approval_request())

    await sender.cancel(APPROVAL_ID, "token_rotated")

    assert bot.markup_edits == []
    [edit] = bot.edits
    assert edit["text"] == CANCELLED_CARD_TEXT
    assert edit["parse_mode"] is None
    assert edit["reply_markup"] is None


async def test_cancel_of_an_unknown_record_is_a_no_op() -> None:
    sender, bot, log = make_sender()
    await sender.cancel("apr_ffffffffffffffff", "token_rotated")
    assert bot.markup_edits == []
    assert bot.edits == []
    assert "telegram.card_cancel_skipped" in log.events


async def test_no_card_body_or_secret_reaches_a_log_record() -> None:
    log = RecordingLogger()
    body = f"{BODY_MARKER} " + "sk-unsloth-" + "ABCDEFGHIJKLMNOPQRST " + "123456789:AAAA token"
    sender, _bot, _log = make_sender(
        RecordingCardBot(fail_send=NetworkError("raw transport detail")),
        logger=log,
    )

    await sender.present(make_approval_request(card_text=body))

    rendered = log.rendered()
    assert body not in rendered
    assert BODY_MARKER not in rendered
    assert "sk-unsloth-" not in rendered
    assert "raw transport detail" not in rendered
    for _level, _event, fields in log.records:
        assert "text" not in fields
        assert "card_text" not in fields
