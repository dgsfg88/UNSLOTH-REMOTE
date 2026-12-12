"""``/settings``: the real Telegram settings, plain text, no secret and no id (P3-2)."""

from __future__ import annotations

import re
from typing import Any

import pytest
from telegram_support import (
    BOT_TOKEN,
    OTHER_ID,
    OWNER_CHAT_ID,
    OWNER_ID,
    FakeApplication,
    FakeContext,
    FakeUpdate,
    telegram_settings,
)

from unsloth_remote.telegram.bot import TelegramBot
from unsloth_remote.telegram.commands import (
    accepted_user_count,
    make_settings_handler,
    settings_text,
)

pytestmark = pytest.mark.unit

_TOKEN_SHAPE_RE = re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,}")
_SECRET_SHAPES = ("sk-", "urg_", "Bearer ")


def make_bot(**overrides: Any) -> TelegramBot:
    """Build an unstarted transport over a valid ``telegram`` section (no I/O)."""
    return TelegramBot(
        telegram_settings(**overrides),
        application_factory=lambda _settings: FakeApplication(),
    )


def render(**overrides: Any) -> str:
    """Render ``/settings`` as the running transport would, with a live poller."""
    bot = make_bot(**overrides)
    return settings_text(bot.settings, bot.access, poller="running")


# --------------------------------------------------------------------------- #
# Field-by-field rendering
# --------------------------------------------------------------------------- #


def test_every_rendered_field_is_the_configured_one() -> None:
    """The values come from the settings snapshot, not from renderer defaults."""
    text = render(message_chunk_chars=1234, edit_interval_ms=750, update_dedupe_ttl_s=90)
    lines = text.splitlines()
    assert lines[0] == "Unsloth Remote Telegram settings"
    assert "enabled: yes" in lines
    assert "polling: long polling (running)" in lines
    assert "owner configured: yes" in lines
    assert "allowed users: 1 (owner only)" in lines
    assert "message chunk: 1234 characters" in lines
    assert "edit interval: 750 ms" in lines
    assert "update dedupe TTL: 90 s" in lines
    assert "webhook: none (long polling only)" in lines
    # The header plus exactly the eight documented fields: nothing invented.
    assert len(lines) == 9


def test_a_disabled_transport_says_so() -> None:
    """``enabled`` is reported as configured, not as assumed."""
    assert "enabled: no" in render(enabled=False)


def test_a_missing_poller_state_still_says_long_polling() -> None:
    """``/settings`` must work before a polling state exists."""
    bot = make_bot()
    text = settings_text(bot.settings, bot.access)
    assert "polling: long polling" in text
    assert "long polling (" not in text


def test_the_polling_state_reflects_the_transport() -> None:
    """A built-but-unstarted transport reports ``stopped``; it never claims ``running``."""
    bot = make_bot()
    text = settings_text(bot.settings, bot.access, poller=bot.poller)
    assert "polling: long polling (stopped)" in text


def test_an_unset_owner_is_reported_as_not_configured() -> None:
    """No owner is ``no``, never a fabricated id or a guessed count."""
    bot = make_bot(owner_user_id=None, owner_chat_id=None, allowed_user_ids=[])
    text = settings_text(bot.settings, bot.access, poller="running")
    assert "owner configured: no" in text
    assert "allowed users: 0 (owner only)" in text
    assert accepted_user_count(bot.access) == 0


def test_the_allowed_user_count_ignores_an_inert_extra_list() -> None:
    """With multi-user off, a stale ``allowed_user_ids`` list does not become a count."""
    bot = make_bot(allowed_user_ids=[OWNER_ID, OTHER_ID, OTHER_ID + 1])
    assert "allowed users: 1 (owner only)" in settings_text(bot.settings, bot.access)


def test_multiple_users_are_counted_once_each() -> None:
    """With multi-user on, the count is the owner plus the distinct allowlist entries."""
    bot = make_bot(allowed_user_ids=[OWNER_ID, OTHER_ID, OTHER_ID], allow_multiple_users=True)
    assert accepted_user_count(bot.access) == 2
    assert "allowed users: 2 (multiple users enabled)" in settings_text(bot.settings, bot.access)


