"""Third-party loggers cannot bypass redaction (task P8-2a).

The incident this guards against: an ``httpx`` INFO request line containing
``https://api.telegram.org/bot<token>/getUpdates`` reached the process stderr because
it belonged to the ``httpx`` logger, propagated to the root logger and never passed
through :class:`~unsloth_remote.monitoring.redaction.Redactor`.

Every token used here is the synthetic ``monitoring_support.BOT_TOKEN`` fixture; no
real credential appears in this file.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
from collections.abc import Callable, Iterator
from io import StringIO
from pathlib import Path

import pytest
from monitoring_support import BOT_TOKEN, FixedClock, build_settings, parse_records

from unsloth_remote.monitoring.logging import (
    GUARDED_LOGGER_NAMES,
    THIRD_PARTY_LOG_FLOOR,
    LoggingSetup,
    configure_logging,
    get_logger,
)

pytestmark = pytest.mark.unit

_TOKEN_URL = f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates"
_THIRD_PARTY_LOGGERS = ("httpx", "httpcore", "telegram", "telegram.ext")


@pytest.fixture
def configure() -> Iterator[Callable[..., tuple[LoggingSetup, StringIO]]]:
    """Install the real logging pipeline over a captured stream and always close it."""
    setups: list[LoggingSetup] = []

    def _configure(settings: object, **kwargs: object) -> tuple[LoggingSetup, StringIO]:
        stream = StringIO()
        setup = configure_logging(settings, console_stream=stream, **kwargs)  # type: ignore[arg-type]
        setups.append(setup)
        return setup, stream

    yield _configure
    for setup in reversed(setups):
        setup.close()


def _flush(setup: LoggingSetup) -> None:
    """Flush every handler so the file sink can be inspected immediately."""
    for handler in setup.handlers:
        handler.flush()


def test_httpx_info_request_url_never_reaches_console_or_file(
    configure: Callable[..., tuple[LoggingSetup, StringIO]], tmp_path: Path
) -> None:
    """A synthetic Telegram token in an httpx INFO URL is absent from both sinks."""
    log_file = tmp_path / "app.jsonl"
    setup, stream = configure(build_settings(file=log_file))
    logging.getLogger("httpx").info(
        'HTTP Request: %s %s "%s"',
        "POST",
        _TOKEN_URL,
        "HTTP/1.1 200 OK",
    )
    _flush(setup)

    assert BOT_TOKEN not in stream.getvalue()
    assert BOT_TOKEN not in log_file.read_text("utf-8")


@pytest.mark.parametrize("logger_name", _THIRD_PARTY_LOGGERS)
def test_every_guarded_logger_drops_the_token_at_info_and_redacts_above_warning(
    configure: Callable[..., tuple[LoggingSetup, StringIO]],
    tmp_path: Path,
    logger_name: str,
) -> None:
    """INFO is dropped; WARNING/ERROR are rendered only after ``Redactor.text``."""
    log_file = tmp_path / "app.jsonl"
    setup, stream = configure(build_settings(file=log_file))
    logger = logging.getLogger(logger_name)

    logger.info("GET %s", _TOKEN_URL)
    logger.warning("transport error for %s", _TOKEN_URL)
    try:
        raise RuntimeError(f"polling failed for {_TOKEN_URL}")
    except RuntimeError:
        logger.error("updater crashed", exc_info=True)
    _flush(setup)

    console_text = stream.getvalue()
    file_text = log_file.read_text("utf-8")
    for text in (console_text, file_text):
        assert BOT_TOKEN not in text
        assert "transport error for" in text
        assert "***" in text
        assert "updater crashed" in text
        assert "RuntimeError:" in text
        assert "Traceback" not in text
    # The INFO request line was dropped rather than rendered.
    records = parse_records(stream)
    assert not [record for record in records if record["level"] == "INFO"]
    assert [record["level"] for record in records] == ["WARNING", "ERROR"]


def test_own_structured_logs_and_ptb_polling_errors_still_work(
    configure: Callable[..., tuple[LoggingSetup, StringIO]],
) -> None:
    """The guard must not silence our own structured logger or PTB error records."""
    _, stream = configure(build_settings())
    get_logger("telegram").warning(
        "telegram.poll_error", error_code="telegram_unavailable", retryable=True
    )
    get_logger("telegram").error(
        "telegram.poll_failed",
        msg=f"token {BOT_TOKEN} rejected",
        error_code="telegram_unavailable",
        retryable=False,
    )
    records = parse_records(stream)
    assert [record["event"] for record in records] == [
        "telegram.poll_error",
        "telegram.poll_failed",
    ]
    assert records[0]["error_code"] == "telegram_unavailable"
    assert records[0]["retryable"] is True
    assert BOT_TOKEN not in stream.getvalue()
    assert "***" in records[1]["msg"]


def test_basic_config_after_setup_cannot_reenable_raw_httpx_output(
    configure: Callable[..., tuple[LoggingSetup, StringIO]],
) -> None:
    """A later ``logging.basicConfig()`` adds only a root handler; httpx never reaches it."""
    setup, stream = configure(build_settings())
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    raw_stderr = io.StringIO()
    try:
        root.handlers.clear()
        with contextlib.redirect_stderr(raw_stderr):
            logging.basicConfig(level=logging.DEBUG, format="%(message)s", force=True)
            logging.getLogger("httpx").info("GET %s", _TOKEN_URL)
            logging.getLogger("httpx").warning("transport error for %s", _TOKEN_URL)
        setup.handlers[0].flush()
        assert BOT_TOKEN not in raw_stderr.getvalue()
        assert BOT_TOKEN not in stream.getvalue()
    finally:
        root.handlers.clear()
        for handler in saved_handlers:
            root.addHandler(handler)
        root.setLevel(saved_level)


def test_configure_logging_is_idempotent_and_close_restores_third_party_loggers(
    configure: Callable[..., tuple[LoggingSetup, StringIO]],
) -> None:
    """Repeated setup does not stack guard handlers; close puts the logger back."""
    httpx_logger = logging.getLogger("httpx")
    original_level = httpx_logger.level
    original_propagate = httpx_logger.propagate
    original_handlers = list(httpx_logger.handlers)

    first, first_stream = configure(build_settings())
    second, second_stream = configure(build_settings())

    assert httpx_logger.propagate is False
    assert httpx_logger.level >= THIRD_PARTY_LOG_FLOOR
    # Only one NullHandler from the active setup plus the shared redacted handlers.
    assert len([h for h in httpx_logger.handlers if isinstance(h, logging.NullHandler)]) == 1
    assert len(httpx_logger.handlers) <= 1 + len(second.handlers)

    logging.getLogger("httpx").warning("second setup %s", _TOKEN_URL)
    second.handlers[0].flush()
    assert BOT_TOKEN not in second_stream.getvalue()
    assert first_stream.getvalue() == ""

    first.close()
    second.close()

    assert httpx_logger.propagate is original_propagate
    assert httpx_logger.level == original_level
    assert httpx_logger.handlers == original_handlers


def test_guarded_set_covers_the_documented_logger_names() -> None:
    """The guard list is the explicit P8-2a set, not inferred at runtime."""
    assert set(GUARDED_LOGGER_NAMES) == {
        "httpx",
        "httpcore",
        "telegram",
        "telegram.ext",
        "urllib3",
    }


def test_guarded_records_are_valid_json_on_both_sinks(
    configure: Callable[..., tuple[LoggingSetup, StringIO]], tmp_path: Path
) -> None:
    """A WARNING from a guarded logger follows the same JSON record shape."""
    log_file = tmp_path / "app.jsonl"
    setup, stream = configure(build_settings(file=log_file), now=FixedClock())
    logging.getLogger("httpcore").warning("connection failed for %s", _TOKEN_URL)
    _flush(setup)

    [record] = parse_records(stream)
    file_records = [json.loads(line) for line in log_file.read_text("utf-8").splitlines()]
    assert record == file_records[0]
    assert record["level"] == "WARNING"
    assert record["logger"] == "httpcore"
    assert record["component"] == "httpcore"
    assert BOT_TOKEN not in json.dumps(record)
    assert "***" in record["msg"]


def test_guard_prevents_last_resort_without_handlers(
    configure: Callable[..., tuple[LoggingSetup, StringIO]],
) -> None:
    """With both sinks off, the NullHandler still stops ``lastResort`` output."""
    _setup, stream = configure(build_settings(console=False), file_output=False)
    assert stream.getvalue() == ""
    raw_stderr = io.StringIO()
    with contextlib.redirect_stderr(raw_stderr):
        logging.getLogger("httpx").warning("token %s", _TOKEN_URL)
    assert stream.getvalue() == ""
    assert BOT_TOKEN not in raw_stderr.getvalue()


def test_guard_level_never_lowers_a_stricter_existing_level(
    configure: Callable[..., tuple[LoggingSetup, StringIO]],
) -> None:
    """An operator's deliberate ERROR floor on a third-party logger is preserved."""
    logger = logging.getLogger("urllib3")
    saved_level = logger.level
    try:
        logger.setLevel(logging.ERROR)
        setup, _stream = configure(build_settings())
        assert logger.level == logging.ERROR
        logger.warning("token %s", _TOKEN_URL)
        setup.close()
    finally:
        logger.setLevel(saved_level)
