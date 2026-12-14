"""The ``notify_user`` transport port (task P7-1, §3.7.1/§3.18).

Every test drives the port with a recording sender, a frozen clock and a recording
logger: no Bot API call, no token, no network. The deadline and outbox tests use
short real waits (tens of milliseconds) because they exist to prove boundedness.

What is asserted, and why it is the contract
-------------------------------------------

* the receipt shape: ``ok``/``status``/``error_code``/``retry_after_s`` per §3.7.1;
* idempotency: one send per ``(dedupe_key, owner_chat)`` per window, first id wins;
* queued semantics: a transient failure is accepted into the bounded outbox and a
  terminal one is reported, never raised (§3.18 "never raises for a delivery
  failure");
* the deadline is a budget, not a suggestion;
* no record ever carries the body, the dedupe key or a token.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest
from telegram.error import Forbidden, NetworkError
from telegram_support import OTHER_ID, OWNER_CHAT_ID, FakeClock

from unsloth_remote.ports import NotifyLevel, NotifyReceipt, NotifyRequest, Origin
from unsloth_remote.telegram import notifier
from unsloth_remote.telegram.notifier import (
    STATUS_DELIVERED,
    STATUS_FAILED,
    STATUS_QUEUED,
    NotificationDedupe,
    TelegramNotificationPort,
)
from unsloth_remote.telegram.rate_limit import RateLimiter

pytestmark = pytest.mark.unit

FIXED_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
FIRST_ID = "ntf_0000000000000a01"
SECOND_ID = "ntf_0000000000000a02"


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class SentMessage:
    """A Bot API ``Message`` stand-in: the transport only reads ``message_id``."""

    message_id: int


class ScriptedBot:
    """Record ``send_message`` calls and raise one scripted failure per call, in order.

    Args:
        *failures: one entry per call. ``None`` succeeds; an exception is raised
            instead of returning a message.
        repeat: failure used once the explicit list is exhausted (a transport that
            stays broken).
        first_message_id: id returned by the first successful call (then +1 each).
    """

    def __init__(
        self,
        *failures: BaseException | None,
        repeat: BaseException | None = None,
        first_message_id: int = 500,
    ) -> None:
        """Create the recorder (see the class docstring)."""
        self.calls: list[dict[str, Any]] = []
        self.delivered: list[str] = []
        self._failures = list(failures)
        self._repeat = repeat
        self._next_id = first_message_id

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> object:
        """Record one call, then fail or return a fresh message."""
        self.calls.append({"chat_id": chat_id, "text": text, **kwargs})
        failure = self._failures.pop(0) if self._failures else self._repeat
        if failure is not None:
            raise failure
        self.delivered.append(text)
        message = SentMessage(self._next_id)
        self._next_id += 1
        return message

    @property
    def texts(self) -> list[str]:
        """Every body handed to the API, in order, including refused attempts."""
        return [call["text"] for call in self.calls]


class BlockingBot:
    """A sender that never completes, to prove the deadline bounds the call."""

    def __init__(self) -> None:
        """Create the bot with a gate that is never opened."""
        self.calls = 0
        self._gate = asyncio.Event()

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> object:
        """Block until cancelled."""
        self.calls += 1
        await self._gate.wait()
        return object()  # pragma: no cover - the gate is never set


@dataclass
class RecordingLogger:
    """A ``ComponentLogger`` stand-in that keeps every record in memory."""

    records: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)

    def debug(self, event: str, **fields: Any) -> None:
        """Record one DEBUG event."""
        self.records.append(("debug", event, fields))

    def info(self, event: str, **fields: Any) -> None:
        """Record one INFO event."""
        self.records.append(("info", event, fields))

    def warning(self, event: str, **fields: Any) -> None:
        """Record one WARNING event."""
        self.records.append(("warning", event, fields))

    def error(self, event: str, **fields: Any) -> None:
        """Record one ERROR event."""
        self.records.append(("error", event, fields))

    @property
    def events(self) -> list[str]:
        """The event names, in order."""
        return [event for _level, event, _fields in self.records]

    def fields_for(self, event: str) -> dict[str, Any]:
        """Return the fields of the first record with that event name."""
        for _level, name, fields in self.records:
            if name == event:
                return fields
        raise AssertionError(f"no {event!r} record; saw {self.events}")


def make_request(
    text: str = "Training started.",
    *,
    notification_id: str = FIRST_ID,
    dedupe_key: str | None = None,
    task_id: str | None = "train-run-7",
    level: NotifyLevel = NotifyLevel.info,
    owner_chat_id: int = OWNER_CHAT_ID,
    corr_id: str = "corr_000000000000c001",
) -> NotifyRequest:
    """Build one sanitised notification request, as the gateway would."""
    return NotifyRequest(
        notification_id=notification_id,
        owner_chat_id=owner_chat_id,
        level=level,
        task_id=task_id,
        text=text,
        dedupe_key=dedupe_key,
        origin=Origin(module="mcp", corr_id=corr_id, received_at=FIXED_NOW),
    )


class PortFactory:
    """Build ports that are closed (worker cancelled) at the end of the test."""

    def __init__(self) -> None:
        """Start with no port. Failure modes: none."""
        self.created: list[TelegramNotificationPort] = []

    def __call__(self, *args: Any, **kwargs: Any) -> TelegramNotificationPort:
        """Create and remember one port."""
        port = TelegramNotificationPort(*args, **kwargs)
        self.created.append(port)
        return port

    async def aclose(self) -> None:
        """Stop every port's worker."""
        for port in self.created:
            await port.aclose()
        self.created.clear()


