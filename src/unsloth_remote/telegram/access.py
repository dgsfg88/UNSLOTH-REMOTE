"""Telegram identity gate: allowlist, chat scope and refusal throttle (task P3-1).

This module implements the first half of ``docs/SECURITY.md`` §4.1 and
``docs/INTERFACES.md`` §4.5.3 for the Telegram transport:

* only ``telegram.owner_user_id`` is accepted unless
  ``telegram.allow_multiple_users`` is explicitly enabled, in which case the
  additional ``telegram.allowed_user_ids`` entries are accepted too;
* a message is routed only from a **private** chat, and the owner is additionally
  bound to ``telegram.owner_chat_id``. Group chats, channels and forwarded-origin
  chats are never routed;
* an unknown user receives **one** short refusal (``Not authorised.``), throttled
  per user so a loop cannot turn the bot into a spam relay.

The gate runs in handler group ``-1`` (see :mod:`unsloth_remote.telegram.bot`), so
nothing else — command router, media ingest, Studio call — executes before it.

Nothing here performs I/O, touches the Bot API, or logs message content: the
decision carries an id and a reason code only.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from unsloth_remote.config import TelegramSettings

__all__ = [
    "REFUSAL_COOLDOWN_S",
    "REFUSAL_MAX_TRACKED_USERS",
    "AccessDecision",
    "AccessPolicy",
    "RefusalThrottle",
]

#: Minimum spacing between two refusals sent to the same unknown user. One refusal
#: per minute is enough for a misconfigured human and useless for a flooder; TM-90
#: ("exactly one short refusal") is satisfied by it.
REFUSAL_COOLDOWN_S: Final[float] = 60.0

#: Bound on the refusal-throttle map, so a scan from many user ids cannot grow it.
REFUSAL_MAX_TRACKED_USERS: Final[int] = 256

_PRIVATE_CHAT: Final[str] = "private"


class AccessDecision(StrEnum):
    """The verdict of :meth:`AccessPolicy.permits` for one incoming update.

    ``ALLOWED`` routes the update; ``UNKNOWN_USER`` refuses it **and** sends one
    short refusal; ``FOREIGN_CHAT`` refuses it silently (a group is not a channel
    for our refusals) and ``MISSING_IDENTITY`` refuses it silently (no user or no
    chat, or a bot account).
    """

    ALLOWED = "allowed"
    UNKNOWN_USER = "unknown_user"
    FOREIGN_CHAT = "foreign_chat"
    MISSING_IDENTITY = "missing_identity"


@dataclass(frozen=True, slots=True)
class AccessPolicy:
    """The allowlist and chat scope derived from ``telegram.*`` (§4.5.3, §4.1).

    Args:
        owner_user_id: ``telegram.owner_user_id``; ``None`` when unset (the transport
            then refuses to start).
        owner_chat_id: ``telegram.owner_chat_id``; ``None`` disables the extra chat
            binding for the owner (tests and disabled transports only).
        allowed_user_ids: ``telegram.allowed_user_ids`` as a set.
        allow_multiple_users: ``telegram.allow_multiple_users``; when ``False`` the
            additional ids are ignored even if the list names them, because the
            single-owner product must not become multi-user by a stale YAML list.

    The dataclass is frozen: a reload builds a new policy, it never mutates this one
    (§4.8.8).
    """

    owner_user_id: int | None
    owner_chat_id: int | None
    allowed_user_ids: frozenset[int]
    allow_multiple_users: bool

    @classmethod
    def from_settings(cls, settings: TelegramSettings) -> AccessPolicy:
        """Build the policy from one validated settings snapshot.

        Args:
            settings: the immutable ``telegram`` section.

        Returns:
            An :class:`AccessPolicy`. A missing owner is preserved as ``None``; the
            transport refuses to start on it, not this constructor.

        Failure modes: none.
        """
        return cls(
            owner_user_id=settings.owner_user_id,
            owner_chat_id=settings.owner_chat_id,
            allowed_user_ids=frozenset(settings.allowed_user_ids),
            allow_multiple_users=settings.allow_multiple_users,
        )

    @property
    def is_single_owner(self) -> bool:
        """Whether only the owner's account is accepted (the product default)."""
        return not self.allow_multiple_users

    def permits(
        self,
        *,
        user_id: int | None,
        chat_id: int | None,
        chat_type: str | None,
        is_bot: bool = False,
    ) -> AccessDecision:
        """Decide whether one update may be routed.

        Args:
            user_id: ``update.effective_user.id``, or ``None``.
            chat_id: ``update.effective_chat.id``, or ``None``.
            chat_type: ``update.effective_chat.type`` (``"private"``, ``"group"`` …).
            is_bot: whether the sender is a bot account.

        Returns:
            ``ALLOWED`` for the owner in the owner chat (or an allowlisted user in a
            private chat when multi-user is enabled); ``UNKNOWN_USER`` for a foreign
            user; ``FOREIGN_CHAT`` for a group/channel or a chat that is not the
            owner's; ``MISSING_IDENTITY`` when there is no usable sender.

        Failure modes: none; a malformed value is treated as a missing one.
        """
        if user_id is None or chat_id is None or is_bot:
            return AccessDecision.MISSING_IDENTITY
        if chat_type is not None and str(chat_type) != _PRIVATE_CHAT:
            return AccessDecision.FOREIGN_CHAT
        if self.owner_user_id is not None and user_id == self.owner_user_id:
            if self.owner_chat_id is not None and chat_id != self.owner_chat_id:
                return AccessDecision.FOREIGN_CHAT
            return AccessDecision.ALLOWED
        if self.allow_multiple_users and user_id in self.allowed_user_ids:
            return AccessDecision.ALLOWED
        return AccessDecision.UNKNOWN_USER


class RefusalThrottle:
    """Per-user cooldown that keeps an unknown sender from being answered forever.

    Args:
        cooldown_s: minimum seconds between two refusals for the same user id.
        max_entries: hard bound on tracked users; the oldest entry is evicted first.
        clock: monotonic seconds source; injected so tests need no sleep.

    The map is bounded and TTL-free on purpose: an entry older than the cooldown is
    simply overwritten, and the bound makes a scan from many ids harmless.
    """

    __slots__ = ("_clock", "_cooldown_s", "_entries", "_max_entries")

    def __init__(
        self,
        cooldown_s: float = REFUSAL_COOLDOWN_S,
        *,
        max_entries: int = REFUSAL_MAX_TRACKED_USERS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create the throttle (see the class docstring). Failure modes: none."""
        self._cooldown_s = max(0.0, float(cooldown_s))
        self._max_entries = max(1, int(max_entries))
        self._clock = clock
        self._entries: OrderedDict[int, float] = OrderedDict()

    def allow(self, user_id: int) -> bool:
        """Report whether a refusal may be sent to ``user_id`` now, and record it.

        Args:
            user_id: the Telegram user id the refusal would go to.

        Returns:
            ``True`` when no refusal was sent within the cooldown (the call then
            starts a new one), ``False`` when it must be suppressed.

        Failure modes: none.
        """
        now = self._clock()
        last = self._entries.get(user_id)
        if last is not None and now - last < self._cooldown_s:
            return False
        self._entries.pop(user_id, None)
        self._entries[user_id] = now
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)
        return True

    def reset(self) -> None:
        """Forget every timestamp (used when the transport restarts).

        Returns: ``None``. Failure modes: none.
        """
        self._entries.clear()

    def __len__(self) -> int:
        """Return the number of tracked users (bounded by ``max_entries``)."""
        return len(self._entries)
