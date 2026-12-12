"""The command registry: validation, availability and ``/help`` rendering (P3-2)."""

from __future__ import annotations

from typing import Any

import pytest
from telegram import Update

from unsloth_remote.telegram.registry import MAX_HELP_CHARS, CommandRegistry, CommandSpec

pytestmark = pytest.mark.unit


async def _handler(update: Update, context: Any) -> None:
    """A placeholder handler: the registry only checks that it is callable."""
    return None


def spec(
    name: str = "start", description: str = "confirm the bot is reachable", **extra: Any
) -> CommandSpec:
    """Build a spec with a valid default shape."""
    return CommandSpec(name=name, description=description, handler=_handler, **extra)


def registry_with(*specs: CommandSpec) -> CommandRegistry:
    """Build a registry containing ``specs`` in order."""
    registry = CommandRegistry()
    for item in specs:
        registry.register(item)
    return registry


# --------------------------------------------------------------------------- #
# CommandSpec validation
# --------------------------------------------------------------------------- #


def test_a_spec_exposes_its_command_and_help_line() -> None:
    """The slash is added for display only; the stored name carries it."""
    item = spec()
    assert item.command == "/start"
    assert item.help_line == "/start - confirm the bot is reachable"
    assert item.available is True


@pytest.mark.parametrize(
    "name",
    ["", "Start", "/start", "st art", "sta-rt", "1start", "start!", "a" * 33, "stàrt"],
)
def test_an_invalid_command_name_is_refused(name: str) -> None:
    """Only what ``setMyCommands`` accepts is registrable: lowercase, no slash."""
    with pytest.raises(ValueError, match="command name"):
        spec(name=name)


def test_the_longest_valid_name_is_accepted() -> None:
    """32 characters is the Bot API ceiling; it must not be rejected."""
    assert spec(name="a" + "b" * 31).name == "a" + "b" * 31


@pytest.mark.parametrize("description", ["", "   ", "two\nlines", "two\rlines"])
def test_a_description_must_be_one_non_empty_line(description: str) -> None:
    """``/help`` is one line per command, so a multi-line description is refused."""
    with pytest.raises(ValueError, match="description"):
        spec(description=description)


def test_a_non_callable_handler_is_refused() -> None:
    """A command without behaviour cannot be registered (no placeholders)."""
    with pytest.raises(TypeError, match="callable"):
        CommandSpec(name="start", description="x", handler="not callable")  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Registration
# --------------------------------------------------------------------------- #


def test_registration_order_is_the_help_order() -> None:
    """The table keeps its order; ``/help`` prints in that order."""
    registry = registry_with(
        spec("start", "confirm the bot is reachable"),
        spec("help", "list the available commands"),
        spec("status", "report core platform health"),
        spec("settings", "show the Telegram settings in use"),
    )
    assert registry.names == ("start", "help", "status", "settings")
    assert [line.split(" - ")[0] for line in registry.help_text().splitlines()[1:5]] == [
        "/start",
        "/help",
        "/status",
        "/settings",
    ]


def test_a_duplicate_command_is_refused() -> None:
    """A second ``/status`` cannot silently replace the first."""
    registry = registry_with(spec("status", "report core platform health"))
    with pytest.raises(ValueError, match="already registered"):
        registry.register(spec("status", "something else"))


def test_a_frozen_registry_refuses_registration() -> None:
    """After wiring, the table is closed so ``/help`` cannot advertise a dead command."""
    registry = registry_with(spec("start", "confirm the bot is reachable"))
    assert registry.frozen is False
    registry.freeze()
    assert registry.frozen is True
    with pytest.raises(RuntimeError, match="frozen"):
        registry.register(spec("late", "registered too late"))
    assert [item.name for item in registry.specs] == ["start"]


def test_get_accepts_a_name_with_or_without_the_slash() -> None:
    """Lookup is slash-tolerant; an unknown name is ``None``."""
    registry = registry_with(spec())
    assert registry.get("start") is registry.get("/start")
    assert registry.get("zork") is None
    assert "start" in registry
    assert "/start" in registry
    assert "zork" not in registry
    assert 42 not in registry


# --------------------------------------------------------------------------- #
# Availability
# --------------------------------------------------------------------------- #


def test_an_unavailable_spec_is_neither_listed_nor_offered() -> None:
    """``available=False`` is the only way a command can be held back, and ``/help``
    must then stay silent about it. No such spec exists in P3-2."""
    registry = registry_with(
        spec("start", "confirm the bot is reachable"),
        spec("future", "not implemented yet", available=False),
    )
    assert [item.name for item in registry.available] == ["start"]
    assert [item.name for item in registry.specs] == ["start", "future"]
    assert len(registry) == 1
    assert "/future" not in registry.help_text()


# --------------------------------------------------------------------------- #
# /help rendering
# --------------------------------------------------------------------------- #


def test_help_text_lists_one_line_per_command() -> None:
    """Each command appears exactly once, as ``/name - description``."""
    registry = registry_with(
        spec("start", "confirm the bot is reachable"),
        spec("help", "list the available commands"),
        spec("status", "report core platform health"),
        spec("settings", "show the Telegram settings in use"),
    )
    text = registry.help_text()
    assert text.splitlines()[0] == "Unsloth Remote commands"
    for item in registry.available:
        lines = [line for line in text.splitlines() if line.startswith(item.command + " ")]
        assert lines == [item.help_line]
    assert text.rstrip().endswith("Only allowlisted users are answered.")
    # Plain text only: no Markdown/HTML that a parse_mode could misread.
    for marker in ("*", "_", "`", "<b>", "["):
        assert marker not in text


def test_help_text_is_derived_from_the_registry_not_from_a_constant() -> None:
    """A command added by a later phase appears without touching any text constant."""
    small = registry_with(spec("start", "confirm the bot is reachable"))
    assert "/settings" not in small.help_text()

    larger = registry_with(
        spec("start", "confirm the bot is reachable"),
        spec("settings", "show the Telegram settings in use"),
    )
    assert "/settings - show the Telegram settings in use" in larger.help_text()


def test_help_text_mentions_no_command_outside_the_registry() -> None:
    """Future commands of P3/P4 are not advertised before they exist."""
    registry = registry_with(
        spec("start", "confirm the bot is reachable"),
        spec("help", "list the available commands"),
        spec("status", "report core platform health"),
        spec("settings", "show the Telegram settings in use"),
    )
    text = registry.help_text()
    for absent in (
        "/chat",
        "/model",
        "/models",
        "/agents",
        "/jobs",
        "/gpu",
        "/approve",
        "/pending",
        "/pause",
        "/resume",
    ):
        assert absent not in text


def test_help_text_of_an_empty_registry_says_so() -> None:
    """An empty table renders a fixed line instead of an empty message."""
    assert "No command is available." in CommandRegistry().help_text()


def test_help_text_is_capped_to_one_telegram_message() -> None:
    """A future long list still fits: the renderer truncates with a marker."""
    registry = registry_with(
        *(
            spec(f"command_{index:03d}", "a description that takes some room " * 3)
            for index in range(400)
        )
    )
    text = registry.help_text()
    assert len(text) <= MAX_HELP_CHARS
    assert text.endswith("(truncated)")
