"""Fakes and factories for the events unit tests (§4.8.9: offline, deterministic).

Nothing here touches the network, Telegram, Studio or a real clock. The clock is frozen,
the id generator is deterministic and every queue and store lives in memory.
"""

from __future__ import annotations

import asyncio
import types
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, get_args, get_origin, get_type_hints

from unsloth_remote.config import (
    AppSettings,
    DatabaseSettings,
    EventSettings,
    Settings,
)
from unsloth_remote.events.bus import EventBus
from unsloth_remote.events.journal import JournalRow
from unsloth_remote.events.types import EVENT_PAYLOAD_TYPES, payload_type
from unsloth_remote.ports import Event, IdKind

#: Fixed instant every test starts from (2026-12-12 12:00:00 UTC).
START = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

#: Prefix per §4.8.2 id kind.
_PREFIXES: dict[IdKind, str] = {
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


class FrozenClock:
    """A deterministic ``ports.Clock`` implementation."""

    def __init__(self, now: datetime = START) -> None:
        """Freeze time at ``now`` with a monotonic reading of ``1000.0``."""
        self._now = now
        self._monotonic = 1000.0

    def now(self) -> datetime:
        """Return the frozen instant (UTC, aware)."""
        return self._now

    def monotonic(self) -> float:
        """Return the frozen monotonic reading (seconds)."""
        return self._monotonic

    async def sleep_until(self, deadline: float) -> None:
        """Advance the monotonic reading to ``deadline`` without sleeping."""
        self._monotonic = max(self._monotonic, deadline)

    def advance(self, seconds: float) -> None:
        """Move both the wall clock and the monotonic reading forward."""
        self._now = self._now + timedelta(seconds=seconds)
        self._monotonic += seconds

    def epoch(self) -> int:
        """Return the frozen instant as epoch seconds."""
        return int(self._now.timestamp())


class SequentialIds:
    """A deterministic ``ports.IdGenerator`` producing §4.8.2-shaped ids."""

    def __init__(self) -> None:
        """Start every counter at zero."""
        self._counters: dict[str, int] = {}

    def new(self, kind: IdKind) -> str:
        """Return the next id for ``kind`` in the frozen format."""
        prefix = _PREFIXES[kind]
        value = self._counters.get(prefix, 0) + 1
        self._counters[prefix] = value
        if kind is IdKind.ARTIFACT:
            return f"art_{value:022d}"
        if kind is IdKind.TOKEN:
            return f"tok_{value:012x}"
        if kind is IdKind.MCP_SESSION:
            return f"urms_{value:032x}"
        return f"{prefix}_{value:016x}"


class RecordingHandler:
    """An ``EventHandler`` that records what it received.

    Attributes:
        received: every event, in delivery order.
        calls: how many times it was invoked (including failed calls).
        cancelled: ``True`` when an in-flight call was cancelled by the bus.
        gate: when set, every call awaits it — the way a test makes a subscriber slow.
        delay: seconds to sleep before recording.
        fail_with: an exception class to raise instead of recording.
        fail_times: how many initial calls fail (``None`` raises every time).
    """

    def __init__(
        self,
        *,
        gate: asyncio.Event | None = None,
        delay: float = 0.0,
        fail_with: type[BaseException] | None = None,
        fail_times: int | None = None,
    ) -> None:
        """Configure the handler."""
        self.received: list[Event] = []
        self.gate = gate
        self.delay = delay
        self.fail_with = fail_with
        self.fail_times = fail_times
        self.calls = 0
        self.cancelled = False

    async def __call__(self, event: Event) -> None:
        """Record one event (or fail exactly as configured)."""
        self.calls += 1
        try:
            if self.gate is not None:
                await self.gate.wait()
            if self.delay:
                await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.fail_with is not None and (
            self.fail_times is None or self.calls <= self.fail_times
        ):
            raise self.fail_with("handler failure for the test")
        self.received.append(event)

    @property
    def names(self) -> list[str]:
        """The names received, in order."""
        return [event.name for event in self.received]


class FakeJournalStore:
    """An in-memory ``JournalStore``.

    Attributes:
        rows: appended rows, oldest first.
        fail_with: an exception class raised by ``append`` while set.
        appends: number of successful appends.
    """

    def __init__(self) -> None:
        """Build an empty store."""
        self.rows: list[JournalRow] = []
        self.fail_with: type[BaseException] | None = None
        self.appends = 0

    async def append(self, row: JournalRow) -> None:
        """Store one row, or raise the configured failure."""
        if self.fail_with is not None:
            raise self.fail_with("journal store failure for the test")
        self.rows.append(row)
        self.appends += 1

    async def count(self) -> int:
        """Return the number of stored rows."""
        return len(self.rows)

    async def tail(self, *, limit: int = 50) -> list[JournalRow]:
        """Return the newest rows, newest first."""
        return list(reversed(self.rows))[:limit]

    async def prune(self, *, now: int, ttl_s: int, max_rows: int) -> int:
        """Apply the TTL/row-cap bounds over the in-memory rows."""
        if ttl_s < 0 or max_rows < 0:
            raise ValueError("negative bound")
        kept: list[JournalRow] = list(self.rows)
        deleted = 0
        if ttl_s > 0:
            cutoff = now - ttl_s
            survivors = [row for row in kept if row.occurred_at >= cutoff]
            deleted += len(kept) - len(survivors)
            kept = survivors
        if max_rows > 0 and len(kept) > max_rows:
            deleted += len(kept) - max_rows
            kept = kept[-max_rows:]
        self.rows = kept
        return deleted


def build_events_settings(**overrides: Any) -> EventSettings:
    """Build an ``EventSettings`` snapshot with valid, test-friendly defaults.

    Args:
        **overrides: fields to override on top of ``queue_size=16`` (the schema minimum).

    Returns:
        A frozen ``EventSettings``.
    """
    values: dict[str, Any] = {"queue_size": 16}
    values.update(overrides)
    return EventSettings(**values)


def build_settings(tmp_path: Path) -> Settings:
    """Build a full ``Settings`` tree rooted under ``tmp_path`` (real-database tests)."""
    data_dir = tmp_path / "data"
    return Settings(
        app=AppSettings(
            data_dir=data_dir,
            log_dir=tmp_path / "logs",
            secrets_dir=tmp_path / "secrets",
        ),
        database=DatabaseSettings(
            path=data_dir / "unsloth_remote.db",
            backup_on_start=False,
            integrity_check="quick",
        ),
    )


# --------------------------------------------------------------------------- #
# Async helpers
# --------------------------------------------------------------------------- #


@asynccontextmanager
async def running(bus: EventBus, *, timeout_s: float = 2.0) -> AsyncIterator[EventBus]:
    """Start ``bus`` for the duration of the block and always stop it."""
    await bus.start()
    try:
        yield bus
    finally:
        await bus.stop(timeout_s)


async def until(predicate: Callable[[], bool], *, tries: int = 2000) -> None:
    """Wait (in small real sleeps) until ``predicate()`` is true.

    Raises:
        AssertionError: when the condition was not reached within ``tries`` turns.
    """
    for _ in range(tries):
        if predicate():
            return
        await asyncio.sleep(0.002)
    raise AssertionError("condition was not reached")


def worker_task_names() -> set[str]:
    """Return the names of the currently running ``events-sub-*``/journal tasks."""
    return {
        task.get_name()
        for task in asyncio.all_tasks()
        if task.get_name().startswith(("events-sub-", "events-journal"))
    }


# --------------------------------------------------------------------------- #
# Sample payloads — one instance per frozen event name
# --------------------------------------------------------------------------- #


def _is_union(annotation: Any) -> bool:
    """Report whether ``annotation`` is a ``X | Y`` union."""
    origin = get_origin(annotation)
    return origin is types.UnionType or str(origin) == "typing.Union"


def _sample_value(annotation: Any) -> Any:
    """Build one valid value for a payload field annotation."""
    if _is_union(annotation):
        candidates = [arg for arg in get_args(annotation) if arg is not type(None)]
        return _sample_value(candidates[0]) if candidates else None
    if get_origin(annotation) is tuple:
        args = [arg for arg in get_args(annotation) if arg is not Ellipsis]
        return (_sample_value(args[0]),) if args else ()
    if annotation is str:
        return "x"
    if annotation is int:
        return 0
    if annotation is bool:
        return False
    if annotation is float:
        return 0.0
    if annotation is datetime:
        return START
    if isinstance(annotation, type) and issubclass(annotation, StrEnum):
        return next(iter(annotation))
    raise AssertionError(f"no sample value for annotation {annotation!r}")


def sample_payload(name: str) -> object:
    """Build a minimal valid payload instance for one frozen event name."""
    payload_cls = payload_type(name)
    hints = get_type_hints(payload_cls)
    return payload_cls(
        **{item.name: _sample_value(hints[item.name]) for item in fields(payload_cls)}
    )


def all_event_names() -> tuple[str, ...]:
    """Return every frozen event name in registry order."""
    return tuple(EVENT_PAYLOAD_TYPES)


def leaf_annotations(annotation: Any) -> Iterator[Any]:
    """Yield the leaf annotations of a payload field annotation."""
    if _is_union(annotation):
        for arg in get_args(annotation):
            if arg is not type(None):
                yield from leaf_annotations(arg)
        return
    if get_origin(annotation) is tuple:
        for arg in get_args(annotation):
            if arg is not Ellipsis:
                yield from leaf_annotations(arg)
        return
    yield annotation
