"""Epoch conversion helper for the frozen ``INTEGER`` timestamp columns (§4.6.1).

Timestamps are stored as INTEGER epoch **seconds** in UTC. Display formatting is
never done here, and storage never reads a raw wall clock: callers pass an epoch
second taken from the injected ``Clock`` (§4.8.1).
"""

from __future__ import annotations

from datetime import UTC, datetime


def epoch_seconds(moment: datetime) -> int:
    """Convert an aware UTC ``datetime`` to the stored epoch-second form.

    Args:
        moment: a timezone-aware instant. Naive datetimes are rejected because a
            naive value would be silently interpreted in local time and could
            resurrect an expired record (§3.15 "expired stays expired").

    Returns:
        Whole seconds since the Unix epoch, floored.

    Failure modes:
        * :class:`ValueError` when ``moment`` is naive (a programming error,
          §4.2.1).
    """
    if moment.tzinfo is None:
        raise ValueError("storage timestamps must be timezone-aware UTC datetimes")
    return int(moment.timestamp())


def utc_now_epoch(clock_now: datetime) -> int:
    """Convert a ``Clock.now()`` value to epoch seconds after normalising to UTC.

    Args:
        clock_now: the value returned by :meth:`unsloth_remote.ports.Clock.now`.

    Returns:
        Epoch seconds of ``clock_now`` in UTC.

    Failure modes:
        * :class:`ValueError` when ``clock_now`` is naive.
    """
    return epoch_seconds(clock_now.astimezone(UTC))


__all__ = ["epoch_seconds", "utc_now_epoch"]
