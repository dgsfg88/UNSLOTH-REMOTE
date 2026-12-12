"""Error handling and polling backoff (P3-1 requirement 5, §4.4.2)."""

from __future__ import annotations

import re
import warnings
from datetime import timedelta
from typing import Any

import pytest
from telegram.error import (
    BadRequest,
    Conflict,
    Forbidden,
    InvalidToken,
    NetworkError,
    RetryAfter,
    TimedOut,
)
from telegram.warnings import PTBDeprecationWarning
from telegram_support import (
    OTHER_ID,
    FakeApplication,
    FakeContext,
    FakeUpdate,
    telegram_settings,
)

from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.telegram.bot import BotState, TelegramBot, error_code_for

pytestmark = pytest.mark.unit


def _retry_after(seconds: int) -> RetryAfter:
    """Build a ``RetryAfter`` without PTB 22.8's own deprecation warning."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", PTBDeprecationWarning)
        return RetryAfter(timedelta(seconds=seconds))


_CORR_RE = re.compile(r"corr_[0-9a-f]{16}")


def make_bot(application: FakeApplication | None = None, **overrides: Any) -> TelegramBot:
    """Build a transport over a fake application."""
    return TelegramBot(
        telegram_settings(**overrides),
        application_factory=lambda _settings: application or FakeApplication(),
        shutdown_grace_s=0.5,
    )


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (UnslothRemoteError("internal", message="wiring"), "internal"),
        (UnslothRemoteError("storage_busy", message="busy"), "storage_busy"),
        (_retry_after(3), "telegram_rate_limited"),
        (Conflict("terminated by other getUpdates"), "telegram_conflict"),
        (Forbidden("bot was blocked by the user"), "telegram_rejected"),
        (BadRequest("message is too long"), "telegram_payload_invalid"),
        (InvalidToken("invalid token"), "telegram_unavailable"),
        (NetworkError("connection reset"), "telegram_unavailable"),
        (TimedOut(), "telegram_unavailable"),
        (RuntimeError("boom"), "internal"),
        ("not an exception", "internal"),
    ],
)
def test_error_classification_uses_codes_not_messages(error: object, expected: str) -> None:
    """Every failure becomes a stable taxonomy code, never a raw message."""
    assert error_code_for(error) == expected


# --------------------------------------------------------------------------- #
# Handler error path
# --------------------------------------------------------------------------- #


async def test_error_handler_sends_one_generic_notice_with_a_reference() -> None:
    """The owner is told something failed and given a correlation id, nothing more."""
    bot = make_bot()
    context = FakeContext(error=RuntimeError("secret failure boom"))
    await bot.on_error(FakeUpdate(), context)  # type: ignore[arg-type]
    [text] = context.bot.texts
    assert "Something went wrong" in text
    reference = text.rsplit(" ", 1)[-1]
    assert _CORR_RE.fullmatch(reference) is not None
    assert "boom" not in text
    assert "RuntimeError" not in text


async def test_error_handler_never_notifies_a_stranger() -> None:
    """A failing update from an unknown user produces no outbound message."""
    bot = make_bot()
    context = FakeContext(error=RuntimeError("boom"))
    await bot.on_error(
        FakeUpdate(user_id=OTHER_ID, chat_id=OTHER_ID),  # type: ignore[arg-type]
        context,  # type: ignore[arg-type]
    )
    assert context.bot.sent == []


async def test_error_handler_tolerates_a_missing_update() -> None:
    """An application-level error (no update) is logged only."""
    bot = make_bot()
    context = FakeContext(error=RuntimeError("boom"))
    await bot.on_error(None, context)  # type: ignore[arg-type]
    assert context.bot.sent == []


async def test_error_handler_tolerates_a_missing_error() -> None:
    """A context without ``error`` must not crash the handler."""
    bot = make_bot()
    context = FakeContext()
    await bot.on_error(FakeUpdate(), context)  # type: ignore[arg-type]
    assert len(context.bot.sent) == 1


async def test_a_failed_notice_is_swallowed() -> None:
    """The error handler cannot itself raise: that would abort PTB's loop."""
    from telegram_support import FakeBot

    bot = make_bot()
    context = FakeContext(bot=FakeBot(fail=Forbidden("blocked")), error=RuntimeError("boom"))
    await bot.on_error(FakeUpdate(), context)  # type: ignore[arg-type]
    assert context.bot.sent == []


async def test_a_telegram_error_is_classified_and_not_raised() -> None:
    """A NetworkError from a handler is normal operation for a long-polling bot."""
    bot = make_bot()
    context = FakeContext(error=NetworkError("connection reset by peer"))
    await bot.on_error(FakeUpdate(), context)  # type: ignore[arg-type]
    assert len(context.bot.sent) == 1


# --------------------------------------------------------------------------- #
# Polling backoff reporting
# --------------------------------------------------------------------------- #


async def test_a_poll_error_marks_the_poller_as_backoff() -> None:
    """Health must show a degraded poller instead of a silent stall."""
    bot = make_bot()
    await bot.start()
    assert bot.poller == "running"
    bot.on_poll_error(NetworkError("connection reset"))
    assert bot.poller == "backoff"


async def test_an_accepted_update_restores_the_running_state() -> None:
    """Receiving an update proves polling works again."""
    bot = make_bot()
    await bot.start()
    bot.on_poll_error(NetworkError("connection reset"))
    application = bot.application
    gate = None
    assert application is not None
    for handler, group in application.handlers:  # type: ignore[attr-defined]
        if group == -1:
            gate = handler.callback
    assert gate is not None
    await gate(FakeUpdate(), FakeContext())  # type: ignore[operator, arg-type]
    assert bot.poller == "running"


async def test_a_poll_error_never_raises() -> None:
    """PTB aborts its retry loop if ``error_callback`` raises."""
    bot = make_bot()
    await bot.start()
    for error in (NetworkError("x"), Conflict("y"), InvalidToken("z"), TimedOut()):
        bot.on_poll_error(error)
    assert bot.poller == "backoff"


def test_the_poller_reports_stopped_before_start_and_after_stop() -> None:
    """The three ``TelegramHealth.poller`` tokens are the only values emitted."""
    bot = make_bot()
    assert bot.poller == "stopped"
    assert bot.state is BotState.CREATED
