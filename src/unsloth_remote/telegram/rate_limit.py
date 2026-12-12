"""Per-chat token bucket for outbound Telegram messages (task P3-5).

Why a bucket, and why this identity
-----------------------------------

``docs/INTERFACES.md`` §4.8.6 fixes the Telegram row: identity ``user_id``, a 60 s
window, in memory. A routed message can only arrive from a **private** chat
(§4.1: groups, channels and forwarded-origin chats are refused) so in the default
single-owner product ``chat_id == owner_user_id``; keying the bucket by the
destination chat id is therefore the same identity, and it is the scope the Bot
API actually throttles. Q-4.11 confirms an in-memory window that resets on
restart is the contract — no counter is persisted here.

A token bucket instead of a fixed window: a burst of one long answer must not be
mistaken for abuse, while the sustained rate stays bounded. The numbers are
deliberately conservative and live as module constants (no new configuration key,
task P3-5):

* :data:`DEFAULT_MESSAGES_PER_MINUTE` = 30 — half of the Bot API's documented
  30 messages/second broadcast ceiling, and above the ~20/minute guidance for a
  group chat; the owner is one human, so a sustained half-message-per-second is
  already far beyond normal use.
* :data:`DEFAULT_BURST` = 12 — a *single* bounded answer may be delivered as up
  to ``MAX_REPLY_CHUNKS`` (8) messages, so the burst has to cover one answer plus
  a handful of command replies, otherwise a legitimate long answer would be cut
  in half by our own limiter.

The clock is monotonic and injected, so a test never sleeps and a wall-clock
change cannot create or destroy tokens.

Nothing here performs I/O, logs, or knows what a message is: it only answers
"may this chat send one more message now, and if not, after how long?".
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

__all__ = [
    "DEFAULT_BURST",
    "DEFAULT_MESSAGES_PER_MINUTE",
    "MAX_TRACKED_CHATS",
    "RateDecision",
    "RateLimiter",
]

#: Sustained outbound messages per minute, per chat. See the module docstring.
DEFAULT_MESSAGES_PER_MINUTE: Final[int] = 30

#: Tokens available at once. Must cover one bounded answer (``MAX_REPLY_CHUNKS``)
#: so chunking a long reply is never throttled by our own limiter.
DEFAULT_BURST: Final[int] = 12

#: Hard bound on the bucket map: a scan from many chat ids cannot grow it.
MAX_TRACKED_CHATS: Final[int] = 256

_SECONDS_PER_MINUTE: Final[float] = 60.0


@dataclass(frozen=True, slots=True)
class RateDecision:
    """The verdict of one :meth:`RateLimiter.consume` call.

    Args:
        allowed: whether the message may be sent now. The token is already spent
            when this is ``True``.
        retry_after_s: how long until a token is available again. ``0.0`` for an
            allowed call.
        remaining: tokens left after this decision (fractional, floored at 0).

    Frozen: a decision is a value, never a handle on the bucket.
    """

    allowed: bool
    retry_after_s: float
    remaining: float


class RateLimiter:
    """A bounded map of per-chat token buckets.

    Args:
        per_minute: sustained tokens per minute, ``>= 1``.
        burst: bucket capacity (the largest instantaneous burst), ``>= 1``.
        max_entries: hard bound on tracked chats; the least recently used entry is
            evicted first, so a scan from many ids is harmless.
        clock: monotonic seconds source; injected so tests need no sleep.

    Inputs: :meth:`consume` with a chat id. Outputs: :class:`RateDecision`.
    Failure modes: :class:`ValueError` at construction for a bound below 1;
    :meth:`consume` never raises.

    Not thread-safe; one transport drives it from one asyncio loop, and its
    methods hold no ``await``.
    """

    __slots__ = ("_burst", "_clock", "_entries", "_max_entries", "_rate_per_s")

    def __init__(
        self,
        *,
        per_minute: int = DEFAULT_MESSAGES_PER_MINUTE,
        burst: int = DEFAULT_BURST,
        max_entries: int = MAX_TRACKED_CHATS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create the limiter (see the class docstring). Failure modes: ``ValueError``."""
        rate = int(per_minute)
        capacity = int(burst)
        bound = int(max_entries)
        if rate < 1:
            raise ValueError("per_minute must be >= 1")
        if capacity < 1:
            raise ValueError("burst must be >= 1")
        if bound < 1:
            raise ValueError("max_entries must be >= 1")
        self._rate_per_s = rate / _SECONDS_PER_MINUTE
        self._burst = capacity
        self._max_entries = bound
        self._clock = clock
        self._entries: OrderedDict[int, tuple[float, float]] = OrderedDict()

    @property
    def burst(self) -> int:
        """The bucket capacity (the largest burst one chat may send at once)."""
        return self._burst

    @property
    def per_minute(self) -> int:
        """The sustained refill rate, in messages per minute."""
        return round(self._rate_per_s * _SECONDS_PER_MINUTE)

    def consume(self, key: int) -> RateDecision:
        """Spend one token for ``key``, refilling it first from the clock.

        Args:
            key: the destination chat id (the §4.8.6 identity for this transport;
                see the module docstring).

        Returns:
            :class:`RateDecision`. ``allowed`` is ``True`` when a whole token was
            available and has been spent; otherwise nothing is spent and
            ``retry_after_s`` says how long until one is.

        Failure modes: none. A backwards clock jump (an injected fake going
        backwards) simply refills nothing instead of creating tokens.
        """
        now = self._clock()
        entry = self._entries.pop(key, None)
        if entry is None:
            tokens, updated = float(self._burst), now
        else:
            tokens, updated = entry
            elapsed = now - updated
            if elapsed > 0:
                tokens = min(float(self._burst), tokens + elapsed * self._rate_per_s)
            updated = now
        allowed = tokens >= 1.0
        if allowed:
            tokens -= 1.0
        # Re-inserting moves the key to the end, so eviction is least-recently-used.
        self._entries[key] = (tokens, updated)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)
        retry_after = 0.0 if allowed else (1.0 - tokens) / self._rate_per_s
        return RateDecision(
            allowed=allowed,
            retry_after_s=retry_after,
            remaining=max(0.0, tokens),
        )

    def reset(self) -> None:
        """Forget every bucket (used when the transport restarts).

        Returns: ``None``. Failure modes: none.
        """
        self._entries.clear()

    def __len__(self) -> int:
        """Return the number of tracked chats (bounded by ``max_entries``)."""
        return len(self._entries)