@pytest.fixture
async def ports() -> Any:
    """Yield a port factory whose ports are all closed afterwards."""
    factory = PortFactory()
    try:
        yield factory
    finally:
        await factory.aclose()


def make_port(
    ports: PortFactory,
    bot: Any,
    *,
    clock: FakeClock | None = None,
    limiter: RateLimiter | None = None,
    logger: RecordingLogger | None = None,
    **kwargs: Any,
) -> TelegramNotificationPort:
    """Build one port over the given sender with a frozen clock."""
    return ports(
        OWNER_CHAT_ID,
        bot,
        clock=clock if clock is not None else FakeClock(),
        limiter=limiter,
        logger=logger if logger is not None else RecordingLogger(),
        **kwargs,
    )


# --------------------------------------------------------------------------- #
# Delivery
# --------------------------------------------------------------------------- #


async def test_a_notification_is_delivered_as_plain_text_to_the_owner_chat(
    ports: PortFactory,
) -> None:
    """One short message, no markup, previews off, receipt = delivered (§3.7.1)."""
    bot, log = ScriptedBot(), RecordingLogger()
    port = make_port(ports, bot, logger=log)
    request = make_request("Training started.")

    receipt = await port.submit(request, deadline_s=2.0)

    assert receipt == NotifyReceipt(
        ok=True,
        notification_id=FIRST_ID,
        status=STATUS_DELIVERED,
        telegram_message_id=500,
        error_code=None,
        retry_after_s=None,
    )
    [call] = bot.calls
    assert call["chat_id"] == OWNER_CHAT_ID
    assert call["text"] == "Training started."
    assert call["parse_mode"] is None
    assert call["disable_web_page_preview"] is True
    assert port.pending == 0


async def test_a_long_notification_is_chunked_and_stays_ordered(ports: PortFactory) -> None:
    """Chunking is the transport's rule; one receipt covers every piece."""
    bot = ScriptedBot()
    port = make_port(ports, bot, chunk_chars=60)
    text = "\n\n".join(f"Step {index}: " + "word " * 12 for index in range(3))

    receipt = await port.submit(make_request(text), deadline_s=2.0)

    assert receipt.ok and receipt.status == STATUS_DELIVERED
    assert len(bot.texts) > 1
    assert all(len(piece) <= 60 for piece in bot.texts)
    assert " ".join(" ".join(bot.texts).split()) == " ".join(text.split())
    # The receipt references the last delivered message.
    assert receipt.telegram_message_id == 500 + len(bot.texts) - 1


async def test_the_request_follows_the_configured_chat_not_the_requested_one(
    ports: PortFactory,
) -> None:
    """Routing is configuration (§3.12): the constructor's chat always wins."""
    bot, log = ScriptedBot(), RecordingLogger()
    port = make_port(ports, bot, logger=log)

    receipt = await port.submit(make_request(owner_chat_id=OTHER_ID), deadline_s=2.0)

    assert receipt.ok
    assert [call["chat_id"] for call in bot.calls] == [OWNER_CHAT_ID]
    assert "telegram.notification.chat_mismatch" in log.events


