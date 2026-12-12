"""The notification port wired to the real transport (task P7-1).

These tests build the genuine ``TelegramBot`` (shape token, no network), take its
per-chat token bucket and its configured chunk size, and drive the
:class:`~unsloth_remote.telegram.notifier.TelegramNotificationPort` through them.
Nothing touches the network: the only sender is a recorder, and the last test feeds
the port a real :class:`telegram.Message` to prove the receipt's message id comes from
the Bot API's own return type.

The fakes are local on purpose: ``tests/unit/telegram/telegram_support.py`` is only on
``sys.path`` for the unit directory, and duplicating ten lines is cheaper than a
cross-directory import that pytest's collection does not support here.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import SecretStr
from telegram import Chat, Message

from unsloth_remote.config import TelegramSettings
from unsloth_remote.ports import NotifyLevel, NotifyRequest, Origin
from unsloth_remote.telegram.bot import TelegramBot
from unsloth_remote.telegram.messages import THROTTLED_TEXT
from unsloth_remote.telegram.notifier import (
    STATUS_DELIVERED,
    STATUS_QUEUED,
    TelegramNotificationPort,
)
from unsloth_remote.telegram.rate_limit import RateLimiter

pytestmark = pytest.mark.integration

BOT_TOKEN = "112233445:" + "T1u2V3w4" * 4 + "xyz"
OWNER_ID = 515151
FIXED_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
NOTIFICATION_ID = "ntf_0000000000000b01"


class FakeClock:
    """A frozen monotonic clock, so the bucket and the outbox never really wait."""

    def __init__(self, start: float = 1000.0) -> None:
        """Freeze the clock at ``start`` seconds."""
        self.now = start

    def __call__(self) -> float:
        """Return the frozen reading."""
        return self.now

    def advance(self, seconds: float) -> float:
        """Move forward and return the new reading."""
        self.now += seconds
        return self.now


class FakeUser:
    """The ``User`` fields the transport reads."""

    def __init__(self, user_id: int) -> None:
        """Create the sender."""
        self.id = user_id
        self.is_bot = False


class FakeChat:
    """The ``Chat`` fields the transport reads."""

    def __init__(self, chat_id: int) -> None:
        """Create the chat."""
        self.id = chat_id
        self.type = "private"


class FakeUpdate:
    """A minimal update from the owner in the owner chat."""

    def __init__(self) -> None:
        """Create the update."""
        self.update_id = 21
        self.effective_user = FakeUser(OWNER_ID)
        self.effective_chat = FakeChat(OWNER_ID)


class RecordingBot:
    """A Bot API sender that records calls and answers with a real ``Message``."""

    def __init__(self) -> None:
        """Create the recorder. Failure modes: none."""
        self.calls: list[dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Message:
        """Record one call and return a genuine ``telegram.Message``."""
        self.calls.append({"chat_id": chat_id, "text": text, **kwargs})
        return Message(
            message_id=4242,
            date=FIXED_NOW,
            chat=Chat(id=chat_id, type="private"),
            text=text,
        )

    @property
    def texts(self) -> list[str]:
        """The bodies handed to the API, in order."""
        return [call["text"] for call in self.calls]


class FakeContext:
    """The two context attributes the transport reads."""

    def __init__(self) -> None:
        """Create the context with a recording bot."""
        self.bot = RecordingBot()
        self.error: BaseException | None = None


def telegram_settings(**overrides: Any) -> TelegramSettings:
    """Return a valid ``telegram`` section with the fake token and owner."""
    values: dict[str, Any] = {
        "bot_token": SecretStr(BOT_TOKEN),
        "owner_user_id": OWNER_ID,
        "owner_chat_id": OWNER_ID,
        "allowed_user_ids": [OWNER_ID],
    }
    values.update(overrides)
    return TelegramSettings(**values)


def make_transport(
    *,
    chunk_chars: int = 4000,
    limiter: RateLimiter | None = None,
) -> TelegramBot:
    """Build a real transport with the configured chunk size and bucket."""
    return TelegramBot(telegram_settings(message_chunk_chars=chunk_chars), limiter=limiter)


def make_port(bot: TelegramBot, sender: Any, **kwargs: Any) -> TelegramNotificationPort:
    """Build the port the way the composition root will: from the transport's values."""
    return TelegramNotificationPort(
        OWNER_ID,
        sender,
        chunk_chars=bot.settings.message_chunk_chars,
        limiter=bot.limiter,
        **kwargs,
    )


def make_request(text: str, *, dedupe_key: str | None = None) -> NotifyRequest:
    """Build one sanitised notification request, as the gateway would."""
    return NotifyRequest(
        notification_id=NOTIFICATION_ID,
        owner_chat_id=OWNER_ID,
        level=NotifyLevel.progress,
        task_id="train-run-7",
        text=text,
        dedupe_key=dedupe_key,
        origin=Origin(module="mcp", corr_id="corr_000000000000c0ff", received_at=FIXED_NOW),
    )


async def test_a_notification_is_chunked_by_the_configured_transport_limit() -> None:
    """``telegram.message_chunk_chars`` really is the budget the port uses."""
    bot = make_transport(chunk_chars=120)
    sender = RecordingBot()
    port = make_port(bot, sender)
    text = "\n\n".join(f"Phase {index}: " + "step " * 20 for index in range(3))

    receipt = await port.submit(make_request(text), deadline_s=2.0)
    await port.aclose()

    assert receipt.ok is True
    assert receipt.status == STATUS_DELIVERED
    assert len(sender.texts) > 1
    assert all(len(piece) <= 120 for piece in sender.texts)
    assert " ".join(" ".join(sender.texts).split()) == " ".join(text.split())
    assert all(call["parse_mode"] is None for call in sender.calls)
    assert all(call["disable_web_page_preview"] is True for call in sender.calls)


async def test_a_notification_and_a_command_reply_share_one_bucket() -> None:
    """The port uses the transport's bucket, so a burst of one is spent once."""
    clock = FakeClock()
    bot = make_transport(limiter=RateLimiter(burst=1, per_minute=60, clock=clock))
    sender = RecordingBot()
    port = make_port(bot, sender, clock=clock)

    receipt = await port.submit(make_request("Training started."), deadline_s=2.0)
    assert receipt.status == STATUS_DELIVERED
    assert sender.texts == ["Training started."]

    # The same token is now gone, so the registered /start handler is refused by the
    # transport's own bucket — proof that both paths draw from one limiter (P7-1).
    start = bot.commands.get("start")
    assert start is not None
    context = FakeContext()
    await start.handler(FakeUpdate(), context)  # type: ignore[arg-type]
    assert context.bot.texts == [THROTTLED_TEXT]

    # And a second notification with its own dedupe key is queued, not sent.
    second = await port.submit(make_request("Second update.", dedupe_key="k2"), deadline_s=2.0)
    assert second.status == STATUS_QUEUED
    assert port.pending == 1
    await port.aclose()


async def test_the_receipt_reports_the_message_id_the_bot_api_returned() -> None:
    """A real ``telegram.Message`` supplies ``telegram_message_id`` (no invention)."""
    bot = make_transport()
    sender = RecordingBot()
    port = make_port(bot, sender)

    receipt = await port.submit(make_request("Done."), deadline_s=2.0)
    await port.aclose()

    assert receipt.telegram_message_id == 4242
    assert receipt.ok is True
