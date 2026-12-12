"""Drop accounting shared by the bus and the journal (task P2-3, §4.3.3).

§4.3.3 fixes one overflow behaviour for every bounded queue in the event path: the
event is dropped, a counter is incremented, and a WARNING is emitted once the drop rate
passes ``events.drop_warn_threshold`` **in a minute**. This module is that rule in one
place so the bus queue and the journal queue cannot drift apart.

The counter is deliberately *not* a global: an instance belongs to one queue, so a
noisy subscriber cannot mask a silent one.
"""

from __future__ import annotations

import time
from typing import Final

__all__ = ["DROP_WINDOW_S", "DropCounter"]

#: §4.3.3: the threshold is "in a minute".
DROP_WINDOW_S: Final[float] = 60.0


class DropCounter:
    """Count drops for one bounded queue and decide when to warn.

    Attributes:
        total: every drop since construction (the number a health check reports).
        windowed: drops inside the current :data:`DROP_WINDOW_S` window.

    Thread-safety: single-threaded (event loop) use only; ``publish`` is synchronous and
    the bus is documented as loop-thread-only, so no lock is taken.
    """

    __slots__ = ("_threshold", "_window_s", "_window_start", "_windowed", "_total", "_now")

    def __init__(
        self,
        threshold: int,
        *,
        window_s: float = DROP_WINDOW_S,
        now: float | None = None,
    ) -> None:
        """Build a counter.

        Args:
            threshold: ``events.drop_warn_threshold`` — warn on every multiple of this
                many drops inside one window.
            window_s: window length in seconds.
            now: an explicit monotonic reading, for tests; defaults to
                :func:`time.monotonic` on the first :meth:`hit`.

        Failure modes:
            * :class:`ValueError` when ``threshold`` is smaller than ``1`` or ``window_s``
              is not positive — both are configuration defects.
        """
        if threshold < 1:
            raise ValueError("drop_warn_threshold must be >= 1")
        if window_s <= 0:
            raise ValueError("drop window must be positive")
        self._threshold = threshold
        self._window_s = window_s
        self._now = now
        self._window_start = float("-inf")
        self._windowed = 0
        self._total = 0

    @property
    def total(self) -> int:
        """Every drop since construction."""
        return self._total

    @property
    def windowed(self) -> int:
        """Drops recorded in the current window."""
        return self._windowed

    def hit(self, *, now: float | None = None) -> bool:
        """Record one drop and report whether a WARNING is due.

        Args:
            now: an explicit monotonic reading, for tests. ``None`` uses
                :func:`time.monotonic`.

        Returns:
            ``True`` when the caller must log a WARNING (the drop count crossed the
            threshold, or another full threshold has accumulated in this window).

        Failure modes: none; never raises.
        """
        instant = time.monotonic() if now is None else now
        if instant - self._window_start >= self._window_s:
            self._window_start = instant
            self._windowed = 0
        self._windowed += 1
        self._total += 1
        return self._windowed % self._threshold == 0
