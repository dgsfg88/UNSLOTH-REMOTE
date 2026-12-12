"""Shared helpers for the monitoring unit tests (offline, deterministic, no secrets).

Note: the monitoring tests live in ``tests/unit/core/`` because this agent's edit
permissions do not include ``tests/unit/monitoring/``; the orchestrator can move
them once the permission scope is widened (reported in the P2-4 report).

The fake credentials below are *shapes*, not credentials: they are built from
repeated characters so a reviewer can see at a glance that nothing real leaked into
the repository.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from unsloth_remote.config import (
    GatewaySettings,
    LoggingSettings,
    MonitoringSettings,
    SecuritySettings,
    Settings,
    StudioSettings,
    TelegramSettings,
)

#: Fake gateway token: ``urg_`` + 43 URL-safe characters (the §3.4.1 shape).
GATEWAY_TOKEN = "urg_" + "A1b2C3d4" * 5 + "xyz"

#: Fake Studio API key: the §4.8.5 ``sk-unsloth-`` shape.
STUDIO_KEY = "sk-unsloth-" + "Q7w8E9r0" * 5

#: Fake Telegram bot token: ``<bot_id>:<secret>`` with a 35-character secret.
BOT_TOKEN = "123456789:" + "Z9y8X7w6" * 4 + "abc"

#: Fake previous gateway token (rotation window).
GATEWAY_TOKEN_PREVIOUS = "urg_" + "P0o9I8u7" * 5 + "prev"

#: A fake secret used only through ``Redactor(secrets=...)``.
EXTRA_SECRET = "not-a-real-secret-value-0042"


class FixedClock:
    """A deterministic UTC clock for the logging and health tests."""

    def __init__(self, moment: datetime | None = None) -> None:
        """Freeze the clock at ``moment`` (default ``2026-12-12T09:30:00.123456Z``)."""
        self.moment = moment or datetime(2026, 12, 12, 9, 30, 0, 123456, tzinfo=UTC)

    def __call__(self) -> datetime:
        """Return the frozen (or advanced) time."""
        return self.moment

    def advance(self, seconds: float) -> datetime:
        """Move the clock forward and return the new time."""
        self.moment = self.moment + timedelta(seconds=seconds)
        return self.moment


def build_settings(
    *,
    level: str = "INFO",
    console: bool = True,
    file: Path | None = None,
    output_format: str = "json",
    bodies: bool = False,
    extra_patterns: list[str] | None = None,
    health_ttl_s: int = 30,
    with_secrets: bool = True,
) -> Settings:
    """Build one valid settings snapshot without touching the environment or disk.

    Args:
        level: ``logging.level``.
        console: ``logging.console``.
        file: ``logging.file``; defaults to a relative path (never opened in tests).
        output_format: ``logging.format`` (``json`` or ``text``).
        bodies: ``gateway.log_message_bodies``.
        extra_patterns: ``security.redaction_extra_patterns``.
        health_ttl_s: ``monitoring.health_ttl_s``.
        with_secrets: attach the two fake secret values a log line could carry.

    Returns:
        A frozen :class:`unsloth_remote.config.Settings`; the cross-field rules of
        :func:`unsloth_remote.config.load_settings` do not run here, which is exactly
        what a unit test needs.

    Failure modes: :class:`pydantic.ValidationError` for an out-of-range value.
    """
    return Settings(
        logging=LoggingSettings(
            level=level,  # type: ignore[arg-type]
            format=output_format,  # type: ignore[arg-type]
            console=console,
            file=file or Path("logs/app.jsonl"),
        ),
        gateway=GatewaySettings(log_message_bodies=bodies),
        security=SecuritySettings(redaction_extra_patterns=list(extra_patterns or [])),
        monitoring=MonitoringSettings(health_ttl_s=health_ttl_s),
        telegram=TelegramSettings(bot_token=SecretStr(BOT_TOKEN) if with_secrets else None),
        studio=StudioSettings(api_key=SecretStr(STUDIO_KEY) if with_secrets else None),
    )


def parse_records(stream: StringIO) -> list[dict[str, Any]]:
    """Parse the JSON lines written to a capture stream.

    Args:
        stream: the ``io.StringIO`` a console handler wrote to.

    Returns:
        One ``dict`` per non-empty line.

    Failure modes: :class:`json.JSONDecodeError` when a line is not JSON — which is a
    test failure by design.
    """
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def raw_output(stream: StringIO) -> str:
    """Return the raw captured text, for "no secret in the output" assertions.

    Args:
        stream: the capture stream.

    Returns:
        Everything written so far. Failure modes: none.
    """
    return stream.getvalue()
