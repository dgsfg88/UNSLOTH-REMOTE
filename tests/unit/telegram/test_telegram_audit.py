"""Telegram audit hooks for unknown-user refusals and notification outcomes (P8-2-B1c-T).

Every test uses a recording hook and offline fakes: no Bot API call, no token, no
network. The assertions pin the contract:

* only ids/enums are emitted — no message text, no user id, no body;
* the throttle still sends one refusal but every refusal decision is audited;
* delivered/queued/failed and outbox final outcomes each emit one event;
* a failing hook never breaks routing or sending; CancelledError propagates.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import pytest
from telegram.error import Forbidden, NetworkError
from telegram.ext import ApplicationHandlerStop
from telegram_support import (
    OTHER_ID,
    OWNER_CHAT_ID,
    FakeApplication,
    FakeClock,
    FakeContext,
    FakeUpdate,
    telegram_settings,
)

from unsloth_remote.ports import NotifyLevel, NotifyRequest, Origin
from unsloth_remote.telegram.bot import TelegramBot
from unsloth_remote.telegram.commands import REFUSAL_TEXT
from unsloth_remote.telegram.notifier import (
    STATUS_DELIVERED,
    STATUS_FAILED,
    STATUS_QUEUED,
    TelegramNotificationPort,
)

pytestmark = pytest.mark.unit

FIXED_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
NOTIFICATION_ID = "ntf_0000000000000c01"
SECOND_ID = "ntf_0000000000000c02"

NOTIFICATION_FIELDS = frozenset({"notification_id", "status", "error_code", "outcome"})
UNKNOWN_USER_FIELDS = frozenset({"outcome", "error_code"})


class RecordingHook:
    """A synchronous audit hook that keeps every ``(event, fields)`` pair."""

    def __init__(self) -> None:
        """Create an empty recorder. Failure modes: none."""
        self.events: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, event: str, fields: Mapping[str, Any]) -> None:
        """Record one event and a snapshot of its fields."""
        self.events.append((event, dict(fields)))

    @property
    def names(self) -> list[str]:
        """The recorded event names in order."""
        return [event for event, _fields in self.events]


class SentMessage:
    """A Bot API ``Message`` stand-in: only ``message_id`` is read."""

    def __init__(self, message_id: int) -> None:
        """Store the message id."""
        self.message_id = message_id


class ScriptedSender:
    """Record sends and raise one scripted failure per call, in order."""

    def __init__(
        self,
        *failures: BaseException | None,
        repeat: BaseException | None = None,
        first_message_id: int = 700,
    ) -> None:
        """Create the recorder (see class docstring)."""
        self.calls: list[dict[str, Any]] = []
        self.delivered: list[str] = []
        self._failures = list(failures)
        self._repeat = repeat
        self._next_id = first_message_id

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> object:
        """Record one call then fail or return a fresh message."""
        self.calls.append({"chat_id": chat_id, "text": text, **kwargs})
        failure = self._failures.pop(0) if self._failures else self._repeat
        if failure is not None:
            raise failure
        self.delivered.append(text)
        message = SentMessage(self._next_id)
        self._next_id += 1
        return message


def make_request(
    text: str = "Training started.",
    *,
    notification_id: str = NOTIFICATION_ID,
    dedupe_key: str | None = None,
) -> NotifyRequest:
    """Build one sanitised notification request, as the gateway would."""
    return NotifyRequest(
        notification_id=notification_id,
        owner_chat_id=OWNER_CHAT_ID,
        level=NotifyLevel.info,
        task_id="train-run-7",
        text=text,
        dedupe_key=dedupe_key,
        origin=Origin(module="mcp", corr_id="corr_000000000000c001", received_at=FIXED_NOW),
    )


def make_bot(
    audit: Any = None,
    *,
    clock: FakeClock | None = None,
) -> TelegramBot:
    """Build a transport over a fake application with an optional audit hook."""
    return TelegramBot(
        telegram_settings(),
        application_factory=lambda _settings: FakeApplication(),
        clock=clock if clock is not None else FakeClock(),
        audit=audit,
        shutdown_grace_s=0.5,
    )


def gate_callback(bot: TelegramBot) -> Any:
    """Return the group ``-1`` gate callback exactly as PTB registered it."""
    application = bot.build()
    for handler, group in application.handlers:
        if group == -1:
            return handler.callback
    raise AssertionError("no gate handler registered")


@pytest.fixture
async def ports() -> Any:
    """Yield a port factory whose ports are all closed afterwards."""
    created: list[TelegramNotificationPort] = []

    def factory(*args: Any, **kwargs: Any) -> TelegramNotificationPort:
        port = TelegramNotificationPort(*args, **kwargs)
        created.append(port)
        return port

    try:
        yield factory
    finally:
        for port in created:
            await port.aclose()


# --------------------------------------------------------------------------- #
# Unknown-user refusals
# --------------------------------------------------------------------------- #


async def test_unknown_user_refusal_emits_ids_and_enums_only() -> None:
    """One refusal decision emits one ``telegram.unknown_user`` event, no user id."""
    hook = RecordingHook()
    bot = make_bot(hook)
    context = FakeContext()

    with pytest.raises(ApplicationHandlerStop):
        await gate_callback(bot)(
            FakeUpdate(update_id=1, user_id=OTHER_ID, chat_id=OTHER_ID),  # type: ignore[arg-type]
            context,  # type: ignore[arg-type]
        )

    [sent] = context.bot.sent
    assert sent["text"] == REFUSAL_TEXT
    assert hook.events == [
        (
            "telegram.unknown_user",
            {"outcome": "rejected", "error_code": "forbidden_actor"},
        )
    ]
    _event, fields = hook.events[0]
    assert set(fields) == UNKNOWN_USER_FIELDS
    assert "user_id" not in fields


async def test_unknown_user_throttle_still_sends_one_refusal_per_window() -> None:
    """Throttle semantics stay: two decisions, one refusal message, two audit rows."""
    hook = RecordingHook()
    bot = make_bot(hook)
    gate = gate_callback(bot)
    first, second = FakeContext(), FakeContext()

    for update_id, context in ((10, first), (11, second)):
        with pytest.raises(ApplicationHandlerStop):
            await gate(
                FakeUpdate(update_id=update_id, user_id=OTHER_ID, chat_id=OTHER_ID),  # type: ignore[arg-type]
                context,  # type: ignore[arg-type]
            )

    assert len(first.bot.sent) == 1
    assert second.bot.sent == []
    assert hook.names == ["telegram.unknown_user", "telegram.unknown_user"]


async def test_a_failing_audit_hook_never_breaks_the_gate() -> None:
    """A hook that raises is swallowed; the refusal still goes out."""

    def broken(_event: str, _fields: Mapping[str, Any]) -> None:
        raise RuntimeError("audit sink unavailable")

    bot = make_bot(broken)
    context = FakeContext()
    with pytest.raises(ApplicationHandlerStop):
        await gate_callback(bot)(
            FakeUpdate(user_id=OTHER_ID, chat_id=OTHER_ID),  # type: ignore[arg-type]
            context,  # type: ignore[arg-type]
        )
    assert context.bot.sent[0]["text"] == REFUSAL_TEXT


async def test_cancelled_error_from_the_gate_audit_hook_propagates() -> None:
    """Cancellation is not a hook failure: it must propagate unchanged."""

    def cancelled(_event: str, _fields: Mapping[str, Any]) -> None:
        raise asyncio.CancelledError

    bot = make_bot(cancelled)
    with pytest.raises(asyncio.CancelledError):
        await gate_callback(bot)(
            FakeUpdate(user_id=OTHER_ID, chat_id=OTHER_ID),  # type: ignore[arg-type]
            FakeContext(),  # type: ignore[arg-type]
        )


# --------------------------------------------------------------------------- #
# Notification outcomes
# --------------------------------------------------------------------------- #


async def test_delivered_notification_emits_one_delivered_event(ports: Any) -> None:
    """A delivered send emits ``telegram.notification.delivered`` with ids/enums."""
    hook = RecordingHook()
    sender = ScriptedSender()
    port = ports(
        OWNER_CHAT_ID,
        sender,
        clock=FakeClock(),
        audit=hook,
    )

    receipt = await port.submit(make_request("Training started."), deadline_s=2.0)

    assert receipt.status == STATUS_DELIVERED
    assert hook.events == [
        (
            "telegram.notification.delivered",
            {
                "notification_id": NOTIFICATION_ID,
                "status": STATUS_DELIVERED,
                "error_code": None,
                "outcome": "ok",
            },
        )
    ]
    assert set(hook.events[0][1]) == NOTIFICATION_FIELDS


async def test_queued_notification_emits_queued_then_outbox_delivered(ports: Any) -> None:
    """A transient failure emits queued; the outbox retry emits the final delivered."""
    hook = RecordingHook()
    sender = ScriptedSender(NetworkError("connection reset"))
    port = ports(
        OWNER_CHAT_ID,
        sender,
        clock=FakeClock(),
        audit=hook,
    )

    receipt = await port.submit(make_request("Progress: 42%."), deadline_s=2.0)
    assert receipt.status == STATUS_QUEUED
    assert hook.events[0] == (
        "telegram.notification.queued",
        {
            "notification_id": NOTIFICATION_ID,
            "status": STATUS_QUEUED,
            "error_code": "telegram_unavailable",
            "outcome": "queued",
        },
    )

    assert await port.drain() == (NOTIFICATION_ID,)
    assert hook.events[1] == (
        "telegram.notification.delivered",
        {
            "notification_id": NOTIFICATION_ID,
            "status": STATUS_DELIVERED,
            "error_code": None,
            "outcome": "ok",
        },
    )
    assert hook.names == [
        "telegram.notification.queued",
        "telegram.notification.delivered",
    ]


async def test_terminal_failure_emits_failed_event(ports: Any) -> None:
    """A blocked bot is audited as failed with the §4.4.2 code and outcome."""
    hook = RecordingHook()
    port = ports(
        OWNER_CHAT_ID,
        ScriptedSender(Forbidden("bot was blocked by the user")),
        clock=FakeClock(),
        audit=hook,
    )

    receipt = await port.submit(make_request(), deadline_s=2.0)

    assert receipt.status == STATUS_FAILED
    assert receipt.error_code == "telegram_rejected"
    assert hook.events == [
        (
            "telegram.notification.failed",
            {
                "notification_id": NOTIFICATION_ID,
                "status": STATUS_FAILED,
                "error_code": "telegram_rejected",
                "outcome": "failed",
            },
        )
    ]


async def test_expired_outbox_entry_emits_failed_final_outcome(ports: Any) -> None:
    """An expired queued notification is audited as a final failed outcome."""
    clock = FakeClock()
    hook = RecordingHook()
    port = ports(
        OWNER_CHAT_ID,
        ScriptedSender(repeat=NetworkError("still down")),
        clock=clock,
        audit=hook,
        outbox_window_s=120.0,
    )

    assert (await port.submit(make_request(), deadline_s=2.0)).status == STATUS_QUEUED
    clock.advance(121.0)
    assert await port.drain() == ()

    assert hook.names == [
        "telegram.notification.queued",
        "telegram.notification.failed",
    ]
    _event, fields = hook.events[1]
    assert fields == {
        "notification_id": NOTIFICATION_ID,
        "status": STATUS_FAILED,
        "error_code": None,
        "outcome": "failed",
    }


async def test_aclose_emits_failed_for_each_dropped_notification(ports: Any) -> None:
    """Shutdown drops pending entries and audits each as a final failed outcome."""
    hook = RecordingHook()
    port = ports(
        OWNER_CHAT_ID,
        ScriptedSender(repeat=NetworkError("connection reset")),
        clock=FakeClock(),
        audit=hook,
    )

    await port.submit(make_request("one"), deadline_s=2.0)
    await port.submit(
        make_request("two", notification_id=SECOND_ID, dedupe_key="k-close"),
        deadline_s=2.0,
    )
    dropped = await port.aclose()

    assert dropped == (NOTIFICATION_ID, SECOND_ID)
    failed = [fields for event, fields in hook.events if event == "telegram.notification.failed"]
    assert [fields["notification_id"] for fields in failed] == [NOTIFICATION_ID, SECOND_ID]
    assert all(fields["status"] == STATUS_FAILED for fields in failed)


async def test_no_notification_audit_fields_carry_the_body_or_chat_id(ports: Any) -> None:
    """Ids/enums only: no body, no chat id, no text/dedupe key fields anywhere."""
    sentinel = "unique-body-sentinel-42"
    hook = RecordingHook()
    port = ports(
        OWNER_CHAT_ID,
        ScriptedSender(NetworkError("down")),
        clock=FakeClock(),
        audit=hook,
    )

    await port.submit(make_request(sentinel, dedupe_key="dedupe-key-sentinel"), deadline_s=2.0)

    rendered = repr(hook.events)
    assert sentinel not in rendered
    assert "dedupe-key-sentinel" not in rendered
    assert str(OWNER_CHAT_ID) not in rendered
    for _event, fields in hook.events:
        assert set(fields) == NOTIFICATION_FIELDS
        assert "text" not in fields
        assert "dedupe_key" not in fields
        assert "chat_id" not in fields


async def test_a_failing_audit_hook_never_breaks_notification_send(ports: Any) -> None:
    """A broken hook cannot turn a delivery into a failure."""

    def broken(_event: str, _fields: Mapping[str, Any]) -> None:
        raise RuntimeError("audit sink unavailable")

    sender = ScriptedSender()
    port = ports(OWNER_CHAT_ID, sender, clock=FakeClock(), audit=broken)

    receipt = await port.submit(make_request("Still delivered."), deadline_s=2.0)

    assert receipt.ok is True
    assert receipt.status == STATUS_DELIVERED
    assert sender.delivered == ["Still delivered."]


async def test_cancelled_error_from_the_notification_audit_hook_propagates(ports: Any) -> None:
    """Cancellation from the hook propagates out of submit unchanged."""

    def cancelled(_event: str, _fields: Mapping[str, Any]) -> None:
        raise asyncio.CancelledError

    port = ports(OWNER_CHAT_ID, ScriptedSender(), clock=FakeClock(), audit=cancelled)

    with pytest.raises(asyncio.CancelledError):
        await port.submit(make_request(), deadline_s=2.0)
