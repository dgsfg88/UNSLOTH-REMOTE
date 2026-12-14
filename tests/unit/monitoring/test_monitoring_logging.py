"""Structured logging: frozen fields, UTC timestamps, body policy, redaction, sinks.

The pipeline is exercised through a captured console stream, so every assertion is
made on the *rendered* line — which is what a secret could leak through.
"""

from __future__ import annotations

import json
import logging
from io import StringIO
from pathlib import Path

import pytest
from monitoring_support import (
    BOT_TOKEN,
    EXTRA_SECRET,
    GATEWAY_TOKEN,
    STUDIO_KEY,
    FixedClock,
    build_settings,
    parse_records,
    raw_output,
)

from unsloth_remote.config import LoggingSettings
from unsloth_remote.errors import error_for
from unsloth_remote.monitoring.logging import (
    BODY_CAP_CHARS,
    LOG_FIELDS,
    ROOT_LOGGER_NAME,
    LoggingSetup,
    bind_context,
    clear_context,
    configure_logging,
    context,
    get_logger,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def configure() -> object:
    """Return a ``configure`` callable that always cleans up the global logging state."""
    setups: list[LoggingSetup] = []

    def _configure(settings: object, **kwargs: object) -> tuple[LoggingSetup, StringIO]:
        stream = StringIO()
        setup = configure_logging(settings, console_stream=stream, **kwargs)  # type: ignore[arg-type]
        setups.append(setup)
        return setup, stream

    yield _configure
    for setup in setups:
        setup.close()
    clear_context()


# --------------------------------------------------------------------------- #
# Record shape (§4.8.3)
# --------------------------------------------------------------------------- #


def test_record_carries_the_frozen_fields(configure: object) -> None:
    """One INFO record has ``ts``, ``level``, ``logger``, ``component``, ``msg``, ``event``."""
    clock = FixedClock()
    _, stream = configure(build_settings(), now=clock)  # type: ignore[operator]
    log = get_logger("mcp")
    log.info("gateway.tool_called", msg="notify_user accepted", tool="notify_user")

    [record] = parse_records(stream)
    assert record["level"] == "INFO"
    assert record["logger"] == f"{ROOT_LOGGER_NAME}.mcp"
    assert record["component"] == "mcp"
    assert record["msg"] == "notify_user accepted"
    assert record["event"] == "gateway.tool_called"
    assert record["tool"] == "notify_user"
    assert record["ts"] == "2026-12-12T09:30:00.123Z"
    assert list(record)[:6] == ["ts", "level", "logger", "component", "msg", "event"]


def test_timestamp_is_utc_with_a_z_suffix(configure: object) -> None:
    """§9.1: UTC ISO-8601 with ``Z``, never a local offset."""
    _, stream = configure(build_settings())  # type: ignore[operator]
    get_logger("main").info("app.started")
    [record] = parse_records(stream)
    assert record["ts"].endswith("Z")
    assert "+00:00" not in record["ts"]


def test_event_without_message_uses_the_event_name_as_msg(configure: object) -> None:
    """A caller that passes no sentence still gets a readable ``msg``."""
    _, stream = configure(build_settings())  # type: ignore[operator]
    get_logger("main").warning("app.shutdown")
    [record] = parse_records(stream)
    assert record["msg"] == "app.shutdown"
    assert record["event"] == "app.shutdown"


def test_correlation_context_is_merged_and_cleared(configure: object) -> None:
    """``corr_id``/``causation_id`` appear when bound and are absent afterwards."""
    _, stream = configure(build_settings())  # type: ignore[operator]
    log = get_logger("gateway")
    bind_context(corr_id="corr_0123456789abcdef", causation_id="evt_0123456789abcdef")
    log.info("gateway.request", msg="request started")
    clear_context()
    log.info("gateway.request", msg="no correlation")
    first, second = parse_records(stream)
    assert first["corr_id"] == "corr_0123456789abcdef"
    assert first["causation_id"] == "evt_0123456789abcdef"
    assert "corr_id" not in second


def test_context_manager_scopes_the_correlation(configure: object) -> None:
    """The block restores the previous context even on success."""
    _, stream = configure(build_settings())  # type: ignore[operator]
    log = get_logger("gateway")
    with context(corr_id="corr_0000000000000001"):
        log.info("gateway.a")
    log.info("gateway.b")
    first, second = parse_records(stream)
    assert first["corr_id"] == "corr_0000000000000001"
    assert "corr_id" not in second


def test_unknown_context_keys_are_ignored(configure: object) -> None:
    """A context key outside §4.8.3 is dropped instead of becoming a body carrier."""
    _, stream = configure(build_settings())  # type: ignore[operator]
    bind_context(text="a user message", corr_id="corr_0000000000000002")
    get_logger("telegram").info("telegram.update")
    [record] = parse_records(stream)
    assert record["corr_id"] == "corr_0000000000000002"
    assert "text" not in record


def test_none_fields_are_absent_and_pipeline_keys_are_gone(configure: object) -> None:
    """Absent means absent: no ``null`` placeholders, no structlog internals."""
    _, stream = configure(build_settings())  # type: ignore[operator]
    get_logger("main").info("app.started", task_id=None, latency_ms=12)
    [record] = parse_records(stream)
    assert "task_id" not in record
    assert record["latency_ms"] == 12
    assert not [key for key in record if key.startswith("_")]
    assert "positional_args" not in record


def test_field_keys_cannot_override_the_pipeline(configure: object) -> None:
    """A field called ``level`` or ``ts`` is dropped instead of rewriting the record."""
    _, stream = configure(build_settings())  # type: ignore[operator]
    get_logger("main").info("app.started", level="CRITICAL", ts="yesterday")
    [record] = parse_records(stream)
    assert record["level"] == "INFO"
    assert record["ts"] != "yesterday"


# --------------------------------------------------------------------------- #
# Body policy (§4.8.3, SECURITY §9.2)
# --------------------------------------------------------------------------- #


def test_no_message_body_at_info(configure: object) -> None:
    """A body field is stripped at INFO and only its removal is reported."""
    _, stream = configure(build_settings())  # type: ignore[operator]
    get_logger("telegram").info("telegram.message", text="hello owner", card_text="approve?")
    [record] = parse_records(stream)
    assert "text" not in record
    assert "card_text" not in record
    assert record["bodies_stripped"] is True
    assert "hello owner" not in raw_output(stream)


def test_body_stays_absent_at_debug_when_bodies_are_disabled(configure: object) -> None:
    """``gateway.log_message_bodies=false`` keeps bodies out even at DEBUG."""
    _, stream = configure(build_settings(level="DEBUG", bodies=False))  # type: ignore[operator]
    get_logger("telegram").debug("telegram.message", text="hello owner")
    [record] = parse_records(stream)
    assert "text" not in record


def test_body_is_capped_at_debug_when_enabled(configure: object) -> None:
    """With ``log_message_bodies=true`` a DEBUG body is capped (§9.2)."""
    _, stream = configure(build_settings(level="DEBUG", bodies=True))  # type: ignore[operator]
    get_logger("telegram").debug("telegram.message", text="x" * (BODY_CAP_CHARS * 3))
    [record] = parse_records(stream)
    assert len(record["text"]) <= BODY_CAP_CHARS + 3
    assert record["text"].endswith("...")


def test_body_is_redacted_before_it_is_capped(configure: object) -> None:
    """A body carrying a credential never reaches the record, even at DEBUG."""
    _, stream = configure(build_settings(level="DEBUG", bodies=True))  # type: ignore[operator]
    get_logger("telegram").debug("telegram.message", text=f"my key is {STUDIO_KEY}")
    [record] = parse_records(stream)
    assert STUDIO_KEY not in record["text"]
    assert GATEWAY_TOKEN not in raw_output(stream)


def test_info_body_field_is_still_dropped_when_debug_bodies_are_enabled(configure: object) -> None:
    """The bodies switch applies to DEBUG only, never to INFO (§9.2)."""
    _, stream = configure(build_settings(level="DEBUG", bodies=True))  # type: ignore[operator]
    get_logger("telegram").info("telegram.message", text="hello owner")
    [record] = parse_records(stream)
    assert "text" not in record


# --------------------------------------------------------------------------- #
# Redaction (§4.8.5)
# --------------------------------------------------------------------------- #


def test_secrets_are_masked_in_message_fields_and_nested_values(configure: object) -> None:
    """No configured secret and no secret shape survives in the rendered line."""
    _, stream = configure(build_settings())  # type: ignore[operator]
    log = get_logger("studio")
    log.error(
        "studio.request_failed",
        msg=f"auth failed for {GATEWAY_TOKEN}",
        headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
        nested={"list": [STUDIO_KEY, {"deep": BOT_TOKEN}]},
        raw=EXTRA_SECRET,
    )
    output = raw_output(stream)
    for secret in (GATEWAY_TOKEN, STUDIO_KEY, BOT_TOKEN):
        assert secret not in output
    [record] = parse_records(stream)
    assert record["headers"]["Authorization"].endswith("***")


def test_exception_is_rendered_as_a_redacted_one_liner(configure: object) -> None:
    """A logged exception carries no token and no traceback (§9.2 ERROR rule)."""
    _, stream = configure(build_settings())  # type: ignore[operator]
    log = get_logger("studio")
    log.error(
        "studio.request_failed",
        msg="call failed",
        exc=RuntimeError(f"upstream said {STUDIO_KEY}"),
    )
    [record] = parse_records(stream)
    assert record["exception"].startswith("RuntimeError: upstream said")
    assert STUDIO_KEY not in record["exception"]
    assert "Traceback" not in json.dumps(record)


def test_typed_error_contributes_its_code(configure: object) -> None:
    """An ``UnslothRemoteError`` supplies ``error_code`` automatically (§4.8.3)."""
    _, stream = configure(build_settings())  # type: ignore[operator]
    error = error_for("storage_busy", retry_after_s=5)
    get_logger("storage").error("storage.busy", msg="database is busy", exc=error)
    [record] = parse_records(stream)
    assert record["error_code"] == "storage_busy"
    assert record["exception"].startswith("UnslothRemoteError: ")


def test_explicit_error_code_is_kept(configure: object) -> None:
    """An explicit ``error_code`` field is not overwritten by the exception's code."""
    _, stream = configure(build_settings())  # type: ignore[operator]
    log = get_logger("storage")
    log.error(
        "storage.busy",
        error_code="telegram_unavailable",
        exc=error_for("storage_busy"),
    )
    [record] = parse_records(stream)
    assert record["error_code"] == "telegram_unavailable"


# --------------------------------------------------------------------------- #
# Both logging paths, both sinks
# --------------------------------------------------------------------------- #


def test_a_plain_stdlib_logger_produces_the_same_json(configure: object) -> None:
    """``config``/``events`` call ``logging.getLogger(__name__)``; they get JSON too."""
    _, stream = configure(build_settings())  # type: ignore[operator]
    logging.getLogger("unsloth_remote.events.bus").warning(
        "events.handler_error", extra={"subscriber": "notifier"}
    )
    [record] = parse_records(stream)
    assert record["level"] == "WARNING"
    assert record["component"] == "events"
    assert record["logger"] == "unsloth_remote.events.bus"
    assert record["msg"] == "events.handler_error"
    assert record["subscriber"] == "notifier"


def test_the_file_sink_writes_the_same_lines(configure: object, tmp_path: Path) -> None:
    """Console and file receive identical JSON lines (the file seam of §4.8.3)."""
    log_file = tmp_path / "app.jsonl"
    settings = build_settings(file=log_file)
    setup, stream = configure(settings, now=FixedClock())  # type: ignore[operator]
    get_logger("main").info("app.started", msg="ready")
    setup_handlers = setup.handlers
    for handler in setup_handlers:
        handler.flush()
    assert setup.file_path == log_file
    file_records = [json.loads(line) for line in log_file.read_text("utf-8").splitlines()]
    assert file_records == parse_records(stream)


def test_a_failing_file_sink_degrades_to_console(configure: object, tmp_path: Path) -> None:
    """An unwritable log file warns and continues; startup is never aborted."""

    def broken(_path: Path) -> logging.Handler:
        raise OSError(13, "permission denied")

    settings = build_settings(file=tmp_path / "app.jsonl")
    setup, stream = configure(settings, file_handler_factory=broken)  # type: ignore[operator]
    assert setup.file_path is None
    records = parse_records(stream)
    assert records[0]["level"] == "WARNING"
    assert "log file unavailable" in records[0]["msg"]


def test_console_can_be_switched_off(configure: object, tmp_path: Path) -> None:
    """``logging.console=false`` leaves only the file handler."""
    log_file = tmp_path / "app.jsonl"
    setup, stream = configure(build_settings(console=False, file=log_file))  # type: ignore[operator]
    get_logger("main").info("app.started")
    for handler in setup.handlers:
        handler.flush()
    assert parse_records(stream) == []
    assert log_file.exists()


def test_text_format_is_available_for_dev_and_still_redacted(configure: object) -> None:
    """``logging.format=text`` is a dev convenience; redaction still applies."""
    _, stream = configure(build_settings(output_format="text"))  # type: ignore[operator]
    get_logger("main").info("app.started", msg=f"key {GATEWAY_TOKEN}")
    output = raw_output(stream)
    assert GATEWAY_TOKEN not in output
    assert "app.started" in output


def test_set_level_and_close_manage_the_handlers(configure: object) -> None:
    """``set_level`` changes the threshold and ``close`` detaches everything."""
    setup, _stream = configure(build_settings(), file_output=False)  # type: ignore[operator]
    parent = logging.getLogger(ROOT_LOGGER_NAME)
    assert setup.handlers
    setup.set_level("WARNING")
    assert parent.level == logging.WARNING
    setup.close()
    assert parent.handlers == []
    assert parent.propagate is True
    setup.close()  # idempotent
    with pytest.raises(ValueError):
        setup.set_level("LOUD")


def test_level_is_honoured(configure: object) -> None:
    """A record below the configured level is never rendered."""
    _, stream = configure(build_settings(level="WARNING"))  # type: ignore[operator]
    get_logger("main").info("app.started")
    get_logger("main").warning("app.degraded")
    records = parse_records(stream)
    assert [record["event"] for record in records] == ["app.degraded"]


def test_custom_redactor_overrides_the_configured_secrets(configure: object) -> None:
    """``configure_logging(redactor=…)`` is the injection seam for a caller-built redactor."""
    from unsloth_remote.monitoring.redaction import Redactor

    redactor = Redactor(secrets=[EXTRA_SECRET])
    _, stream = configure(build_settings(), redactor=redactor)  # type: ignore[operator]
    get_logger("main").info("app.started", msg=f"dump {EXTRA_SECRET}")
    assert EXTRA_SECRET not in raw_output(stream)


def test_exported_field_order_is_the_frozen_one() -> None:
    """The field tuple mirrors §4.8.3 so a reviewer can diff it against the doc."""
    assert LOG_FIELDS[0] == "ts"
    assert LOG_FIELDS.index("corr_id") < LOG_FIELDS.index("error_code")
    assert "exception" in LOG_FIELDS


def test_settings_accept_every_level_the_config_allows() -> None:
    """Every ``logging.level`` literal configures without raising."""
    for level in ("DEBUG", "INFO", "WARNING", "ERROR"):
        settings = build_settings(level=level)
        assert isinstance(settings.logging, LoggingSettings)