# --------------------------------------------------------------------------- #
# Idempotency
# --------------------------------------------------------------------------- #


async def test_a_repeated_dedupe_key_returns_the_first_id_and_sends_nothing(
    ports: PortFactory,
) -> None:
    """§3.7.1: same ``notification_id``, one Telegram message, stored status."""
    bot, log = ScriptedBot(), RecordingLogger()
    port = make_port(ports, bot, logger=log)

    first = await port.submit(make_request("Started.", dedupe_key="k1"), deadline_s=2.0)
    second = await port.submit(
        make_request("Different text.", notification_id=SECOND_ID, dedupe_key="k1"),
        deadline_s=2.0,
    )

    assert first.notification_id == FIRST_ID
    assert second.notification_id == FIRST_ID
    assert second.status == STATUS_DELIVERED
    assert second.telegram_message_id == first.telegram_message_id
    assert len(bot.calls) == 1
    assert bot.texts == ["Started."]
    assert log.fields_for("telegram.notification.deduplicated")["dedupe_hit"] is True


async def test_without_a_dedupe_key_every_call_sends(ports: PortFactory) -> None:
    """No key is no idempotency, which is explicitly the caller's choice (§3.7.1)."""
    bot = ScriptedBot()
    port = make_port(ports, bot)

    await port.submit(make_request("one"), deadline_s=2.0)
    await port.submit(make_request("two", notification_id=SECOND_ID), deadline_s=2.0)

    assert bot.texts == ["one", "two"]


async def test_the_dedupe_window_expires(ports: PortFactory) -> None:
    """After 600 s the same key is a new notification, not a duplicate."""
    clock = FakeClock()
    bot = ScriptedBot()
    port = make_port(ports, bot, clock=clock)

    await port.submit(make_request("one", dedupe_key="k1"), deadline_s=2.0)
    clock.advance(601.0)
    second = await port.submit(
        make_request("two", notification_id=SECOND_ID, dedupe_key="k1"), deadline_s=2.0
    )

    assert second.notification_id == SECOND_ID
    assert bot.texts == ["one", "two"]


def test_the_dedupe_map_is_bounded_and_ordered() -> None:
    """A caller sending unique keys cannot grow the cache without limit."""
    clock = FakeClock()
    cache = NotificationDedupe(600.0, max_entries=2, clock=clock)
    for index in range(3):
        cache.remember(
            cache.key(f"key-{index}", OWNER_CHAT_ID),
            notifier.CachedNotification(f"ntf_{index:016x}", STATUS_DELIVERED),
        )
    assert len(cache) == 2
    assert cache.lookup(cache.key("key-0", OWNER_CHAT_ID)) is None
    assert cache.lookup(cache.key("key-2", OWNER_CHAT_ID)) is not None
    assert cache.key(None, OWNER_CHAT_ID) is None
    assert cache.key("   ", OWNER_CHAT_ID) is None


# --------------------------------------------------------------------------- #
# Rate limit
# --------------------------------------------------------------------------- #


async def test_a_local_rate_limit_queues_instead_of_sending(ports: PortFactory) -> None:
    """Our own bucket refuses: nothing is sent, the request is queued, no notice."""
    clock = FakeClock()
    bot, log = ScriptedBot(), RecordingLogger()
    port = make_port(
        ports,
        bot,
        clock=clock,
        limiter=RateLimiter(burst=1, per_minute=60, clock=clock),
        logger=log,
    )

    first = await port.submit(make_request("one"), deadline_s=2.0)
    second = await port.submit(
        make_request("two", notification_id=SECOND_ID, dedupe_key="k2"), deadline_s=2.0
    )

    assert first.status == STATUS_DELIVERED
    assert second.ok is True
    assert second.status == STATUS_QUEUED
    assert second.error_code is None
    assert bot.texts == ["one"]  # the body was never sent, and no notice either
    queued = log.fields_for("telegram.notification.queued")
    assert queued["error_code"] == "telegram_rate_limited"
    assert isinstance(queued["retry_after_s"], int) and queued["retry_after_s"] >= 1
    assert port.pending == 1


