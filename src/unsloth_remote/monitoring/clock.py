"""The one time source of the process — ``ports.Clock`` implemented (§4.8.1, Q-4.5).

Two readings, never confused:

* :meth:`SystemClock.now` — the **wall clock**, always UTC and always aware. It is
  used for timestamps, expiry comparisons (with ``security.skew_tolerance_s``) and
  audit rows.
* :meth:`SystemClock.monotonic` — **monotonic seconds**, used for deadlines and
  blocking budgets. A wall-clock jump can never extend or shorten a budget.

A backwards wall-clock jump is logged as a WARNING (§4.8.1, ``ARCHITECTURE.md``
§4.1 "Clock jumps backwards"): expiry depends on wall time, so the jump must be
visible. The clock does **not** try to repair it — the record-level monotonic guard
lives with the record, not here.

There is no module-level mutable time and no ``time.time()`` call anywhere else in
the package: every module receives a ``Clock`` instance from the composition root
(P2-5) or a fake from its own test. The fake is delivered here too
(:class:`ManualClock`) so a test cannot invent a naive or non-UTC clock.

Failure modes of every method below are limited to :class:`ValueError` for a naive
datetime (a programming error, §4.8.1) and :class:`asyncio.CancelledError`
propagating from :meth:`SystemClock.sleep_until`. No method performs I/O.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Final

from unsloth_remote.ports import Clock

__all__ = [
    "BACKWARDS_JUMP_TOLERANCE_S",
    "ManualClock",
    "SystemClock",
]

_LOG: Final[logging.Logger] = logging.getLogger(__name__)

#: A backwards jump smaller than this is treated as NTP slew and not reported.
#: ``docs/ARCHITECTURE.md`` §4.1 only requires the *jump* to be visible; a few
#: milliseconds of correction are normal and would otherwise spam the log.
BACKWARDS_JUMP_TOLERANCE_S: Final[float] = 1.0


def _require_aware(moment: datetime) -> datetime:
    """Normalise a datetime to UTC and refuse a naive one.

    Args:
        moment: the value a clock source returned.

    Returns:
        The same instant with ``tzinfo=timezone.utc``.

    Failure modes:
        :class:`ValueError` when ``moment`` is naive — §4.8.1 forbids a naive
        datetime anywhere in the process, so a naive source is a programming error
        that must fail loudly instead of being silently assumed to be UTC.
    """
    if not isinstance(moment, datetime):
        raise ValueError("a clock source must return a datetime")
    if moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        raise ValueError("naive datetime: a clock must return an aware UTC datetime (4.8.1)")
    return moment.astimezone(UTC)


class SystemClock(Clock):
    """The production clock: ``datetime.now(UTC)`` plus ``time.monotonic``.

    Implements the three frozen :class:`~unsloth_remote.ports.Clock` methods. One
    instance per process is created by the composition root and injected everywhere;
    it is never a global.

    Args:
        wall: injectable wall-clock source (tests only); defaults to
            ``lambda: datetime.now(UTC)``. It must return an aware datetime.
        mono: injectable monotonic source (tests only); defaults to
            :func:`time.monotonic`.
        warn_on_backwards: emit the §4.8.1 WARNING when the wall clock moves
            backwards by more than :data:`BACKWARDS_JUMP_TOLERANCE_S`. Tests turn it
            off when they deliberately skew the clock without asserting the warning.

    Thread safety: :meth:`now` keeps the last wall reading in one float slot, so it
    is safe to call from the writer thread and the loop; the worst case of a race is
    one extra or one missed warning, never a wrong timestamp.
    """

    __slots__ = ("_last_wall", "_mono", "_wall", "_warn_on_backwards")

    def __init__(
        self,
        *,
        wall: Callable[[], datetime] | None = None,
        mono: Callable[[], float] | None = None,
        warn_on_backwards: bool = True,
    ) -> None:
        """Build the clock (see the class docstring). Failure modes: none."""
        self._wall: Callable[[], datetime] = wall or (lambda: datetime.now(UTC))
        self._mono: Callable[[], float] = mono or time.monotonic
        self._warn_on_backwards = bool(warn_on_backwards)
        self._last_wall: datetime | None = None

    def now(self) -> datetime:
        """Return the current UTC time.

        Returns:
            An aware ``datetime`` with ``tzinfo=timezone.utc`` (§4.8.1).

        Failure modes:
            :class:`ValueError` when the underlying source returns a naive datetime.
            A backwards jump is reported as a WARNING and otherwise ignored.
        """
        moment = _require_aware(self._wall())
        previous = self._last_wall
        self._last_wall = moment
        if previous is not None and self._warn_on_backwards:
            delta_s = (moment - previous).total_seconds()
            if delta_s < -BACKWARDS_JUMP_TOLERANCE_S:
                _LOG.warning(
                    "clock.went_backwards",
                    extra={"skew_ms": int(delta_s * 1000)},
                )
        return moment

    def monotonic(self) -> float:
        """Return monotonic seconds for deadlines.

        Returns:
            A non-decreasing ``float`` in seconds (an arbitrary origin, not wall time).

        Failure modes: none.
        """
        return float(self._mono())

    async def sleep_until(self, deadline: float) -> None:
        """Await until ``deadline`` (a :meth:`monotonic` reading).

        Args:
            deadline: monotonic seconds; a deadline already in the past returns
                immediately.

        Returns:
            ``None`` once the monotonic reading reached the deadline.

        Failure modes:
            Propagates :class:`asyncio.CancelledError` — a cancelled wait must not be
            converted into a "deadline reached" result.
        """
        delay = float(deadline) - self.monotonic()
        if delay <= 0.0:
            return
        await asyncio.sleep(delay)


class ManualClock(Clock):
    """A deterministic clock for tests and golden fixtures (§4.8.9).

    It never sleeps: :meth:`sleep_until` teleports the monotonic reading to the
    deadline, so a polling loop terminates immediately and a test can assert the
    timeline instead of waiting for it. It is **not** a production clock — the
    composition root always builds :class:`SystemClock`.

    Args:
        now: the frozen instant; must be aware. Defaults to ``1970-01-01T00:00:00Z``
            so an accidental timestamp is obviously a fixture.
        monotonic: the initial monotonic reading (seconds); defaults to ``1000.0`` so
            "now minus a deadline" never becomes negative by accident.

    Failure modes of the constructor: :class:`ValueError` for a naive datetime.
    """

    __slots__ = ("_mono", "_now")

    def __init__(self, now: datetime | None = None, *, monotonic: float = 1000.0) -> None:
        """Build the frozen clock (see the class docstring)."""
        self._now = _require_aware(now if now is not None else datetime(1970, 1, 1, tzinfo=UTC))
        self._mono = float(monotonic)

    def now(self) -> datetime:
        """Return the frozen instant (UTC, aware). Failure modes: none."""
        return self._now

    def monotonic(self) -> float:
        """Return the frozen monotonic reading. Failure modes: none."""
        return self._mono

    async def sleep_until(self, deadline: float) -> None:
        """Advance the monotonic reading to ``deadline`` without sleeping.

        Args:
            deadline: monotonic seconds; a past deadline leaves the reading unchanged.

        Returns:
            ``None``. Failure modes: propagates :class:`asyncio.CancelledError`
            if the caller is cancelled before the (immediate) return.
        """
        self._mono = max(self._mono, float(deadline))

    def advance(self, seconds: float) -> datetime:
        """Move wall and monotonic time forward together.

        Args:
            seconds: how far to advance; a negative value moves backwards, which is
                only useful to test the backwards-jump guard.

        Returns:
            The new frozen instant.

        Failure modes: none.
        """
        delta = timedelta(seconds=seconds)
        self._now = _require_aware(self._now + delta)
        self._mono += float(seconds)
        return self._now

    def set_now(self, moment: datetime) -> None:
        """Replace the wall reading without touching the monotonic one.

        Args:
            moment: the new aware instant.

        Returns: ``None``.

        Failure modes: :class:`ValueError` for a naive datetime.
        """
        self._now = _require_aware(moment)

    def epoch(self) -> int:
        """Return the frozen instant as epoch seconds (what the schema stores).

        Returns:
            ``int`` seconds since ``1970-01-01T00:00:00Z``. Failure modes: none.
        """
        return int(self._now.timestamp())
