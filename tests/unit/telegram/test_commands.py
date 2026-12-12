"""``/start``, ``/help`` and ``/status`` rendering (P3-1 requirement 4)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from telegram.error import Forbidden
from telegram_support import OWNER_CHAT_ID, FakeBot, FakeContext, FakeUpdate, snapshot

from unsloth_remote.monitoring.health import ComponentHealth, ComponentStatus, HealthSnapshot
from unsloth_remote.telegram.commands import (
    HELP_TEXT,
    MAX_STATUS_CHARS,
    START_TEXT,
    help_command,
    make_status_handler,
    reply,
    start_command,
    status_text,
)

pytestmark = pytest.mark.unit


async def test_start_sends_plain_text_to_the_chat() -> None:
    """The reply is plain text: no ``parse_mode`` and previews disabled (§4.8.7)."""
    context = FakeContext()
    await start_command(FakeUpdate(), context)  # type: ignore[arg-type]
    [sent] = context.bot.sent
    assert sent["chat_id"] == OWNER_CHAT_ID
    assert sent["text"] == START_TEXT
    assert sent["disable_web_page_preview"] is True
    assert sent["parse_mode"] is None


async def test_help_sends_the_command_list() -> None:
    """``/help`` lists exactly the commands of this phase."""
    context = FakeContext()
    await help_command(FakeUpdate(), context)  # type: ignore[arg-type]
    [sent] = context.bot.sent
    assert sent["text"] == HELP_TEXT
    for command in ("/start", "/help", "/status"):
        assert command in sent["text"]


async def test_an_update_without_a_chat_is_not_answered() -> None:
    """There is nowhere to reply; the handler must not raise."""
    context = FakeContext()
    await start_command(FakeUpdate(chat_id=None), context)  # type: ignore[arg-type]
    assert context.bot.sent == []


async def test_a_failed_send_is_reported_not_raised() -> None:
    """A Telegram failure is a normal outcome for the port (§4.2.8)."""
    bot = FakeBot(fail=Forbidden("bot was blocked"))
    assert await reply(FakeContext(bot), OWNER_CHAT_ID, "hello") is False  # type: ignore[arg-type]
    assert bot.sent == []


# --------------------------------------------------------------------------- #
# /status
# --------------------------------------------------------------------------- #


async def test_status_renders_the_injected_snapshot() -> None:
    """Every component of the snapshot appears; nothing is invented."""
    handler = make_status_handler(snapshot, poller_state=lambda: "running")
    context = FakeContext()
    await handler(FakeUpdate(), context)  # type: ignore[arg-type]
    [sent] = context.bot.sent
    text = sent["text"]
    assert text.startswith("Unsloth Remote status")
    assert "state: ok (ready=yes, live=yes)" in text
    assert "polling: running" in text
    for name in ("config", "storage", "events", "logging"):
        assert f"- {name}: ok" in text
    # Nothing outside the snapshot is claimed: no Studio, model or media state.
    assert "studio" not in text
    assert "model" not in text
    assert "media" not in text


async def test_status_accepts_an_async_health_probe() -> None:
    """``Runtime.health`` is a coroutine and must work the same way."""

    async def probe() -> HealthSnapshot:
        return snapshot()

    handler = make_status_handler(probe)
    context = FakeContext()
    await handler(FakeUpdate(), context)  # type: ignore[arg-type]
    assert "state: ok" in context.bot.texts[0]


async def test_status_without_a_health_source_says_so() -> None:
    """No probe means no status — never a fabricated one."""
    handler = make_status_handler(None)
    context = FakeContext()
    await handler(FakeUpdate(), context)  # type: ignore[arg-type]
    assert "no health source" in context.bot.texts[0]


async def test_status_reports_a_failing_probe_as_unavailable() -> None:
    """A probe error becomes one sentence, not a traceback or a wrong status."""

    def probe() -> HealthSnapshot:
        raise RuntimeError("connection refused: sk-unsloth-secret")

    handler = make_status_handler(probe)
    context = FakeContext()
    await handler(FakeUpdate(), context)  # type: ignore[arg-type]
    [text] = context.bot.texts
    assert "not available right now" in text
    assert "sk-unsloth" not in text
    assert "RuntimeError" not in text


async def test_status_times_out_a_hung_probe() -> None:
    """A stuck probe cannot hold the handler forever."""

    async def probe() -> HealthSnapshot:
        await asyncio.sleep(3600)
        return snapshot()

    handler = make_status_handler(probe, timeout_s=0.01)
    context = FakeContext()
    await handler(FakeUpdate(), context)  # type: ignore[arg-type]
    assert "not available right now" in context.bot.texts[0]


def test_status_text_includes_codes_and_staleness() -> None:
    """A degraded component is visible with its §4.4.2 code, never silently ok."""
    moment = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    degraded = ComponentHealth(
        name="storage",
        status=ComponentStatus.degraded,
        error_code="storage_busy",
        required=True,
        observed_at=moment,
        changed_at=moment,
        consecutive_failures=2,
        stale=True,
    )
    text = status_text(
        HealthSnapshot(
            components=(degraded,),
            status=ComponentStatus.degraded,
            ready=False,
            live=True,
            generated_at=moment,
            started_at=moment,
        )
    )
    assert "- storage: degraded (storage_busy) [stale]" in text
    assert "ready=no" in text


def test_status_text_is_capped_to_one_message() -> None:
    """Even a pathological component list stays inside the message budget."""
    moment = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    components = tuple(
        ComponentHealth(
            name=f"component-{index:04d}",
            status=ComponentStatus.ok,
            error_code=None,
            required=True,
            observed_at=moment,
            changed_at=moment,
            consecutive_failures=0,
        )
        for index in range(500)
    )
    text = status_text(
        HealthSnapshot(
            components=components,
            status=ComponentStatus.ok,
            ready=True,
            live=True,
            generated_at=moment,
        )
    )
    assert len(text) <= MAX_STATUS_CHARS
    assert text.endswith("(truncated)")


def test_status_text_reports_an_empty_registry() -> None:
    """A snapshot with no component is stated, not hidden."""
    moment = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    text = status_text(
        HealthSnapshot(
            components=(),
            status=ComponentStatus.unknown,
            ready=False,
            live=False,
            generated_at=moment,
        )
    )
    assert "components: none registered" in text
    assert "started:" not in text