# --------------------------------------------------------------------------- #
# Failure and the outbox
# --------------------------------------------------------------------------- #


async def test_a_terminal_failure_is_reported_not_raised(ports: PortFactory) -> None:
    """A blocked bot is ``telegram_rejected`` (§4.4.2): no queue, no exception."""
    bot, log = ScriptedBot(Forbidden("bot was blocked by the user")), RecordingLogger()
    port = make_port(ports, bot, logger=log)

    receipt = await port.submit(make_request(), deadline_s=2.0)

    assert receipt.ok is False
    assert receipt.status == STATUS_FAILED
    assert receipt.error_code == "telegram_rejected"
    assert port.pending == 0
    assert log.fields_for("telegram.notification.failed")["error_code"] == "telegram_rejected"


async def test_a_transient_failure_is_queued_then_delivered(ports: PortFactory) -> None:
    """``queued`` is a real promise: the outbox retries and the cache is amended."""
    bot, log = ScriptedBot(NetworkError("connection reset")), RecordingLogger()
    port = make_port(ports, bot, logger=log, dedupe_ttl_s=600.0)
    request = make_request("Progress: 42%.", dedupe_key="k3")

    queued = await port.submit(request, deadline_s=2.0)

    assert queued.ok is True
    assert queued.status == STATUS_QUEUED
    assert port.pending == 1
    assert bot.delivered == []  # nothing was accepted by Telegram

    delivered = await port.drain()

    assert delivered == (FIRST_ID,)
    assert port.pending == 0
    assert bot.delivered == ["Progress: 42%."]
    assert "telegram.notification.retry_delivered" in log.events
    # A repeat now reports the amended truth, still without a second send.
    repeat = await port.submit(request, deadline_s=2.0)
    assert repeat.status == STATUS_DELIVERED
    assert repeat.telegram_message_id is not None
    assert len(bot.calls) == 2  # one refused attempt, one successful retry
    assert bot.delivered == ["Progress: 42%."]


