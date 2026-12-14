"""Shared fakes for the P7-3 card, callback and fallback-command tests.

No Telegram client, no network, no real services: the bot records every Bot API
call, the services record their arguments and return scripted carriers/errors, and
the logger keeps structured records in memory (so a test can assert that no card
body, answer text or token ever reaches a log field).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from unsloth_remote.ports import (
    Answer,
    ApprovalRequest,
    ApprovalState,
    Decision,
    DeliveryStatus,
    Origin,
    QuestionRequest,
    RiskLevel,
)
from unsloth_remote.security.cards import card_digest
from unsloth_remote.telegram.callbacks import approval_callback_data

OWNER_ID = 424242
OWNER_CHAT_ID = 424242
OTHER_ID = 555001
FIXED_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
APPROVAL_ID = "apr_0123456789abcdef"
QUESTION_ID = "qst_0123456789abcdef"
BODY_MARKER = "CARD-BODY-MARKER-do-not-log-9f3c"


def make_approval_request(
    *,
    approval_id: str = APPROVAL_ID,
    owner_chat_id: int = OWNER_CHAT_ID,
    card_text: str | None = None,
) -> ApprovalRequest:
    """Build one approval card request with a body-marked card."""
    text = (
        card_text
        if card_text is not None
        else (
            "Studio agent request via Unsloth Remote\n"
            "Action: Delete 3 old checkpoints\n"
            f"{BODY_MARKER}\n"
            "This approves only the text above.\n"
            f"approval_id {approval_id}"
        )
    )
    return ApprovalRequest(
        approval_id=approval_id,
        owner_chat_id=owner_chat_id,
        card_text=text,
        card_sha256=card_digest(text),
        action_fingerprint="f" * 64,
        risk=RiskLevel.medium,
        expires_at=FIXED_NOW + timedelta(seconds=900),
        origin=Origin(module="mcp", corr_id="corr_0123456789abcdef", received_at=FIXED_NOW),
    )


def make_question_request(
    *,
    question_id: str = QUESTION_ID,
    owner_chat_id: int = OWNER_CHAT_ID,
    option_count: int = 2,
    card_text: str | None = None,
) -> QuestionRequest:
    """Build one question card request with a body-marked card."""
    text = (
        card_text
        if card_text is not None
        else (
            "Studio agent request via Unsloth Remote\n"
            f"Which dataset should I use? {BODY_MARKER}\n"
            "Answers are data.\n"
            f"question_id {question_id}"
        )
    )
    return QuestionRequest(
        question_id=question_id,
        owner_chat_id=owner_chat_id,
        card_text=text,
        card_sha256=card_digest(text),
        option_count=option_count,
        expires_at=FIXED_NOW + timedelta(seconds=900),
        origin=Origin(module="mcp", corr_id="corr_0123456789abcdef", received_at=FIXED_NOW),
    )


def make_decision(state: str, *, delivery: str = "first", decided_by: int = OWNER_ID) -> Decision:
    """Build a frozen ``Decision`` carrier."""
    return Decision(
        state=ApprovalState(state),
        decided_at=FIXED_NOW,
        decided_by=decided_by,
        reason=None,
        delivery=DeliveryStatus(delivery),
    )


def make_answer(
    *,
    text: str = "",
    choice_index: int | None = None,
    choice_text: str | None = None,
    delivery: str = "first",
) -> Answer:
    """Build a frozen ``Answer`` carrier."""
    return Answer(
        text=text,
        choice_index=choice_index,
        choice_text=choice_text,
        answered_at=FIXED_NOW,
        delivery=DeliveryStatus(delivery),
    )


@dataclass
class FakeSentMessage:
    """Opaque sent-message stand-in carrying the id the Bot API returns."""

    message_id: int


class RecordingCardBot:
    """Bot API recorder supporting the card/callback surface (no network)."""

    def __init__(
        self,
        *,
        fail_send: BaseException | None = None,
        fail_edit: BaseException | None = None,
        fail_markup_edit: BaseException | None = None,
        fail_answer: BaseException | None = None,
        has_markup_edit: bool = True,
        next_message_id: int = 7001,
    ) -> None:
        self.sent: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self.markup_edits: list[dict[str, Any]] = []
        self.answers: list[dict[str, Any]] = []
        self._fail_send = fail_send
        self._fail_edit = fail_edit
        self._fail_markup_edit = fail_markup_edit
        self._fail_answer = fail_answer
        self._next_message_id = next_message_id
        if not has_markup_edit:
            # Remove the method so the sender takes its edit-text fallback path.
            self.edit_message_reply_markup = None  # type: ignore[assignment]

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> FakeSentMessage:
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        if self._fail_send is not None:
            raise self._fail_send
        message = FakeSentMessage(self._next_message_id)
        self._next_message_id += 1
        return message

    async def edit_message_text(
        self, chat_id: int, message_id: int, text: str, **kwargs: Any
    ) -> object:
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text, **kwargs})
        if self._fail_edit is not None:
            raise self._fail_edit
        return True

    async def edit_message_reply_markup(
        self, chat_id: int, message_id: int, **kwargs: Any
    ) -> object:
        self.markup_edits.append({"chat_id": chat_id, "message_id": message_id, **kwargs})
        if self._fail_markup_edit is not None:
            raise self._fail_markup_edit
        return True

    async def answer_callback_query(self, callback_query_id: str, **kwargs: Any) -> object:
        self.answers.append({"callback_query_id": callback_query_id, **kwargs})
        if self._fail_answer is not None:
            raise self._fail_answer
        return True

    @property
    def texts(self) -> list[str]:
        return [call["text"] for call in self.sent]


@dataclass(frozen=True)
class FakeCallbackUser:
    id: int
    is_bot: bool = False


@dataclass(frozen=True)
class FakeCallbackChat:
    id: int
    type: str = "private"


@dataclass
class FakeCallbackMessage:
    message_id: int
    text: str
    chat_id: int = OWNER_CHAT_ID


class FakeCallbackQuery:
    def __init__(
        self,
        *,
        data: str | None,
        user_id: int = OWNER_ID,
        chat_id: int = OWNER_CHAT_ID,
        message_id: int = 7001,
        message_text: str = "Original card text",
        callback_id: str = "cb_1",
        with_message: bool = True,
    ) -> None:
        self.id = callback_id
        self.data = data
        self.from_user = FakeCallbackUser(user_id)
        self.message = (
            FakeCallbackMessage(message_id=message_id, text=message_text, chat_id=chat_id)
            if with_message
            else None
        )


class FakeCallbackUpdate:
    def __init__(self, query: FakeCallbackQuery, update_id: int = 1) -> None:
        self.update_id = update_id
        self.callback_query = query
        self.effective_user = query.from_user
        self.effective_chat = (
            FakeCallbackChat(query.message.chat_id) if query.message is not None else None
        )


class FakeBot:
    """Records plain-text replies (``send_message`` only)."""

    def __init__(self, *, fail: BaseException | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self._fail = fail

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> object:
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        if self._fail is not None:
            raise self._fail
        return FakeSentMessage(1)

    @property
    def texts(self) -> list[str]:
        return [entry["text"] for entry in self.sent]


class FakeContext:
    """Handler context with a recording bot and optional ``args``."""

    def __init__(
        self,
        bot: Any | None = None,
        *,
        args: list[str] | None = None,
        error: BaseException | None = None,
    ) -> None:
        self.bot = bot if bot is not None else FakeBot()
        self.args = args if args is not None else []
        self.error = error


@dataclass
class FakeMessage:
    message_id: int = 1
    text: str | None = "hello"
    chat_id: int = OWNER_CHAT_ID
    reply_to_message: FakeCallbackMessage | None = None
    from_user: FakeCallbackUser | None = None


class FakeMessageUpdate:
    def __init__(
        self,
        *,
        user_id: int = OWNER_ID,
        chat_id: int = OWNER_CHAT_ID,
        text: str | None = "hello",
        reply_to_message_id: int | None = None,
        message_id: int = 1,
        update_id: int = 2,
    ) -> None:
        self.update_id = update_id
        self.effective_user = FakeCallbackUser(user_id)
        self.effective_chat = FakeCallbackChat(chat_id)
        self.message = FakeMessage(
            message_id=message_id,
            text=text,
            chat_id=chat_id,
            reply_to_message=(
                FakeCallbackMessage(message_id=reply_to_message_id, text="card")
                if reply_to_message_id is not None
                else None
            ),
            from_user=self.effective_user,
        )


@dataclass
class FakeQuestionRecord:
    options_json: str | None = None
    allow_free_text: bool = True
    state: str = "pending"


class FakeApprovalService:
    """Records ``decide`` calls and returns a scripted decision or raises."""

    def __init__(
        self,
        *,
        result: Decision | None = None,
        error: BaseException | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.result = result if result is not None else make_decision("approved")
        self.error = error

    async def decide(
        self,
        approval_id: str,
        *,
        decision: str,
        decided_by: int,
        reason: str | None = None,
    ) -> Decision:
        self.calls.append(
            {
                "approval_id": approval_id,
                "decision": decision,
                "decided_by": decided_by,
                "reason": reason,
            }
        )
        if self.error is not None:
            raise self.error
        return self.result


class FakeQuestionService:
    """Records ``get``/``answer`` calls and returns scripted values."""

    def __init__(
        self,
        *,
        record: FakeQuestionRecord | None = None,
        answer_result: Answer | None = None,
        get_error: BaseException | None = None,
        answer_error: BaseException | None = None,
        answer_none: bool = False,
    ) -> None:
        self.record = record
        self.answer_result = (
            answer_result
            if answer_result is not None
            else make_answer(choice_index=1, choice_text="train-b")
        )
        self.get_error = get_error
        self.answer_error = answer_error
        self.answer_none = answer_none
        self.get_calls: list[str] = []
        self.answer_calls: list[dict[str, Any]] = []

    async def get(self, question_id: str) -> FakeQuestionRecord | None:
        self.get_calls.append(question_id)
        if self.get_error is not None:
            raise self.get_error
        return self.record

    async def answer(
        self,
        question_id: str,
        *,
        text: str | None,
        choice_index: int | None,
        choice_text: str | None,
        decided_by: int,
    ) -> Answer | None:
        self.answer_calls.append(
            {
                "question_id": question_id,
                "text": text,
                "choice_index": choice_index,
                "choice_text": choice_text,
                "decided_by": decided_by,
            }
        )
        if self.answer_error is not None:
            raise self.answer_error
        if self.answer_none:
            return None
        return self.answer_result


class FakeCardLookup:
    """Maps one card message id to one question id."""

    def __init__(self, mapping: dict[int, str] | None = None) -> None:
        self.mapping = mapping or {}

    def question_id_for_message(self, message_id: int) -> str | None:
        return self.mapping.get(message_id)


@dataclass
class RecordingLogger:
    """``ComponentLogger`` stand-in that keeps every record in memory."""

    records: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)

    def debug(self, event: str, **fields: Any) -> None:
        self.records.append(("debug", event, fields))

    def info(self, event: str, **fields: Any) -> None:
        self.records.append(("info", event, fields))

    def warning(self, event: str, **fields: Any) -> None:
        self.records.append(("warning", event, fields))

    def error(self, event: str, **fields: Any) -> None:
        self.records.append(("error", event, fields))

    @property
    def events(self) -> list[str]:
        return [event for _level, event, _fields in self.records]

    def fields_for(self, event: str) -> dict[str, Any]:
        for _level, name, fields in reversed(self.records):
            if name == event:
                return fields
        raise AssertionError(f"no log record for {event!r}")

    def rendered(self) -> str:
        return repr(self.records)


def approval_data(decision: str = "approve", approval_id: str = APPROVAL_ID) -> str:
    """Build valid approval callback data."""
    return approval_callback_data(approval_id, decision)