def test_a_configured_webhook_is_reported_without_its_url() -> None:
    """Config refuses a webhook, but the renderer must never leak one either."""
    text = render(webhook_url="https://example.invalid/hook?token=" + BOT_TOKEN)
    assert "webhook: set, refused (long polling only)" in text
    assert "example.invalid" not in text
    assert "https://" not in text


# --------------------------------------------------------------------------- #
# Hygiene: no secret, no id
# --------------------------------------------------------------------------- #


def test_settings_never_contains_the_token_or_any_user_id() -> None:
    """The message is safe to screenshot: booleans, counts and fixed sentences only."""
    text = render(allowed_user_ids=[OWNER_ID, OTHER_ID], allow_multiple_users=True)
    assert BOT_TOKEN not in text
    assert _TOKEN_SHAPE_RE.search(text) is None
    for secret_shape in _SECRET_SHAPES:
        assert secret_shape not in text
    assert str(OWNER_ID) not in text
    assert str(OWNER_CHAT_ID) not in text
    assert str(OTHER_ID) not in text


def test_settings_does_not_print_a_chat_id_or_a_path() -> None:
    """No id field, no filesystem path, no URL: the renderer has no such input."""
    text = render()
    assert "\\" not in text
    assert "C:" not in text
    assert "chat_id" not in text
    assert "token" not in text


# --------------------------------------------------------------------------- #
# Handler
# --------------------------------------------------------------------------- #


async def test_the_handler_sends_plain_text_to_the_chat() -> None:
    """One message, plain text, previews off — and never a secret (§4.8.7 L-4)."""
    bot = make_bot()
    handler = make_settings_handler(bot.settings, bot.access, poller_state=lambda: "running")
    context = FakeContext()
    await handler(FakeUpdate(), context)  # type: ignore[arg-type]
    [sent] = context.bot.sent
    assert sent["chat_id"] == OWNER_CHAT_ID
    assert sent["parse_mode"] is None
    assert sent["disable_web_page_preview"] is True
    assert "Unsloth Remote Telegram settings" in sent["text"]
    assert BOT_TOKEN not in sent["text"]


async def test_a_raising_poller_state_only_drops_the_suffix() -> None:
    """A broken diagnostic label cannot fail the reply or leak its message."""

    def boom() -> str:
        raise RuntimeError("poller exploded")

    bot = make_bot()
    handler = make_settings_handler(bot.settings, bot.access, poller_state=boom)
    context = FakeContext()
    await handler(FakeUpdate(), context)  # type: ignore[arg-type]
    [text] = context.bot.texts
    assert "polling: long polling" in text
    assert "exploded" not in text


async def test_an_update_without_a_chat_is_not_answered() -> None:
    """There is nowhere to reply; the handler must not raise."""
    bot = make_bot()
    handler = make_settings_handler(bot.settings, bot.access)
    context = FakeContext()
    await handler(FakeUpdate(chat_id=None), context)  # type: ignore[arg-type]
    assert context.bot.sent == []


async def test_a_stranger_is_refused_before_the_settings_are_rendered() -> None:
    """The command wrapper's allowlist re-check runs first (§4.1); no config leaks."""
    from telegram.ext import ApplicationHandlerStop

    from unsloth_remote.telegram.commands import REFUSAL_TEXT

    bot = make_bot()
    guarded = bot._guarded(  # noqa: SLF001 - the wrapper the transport registers
        make_settings_handler(bot.settings, bot.access)
    )
    context = FakeContext()
    with pytest.raises(ApplicationHandlerStop):
        await guarded(
            FakeUpdate(user_id=OTHER_ID, chat_id=OTHER_ID),  # type: ignore[arg-type]
            context,  # type: ignore[arg-type]
        )
    assert context.bot.texts == [REFUSAL_TEXT]
    assert "Unsloth Remote Telegram settings" not in context.bot.texts
