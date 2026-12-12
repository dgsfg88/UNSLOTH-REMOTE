"""Storage-first, resolve-once waiters for approvals and questions (task P2-3, §4.2.7).

The gateway may block inside a tool call while the owner decides (§3.8). The decision
arrives on the Telegram callback path and must reach every blocked caller **exactly
once**: a second tap must not resolve anything twice, and a caller that arrives after the
decision must still get that decision instead of waiting for its deadline.

This module implements ``ports.ResolutionLatch``:

* :meth:`SingleResolutionLatch.resolve` stores the **first** value for a key and wakes
  every current waiter; a later ``resolve`` for the same key keeps the first value
  (single resolution) and never raises.
* :meth:`SingleResolutionLatch.wait` returns the stored value immediately when the key was
  already resolved — that is the "a value resolved before the wait started is still
  returned" rule — otherwise it waits until the caller's **monotonic** deadline and then
  returns ``None`` (pending, not an error).
* :meth:`SingleResolutionLatch.forget` drops the retained value once the record's
  resolvability window ends. A wait after ``forget`` behaves like a fresh wait: it holds
  until its deadline in case a value still arrives, rather than reporting "expired" for a
  record that is merely no longer retained here.

**Storage is authoritative.** The latch is a wake-up memo: a caller must read the record
first and treat ``None`` as "not decided yet", never as "rejected". A process restart
loses the memo and loses nothing else.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Coroutine
from typing import Any, Final

from unsloth_remote.ports import Answer, Clock, Decision, ResolutionLatch

__all__ = ["LATCH_KEY_RE", "SingleResolutionLatch"]

_LOG = logging.getLogger("unsloth_remote.events")

#: §4.8.2 / §4.2.7: the only keys a latch accepts are approval and question ids.
LATCH_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^(?:apr|qst)_[0-9a-f]{16}$")


class _Entry:
    """One retained key: at most one value plus a wake-up event."""

    __slots__ = ("event", "forgotten", "value", "waiters")

    def __init__(self) -> None:
        self.event = asyncio.Event()
        self.value: Decision | Answer | None = None
        self.waiters = 0
        self.forgotten = False


class SingleResolutionLatch(ResolutionLatch):
    """In-process ``ResolutionLatch`` (single resolution, many waiters, cancellation).

    Not thread-safe by design: every caller is a coroutine on the one event loop (§4.8.1),
    so no lock is needed and none is taken.

    Growth: the latch retains one entry per key until :meth:`forget` is called. It never
    evicts on its own (dropping a pending key would strand a blocked caller), so the
    approval/question lifecycle must call ``forget`` when a record leaves its
    resolvability window. ``max_keys`` exists only to make the defect visible: past it the
    latch logs a WARNING once and keeps working.
    """

    __slots__ = ("_clock", "_entries", "_max_keys", "_warned_at_cap")

    def __init__(self, *, clock: Clock, max_keys: int = 4096) -> None:
        """Build an empty latch.

        Args:
            clock: ``ports.Clock``; the only source of monotonic deadlines (§4.2.8).
            max_keys: soft ceiling for the retained entries; used for a one-time WARNING,
                never for an eviction.

        Failure modes: :class:`ValueError` when ``max_keys`` is below ``1``.
        """
        if max_keys < 1:
            raise ValueError("max_keys must be >= 1")
        self._clock = clock
        self._entries: dict[str, _Entry] = {}
        self._max_keys = max_keys
        self._warned_at_cap = False

    # -- inspection -------------------------------------------------------- #

    def __len__(self) -> int:
        """Number of retained keys (resolved or pending)."""
        return len(self._entries)

    @property
    def retained(self) -> int:
        """Number of retained keys — a health reading."""
        return len(self._entries)

    @property
    def pending(self) -> int:
        """Number of retained keys that are not resolved yet."""
        return sum(1 for entry in self._entries.values() if entry.value is None)

    def resolved(self, key: str) -> bool:
        """Report whether a value is retained for ``key``.

        Args:
            key: an ``apr_``/``qst_`` id.

        Returns:
            ``True`` when a value is retained (and would be returned immediately).

        Failure modes: none; an unknown or malformed key yields ``False``.
        """
        entry = self._entries.get(key)
        return entry is not None and entry.value is not None

    # -- contract ---------------------------------------------------------- #

    def wait(self, key: str, deadline: float) -> Coroutine[Any, Any, Decision | Answer | None]:
        """Return a coroutine for one record's decision/answer.

        Args:
            key: the record id (``apr_``/``qst_`` only — never a fingerprint, never a
                session id).
            deadline: a **monotonic** deadline in ``ports.Clock.monotonic`` seconds.

        Returns:
            A coroutine resolving to the already-retained value, a value resolved while
            waiting, or ``None`` when the deadline passed while the record is unretained.
            It is a real coroutine, so ``asyncio.create_task(latch.wait(...))`` works.

        Failure modes:
            * :class:`ValueError` for a key that is not an approval or question id — a
              programming error, raised at call time so it is never swallowed by a
              forgotten ``await``.
            * The coroutine propagates :class:`asyncio.CancelledError` and leaves the
              record pending; no value is consumed or lost by a cancelled waiter.
        """
        if not LATCH_KEY_RE.match(key):
            raise ValueError("latch keys are 'apr_' or 'qst_' plus 16 lower-case hex characters")
        return self._run(key, self._entry(key), deadline)

    def resolve(self, key: str, value: Decision | Answer) -> None:
        """Deliver a value to every current and future waiter.

        Args:
            key: the record id.
            value: the decision or answer.

        Returns:
            ``None``.

        Failure modes: never raises for a valid key — resolving twice keeps the **first**
        value and wakes nobody twice. A malformed key is a programming error and raises
        :class:`ValueError` (it can only come from our own callback path).
        """
        if not LATCH_KEY_RE.match(key):
            raise ValueError("latch keys are 'apr_' or 'qst_' plus 16 lower-case hex characters")
        entry = self._entry(key)
        if entry.value is not None:
            return
        entry.value = value
        entry.event.set()

    def forget(self, key: str) -> None:
        """Drop the retained value for ``key``.

        Args:
            key: the record id.

        Returns:
            ``None``.

        Failure modes: never raises, including for an unknown key. A waiter that is
        already blocked keeps its key alive and still resolves if a value arrives (it
        holds the entry); the entry is removed as soon as the last such waiter finishes.
        A waiter that starts after ``forget`` waits normally until its deadline instead of
        reporting a spurious "expired".
        """
        entry = self._entries.get(key)
        if entry is None:
            return
        entry.value = None
        entry.event.clear()
        entry.forgotten = True
        self._warned_at_cap = False
        if entry.waiters == 0:
            self._entries.pop(key, None)

    # -- internals --------------------------------------------------------- #

    def _entry(self, key: str) -> _Entry:
        """Return the entry for ``key``, creating it when absent."""
        existing = self._entries.get(key)
        if existing is not None:
            return existing
        entry = _Entry()
        self._entries[key] = entry
        if len(self._entries) > self._max_keys and not self._warned_at_cap:
            self._warned_at_cap = True
            _LOG.warning(
                "events.latch_retained_keys_high",
                extra={"retained": len(self._entries), "max_keys": self._max_keys},
            )
        return entry

    async def _run(self, key: str, entry: _Entry, deadline: float) -> Decision | Answer | None:
        """Wait for the entry's value or its deadline (see :meth:`wait`)."""
        if entry.value is not None:
            return entry.value
        remaining = deadline - self._clock.monotonic()
        if remaining <= 0:
            return entry.value
        entry.waiters += 1
        try:
            await asyncio.wait_for(entry.event.wait(), remaining)
        except TimeoutError:
            pass
        finally:
            entry.waiters -= 1
            if entry.waiters == 0 and entry.forgotten and self._entries.get(key) is entry:
                self._entries.pop(key, None)
        return entry.value
