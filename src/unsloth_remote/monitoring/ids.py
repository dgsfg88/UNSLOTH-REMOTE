"""Identifier minting — ``ports.IdGenerator`` implemented once (§4.8.2, Q-4.5).

Every id in the process is minted **here**, through the injected generator: a
module never formats an id itself, never derives one from a filename, a hash of user
text, a counter or a timestamp (Q-4.5). That is what makes a fake generator in a test
cover every id in the system.

Frozen formats (``docs/INTERFACES.md`` §4.8.2, repeated here as the executable
truth; :data:`ID_PATTERNS` is what tests and validators use):

============= ============================== =========================
Kind          Shape                          Entropy
============= ============================== =========================
``token``     ``tok_`` + 12 hex              48 bit (audit id only)
``approval``  ``apr_`` + 16 hex              64 bit
``question``  ``qst_`` + 16 hex              64 bit
``notification`` ``ntf_`` + 16 hex           64 bit
``send``      ``snd_`` + 16 hex              64 bit
``artifact``  ``art_`` + 22…40 base64url      128 bit (16 random bytes)
``mcp_session`` ``urms_`` + 32 hex            128 bit
``correlation`` ``corr_`` + 16 hex            64 bit
``event``     ``evt_`` + 16 hex              64 bit
``audit``     ``aud_`` + 16 hex              64 bit
``session``   ``ses_`` + 16 hex              64 bit
``message``   ``msg_`` + 16 hex              64 bit
``persona``   ``per_`` + 16 hex              64 bit
============= ============================== =========================

``migration`` versions are zero-padded integers written by ``storage/migrations``
and are the one exception: they are not minted through this generator (§4.8.2).

Entropy comes from :mod:`secrets` (the OS CSPRNG); nothing here touches ``random``.
No id is a secret, but ids are never guessed: a Telegram callback carries an id the
user can see, so it must not be enumerable (TM-27).

``SequenceIdGenerator`` is deterministic test support, delivered here so every future
module's tests share one format-correct fake instead of hand-rolling strings. It must
never be created in production code.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Mapping
from typing import Final

from unsloth_remote.ports import IdKind

__all__ = [
    "ID_PATTERNS",
    "ID_PREFIXES",
    "ID_WIDTHS",
    "SequenceIdGenerator",
    "SystemIdGenerator",
    "matches",
]

_HEX16: Final[int] = 16
_HEX12: Final[int] = 12
_HEX32: Final[int] = 32

#: Entropy bytes per kind (only the hex kinds; ``artifact`` is base64url).
ID_WIDTHS: Final[Mapping[IdKind, int]] = {
    IdKind.TOKEN: _HEX12,
    IdKind.APPROVAL: _HEX16,
    IdKind.QUESTION: _HEX16,
    IdKind.NOTIFICATION: _HEX16,
    IdKind.SEND: _HEX16,
    IdKind.MCP_SESSION: _HEX32,
    IdKind.CORRELATION: _HEX16,
    IdKind.EVENT: _HEX16,
    IdKind.AUDIT: _HEX16,
    IdKind.SESSION: _HEX16,
    IdKind.MESSAGE: _HEX16,
    IdKind.PERSONA: _HEX16,
}

#: Prefix per kind (the leading token before the underscore, §4.8.2).
ID_PREFIXES: Final[Mapping[IdKind, str]] = {
    IdKind.TOKEN: "tok",
    IdKind.APPROVAL: "apr",
    IdKind.QUESTION: "qst",
    IdKind.NOTIFICATION: "ntf",
    IdKind.SEND: "snd",
    IdKind.ARTIFACT: "art",
    IdKind.MCP_SESSION: "urms",
    IdKind.CORRELATION: "corr",
    IdKind.EVENT: "evt",
    IdKind.AUDIT: "aud",
    IdKind.SESSION: "ses",
    IdKind.MESSAGE: "msg",
    IdKind.PERSONA: "per",
}

#: Random bytes per artifact id: 16 bytes = 128 bit (§4.8.2, M-3).
_ARTIFACT_BYTES: Final[int] = 16

#: Minimum/maximum artifact body length in base64url characters (§4.8.2).
_ARTIFACT_MIN_CHARS: Final[int] = 22
_ARTIFACT_MAX_CHARS: Final[int] = 40


def _build_pattern(kind: IdKind) -> re.Pattern[str]:
    """Compile the frozen §4.8.2 regex for one kind.

    Args:
        kind: an :class:`~unsloth_remote.ports.IdKind` member.

    Returns:
        The anchored pattern for that kind.

    Failure modes:
        :class:`KeyError` when a kind has no prefix — a new ``IdKind`` member that was
        not added to this table is a programming error and must fail at import time.
    """
    prefix = ID_PREFIXES[kind]
    if kind is IdKind.ARTIFACT:
        body = rf"[A-Za-z0-9_-]{{{_ARTIFACT_MIN_CHARS},{_ARTIFACT_MAX_CHARS}}}"
        return re.compile(rf"^{prefix}_{body}$")
    width = ID_WIDTHS[kind]
    return re.compile(rf"^{prefix}_[0-9a-f]{{{width}}}$")


#: The frozen pattern per kind; validators import this instead of writing a regex.
ID_PATTERNS: Final[Mapping[IdKind, re.Pattern[str]]] = {
    kind: _build_pattern(kind) for kind in IdKind
}


def _require_kind(kind: IdKind) -> IdKind:
    """Validate the requested kind.

    Args:
        kind: the caller's value.

    Returns:
        The same member when it is an :class:`~unsloth_remote.ports.IdKind`.

    Failure modes:
        :class:`ValueError` for anything else — §4.2.1 makes a bad kind a programming
        error, and a bare string such as ``"approval"`` must not silently mint.
    """
    if not isinstance(kind, IdKind):
        raise ValueError(f"kind must be an IdKind member, got {type(kind).__name__}")
    return kind


class SystemIdGenerator:
    """The production generator: one CSPRNG draw per id, no state.

    Implements :class:`~unsloth_remote.ports.IdGenerator`. One instance per process
    is created by the composition root and injected; being stateless, it is safe to
    call from any task or thread.

    Failure modes of :meth:`new`: :class:`ValueError` for a non-:class:`IdKind`
    value. A valid kind cannot fail.
    """

    __slots__ = ()

    def new(self, kind: IdKind) -> str:
        """Mint one fresh identifier of the requested kind.

        Args:
            kind: the :class:`~unsloth_remote.ports.IdKind` to mint.

        Returns:
            An id whose shape is :data:`ID_PATTERNS` ``[kind]``: e.g. ``apr_`` plus 16
            lower-case hex characters, or ``art_`` plus 22 base64url characters.

        Failure modes:
            :class:`ValueError` when ``kind`` is not an ``IdKind`` member. Never
            returns a value that fails :func:`matches`.
        """
        member = _require_kind(kind)
        prefix = ID_PREFIXES[member]
        if member is IdKind.ARTIFACT:
            return f"{prefix}_{secrets.token_urlsafe(_ARTIFACT_BYTES)}"
        width = ID_WIDTHS[member]
        return f"{prefix}_{secrets.token_hex(width // 2)}"


class SequenceIdGenerator:
    """A deterministic, format-correct generator for tests (§4.8.9).

    Two instances produce the same sequence, so a test can assert an exact id. Every
    value still satisfies :data:`ID_PATTERNS` — a test must never have to know the
    format.

    **Never use this in production code**: §4.8.2 forbids deriving an id from a
    counter, so this class exists only for fixtures. The composition root always
    builds :class:`SystemIdGenerator`.

    Args:
        start: the first counter value (default ``1``); ids stay unique as long as one
            instance is used.

    Failure modes of :meth:`new`: :class:`ValueError` for a non-:class:`IdKind` value.
    """

    __slots__ = ("_counters", "_start")

    def __init__(self, *, start: int = 1) -> None:
        """Build the generator (see the class docstring). Failure modes: none."""
        self._start = int(start)
        self._counters: dict[IdKind, int] = {}

    def new(self, kind: IdKind) -> str:
        """Return the next deterministic id for ``kind``.

        Args:
            kind: the :class:`~unsloth_remote.ports.IdKind` to mint.

        Returns:
            A value matching :data:`ID_PATTERNS` ``[kind]``.

        Failure modes: :class:`ValueError` when ``kind`` is not an ``IdKind``.
        """
        member = _require_kind(kind)
        value = self._counters.get(member, self._start - 1) + 1
        self._counters[member] = value
        prefix = ID_PREFIXES[member]
        if member is IdKind.ARTIFACT:
            return f"{prefix}_{value:022d}"
        return f"{prefix}_{value:0{ID_WIDTHS[member]}x}"


def matches(kind: IdKind, value: object) -> bool:
    """Report whether ``value`` has the frozen shape of ``kind``.

    Use this for an untrusted id arriving from Telegram or Studio (a callback id, a
    session id) instead of writing a regex at the call site.

    Args:
        kind: the expected :class:`~unsloth_remote.ports.IdKind`.
        value: the candidate; a non-string is simply not a match.

    Returns:
        ``True`` when :data:`ID_PATTERNS` ``[kind]`` fullmatches ``value``.

    Failure modes:
        :class:`ValueError` when ``kind`` is not an ``IdKind`` member; a non-string
        ``value`` returns ``False`` instead of raising, because it comes from untrusted
        input.
    """
    member = _require_kind(kind)
    if not isinstance(value, str):
        return False
    return ID_PATTERNS[member].fullmatch(value) is not None
