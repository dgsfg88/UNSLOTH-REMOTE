"""Concurrency and cancellation: no double start/stop, no lost work, no leaked task.

Acceptance criterion 8 of task P2-6. The lifecycle lock, the single-writer storage
executor and the resolve-once latch are the three places where two coroutines meet; each
is exercised here with the real objects (``ARCHITECTURE.md`` §1.4, §4.6.1).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from core_support import (
    SHUTDOWN_ORDER,
    STARTUP_ORDER,
    build_settings,
    count_rows,
    event_tasks,
    make_runtime,
    notify_event,
)

import unsloth_remote.lifecycle as lifecycle_module
from unsloth_remote.events import EventFactory, SingleResolutionLatch
from unsloth_remote.lifecycle import LifecycleStep, Runtime, RuntimePhase
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import ApprovalState, Decision, DeliveryStatus
from unsloth_remote.storage import Database

pytestmark = pytest.mark.integration


async def test_three_concurrent_starts_run_the_sequence_once(tmp_path: Path) -> None:
    runtime = make_runtime(
        build_settings(tmp_path), clock=ManualClock(), ids=SequenceIdGenerator(), cwd=tmp_path
    )

    results = await asyncio.gather(runtime.start(), runtime.start(), runtime.start())

    assert results == [None, None, None]
    assert runtime.phase is RuntimePhase.RUNNING
    assert runtime.steps == STARTUP_ORDER
    assert runtime.steps.count(LifecycleStep.CONFIG) == 1
    assert runtime.steps.count(LifecycleStep.STORAGE) == 1
    assert runtime.db is not None
    assert (await runtime.health()).ready is True

    await runtime.stop()
    assert runtime.phase is RuntimePhase.STOPPED


async def test_concurrent_stops_shut_down_once(tmp_path: Path) -> None:
    runtime = make_runtime(
        build_settings(tmp_path), clock=ManualClock(), ids=SequenceIdGenerator(), cwd=tmp_path
    )
    await runtime.start()

    await asyncio.gather(runtime.stop(), runtime.stop(), runtime.stop())

    assert runtime.phase is RuntimePhase.STOPPED
    for step in SHUTDOWN_ORDER:
        assert runtime.steps.count(step) == 1, step
    assert runtime.checkpoint_result is not None
    assert runtime.db is None
    assert event_tasks() == set()


async def test_concurrent_publishes_and_writes_all_land(tmp_path: Path) -> None:
    runtime = make_runtime(
        build_settings(tmp_path, event_queue_size=256),
        clock=ManualClock(),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
    )
    await runtime.start()
    bus = runtime.bus
    journal = runtime.journal
    database = runtime.db
    assert bus is not None and journal is not None and database is not None
    factory = EventFactory(clock=runtime.clock, ids=runtime.ids)

    async def work(index: int) -> None:
        bus.publish(notify_event(factory, number=index))
        await database.settings_kv.set(f"worker.{index:02d}", index, now=index)

    try:
        await asyncio.gather(*(work(index) for index in range(20)))
        await bus.drain(5.0)
        await journal.drain(5.0)

        assert bus.stats.published == 20
        assert bus.stats.dropped == 0
        assert journal.errors == 0
        assert await count_rows(database, "events") == 20
        assert await count_rows(database, "settings") == 20
        stored = await database.settings_kv.get_all(prefix="worker.")
        assert stored == {f"worker.{index:02d}": index for index in range(20)}
    finally:
        await runtime.stop()
    assert event_tasks() == set()


async def test_a_cancelled_waiter_consumes_nothing_and_a_later_wait_succeeds(
    clock: ManualClock,
) -> None:
    latch = SingleResolutionLatch(clock=clock)
    key = "apr_" + "4" * 16
    waiter = asyncio.create_task(latch.wait(key, clock.monotonic() + 30))
    await asyncio.sleep(0)
    assert latch.resolved(key) is False

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert latch.resolved(key) is False
    assert latch.pending == 1

    decision = Decision(
        state=ApprovalState.denied,
        decided_at=clock.now(),
        decided_by=555,
        reason=None,
        delivery=DeliveryStatus.first,
    )
    latch.resolve(key, decision)
    assert await latch.wait(key, clock.monotonic() + 1) == decision
    assert latch.resolved(key) is True
    assert latch.pending == 0

    latch.forget(key)
    assert len(latch) == 0


async def test_every_waiter_of_one_approval_gets_the_same_decision(
    clock: ManualClock,
) -> None:
    latch = SingleResolutionLatch(clock=clock)
    key = "apr_" + "5" * 16
    waiters = [asyncio.create_task(latch.wait(key, clock.monotonic() + 30)) for _ in range(4)]
    await asyncio.sleep(0)

    decision = Decision(
        state=ApprovalState.approved,
        decided_at=clock.now(),
        decided_by=555,
        reason="ok",
        delivery=DeliveryStatus.first,
    )
    latch.resolve(key, decision)

    results = await asyncio.gather(*waiters)
    assert results == [decision, decision, decision, decision]
    assert latch.pending == 0


async def test_a_cancelled_start_rolls_everything_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowDatabase(Database):
        @classmethod
        async def open(cls, *args: object, **kwargs: object) -> Database:
            started.set()
            await release.wait()
            return await Database.open(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(lifecycle_module, "Database", _SlowDatabase)
    runtime = make_runtime(
        build_settings(tmp_path), clock=ManualClock(), ids=SequenceIdGenerator(), cwd=tmp_path
    )
    baseline = {task.get_name() for task in asyncio.all_tasks()}

    task = asyncio.create_task(runtime.start())
    await asyncio.wait_for(started.wait(), 2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.db is None
    assert runtime.bus is None
    assert runtime.journal is None
    assert runtime.log_setup is None
    assert runtime.steps[:3] == (
        LifecycleStep.CONFIG,
        LifecycleStep.LOGGING,
        LifecycleStep.SECRETS,
    )
    assert runtime.steps[-1] is LifecycleStep.ROLLBACK
    assert not (tmp_path / "data").exists()

    await asyncio.sleep(0)
    assert event_tasks() == set()
    assert {task.get_name() for task in asyncio.all_tasks()} - baseline == set()

    # A failed runtime is terminal and stop() is a no-op, never a second rollback.
    await runtime.stop()
    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.steps[-1] is LifecycleStep.ROLLBACK


async def test_a_runtime_survives_repeated_start_stop_cycles(tmp_path: Path) -> None:
    settings = build_settings(tmp_path)
    for _cycle in range(3):
        runtime = Runtime(settings, clock=ManualClock(), ids=SequenceIdGenerator(), cwd=tmp_path)
        await runtime.start()
        assert (await runtime.health()).ready is True
        await runtime.stop()
        assert runtime.phase is RuntimePhase.STOPPED
        assert event_tasks() == set()
