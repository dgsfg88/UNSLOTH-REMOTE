"""In-memory update deduplication keyed by ``update_id`` (task P3-1).

Telegram retries an update when it does not receive an answer quickly enough, and a
long-poll restart can re-deliver the tail of the previous batch. Acting twice on the
same ``update_id`` would mean two replies, two Studio chats or, later, two approval
decisions, so the transport keeps a small TTL cache in front of every handler.

Contract (``docs/INTERFACES.md`` §4.5.3 ``telegram.update_dedupe_ttl_s``):

* one entry per ``update_id``, valid for ``ttl_s`` seconds of **monotonic** time — a
  wall-clock jump cannot expire the window early or resurrect a stale id;
* the map is bounded (``MAX_TRACKED_UPDATES``) so a burst cannot grow it without
  limit: the oldest entry is evicted first, which is also the one that would expire
  first;
* the cache is process-local and therefore empty after a restart. That is accepted
  by §4.6.3: the persistent guarantee is the ``telegram_message_id`` / record state
  in SQLite (P3-3/P3-4), not this cache.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Final

__all__ = ["MAX_TRACKED_UPDATES", "UpdateDeduper"]

#: Hard bound on remembered update ids. At the default 600 s TTL this covers a very
#: busy bot (≈7 ids/s) and keeps the structure well under a megabyte.
MAX_TRACKED_UPDATES: Final[int] = 4096


class UpdateDeduper:
    """A bounded, monotonic TTL set of recently seen ``update_id`` values.

    Args:
        ttl_s: how long an id stays remembered (``telegram.update_dedupe_ttl_s``,
            60-86400 s). A non-positive value would recall nothing, so it is clamped
            to a minimum of 1 s.
        max_entries: hard bound on the map (oldest evicted first).
        clock: monotonic seconds source; injected so tests never sleep.

    Inputs: an update id. Outputs: :meth:`seen`, :meth:`discard`, :func:`len`.
    Failure modes: none; the class never performs I/O and never raises.
    """

    __slots__ = ("_clock", "_entries", "_max_entries", "_ttl_s")

    def __init__(
        self,
        ttl_s: float,
        *,
        max_entries: int = MAX_TRACKED_UPDATES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create the cache (see the class docstring). Failure modes: none."""
        self._ttl_s = max(1.0, float(ttl_s))
        self._max_entries = max(1, int(max_entries))
        self._clock = clock
        self._entries: OrderedDict[int, float] = OrderedDict()

    @property
    def ttl_s(self) -> float:
        """The effective TTL in seconds."""
        return self._ttl_s

    def seen(self, update_id: int | None) -> bool:
        """Report whether ``update_id`` was already handled, and remember it.

        Args:
            update_id: ``Update.update_id``. ``None`` (an update shape we do not
                expect) is never remembered and never treated as a duplicate.

        Returns:
            ``True`` for a duplicate inside the TTL window — the caller must drop
            the update; ``False`` for a first sighting (now recorded).

        Failure modes: none.
        """
        if update_id is None:
            return False
        now = self._clock()
        self._prune(now)
        recorded = self._entries.get(update_id)
        if recorded is not None and now - recorded < self._ttl_s:
            return True
        self._entries.pop(update_id, None)
        self._entries[update_id] = now
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)
        return False

    def discard(self, update_id: int) -> None:
        """Forget one id, so a caller that failed before routing can retry it.

        Args:
            update_id: the id to forget.

        Returns: ``None``. Failure modes: none; an unknown id is a no-op.
        """
        self._entries.pop(update_id, None)

    def clear(self) -> None:
        """Drop every remembered id (transport restart).

        Returns: ``None``. Failure modes: none.
        """
        self._entries.clear()

    def __len__(self) -> int:
        """Return the number of remembered ids (never above ``max_entries``)."""
        return len(self._entries)

    def _prune(self, now: float) -> None:
        """Drop entries older than the TTL from the front of the insertion order.

        Args:
            now: current monotonic seconds.

        Returns: ``None``. Failure modes: none; the loop stops at the first live
        entry because insertion time is monotonic.
        """
        cutoff = now - self._ttl_s
        while self._entries:
            update_id, recorded = next(iter(self._entries.items()))
            if recorded > cutoff:
                return
            del self._entries[update_id]
