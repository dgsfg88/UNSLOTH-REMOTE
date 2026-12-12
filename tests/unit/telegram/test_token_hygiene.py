"""Token hygiene: no configuration secret may reach a log record or an error (SR-34)."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterator
from io import StringIO
from typing import Any

import pytest
from telegram.error import NetworkError
from telegram_support import (
    BOT_TOKEN,
    GATEWAY_TOKEN,
    OTHER_ID,
    STUDIO_KEY,
    FakeApplication,
    FakeContext,
    FakeUpdate,
    full_settings,
    telegram_settings,
)

from unsloth_remote.config import SECRET_TELEGRAM_BOT_TOKEN
from unsloth_remote.monitoring.logging import LoggingSetup, configure_logging
from unsloth_remote.telegram.bot import TelegramBot, build_application

pytestmark = pytest.mark.unit

_CORR_RE = re.compile(r"corr_[0-9a-f]{16}")
_TOKEN_SHAPE_RE = re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,}")


@pytest.fixture
def capture() -> Iterator[Callable[[], StringIO]]:
    """Install the real logging pipeline over a captured stream, and always close it."""
    setups: list[LoggingSetup] = []

    def _configure() -> StringIO:
        stream = StringIO()
        setups.append(configure_logging(full_settings(), console_stream=stream, file_output=False))
        return stream

    yield _configure
    for setup in setups:
        setup.close()


def make_bot(application: FakeApplication | None = None) -> TelegramBot:
    """Build a transport over a fake application."""
    return TelegramBot(
        telegram_settings(),
        application_factory=lambda _settings: application or FakeApplication(),
        shutdown_grace_s=0.5,
    )


def records(stream: StringIO) -> list[dict[str, Any]]:
    """Parse the captured JSON lines."""
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


async def test_the_bot_token_never_reaches_a_log_record(capture: Callable[[], StringIO]) -> None:
    """Startup logging, refusals and a token-bearing exception are all redacted."""
    stream = capture()
    bot = make_bot()

    await bot.start()
    bot.on_poll_error(NetworkError(f"connection failed for {BOT_TOKEN}"))
    await bot.on_error(
        FakeUpdate(),  # type: ignore[arg-type]
        FakeContext(error=RuntimeError(f"boom {BOT_TOKEN}")),  # type: ignore[arg-type]
    )
    await bot.stop()

    raw = stream.getvalue()
    assert BOT_TOKEN not in raw
    assert STUDIO_KEY not in raw
    assert GATEWAY_TOKEN not in raw
    assert "***" in raw
    assert _TOKEN_SHAPE_RE.search(raw) is None

    events = [record.get("event") for record in records(stream)]
    assert "telegram.started" in events
    assert "telegram.handler_failed" in events
    assert "telegram.stopped" in events


async def test_an_error_record_carries_a_code_and_a_correlation_id(
    capture: Callable[[], StringIO],
) -> None:
    """The operator gets ``error_code`` + ``corr_id``; the model gets neither."""
    stream = capture()
    bot = make_bot()
    await bot.on_error(
        FakeUpdate(),  # type: ignore[arg-type]
        FakeContext(error=RuntimeError("boom")),  # type: ignore[arg-type]
    )
    [record] = [item for item in records(stream) if item.get("event") == "telegram.handler_failed"]
    assert record["level"] == "ERROR"
    assert record["error_code"] == "internal"
    assert _CORR_RE.fullmatch(record["corr_id"]) is not None
    assert record["component"] == "telegram"
    # The exception is rendered as "<Class>: <message>", never a traceback, and the
    # record carries no message body (§4.8.3).
    assert record["exception"].startswith("RuntimeError:")
    for body_field in ("text", "message_text", "content", "body", "prompt"):
        assert body_field not in record


async def test_a_startup_record_does_not_carry_the_token_field(
    capture: Callable[[], StringIO],
) -> None:
    """``telegram.started`` reports counts and limits, never the secret."""
    stream = capture()
    bot = make_bot()
    await bot.start()
    [record] = [item for item in records(stream) if item.get("event") == "telegram.started"]
    assert "bot_token" not in record
    assert "token" not in record
    assert record["poll_timeout_s"] == 25
    assert record["dedupe_ttl_s"] == 600
    assert record["allow_multiple_users"] is False


async def test_an_unknown_user_logs_the_id_and_no_message_body(
    capture: Callable[[], StringIO],
) -> None:
    """SR-10: ids and decisions only; message content never reaches INFO."""
    stream = capture()
    bot = make_bot()
    from telegram.ext import ApplicationHandlerStop

    application = bot.build()
    gate = next(
        handler.callback
        for handler, group in application.handlers
        if group == -1  # type: ignore[attr-defined]
    )
    with pytest.raises(ApplicationHandlerStop):
        await gate(
            FakeUpdate(user_id=OTHER_ID, chat_id=OTHER_ID),  # type: ignore[arg-type]
            FakeContext(),  # type: ignore[arg-type]
        )
    [record] = [item for item in records(stream) if item.get("event") == "telegram.unknown_user"]
    assert record["user_id"] == OTHER_ID
    for body_field in ("text", "message_text", "content", "body", "prompt"):
        assert body_field not in record


def test_the_token_is_masked_in_every_rendering_of_the_settings() -> None:
    """``repr``/``str``/``redacted_dump`` never echo a secret value."""
    settings = full_settings()
    for rendered in (repr(settings), str(settings), json.dumps(settings.redacted_dump())):
        assert BOT_TOKEN not in rendered
        assert STUDIO_KEY not in rendered
        assert GATEWAY_TOKEN not in rendered


def test_the_bot_repr_does_not_contain_the_token() -> None:
    """A debugging ``repr(bot)`` must be safe to paste into an issue."""
    bot = make_bot()
    assert BOT_TOKEN not in repr(bot)
    assert BOT_TOKEN not in str(bot)


def test_the_library_debug_url_is_never_emitted(caplog: Any) -> None:
    """PTB logs the base URL (with the token) at DEBUG; the transport silences it."""
    library = logging.getLogger("telegram")
    previous = library.level
    library.setLevel(logging.DEBUG)
    try:
        build_application(telegram_settings())
        assert library.level == logging.WARNING
        with caplog.at_level(logging.DEBUG):
            logging.getLogger("telegram.Bot").debug(
                "Set Bot API URL: %s", f"https://api.telegram.org/bot{BOT_TOKEN}"
            )
        assert BOT_TOKEN not in caplog.text
    finally:
        library.setLevel(previous)


def test_a_deliberate_error_floor_is_not_lowered() -> None:
    """A deployment that already silenced PTB keeps its choice."""
    library = logging.getLogger("telegram")
    previous = library.level
    library.setLevel(logging.ERROR)
    try:
        build_application(telegram_settings())
        assert library.level == logging.ERROR
    finally:
        library.setLevel(previous)


def test_the_builder_does_not_log_the_token(capture: Callable[[], StringIO]) -> None:
    """Building the application is silent; the token only reaches PTB."""
    stream = capture()
    application = build_application(telegram_settings())
    assert application is not None
    assert BOT_TOKEN not in stream.getvalue()


def test_a_missing_token_error_names_the_source_not_the_value() -> None:
    """The ``config_secret_missing`` error names the environment variable only."""
    from unsloth_remote.config import ConfigError

    with pytest.raises(ConfigError) as caught:
        build_application(telegram_settings(bot_token=None))
    rendered = str(caught.value) + repr(caught.value) + caught.value.user_message
    assert SECRET_TELEGRAM_BOT_TOKEN in rendered
    assert BOT_TOKEN not in rendered
