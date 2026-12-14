"""Volume controls and short-lived caches for the gateway (§3.5, §3.13, §5.6).

Four independent controls live here, all in memory and all clock-driven so a test can
advance a :class:`~unsloth_remote.monitoring.clock.ManualClock` instead of sleeping:

* :class:`RateWindow` — a sliding window of ``limit`` events per ``window_s`` used for
  the per-tool and global request limits (§3.5). A breach is always an explicit
  ``rate_limited`` error carrying ``retry_after_s``; nothing is ever queued silently
  (P1-3 §8.4.6). The rolling-hour interactive-card budget (M-2) is **not** enforced
  here: since P7-4g it is derived from durable service counts (§3.13, SR-28).
* :class:`DedupeCache` — the ``dedupe_key``/artifact idempotency windows
  (``gateway.notify_dedupe_window_s``, ``gateway.artifact_dedupe_window_s``).
* :class:`PendingCounters` — non-authoritative UI hints (``get_status``, tests) for
  pending approvals/questions and in-flight blocking calls; caps are enforced from
  durable service counts since P7-4g.
* :class:`ConcurrencyGate` — the server-wide ``max_concurrent_waits`` permit
  (§3.13): acquired before a call blocks and released in a ``finally``.

None of these hold a lock, and none of them await: on one event loop a check followed
immediately by a mutation is atomic, which is what keeps a blocked tool call from
holding anything the discovery path needs (H-4, SR-15).
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Hashable
from dataclasses import dataclass
from typing import Final, Generic, TypeVar

__all__ = [
    "ConcurrencyGate",
    "DedupeCache",
    "PendingCounters",
    "RateWindow",
]

#: A rate window of this length is the frozen "per minute" and "rolling hour" base.
MINUTE_S: Final[float] = 60.0

T = TypeVar("T")


class RateWindow:
    """A sliding-window limiter: at most ``limit`` events in any ``window_s``.

    Args:
        limit: events permitted inside the window; must be positive.
        window_s: window length in seconds.

    Failure modes: :class:`ValueError` for a non-positive limit or window, which is a
    configuration error and must not silently become an unlimited window.
    """

    __slots__ = ("_events", "_limit", "_window_s")

    def __init__(self, limit: int, window_s: float = MINUTE_S) -> None:
        if limit <= 0:
            raise ValueError("a rate window needs a positive limit")
        if window_s <= 0:
            raise ValueError("a rate window needs a positive window")
        self._limit = int(limit)
        self._window_s = float(window_s)
        self._events: deque[float] = deque()

    @property
    def limit(self) -> int:
        """The configured event limit. Failure modes: none."""
        return self._limit

    def take(self, now: float) -> int | None:
        """Record one event if the window has room.

        Args:
            now: a monotonic reading in seconds.

        Returns:
            ``None`` when the event was admitted, otherwise the whole-second
            ``retry_after_s`` hint for the ``rate_limited`` error.

        Failure modes: none; never raises for a full window.
        """
        self._prune(now)
        if len(self._events) >= self._limit:
            oldest = self._events[0]
            return max(1, math.ceil(self._window_s - (now - oldest)))
        self._events.append(now)
        return None

    def peek(self, now: float) -> int:
        """Count the events still inside the window, without recording one.

        Args:
            now: a monotonic reading in seconds.

        Returns:
            The number of admitted events not yet expired. Failure modes: none.
        """
        self._prune(now)
        return len(self._events)

    def reset(self) -> None:
        """Forget every recorded event (used by a total revocation, H-3). Never raises."""
        self._events.clear()

    def _prune(self, now: float) -> None:
        """Drop events older than the window. Args: ``now`` monotonic. Never raises."""
        cutoff = now - self._window_s
        while self._events and self._events[0] <= cutoff:
            self._events.popleft()


@dataclass(slots=True)
class _Entry(Generic[T]):
    """One cache entry: the stored value and the monotonic instant it expires at."""

    value: T
    expires_at: float


class DedupeCache(Generic[T]):
    """A time-boxed key/value cache for idempotency windows (§3.7.1, §3.7.5).

    Args:
        window_s: how long an entry stays answerable. ``0`` disables deduplication,
            which is a legal configuration and means every call sends.

    Failure modes: none. An expired or absent key is simply a miss, and a miss is
    never an error.
    """

    __slots__ = ("_entries", "_window_s")

    def __init__(self, window_s: float) -> None:
        self._window_s = max(0.0, float(window_s))
        self._entries: dict[Hashable, _Entry[T]] = {}

    def get(self, key: Hashable, now: float) -> T | None:
        """Return the live value for ``key``.

        Args:
            key: the idempotency key (a string, or a tuple such as
                ``(artifact_id, owner_chat_id)``).
            now: a monotonic reading in seconds.

        Returns:
            The stored value, or ``None`` when the key is absent or expired.
        Failure modes: none.
        """
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry.expires_at <= now:
            del self._entries[key]
            return None
        return entry.value

    def put(self, key: Hashable, value: T, now: float) -> None:
        """Store ``value`` for ``key`` until ``now + window_s``.

        Args:
            key: the idempotency key.
            value: the value to return for a repeat inside the window.
            now: a monotonic reading in seconds.
        Failure modes: none. A disabled window stores nothing.
        """
        if self._window_s <= 0.0:
            return
        self._entries[key] = _Entry(value=value, expires_at=now + self._window_s)

    def prune(self, now: float) -> int:
        """Drop expired entries and return how many were removed.

        Args:
            now: a monotonic reading in seconds. Outputs: the number removed; pruning
            never raises and never touches a live entry.
        """
        expired = [key for key, entry in self._entries.items() if entry.expires_at <= now]
        for key in expired:
            del self._entries[key]
        return len(expired)

    def __len__(self) -> int:
        """Number of entries currently stored, including not-yet-pruned expired ones."""
        return len(self._entries)


@dataclass(slots=True)
class PendingCounters:
    """Process-local pending hints for ``get_status`` and tests (non-authoritative).

    Since P7-4g the ``pending_limit_reached`` caps of §3.13 are enforced from the
    services' durable ``pending_count()``, never from these counters: they are a
    best-effort process-only approximation that a restart or out-of-band decision
    cannot update (documented in ``docs/MCP_TOOLS.md``). They are retained only as a
    UI hint so a status read stays O(1) and I/O-free.

    Failure modes: none; a negative release is clamped to zero rather than raising on
    a shutdown path.
    """

    approvals: int = 0
    questions: int = 0
    waits: int = 0

    def pending_total(self) -> int:
        """Return approvals + questions pending. Failure modes: none."""
        return self.approvals + self.questions


class ConcurrencyGate:
    """A non-blocking permit counter for the server-wide blocking-wait cap (§3.13).

    Args:
        limit: ``gateway.max_concurrent_waits`` (default 4).

    Failure modes: :class:`ValueError` for a non-positive limit; a release below zero
    is clamped, because a shutdown path must never raise.
    """

    __slots__ = ("_active", "_limit")

    def __init__(self, limit: int) -> None:
        if limit <= 0:
            raise ValueError("a concurrency gate needs a positive limit")
        self._limit = int(limit)
        self._active = 0

    @property
    def active(self) -> int:
        """Number of permits currently held. Failure modes: none."""
        return self._active

    def try_acquire(self) -> bool:
        """Take a permit if one is free.

        Returns:
            ``True`` when the caller may block, ``False`` when the cap is reached (the
            caller then answers ``pending_limit_reached`` with a retry hint).
        Failure modes: none.
        """
        if self._active >= self._limit:
            return False
        self._active += 1
        return True

    def release(self) -> None:
        """Return one permit. Never raises; clamps at zero."""
        if self._active > 0:
            self._active -= 1
