"""The command registry: one :class:`CommandSpec` per command the bot really has.

Task P3-2 replaces the growing ``if/elif`` of a command dispatcher with an explicit
table. A command exists only if its backend exists: the transport
(:mod:`unsloth_remote.telegram.bot`) registers exactly the handlers that are
implemented today, and ``/help`` renders whatever is in the registry. A later phase
that adds ``/chat``, ``/approve`` or ``/gpu`` adds its own spec then; a "not
implemented" placeholder cannot be registered because a spec without a handler cannot
be built.

``available`` is the same rule read backwards: a spec constructed with
``available=False`` is neither listed in ``/help`` nor registered as a handler, so a
future phase can ship a command ahead of its backend switch. No such spec exists in
P3-2 — every command of this phase is available, and a test asserts it.

``/help`` rendering lives here because it depends on nothing but the registry: plain
text (``docs/INTERFACES.md`` §4.8.7 — no ``parse_mode``, no auto-linking, previews off
at the send site), one ``"/name - description"`` line per command, capped so a future
long list still fits one Telegram message.

Nothing here performs I/O, touches the Bot API, or stores user data.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Coroutine, Iterator
from dataclasses import dataclass
from typing import Any, Final

from telegram import Update
from telegram.ext import ContextTypes

__all__ = [
    "COMMAND_NAME_PATTERN",
    "MAX_HELP_CHARS",
    "CommandRegistry",
    "CommandSpec",
    "HandlerCallback",
]

#: Handler signature accepted by ``python-telegram-bot`` 22.x.
HandlerCallback = Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, None]]

#: A command name as the Bot API accepts it in ``setMyCommands``: lowercase ASCII,
#: digits and underscore, 1–32 characters, never a leading digit or a ``/``. The name
#: is stored **without** the slash; :attr:`CommandSpec.command` adds it for display.
COMMAND_NAME_PATTERN: Final[str] = r"[a-z][a-z0-9_]{0,31}"

#: A rendered ``/help`` must fit one Telegram message with headroom (4096 is the Bot
#: API ceiling; ``telegram.message_chunk_chars`` defaults to 4000 for the same reason).
MAX_HELP_CHARS: Final[int] = 3500

_COMMAND_NAME_RE: Final[re.Pattern[str]] = re.compile(COMMAND_NAME_PATTERN)

_HELP_HEADER: Final[str] = "Unsloth Remote commands"
_HELP_EMPTY: Final[str] = "No command is available."
_HELP_FOOTER: Final[str] = "Only allowlisted users are answered."
_TRUNCATED_SUFFIX: Final[str] = "\n(truncated)"


@dataclass(frozen=True, slots=True)
class CommandSpec:
    """One registered command: its name, its one-line description and its handler.

    Args:
        name: the command name without the slash (``"status"``), lowercase ASCII per
            :data:`COMMAND_NAME_PATTERN`.
        description: one short line for ``/help``; no newline, no trailing period is
            required and none is added.
        handler: the ``python-telegram-bot`` callback that serves the command. The
            transport wraps it with the allowlist re-check before registration.
        available: whether the command is offered (``/help``) and registered. Always
            ``True`` in P3-2; see the module docstring.

    The spec is frozen: a reload builds a new registry, it never mutates an entry
    (§4.8.8). Construction validates its arguments, so a malformed command fails at
    import/wiring time rather than in front of the user.

    Failure modes: :class:`ValueError` for a bad name or description,
    :class:`TypeError` for a non-callable handler.
    """

    name: str
    description: str
    handler: HandlerCallback
    available: bool = True

    def __post_init__(self) -> None:
        """Validate the name, the description and the handler.

        Failure modes: :class:`ValueError` / :class:`TypeError` as documented on the
        class. The messages name the shape that failed, never a user value.
        """
        if _COMMAND_NAME_RE.fullmatch(self.name) is None:
            raise ValueError(
                f"command name {self.name!r} must match {COMMAND_NAME_PATTERN!r} "
                "(lowercase, no leading slash)"
            )
        if not self.description.strip():
            raise ValueError(f"command '/{self.name}' needs a non-empty description")
        if "\n" in self.description or "\r" in self.description:
            raise ValueError(f"command '/{self.name}' needs a single-line description")
        if not callable(self.handler):
            raise TypeError(f"command '/{self.name}' needs a callable handler")

    @property
    def command(self) -> str:
        """The command as a user types it, with the leading slash."""
        return "/" + self.name

    @property
    def help_line(self) -> str:
        """The one ``/help`` line for this command: ``"/name - description"``."""
        return f"{self.command} - {self.description}"


class CommandRegistry:
    """An ordered, validated set of :class:`CommandSpec` entries.

    Args:
        none. The registry starts empty so the caller can register ``/help`` before
        the commands it will list (its handler renders the registry at call time, not
        at registration time); see :mod:`unsloth_remote.telegram.bot`.

    Inputs: :meth:`register` while the table is open, :meth:`freeze` to close it.
    Outputs: :attr:`specs`, :attr:`available`, :attr:`names`, :attr:`frozen`,
    :meth:`help_text`. Failure modes: :meth:`register` raises :class:`ValueError` for a
    duplicate name, :class:`RuntimeError` once frozen, and lets the spec's own
    validation errors through. Registration order is preserved, and it is the order
    ``/help`` prints and the transport registers handlers in.

    Not thread-safe; it is populated once during wiring, frozen, and read afterwards.
    """

    __slots__ = ("_frozen", "_specs")

    def __init__(self) -> None:
        """Create an empty registry. Failure modes: none."""
        self._specs: dict[str, CommandSpec] = {}
        self._frozen = False

    def register(self, spec: CommandSpec) -> None:
        """Add one command.

        Args:
            spec: the validated command spec.

        Returns: ``None``.

        Failure modes: :class:`ValueError` when the name is already registered — a
        second ``/status`` cannot silently replace the first — and :class:`RuntimeError`
        on a frozen registry (see :meth:`freeze`).
        """
        if self._frozen:
            raise RuntimeError(
                "the command registry is frozen: it is populated once during wiring and "
                "only read afterwards, so /help and the registered handlers cannot diverge"
            )
        if spec.name in self._specs:
            raise ValueError(f"command '/{spec.name}' is already registered")
        self._specs[spec.name] = spec

    def freeze(self) -> None:
        """Make the registry read-only.

        Returns: ``None``.

        The transport calls this once its table is complete. A later
        ``register`` would add a command that ``/help`` advertises but no handler
        serves, which is exactly the drift the registry exists to prevent, so it is
        refused instead. Failure modes: none.
        """
        self._frozen = True

    @property
    def frozen(self) -> bool:
        """Whether the table is closed to further registration."""
        return self._frozen

    def get(self, name: str) -> CommandSpec | None:
        """Return the spec registered under ``name`` (with or without a slash).

        Args:
            name: ``"status"`` or ``"/status"``.

        Returns: the spec, or ``None`` when the command is not registered.
        Failure modes: none.
        """
        return self._specs.get(name.removeprefix("/"))

    @property
    def specs(self) -> tuple[CommandSpec, ...]:
        """Every registered spec, in registration order, available or not."""
        return tuple(self._specs.values())

    @property
    def available(self) -> tuple[CommandSpec, ...]:
        """The specs a user may invoke today, in registration order."""
        return tuple(spec for spec in self._specs.values() if spec.available)

    @property
    def names(self) -> tuple[str, ...]:
        """The available command names, without the slash, in registration order."""
        return tuple(spec.name for spec in self.available)

    def help_text(self) -> str:
        """Render the registry as the plain-text body of ``/help``.

        Returns:
            A header, one ``"/name - description"`` line per **available** command and
            a closing line stating that only allowlisted users are answered. It holds
            no user value, no configuration value and no secret. Capped at
            :data:`MAX_HELP_CHARS` with a ``(truncated)`` marker.

        Failure modes: none.
        """
        lines: list[str] = [_HELP_HEADER]
        available = self.available
        if available:
            lines.extend(spec.help_line for spec in available)
        else:
            lines.append(_HELP_EMPTY)
        lines.extend(("", _HELP_FOOTER))
        text = "\n".join(lines)
        if len(text) <= MAX_HELP_CHARS:
            return text
        return text[: MAX_HELP_CHARS - len(_TRUNCATED_SUFFIX)].rstrip() + _TRUNCATED_SUFFIX

    def __iter__(self) -> Iterator[CommandSpec]:
        """Iterate the available specs, in registration order."""
        return iter(self.available)

    def __len__(self) -> int:
        """Return the number of **available** commands (what a user can invoke)."""
        return len(self.available)

    def __contains__(self, name: object) -> bool:
        """Report whether a command name (with or without a slash) is registered."""
        return isinstance(name, str) and self.get(name) is not None
