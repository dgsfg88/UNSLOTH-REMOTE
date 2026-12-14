"""The Telegram audit hook wired through both transport and notification port (P8-2-B1c-T).

One recording hook is passed to the real :class:`TelegramBot` and to the
:class:`TelegramNotificationPort` built over its limiter, mirroring the composition
root seam. Nothing touches the network: the application and sender are recorders.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import pytest
from telegram.ext import ApplicationHandlerStop
from telegram_support import (
    OTHER_ID,
    OWNER_CHAT_ID,
    FakeApplication,
    FakeBot,
    FakeClock,
    FakeContext,
    FakeUpdate,
    telegram_settings,
)

from unsloth_remote.ports import NotifyLevel, NotifyRequest, Origin
from unsloth_remote.telegram.bot import TelegramBot
from unsloth_remote.telegram.notifier import STATUS_DELIVERED, TelegramNotificationPort

pytestmark = pytest.mark.integration

FIXED_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
NOTIFICATION_ID = "ntf_0000000000000d01"


class RecordingHook:
    """A synchronous audit hook that keeps every ``(event, fields)`` pair."""

    def __init__(self) -> None:
        """Create an empty recorder. Failure modes: none."""
        self.events: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, event: str, fields: Mapping[str, Any]) -> None:
        """Record one event and a snapshot of its fields."""
        self.events.append((event, dict(fields)))


def gate_callback(bot: TelegramBot) -> Any:
    """Return the group ``-1`` gate callback exactly as PTB registered it."""
    application = bot.build()
    for handler, group in application.handlers:
        if group == -1:
            return handler.callback
    raise AssertionError("no gate handler registered")


async def test_one_hook_receives_unknown_user_and_notification_delivered() -> None:
    """The same injected hook sees both Telegram audit surfaces, ids/enums only."""
    hook = RecordingHook()
    clock = FakeClock()
    bot = TelegramBot(
        telegram_settings(),
        application_factory=lambda _settings: FakeApplication(),
        clock=clock,
        audit=hook,
        shutdown_grace_s=0.5,
    )

    with pytest.raises(ApplicationHandlerStop):
        await gate_callback(bot)(
            FakeUpdate(update_id=1, user_id=OTHER_ID, chat_id=OTHER_ID),  # type: ignore[arg-type]
            FakeContext(),  # type: ignore[arg-type]
        )

    sender = FakeBot()
    port = TelegramNotificationPort(
        OWNER_CHAT_ID,
        sender,
        chunk_chars=bot.settings.message_chunk_chars,
        limiter=bot.limiter,
        clock=clock,
        audit=hook,
    )
    request = NotifyRequest(
        notification_id=NOTIFICATION_ID,
        owner_chat_id=OWNER_CHAT_ID,
        level=NotifyLevel.info,
        task_id="train-run-7",
        text="Training started.",
        dedupe_key=None,
        origin=Origin(module="mcp", corr_id="corr_000000000000c0ff", received_at=FIXED_NOW),
    )
    try:
        receipt = await port.submit(request, deadline_s=2.0)
    finally:
        await port.aclose()

    assert receipt.status == STATUS_DELIVERED
    assert [event for event, _fields in hook.events] == [
        "telegram.unknown_user",
        "telegram.notification.delivered",
    ]
    assert hook.events[0][1] == {"outcome": "rejected", "error_code": "forbidden_actor"}
    assert hook.events[1][1] == {
        "notification_id": NOTIFICATION_ID,
        "status": STATUS_DELIVERED,
        "error_code": None,
        "outcome": "ok",
    }
    assert "Training started." not in repr(hook.events)
    assert str(OTHER_ID) not in repr(hook.events)
    assert str(OWNER_CHAT_ID) not in repr(hook.events)
