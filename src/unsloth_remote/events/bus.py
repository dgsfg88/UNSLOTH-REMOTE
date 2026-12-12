"""The bounded, isolated, at-most-once event bus (task P2-3, §4.3.3).

Semantics, all frozen in ``docs/INTERFACES.md`` §4.3.3 and implemented here:

======================  ==============================================================
Model                   at-most-once, best-effort, in-process. The bus is observability
                        and wake-up, never the record of truth; every consumer can
                        rebuild state from SQLite.
Backpressure            one bounded ``asyncio.Queue`` per subscription
                        (``events.queue_size``, default 1024). ``publish`` is
                        synchronous: ``put_nowait`` only, never blocks, never raises.
Overflow                the event is dropped **for that subscription only**, the drop
                        counters are incremented and a WARNING is emitted once the
                        threshold (``events.drop_warn_threshold``, 100 per minute) is
                        reached. A drop never fails the publisher and never reaches
                        another subscriber.
Isolation               one worker task per subscription; a handler exception is caught,
                        counted and logged, and the subscription continues. A handler
                        slower than ``events.subscriber_timeout_s`` is cancelled, logged
                        and counted — it cannot stall another subscriber and it cannot
                        become an orphan task.
Ordering                FIFO per subscription. No global order; ``seq`` +
                        ``occurred_at`` give the total order for the journal only.
Journal                 every valid event is handed to :class:`~.journal.EventJournal`
                        asynchronously; the bus never awaits a write.
Correlation             ``corr_id``/``causation_id`` are carried unchanged on the
                        envelope (:func:`~.factory.EventFactory` builds them).
Latch                   not here: see :mod:`.latch` for single-resolution waiters.
Limits                  ``publish`` is loop-thread only (no lock, by design); events
                        published before :meth:`EventBus.start` wait in the
                        per-subscription queues and are delivered after it; events
                        published after :meth:`EventBus.stop` are queued with no
                        consumer (and dropped once the queue is full); nothing is
                        replayed after a restart; :meth:`EventBus.drain` bounds the
                        shutdown flush.
======================  ==============================================================

No scheduler, no periodic job and no business handler lives in this module.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from unsloth_remote.config import EventSettings
from unsloth_remote.ports import Event, EventHandler, Subscription
from unsloth_remote.ports import EventBus as EventBusPort

from .drops import DropCounter
from .journal import EventJournal
from .types import payload_type, validate_payload

__all__ = ["BusStats", "BusSubscription", "EventBus"]

_LOG = logging.getLogger("unsloth_remote.events")


@dataclass(frozen=True, slots=True)
class BusStats:
    """A point-in-time snapshot of the bus counters (health/reporting only).

    Attributes:
        published: :meth:`EventBus.publish` calls, including rejected ones.
        delivered: successful handler invocations.
        unrouted: events with no live subscription (normal, not an error).
        dropped: per-subscription drops caused by a full queue.
        handler_errors: handler exceptions plus handler timeouts.
        rejected: publishes refused because the name/payload pairing was invalid.
        subscriptions: live subscriptions.
        pending: sum of all subscription queue depths.
        journal_dropped: journal rows dropped because the journal queue was full.
        journal_errors: journal writes that failed or were refused.

    Failure modes: none; a frozen value.
    """

    published: int
    delivered: int
    unrouted: int
    dropped: int
    handler_errors: int
    rejected: int
    subscriptions: int
    pending: int
    journal_dropped: int
    journal_errors: int


@dataclass(frozen=True, slots=True, eq=False)
class BusSubscription(Subscription):
    """A live subscription returned by :meth:`EventBus.subscribe`.

    It is the frozen :class:`~unsloth_remote.ports.Subscription` carrier plus a handle to
    its queue. ``names``/``dropped``/``errors`` are the frozen fields, and the two
    counters are kept **live** by the bus (they are updated in place through
    ``object.__setattr__``, which is how a frozen dataclass exposes a counter read).

    ``eq=False`` on purpose: the counters change, so a subscription must never be used as
    a dictionary key or a set member. The bus keys its own registry by an integer token.
    """

    _state: _SubState = field(repr=False, compare=False)

    def close(self) -> None:
        """Detach this subscription and stop its worker.

        Inputs: none. Outputs: ``None``.

        Failure modes: never raises. Calling it twice is a no-op; queued events that
        were not delivered yet are discarded (at-most-once, §4.3.3); a handler that
        closes its own subscription is not cancelled mid-call — the worker exits after
        the handler returns.
        """
        self._state.close()


class _SubState:
    """Mutable bookkeeping for one subscription (never exposed; the carrier is frozen)."""

    __slots__ = (
        "closed",
        "delivered",
        "detach",
        "drops",
        "dropped",
        "errors",
        "handler",
        "names",
        "queue",
        "subscription",
        "task",
        "token",
    )

    def __init__(
        self,
        token: int,
        names: tuple[str, ...],
        handler: EventHandler,
        queue: asyncio.Queue[Event],
        drops: DropCounter,
        detach: Callable[[_SubState], None],
    ) -> None:
        self.token = token
        self.names = names
        self.handler = handler
        self.queue = queue
        self.drops = drops
        self.detach = detach
        self.subscription: BusSubscription | None = None
        self.task: asyncio.Task[None] | None = None
        self.dropped = 0
        self.errors = 0
        self.delivered = 0
        self.closed = False

    def close(self) -> None:
        """Detach through the owning bus (one path, so no state is left behind)."""
        self.detach(self)


class EventBus(EventBusPort):
    """Concrete :class:`~unsloth_remote.ports.EventBus` (§4.3.3).

    One instance per process, created by the composition root (P2-5) with the frozen
    ``events.*`` settings and, optionally, a journal. The class holds no module-level
    state: two buses in one test process are fully independent.

    Lifecycle: ``bus = EventBus(settings.events, journal=journal)`` → ``await bus.start()``
    → publish/subscribe → ``await bus.stop()``. Subscribing before ``start`` is supported
    and events wait in the per-subscription queues.

    The explicit inheritance from the protocol is deliberate: it makes ``mypy`` verify the
    three frozen methods (``subscribe``/``publish``/``drain``) against §4.2.9 instead of
    trusting a duck-typed class.
    """

    def __init__(self, settings: EventSettings, *, journal: EventJournal | None = None) -> None:
        """Build a stopped bus.

        Args:
            settings: the frozen ``events.*`` snapshot (queue size, subscriber timeout,
                drop threshold).
            journal: the optional bounded journal. When given, the bus starts and stops
                it and submits every valid event to it without awaiting.

        Failure modes: none; no task or queue is created here.
        """
        self._settings = settings
        self._journal = journal
        self._timeout_s = float(settings.subscriber_timeout_s)
        self._by_name: dict[str, list[_SubState]] = {}
        self._states: dict[int, _SubState] = {}
        self._next_token = 0
        self._running = False
        self._published = 0
        self._delivered = 0
        self._unrouted = 0
        self._dropped = 0
        self._handler_errors = 0
        self._rejected = 0

    # -- inspection -------------------------------------------------------- #

    @property
    def journal(self) -> EventJournal | None:
        """The attached journal, if any (``tail``/``count`` live there)."""
        return self._journal

    @property
    def running(self) -> bool:
        """``True`` between :meth:`start` and :meth:`stop`."""
        return self._running

    @property
    def stats(self) -> BusStats:
        """Return the counter snapshot. Never raises."""
        journal_dropped = 0 if self._journal is None else self._journal.dropped
        journal_errors = 0 if self._journal is None else self._journal.errors
        return BusStats(
            published=self._published,
            delivered=self._delivered,
            unrouted=self._unrouted,
            dropped=self._dropped,
            handler_errors=self._handler_errors,
            rejected=self._rejected,
            subscriptions=len(self._states),
            pending=sum(state.queue.qsize() for state in self._states.values()),
            journal_dropped=journal_dropped,
            journal_errors=journal_errors,
        )

    # -- lifecycle --------------------------------------------------------- #

    async def start(self) -> None:
        """Start one worker per live subscription and the journal writer.

        Inputs: none. Outputs: ``None``.

        Failure modes: calling it twice is a no-op. A subscription whose handler returns
        immediately is harmless: its worker simply waits on the queue.
        """
        if self._running:
            return
        self._running = True
        for state in tuple(self._states.values()):
            if not state.closed:
                self._spawn(state)
        if self._journal is not None:
            self._journal.start()

    async def drain(self, timeout_s: float) -> None:
        """Wait until every queued event has been handled, bounded by ``timeout_s``.

        Args:
            timeout_s: best-effort budget in seconds.

        Returns:
            ``None``.

        Failure modes: a timeout is logged as a WARNING (``events.drain_timeout``) and
        never raised; propagates :class:`asyncio.CancelledError`. A drain on a stopped
        bus is a no-op because no worker is consuming the queues.
        """
        if not self._running:
            return
        queues = [state.queue for state in self._states.values() if not state.closed]
        if not queues:
            return
        try:
            async with asyncio.timeout(max(0.0, timeout_s)):
                await asyncio.gather(*(queue.join() for queue in queues))
        except TimeoutError:
            _LOG.warning(
                "events.drain_timeout",
                extra={
                    "subscriptions": len(queues),
                    "pending": sum(queue.qsize() for queue in queues),
                },
            )

    async def stop(self, timeout_s: float = 5.0) -> None:
        """Flush, then stop every worker and the journal. Idempotent.

        Args:
            timeout_s: best-effort budget for the drain and the journal flush.

        Returns:
            ``None``.

        Failure modes: never raises for a slow handler or a slow journal — both are
        logged. Every worker task is cancelled and awaited, so no task is left behind;
        subscriptions stay registered, so a restart re-creates their workers.
        """
        await self.drain(timeout_s)
        self._running = False
        tasks: list[asyncio.Task[None]] = []
        for state in self._states.values():
            task, state.task = state.task, None
            if task is not None:
                tasks.append(task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._journal is not None:
            await self._journal.stop(timeout_s)

    # -- registration ------------------------------------------------------ #

    def subscribe(
        self,
        names: Sequence[str] | str,
        handler: EventHandler,
        *,
        queue_size: int | None = None,
    ) -> Subscription:
        """Register a subscriber with its own bounded queue.

        Args:
            names: one frozen event name, or several. Duplicates collapse — a
                subscription never receives one event twice.
            handler: the async callable of :class:`~unsloth_remote.ports.EventHandler`.
            queue_size: override ``events.queue_size`` for this subscription.

        Returns:
            A :class:`BusSubscription`; ``close()`` detaches it.

        Failure modes:
            * :class:`ValueError` for an unknown event name (§4.3.2 freezes the set, so
              this is a programming error), for an empty name list, or for a
              ``queue_size`` below ``1``.
            * Never raises for a full queue: overflow is a drop plus a counter.
        """
        resolved = (names,) if isinstance(names, str) else tuple(names)
        if not resolved:
            raise ValueError("a subscription needs at least one event name")
        for name in resolved:
            payload_type(name)  # ValueError for an unknown name
        unique = tuple(dict.fromkeys(resolved))
        size = self._settings.queue_size if queue_size is None else queue_size
        if size < 1:
            raise ValueError("queue_size must be >= 1")

        state = _SubState(
            token=self._next_token,
            names=unique,
            handler=handler,
            queue=asyncio.Queue(maxsize=size),
            drops=DropCounter(self._settings.drop_warn_threshold),
            detach=self._detach,
        )
        self._next_token += 1
        subscription = BusSubscription(names=unique, dropped=0, errors=0, _state=state)
        state.subscription = subscription
        self._states[state.token] = state
        for name in unique:
            self._by_name.setdefault(name, []).append(state)
        if self._running:
            self._spawn(state)
        return subscription

    def _detach(self, state: _SubState) -> None:
        """Remove one subscription from every registry and cancel its worker.

        Args:
            state: the subscription state.

        Outputs: ``None``. Failure modes: never raises; a second call is a no-op.
        """
        if state.closed:
            return
        state.closed = True
        self._states.pop(state.token, None)
        for name in state.names:
            bucket = self._by_name.get(name)
            if bucket is None:
                continue
            if state in bucket:
                bucket.remove(state)
            if not bucket:
                self._by_name.pop(name, None)
        task, state.task = state.task, None
        if task is not None and task is not _current_task():
            task.cancel()

    # -- publishing -------------------------------------------------------- #

    def publish(self, event: Event) -> None:
        """Publish one event without blocking.

        Args:
            event: a frozen :class:`~unsloth_remote.ports.Event`.

        Returns:
            ``None``.

        Failure modes: **never raises and never blocks** (§4.3.3). A name/payload
        mismatch increments ``rejected`` and logs a WARNING instead of raising; a full
        subscription queue drops the event for that subscriber only, increments the drop
        counters and logs a WARNING past the threshold. The journal, when attached, is
        handed every valid event asynchronously and cannot fail this call.
        """
        self._published += 1
        name = event.name
        valid = True
        try:
            validate_payload(name, event.payload)
        except ValueError as exc:
            valid = False
            self._rejected += 1
            _LOG.warning(
                "events.payload_rejected",
                extra={"event_name": name, "error": type(exc).__name__},
            )
        if valid and self._journal is not None:
            self._journal.submit(event)
        if not valid:
            return
        subscribers = self._by_name.get(name)
        if not subscribers:
            self._unrouted += 1
            return
        try:
            for state in tuple(subscribers):
                if state.closed:
                    continue
                try:
                    state.queue.put_nowait(event)
                except asyncio.QueueFull:
                    self._drop(state, name)
        except Exception as exc:  # noqa: BLE001 - publish must never raise (§4.3.3)
            _LOG.error(
                "events.publish_failed",
                extra={"event_name": name, "error": type(exc).__name__},
            )

    def _drop(self, state: _SubState, name: str) -> None:
        """Count one overflow drop for one subscription and warn past the threshold.

        Args:
            state: the slow subscription.
            name: the event name that did not fit (never a body).

        Outputs: ``None``. Failure modes: none.
        """
        state.dropped += 1
        self._dropped += 1
        self._sync(state)
        if state.drops.hit():
            _LOG.warning(
                "events.dropped",
                extra={
                    "event_name": name,
                    "subscriber": state.token,
                    "dropped": state.dropped,
                    "windowed": state.drops.windowed,
                    "threshold": self._settings.drop_warn_threshold,
                },
            )

    # -- the worker -------------------------------------------------------- #

    def _spawn(self, state: _SubState) -> None:
        """Create the worker task for one subscription.

        Args:
            state: the subscription state.

        Outputs: ``None``. Failure modes: :class:`RuntimeError` when no loop is running —
        :meth:`start` is async, so this can only happen if a caller breaks the contract.
        """
        if state.task is not None:
            return
        loop = asyncio.get_running_loop()
        state.task = loop.create_task(self._run(state), name=f"events-sub-{state.token}")

    async def _run(self, state: _SubState) -> None:
        """Consume one subscription's queue until cancelled.

        Args:
            state: the subscription state.

        Failure modes: propagates :class:`asyncio.CancelledError` when the worker itself
        is cancelled (:meth:`stop`) or the subscription is closed. A ``CancelledError``
        raised **by a handler** is not a bus cancellation: it is counted, logged and the
        worker keeps its subscription alive instead of dying silently.
        """
        queue = state.queue
        while not state.closed:
            event = await queue.get()
            try:
                await self._invoke(state, event)
            except asyncio.CancelledError:
                if state.closed or _task_is_cancelling():
                    raise
                state.errors += 1
                self._handler_errors += 1
                self._sync(state)
                _LOG.error(
                    "events.handler_cancelled",
                    extra={"event_name": event.name, "subscriber": state.token},
                )
            finally:
                queue.task_done()

    async def _invoke(self, state: _SubState, event: Event) -> None:
        """Call one handler under the subscriber timeout, isolating every failure.

        Args:
            state: the subscription state.
            event: the event to deliver.

        Failure modes: catches every handler exception and the timeout; propagates only
        the cancellation of the worker itself (stop/close), which is not a handler
        failure.
        """
        try:
            async with asyncio.timeout(self._timeout_s):
                await state.handler(event)
        except TimeoutError:
            state.errors += 1
            self._handler_errors += 1
            self._sync(state)
            _LOG.warning(
                "events.handler_timeout",
                extra={
                    "event_name": event.name,
                    "subscriber": state.token,
                    "timeout_s": self._timeout_s,
                },
            )
        except Exception as exc:  # noqa: BLE001 - a handler must never stop the bus
            state.errors += 1
            self._handler_errors += 1
            self._sync(state)
            _LOG.warning(
                "events.handler_error",
                extra={
                    "event_name": event.name,
                    "subscriber": state.token,
                    "error": type(exc).__name__,
                },
            )
        else:
            state.delivered += 1
            self._delivered += 1

    @staticmethod
    def _sync(state: _SubState) -> None:
        """Publish the live counters onto the frozen subscription carrier.

        Args:
            state: the subscription state.

        Outputs: ``None``. Failure modes: none — ``object.__setattr__`` is the only way
        to update a frozen dataclass field, and it is exactly what ``__init__`` uses.
        """
        subscription = state.subscription
        if subscription is None:  # pragma: no cover - always set before registration
            return
        object.__setattr__(subscription, "dropped", state.dropped)
        object.__setattr__(subscription, "errors", state.errors)


def _current_task() -> Any:
    """Return the running task, or ``None`` outside a loop.

    Failure modes: none; used only to avoid cancelling a worker from inside itself.
    """
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def _task_is_cancelling() -> bool:
    """Report whether the running task has a pending cancellation request.

    Returns:
        ``True`` when :meth:`asyncio.Task.cancel` was called on this task, so a
        ``CancelledError`` is a real shutdown and must be re-raised. ``False`` means the
        exception came from the handler body.

    Failure modes: none; returns ``True`` outside a loop so a shutdown is never
    swallowed.
    """
    task = _current_task()
    if task is None:
        return True
    try:
        return bool(task.cancelling())
    except AttributeError:  # pragma: no cover - Python < 3.11 has no cancelling()
        return True
