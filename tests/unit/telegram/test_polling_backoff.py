"""Polling reconnection and backoff (task P3-5 requirement 4).

Two layers are asserted here:

* **Our wiring** — the transport passes its own ``error_callback`` to PTB, records
  ``backoff`` for health when a plain ``TelegramError`` is retried, and never raises
  from that callback (PTB aborts its retry loop if it does).
* **PTB's loop itself** — ``telegram.ext._utils.networkloop.network_retry_loop`` in
  the installed 22.8, driven offline with a fake ``asyncio.sleep``: it retries a
  network error indefinitely, backs off exponentially to a 30 s cap, waits out a
  ``RetryAfter``, retries a ``TimedOut`` at once, and aborts only on
  ``InvalidToken``. This is the evidence behind the reconnection paragraph in
  :mod:`unsloth_remote.telegram.bot`; nothing here opens a socket.
"""

from __future__ import annotations

import asyncio
import warnings

import pytest
from telegram.error import (
    Conflict,
    InvalidToken,
    NetworkError,
    RetryAfter,
    TimedOut,
)
from telegram.ext._utils import networkloop
from telegram.warnings import PTBDeprecationWarning
from telegram_support import FakeApplication, FakeContext, FakeUpdate, telegram_settings

from unsloth_remote.telegram.bot import BotState, TelegramBot

pytestmark = pytest.mark.unit


def retry_after(seconds: int) -> RetryAfter:
    """Build a ``RetryAfter`` without PTB 22.8's construction-time deprecation noise."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", PTBDeprecationWarning)
        return RetryAfter(seconds)


class FakeAsyncio:
    """Stand-in for the ``asyncio`` module inside PTB's retry loop: records sleeps."""

    def __init__(self) -> None:
        """Create the recorder. Failure modes: none."""
        self.sleeps: list[float] = []

    async def sleep(self, delay: float) -> None:
        """Record one backoff delay instead of waiting."""
        self.sleeps.append(delay)


async def run_retry_loop(
    monkeypatch: pytest.MonkeyPatch,
    failures: list[BaseException],
    *,
    attempts: int,
) -> tuple[list[BaseException], list[float]]:
    """Drive PTB's own retry loop with a scripted action, offline.

    Args:
        monkeypatch: pytest fixture used to swap the loop module's ``asyncio``.
        failures: one exception raised per attempt, in order.
        attempts: how many attempts to allow before the loop stops.

    Returns:
        ``(reported_errors, sleep_durations)`` — what PTB handed to the
        ``error_callback`` and how long it asked to wait between attempts.

    Failure modes: whatever the loop itself raises (``InvalidToken`` aborts it).
    """
    fake = FakeAsyncio()
    monkeypatch.setattr(networkloop, "asyncio", fake)
    raised: list[BaseException] = []
    reported: list[BaseException] = []

    async def action() -> None:
        raised.append(failures[len(raised)])
        raise raised[-1]

    def is_running() -> bool:
        return len(raised) < attempts

    await networkloop.network_retry_loop(  # noqa: SLF001 - private loop, deliberately
        action_cb=action,
        on_err_cb=reported.append,
        description="getUpdates",
        interval=0,
        stop_event=None,
        is_running=is_running,
        max_retries=-1,
    )
    return reported, fake.sleeps


def make_bot(application: FakeApplication) -> TelegramBot:
    """Build a transport over a fake application."""
    return TelegramBot(
        telegram_settings(),
        application_factory=lambda _settings: application,
        shutdown_grace_s=0.5,
    )


# --------------------------------------------------------------------------- #
# Our wiring
# --------------------------------------------------------------------------- #


async def test_the_transport_passes_its_own_error_callback_to_the_poller() -> None:
    """The health state is fed by our callback, not by PTB's default."""
    application = FakeApplication()
    bot = make_bot(application)
    await bot.start()
    assert application.updater is not None
    kwargs = application.updater.start_kwargs
    assert kwargs is not None
    assert kwargs["error_callback"] == bot.on_poll_error
    await bot.stop()


async def test_a_retried_poll_error_marks_backoff_and_keeps_the_bot_running() -> None:
    """A network failure or a conflict is retried; the loop and the state survive."""
    application = FakeApplication()
    bot = make_bot(application)
    await bot.start()
    for error in (NetworkError("connection reset"), Conflict("terminated"), TimedOut()):
        bot.on_poll_error(error)
        assert bot.poller == "backoff"
        assert bot.state is BotState.RUNNING
    # A delivered update proves polling recovered, without a restart.
    gate = next(
        handler.callback  # type: ignore[attr-defined]
        for handler, group in application.handlers
        if group == -1
    )
    await gate(FakeUpdate(), FakeContext())  # type: ignore[operator, arg-type]
    assert bot.poller == "running"
    await bot.stop()


async def test_a_poll_error_callback_never_raises_even_for_a_terminal_token() -> None:
    """PTB aborts the loop when ``error_callback`` raises, so it must not."""
    bot = make_bot(FakeApplication())
    await bot.start()
    for error in (NetworkError("x"), Conflict("y"), InvalidToken("z"), retry_after(1)):
        bot.on_poll_error(error)
    assert bot.poller == "backoff"
    await bot.stop()


# --------------------------------------------------------------------------- #
# PTB's own loop (installed 22.8)
# --------------------------------------------------------------------------- #


async def test_ptb_retries_a_network_error_forever_and_caps_the_wait_at_30s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Observed on the installed 22.8: no attempt limit, exponential backoff to 30 s."""
    attempts = 12
    reported, sleeps = await run_retry_loop(
        monkeypatch, [NetworkError("connection reset")] * attempts, attempts=attempts
    )
    assert len(reported) == attempts
    assert sleeps
    assert all(0 < delay <= 30 for delay in sleeps)
    assert max(sleeps) == 30
    # Growth is 1, 1.5, 2.25, ... until the cap; never zero, never above the cap.
    assert sleeps[0] == 1
    assert sleeps[1] == pytest.approx(1.5)


async def test_ptb_waits_out_a_retry_after_without_reporting_it_to_us(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flood wait is handled inside the loop: delay + 0.5 s, and it keeps polling."""
    reported, sleeps = await run_retry_loop(monkeypatch, [retry_after(2)] * 3, attempts=3)
    assert sleeps == [2.5, 2.5, 2.5]
    assert reported == []


async def test_ptb_retries_a_timeout_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long-poll timeout is normal: PTB retries with no delay and reports nothing."""
    reported, sleeps = await run_retry_loop(monkeypatch, [TimedOut()] * 3, attempts=3)
    assert reported == []
    assert sleeps == []


async def test_an_invalid_token_stops_the_polling_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bad token cannot be retried away, so PTB aborts instead of looping silently."""
    with pytest.raises(InvalidToken):
        await run_retry_loop(monkeypatch, [InvalidToken("bad token")], attempts=3)


async def test_shutdown_is_cooperative_and_needs_no_process_supervisor() -> None:
    """Setting the stop event ends the loop after one action.

    A ``FakeAsyncio`` is not used here: with no failure there is nothing to sleep
    for, and the real :class:`asyncio.Event` is what PTB's ``do_action`` expects.
    """
    stop = asyncio.Event()
    attempts: list[int] = []

    async def action() -> None:
        attempts.append(1)
        stop.set()

    await networkloop.network_retry_loop(  # noqa: SLF001 - private loop, deliberately
        action_cb=action,
        on_err_cb=None,
        description="getUpdates",
        interval=0,
        stop_event=stop,
        is_running=lambda: True,
        max_retries=-1,
    )
    assert len(attempts) == 1
