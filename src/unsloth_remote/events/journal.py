"""The bounded, best-effort events journal (task P2-3, §4.3.3 / Q-4.12).

The bus is **at-most-once and never the source of truth**. The journal exists for two
jobs only: it is the durable consumer-idempotency key (``event_id``) and the post-mortem
aid that is ordered independently of the audit. It is bounded by
``events.journal_ttl_s`` (24 h) **and** ``events.journal_max_rows`` (200 000), it holds
no message body, and it is pruned by the startup reconciliation
(``storage.reconcile`` step 7) — this module never schedules anything.

Why the write is asynchronous
-----------------------------

``EventBus.publish`` is synchronous and must never block or raise (§4.3.3). A journal
write is a SQLite transaction, so it runs on its own single consumer task behind a
bounded queue:

* :meth:`EventJournal.submit` only enqueues — it never awaits, never raises;
* a full journal queue drops the *diagnostic row* and increments ``dropped``, it never
  touches the producer and never blocks delivery to subscribers;
* a store failure (busy, locked, constraint) is counted, logged as a WARNING with the
  event **name** and the exception class only, and the writer keeps going.

Why this module does not import ``storage``
-------------------------------------------

§4.1.2 allows ``events`` to import ``config``, ``monitoring``, ``errors`` and ``ports``
— **not** ``storage``. The journal therefore depends on the structural
:class:`JournalStore` protocol and the composition root (P2-5) passes
``Database.events_journal`` wrapped in :class:`RepositoryJournalStore`. :class:`JournalRow`
declares exactly the nine columns ``EventJournalRepository.append`` reads, so the
repository accepts it unchanged and neither module needs the other at import time.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Final, Protocol, cast, runtime_checkable

from unsloth_remote.config import EventSettings
from unsloth_remote.ports import Clock, Event

from .drops import DropCounter
from .types import FORBIDDEN_PAYLOAD_KEYS

__all__ = [
    "MAX_PAYLOAD_JSON_CHARS",
    "EventJournal",
    "JournalRow",
    "JournalStore",
    "RepositoryJournalStore",
    "payload_to_json",
]

_LOG = logging.getLogger("unsloth_remote.events")

#: A payload is ids, digests, counts and enums; anything larger than this is a bug or a
#: body that slipped in. The guard is deliberately generous (§3.3.2 keeps tool payloads
#: far smaller) and a rejection is counted, never raised at the producer.
MAX_PAYLOAD_JSON_CHARS: Final[int] = 8192

#: JSON separators: canonical, compact and stable across runs (no insignificant spaces).
_SEPARATORS: Final[tuple[str, str]] = (",", ":")


@dataclass(frozen=True, slots=True)
class JournalRow:
    """One ``events`` journal row (§4.6.2) — ids, counts and a frozen payload.

    The nine fields are the nine columns ``EventJournalRepository.append`` copies, in
    the same order, with the same types, so the repository consumes this value directly
    (no storage import here, no re-mapping there).

    Attributes:
        event_id: ``evt_`` + 16 hex; the primary key and the idempotency key.
        name: the §4.3.2 event name.
        seq: the per-process monotonic tie-breaker from the envelope.
        occurred_at: epoch **seconds** (the envelope's UTC datetime, truncated).
        corr_id: ``corr_`` + 16 hex, or ``None``.
        causation_id: the causing event/request id, or ``None``.
        origin_module: the publishing module.
        payload_json: the canonical JSON of the frozen payload — never a body.
        created_at: epoch seconds when the row was written.

    Failure modes: none; a frozen value with no I/O.
    """

    event_id: str
    name: str
    seq: int
    occurred_at: int
    corr_id: str | None
    causation_id: str | None
    origin_module: str
    payload_json: str
    created_at: int


@runtime_checkable
class JournalStore(Protocol):
    """The journal persistence seam (§4.3.3).

    Implemented by :class:`RepositoryJournalStore` over ``storage`` in production and by
    an in-memory fake in tests. The methods mirror ``EventJournalRepository`` exactly.
    """

    async def append(self, row: JournalRow) -> None:
        """Append one row.

        Args:
            row: the row to store.

        Returns:
            ``None``.

        Failure modes: raises the storage taxonomy (``storage_busy``,
        ``storage_unavailable``, ``storage_constraint``); the journal counts the failure
        and keeps going — a journal failure never fails the producing operation.
        """
        ...

    async def count(self) -> int:
        """Return the number of stored rows. Failure modes: the storage taxonomy."""
        ...

    async def tail(self, *, limit: int = 50) -> Sequence[JournalRow]:
        """Return the newest rows, newest first.

        Args:
            limit: maximum number of rows.

        Returns:
            Up to ``limit`` rows.

        Failure modes: the storage taxonomy.
        """
        ...

    async def prune(self, *, now: int, ttl_s: int, max_rows: int) -> int:
        """Apply the frozen two-part bound (TTL, then row cap).

        Args:
            now: epoch seconds.
            ttl_s: ``events.journal_ttl_s``; ``0`` disables the TTL bound.
            max_rows: ``events.journal_max_rows``; ``0`` disables the row cap.

        Returns:
            Number of deleted rows.

        Failure modes: :class:`ValueError` for a negative bound; the storage taxonomy.
        """
        ...


class RepositoryJournalStore:
    """Adapter from :class:`JournalStore` to ``Database.events_journal`` (P2-5 wires it).

    ``EventJournalRepository`` is deliberately duck-typed for ``append`` (it copies nine
    named attributes from the record it is given), so a :class:`JournalRow` is accepted
    as-is. The repository is typed as ``Any`` here only because naming its class would
    require the ``storage`` import that §4.1.2 forbids in this module.
    """

    def __init__(self, repository: Any) -> None:
        """Bind one repository instance.

        Args:
            repository: an ``EventJournalRepository`` (or anything with the same four
                coroutines).

        Failure modes:
            * :class:`ValueError` when ``repository`` is ``None`` — wiring a missing
              repository is a composition-root defect, not a runtime condition.
        """
        if repository is None:
            raise ValueError("RepositoryJournalStore requires an events journal repository")
        self._repository = repository

    async def append(self, row: JournalRow) -> None:
        """Append one row through the repository. Failure modes: the storage taxonomy."""
        await self._repository.append(row)

    async def count(self) -> int:
        """Return the stored row count. Failure modes: the storage taxonomy."""
        return int(await self._repository.count())

    async def tail(self, *, limit: int = 50) -> Sequence[JournalRow]:
        """Return the newest rows, newest first. Failure modes: the storage taxonomy."""
        rows = await self._repository.tail(limit=limit)
        return cast("Sequence[JournalRow]", rows)

    async def prune(self, *, now: int, ttl_s: int, max_rows: int) -> int:
        """Apply the frozen two-part bound. Failure modes: :class:`ValueError`, storage."""
        return int(await self._repository.prune(now=now, ttl_s=ttl_s, max_rows=max_rows))


# --------------------------------------------------------------------------- #
# Serialisation — the only place a payload becomes text
# --------------------------------------------------------------------------- #


def _encode_value(name: str, value: object) -> object:
    """Convert one payload field into a JSON-safe value.

    Args:
        name: the field name, used only in the error message.
        value: the field value (primitive, enum, ``datetime`` or a tuple of those).

    Returns:
        ``None``/``bool``/``int``/``float``/``str``/``list`` — whatever
        :func:`json.dumps` accepts.

    Failure modes:
        * :class:`ValueError` for an unsupported type or a naive ``datetime``; a payload
          that reaches this branch is a §4.3.2 violation, so the journal counts the
          rejection instead of writing an ambiguous row.
    """
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, Enum):
        return str(value.value)
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError(f"payload field {name!r} carries a naive datetime")
        return value.astimezone(tz=UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, tuple):
        return [_encode_value(name, item) for item in value]
    raise ValueError(f"payload field {name!r} has unsupported type {type(value).__name__}")


def payload_to_json(payload: object) -> str:
    """Serialise one frozen payload into canonical, body-free JSON.

    Args:
        payload: a payload dataclass from :mod:`unsloth_remote.events.types`.

    Returns:
        A compact JSON object whose keys are the declared fields in declaration order,
        with enums as their string value and datetimes as ISO-8601 ``Z``.

    Failure modes:
        * :class:`TypeError` when ``payload`` is not a dataclass instance.
        * :class:`ValueError` when a field name is one of
          :data:`~unsloth_remote.events.types.FORBIDDEN_PAYLOAD_KEYS` (a body would reach
          the journal), when a field value has an unsupported type, or when the result
          exceeds :data:`MAX_PAYLOAD_JSON_CHARS`.
    """
    if not hasattr(payload, "__dataclass_fields__"):
        raise TypeError(f"{type(payload).__name__} is not an event payload dataclass")
    declared = fields(payload)  # type: ignore[arg-type]
    forbidden = sorted({item.name for item in declared} & FORBIDDEN_PAYLOAD_KEYS)
    if forbidden:
        raise ValueError(f"payload carries forbidden body keys: {', '.join(forbidden)}")
    document: dict[str, object] = {
        item.name: _encode_value(item.name, getattr(payload, item.name)) for item in declared
    }
    encoded = json.dumps(document, separators=_SEPARATORS, ensure_ascii=True)
    if len(encoded) > MAX_PAYLOAD_JSON_CHARS:
        raise ValueError(
            f"payload is {len(encoded)} chars; the journal cap is {MAX_PAYLOAD_JSON_CHARS}"
        )
    return encoded


def _epoch_seconds(value: datetime) -> int:
    """Convert one aware UTC datetime to epoch seconds.

    Args:
        value: the envelope timestamp.

    Returns:
        Whole seconds since the epoch.

    Failure modes: :class:`ValueError` for a naive datetime (§4.8.1 forbids one).
    """
    if value.tzinfo is None:
        raise ValueError("journal timestamps must be timezone-aware UTC datetimes")
    return int(value.timestamp())


# --------------------------------------------------------------------------- #
# The journal itself
# --------------------------------------------------------------------------- #


class EventJournal:
    """Bounded, asynchronous, best-effort event journal (§4.3.3, Q-4.12).

    Lifecycle matches the bus: :meth:`start` spawns the single writer task,
    :meth:`stop` drains and cancels it. Both are idempotent, so a restart of the bus does
    not leak a second writer. No task is created in ``__init__``.
    """

    def __init__(
        self,
        store: JournalStore | None,
        *,
        clock: Clock,
        settings: EventSettings,
    ) -> None:
        """Build an unstarted journal.

        Args:
            store: the persistence seam, or ``None`` for a journal-less run.
            clock: the injected clock (§4.8.1) — the only source of ``created_at``.
            settings: the frozen ``events.*`` settings (queue size, enabled flag, bounds).

        Failure modes: none; nothing is allocated beyond the queue.
        """
        self._store = store
        self._clock = clock
        self._settings = settings
        self._enabled = bool(settings.journal_enabled) and store is not None
        self._queue: asyncio.Queue[Event] | None = (
            asyncio.Queue(maxsize=settings.queue_size) if self._enabled else None
        )
        self._task: asyncio.Task[None] | None = None
        self._drops = DropCounter(settings.drop_warn_threshold)
        self._errors = 0
        self._written = 0

    # -- inspection -------------------------------------------------------- #

    @property
    def enabled(self) -> bool:
        """``True`` when rows are persisted (``events.journal_enabled`` plus a store)."""
        return self._enabled

    @property
    def dropped(self) -> int:
        """Rows dropped because the journal queue was full (never a producer error)."""
        return self._drops.total

    @property
    def errors(self) -> int:
        """Write attempts that failed (store error, payload rejection, oversized payload)."""
        return self._errors

    @property
    def written(self) -> int:
        """Rows accepted by the store since :meth:`start`."""
        return self._written

    @property
    def pending(self) -> int:
        """Queued rows not yet written (a depth, not a promise)."""
        return 0 if self._queue is None else int(self._queue.qsize())

    # -- lifecycle --------------------------------------------------------- #

    def start(self) -> None:
        """Start the single writer task.

        Inputs: none. Outputs: ``None``.

        Failure modes: requires a running event loop (the composition root starts the
        bus from an async context, §3.2.1); calling it twice is a no-op, and a disabled
        journal starts nothing.
        """
        if not self._enabled or self._task is not None:
            return
        self._task = asyncio.get_running_loop().create_task(self._run(), name="events-journal")

    async def stop(self, timeout_s: float = 5.0) -> None:
        """Drain the queue (bounded) and stop the writer task.

        Args:
            timeout_s: best-effort budget for the drain; the wait never exceeds it.

        Returns:
            ``None``.

        Failure modes: a drain timeout is logged as a WARNING and the remaining
        diagnostic rows are discarded — it is never raised, and no producer is affected.
        A journal that was never started returns immediately instead of waiting for a
        queue no task is consuming.
        """
        task, self._task = self._task, None
        if task is None:
            return
        await self.drain(timeout_s)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 - a shutting-down writer cannot fail the caller
            _LOG.warning("events.journal_writer_failed", extra={"error": "unexpected"})

    async def drain(self, timeout_s: float) -> None:
        """Wait until every queued row is written or the budget expires.

        Args:
            timeout_s: seconds.

        Returns:
            ``None``.

        Failure modes: a timeout is logged (``events.journal_drain_timeout``) and never
        raised; propagates :class:`asyncio.CancelledError`.
        """
        if self._queue is None:
            return
        try:
            async with asyncio.timeout(max(0.0, timeout_s)):
                await self._queue.join()
        except TimeoutError:
            _LOG.warning("events.journal_drain_timeout", extra={"pending": self.pending})

    # -- producing --------------------------------------------------------- #

    def submit(self, event: Event) -> None:
        """Enqueue one event for persistence. Never blocks, never raises.

        Args:
            event: the envelope that was just published to the bus.

        Returns:
            ``None``.

        Failure modes: none by contract. A full queue drops the *diagnostic row*,
        increments :attr:`dropped` and logs a WARNING once past
        ``events.drop_warn_threshold``; a disabled journal is silent.
        """
        if self._queue is None:
            return
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self._record_drop(event.name)
        except Exception:  # noqa: BLE001 - the producer must never see a journal failure
            self._record_drop(event.name)

    def _record_drop(self, name: str) -> None:
        """Count one dropped diagnostic row and warn once past the threshold.

        Args:
            name: the event name (never a body).

        Outputs: ``None``. Failure modes: none.
        """
        if self._drops.hit():
            _LOG.warning(
                "events.journal_queue_full",
                extra={
                    "event_name": name,
                    "dropped": self._drops.total,
                    "windowed": self._drops.windowed,
                    "threshold": self._settings.drop_warn_threshold,
                },
            )

    # -- reading ----------------------------------------------------------- #

    async def count(self) -> int:
        """Return the number of stored journal rows (``0`` without a store).

        Failure modes: the storage taxonomy — a diagnostic read may fail loudly, unlike
        a write from the bus.
        """
        if self._store is None:
            return 0
        return await self._store.count()

    async def tail(self, *, limit: int = 50) -> tuple[JournalRow, ...]:
        """Return the newest stored rows, newest first (diagnostics only).

        Args:
            limit: maximum number of rows.

        Returns:
            Up to ``limit`` rows; empty without a store.

        Failure modes: the storage taxonomy.
        """
        if self._store is None:
            return ()
        return tuple(await self._store.tail(limit=limit))

    async def prune(
        self,
        *,
        now: int,
        ttl_s: int | None = None,
        max_rows: int | None = None,
    ) -> int:
        """Apply the frozen TTL + row-cap bound now.

        Args:
            now: epoch seconds.
            ttl_s: override ``events.journal_ttl_s``; ``None`` uses the snapshot.
            max_rows: override ``events.journal_max_rows``; ``None`` uses the snapshot.

        Returns:
            Number of deleted rows (``0`` without a store).

        Failure modes: :class:`ValueError` for a negative bound; the storage taxonomy.
        The startup reconciliation already prunes, so this is only the explicit/manual
        path — this module schedules nothing.
        """
        if self._store is None:
            return 0
        return await self._store.prune(
            now=now,
            ttl_s=self._settings.journal_ttl_s if ttl_s is None else ttl_s,
            max_rows=self._settings.journal_max_rows if max_rows is None else max_rows,
        )

    # -- the writer -------------------------------------------------------- #

    async def _run(self) -> None:
        """Consume the queue forever; stop on cancellation. Never raises.

        Failure modes: propagates :class:`asyncio.CancelledError` (the only exit).
        Every exception from the store or the serialiser is caught and counted.
        """
        queue = self._queue
        if queue is None:
            return
        while True:
            event = await queue.get()
            try:
                await self._write(event)
            finally:
                queue.task_done()

    async def _write(self, event: Event) -> None:
        """Persist one event as a journal row, swallowing every failure.

        Args:
            event: the envelope to persist.

        Returns:
            ``None``.

        Failure modes: none — a rejection increments :attr:`errors` and logs the event
        **name** plus the exception class only (never ``str(exc)``, which could carry a
        row value or a path; §9.2/§4.4.1).
        """
        try:
            row = JournalRow(
                event_id=event.event_id,
                name=event.name,
                seq=event.seq,
                occurred_at=_epoch_seconds(event.occurred_at),
                corr_id=event.corr_id,
                causation_id=event.causation_id,
                origin_module=event.origin_module,
                payload_json=payload_to_json(event.payload),
                created_at=_epoch_seconds(self._clock.now()),
            )
        except (TypeError, ValueError) as exc:
            self._errors += 1
            _LOG.error(
                "events.journal_payload_rejected",
                extra={"event_name": event.name, "error": type(exc).__name__},
            )
            return
        store = self._store
        if store is None:
            return
        try:
            await store.append(row)
        except Exception as exc:  # noqa: BLE001 - best effort by contract
            self._errors += 1
            _LOG.warning(
                "events.journal_append_failed",
                extra={"event_name": event.name, "error": type(exc).__name__},
            )
            return
        self._written += 1