async def test_the_outbox_worker_delivers_without_a_manual_drain(
    ports: PortFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker really retries: a transient failure heals by itself."""
    monkeypatch.setattr(notifier, "OUTBOX_RETRY_DELAY_S", 0.01)
    bot = ScriptedBot(NetworkError("connection reset"))
    port = make_port(ports, bot, outbox_window_s=5.0)

    assert (await port.submit(make_request(), deadline_s=2.0)).status == STATUS_QUEUED
    for _ in range(100):
        if port.pending == 0:
            break
        await asyncio.sleep(0.01)

    assert port.pending == 0
    assert bot.delivered == ["Training started."]


async def test_the_outbox_window_bounds_the_retries(ports: PortFactory) -> None:
    """An expired entry is dropped, not retried forever (§4.6.3)."""
    clock, log = FakeClock(), RecordingLogger()
    bot = ScriptedBot(repeat=NetworkError("still down"))
    port = make_port(ports, bot, clock=clock, logger=log, outbox_window_s=120.0)

    assert (await port.submit(make_request(), deadline_s=2.0)).status == STATUS_QUEUED
    clock.advance(121.0)
    assert await port.drain() == ()
    assert port.pending == 0
    assert log.fields_for("telegram.notification.dropped")["reason"] == "expired"


async def test_a_full_outbox_reports_failure_instead_of_lying(ports: PortFactory) -> None:
    """Bounded memory: with no room, the receipt says failed, not queued."""
    bot = ScriptedBot(repeat=NetworkError("still down"))
    port = make_port(ports, bot, outbox_window_s=120.0, outbox_max_entries=1)

    first = await port.submit(make_request("one"), deadline_s=2.0)
    second = await port.submit(
        make_request("two", notification_id=SECOND_ID, dedupe_key="k4"), deadline_s=2.0
    )

    assert first.status == STATUS_QUEUED
    assert second.ok is False
    assert second.status == STATUS_FAILED
    assert second.error_code == "telegram_unavailable"
    assert port.pending == 1


async def test_a_disabled_outbox_reports_failure(ports: PortFactory) -> None:
    """``outbox_window_s = 0`` makes the port a pure bounded send."""
    bot = ScriptedBot(NetworkError("connection reset"))
    port = make_port(ports, bot, outbox_window_s=0.0)

    receipt = await port.submit(make_request(), deadline_s=2.0)

    assert receipt.ok is False
    assert receipt.status == STATUS_FAILED
    assert receipt.error_code == "telegram_unavailable"
    assert port.pending == 0


async def test_aclose_drops_pending_notifications_and_returns_their_ids(
    ports: PortFactory,
) -> None:
    """Shutdown is the caller's cue to reconcile rows to ``failed`` (§4.6.3)."""
    bot = ScriptedBot(repeat=NetworkError("connection reset"))
    port = make_port(ports, bot)

    await port.submit(make_request("one"), deadline_s=2.0)
    await port.submit(
        make_request("two", notification_id=SECOND_ID, dedupe_key="k5"), deadline_s=2.0
    )
    dropped = await port.aclose()

    assert dropped == (FIRST_ID, SECOND_ID)
    assert port.pending == 0
    assert await port.aclose() == ()  # idempotent


async def test_an_unexpected_sender_error_is_reported_as_internal(ports: PortFactory) -> None:
    """A bug in the seam is a receipt, never an exception escaping the port."""
    port = make_port(ports, ScriptedBot(RuntimeError("boom")))

    receipt = await port.submit(make_request(), deadline_s=2.0)

    assert receipt.ok is False
    assert receipt.status == STATUS_FAILED
    assert receipt.error_code == "internal"


# --------------------------------------------------------------------------- #
# Deadline
# --------------------------------------------------------------------------- #


async def test_the_deadline_bounds_the_delivery_attempt(ports: PortFactory) -> None:
    """A socket that never answers cannot hold the tool call past its budget."""
    bot = BlockingBot()
    port = make_port(ports, bot)

    started = time.monotonic()
    receipt = await port.submit(make_request(), deadline_s=0.05)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert receipt.status == STATUS_QUEUED
    assert bot.calls == 1
    assert port.pending == 1


async def test_a_spent_budget_does_not_touch_the_network(ports: PortFactory) -> None:
    """``deadline_s <= 0`` means "no time left": queue it, do not send."""
    bot = ScriptedBot()
    port = make_port(ports, bot)

    receipt = await port.submit(make_request(), deadline_s=0.0)

    assert receipt.status == STATUS_QUEUED
    assert bot.calls == []


# --------------------------------------------------------------------------- #
# Logging hygiene
# --------------------------------------------------------------------------- #


async def test_no_record_carries_the_body_the_dedupe_key_or_a_token(
    ports: PortFactory,
) -> None:
    """Traceability is ids only: no text, no key, no secret (§4.2.3 note, Q-4.7)."""
    body = "Progress 42% — key " + "sk-unsloth-" + "ABCDEFGHIJKLMNOPQRST and token 123456789:AAAA"
    log = RecordingLogger()
    port = make_port(ports, ScriptedBot(NetworkError("down")), logger=log)

    await port.submit(make_request(body, dedupe_key="dedupe-secret-shape"), deadline_s=2.0)
    await port.drain()

    for _level, _event, fields in log.records:
        rendered = repr(fields)
        assert body not in rendered
        assert "sk-unsloth-" not in rendered
        assert "dedupe-secret-shape" not in rendered
        assert "text" not in fields
        assert "dedupe_key" not in fields
    for event in (
        "telegram.notification.queued",
        "telegram.notification.retry_delivered",
    ):
        fields = log.fields_for(event)
        assert fields["notification_id"] == FIRST_ID
        assert fields["task_id"] == "train-run-7"
        assert fields["corr_id"] == "corr_000000000000c001"


# --------------------------------------------------------------------------- #
# Construction
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "kwargs",
    [
        {"owner_chat_id": 0},
        {"owner_chat_id": True},
        {"chunk_chars": 0},
        {"chunk_chars": 4097},
        {"outbox_window_s": -1.0},
        {"send_timeout_s": 0.0},
    ],
)
def test_an_unusable_wiring_is_refused(kwargs: dict[str, Any]) -> None:
    """A bad configuration fails in front of the operator, not a user."""
    values: dict[str, Any] = {"owner_chat_id": OWNER_CHAT_ID, "sender": ScriptedBot()}
    values.update(kwargs)
    with pytest.raises(ValueError):
        TelegramNotificationPort(**values)
