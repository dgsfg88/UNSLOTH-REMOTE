"""In-flight handler task tracking (P3-1 requirement 6: no orphan tasks)."""

from __future__ import annotations

import asyncio

import pytest

from unsloth_remote.telegram.tasks import HandlerTasks

pytestmark = pytest.mark.unit


async def test_a_running_handler_is_counted_and_untracked_on_exit() -> None:
    """The registry only holds tasks that are actually running."""
    tasks = HandlerTasks()
    release = asyncio.Event()

    async def handler() -> None:
        with tasks.track_current():
            await release.wait()

    task = asyncio.create_task(handler())
    await asyncio.sleep(0)
    assert tasks.active == 1
    release.set()
    await task
    assert tasks.active == 0


async def test_cancel_all_cancels_a_blocked_handler() -> None:
    """Shutdown must not wait forever for a handler blocked on I/O."""
    tasks = HandlerTasks()
    started = asyncio.Event()

    async def handler() -> None:
        with tasks.track_current():
            started.set()
            await asyncio.sleep(3600)

    task = asyncio.create_task(handler())
    await started.wait()
    cancelled = await tasks.cancel_all(timeout_s=1.0)
    assert cancelled == 1
    assert task.cancelled() is True
    assert tasks.active == 0


async def test_cancel_all_is_a_no_op_when_nothing_runs() -> None:
    """A clean shutdown cancels nothing and does not raise."""
    tasks = HandlerTasks()
    assert await tasks.cancel_all(timeout_s=0.1) == 0


async def test_tracking_outside_a_running_task_is_harmless() -> None:
    """A direct handler call in a test must not need an event loop task."""
    tasks = HandlerTasks()
    with tasks.track_current():
        assert tasks.active == 1
    assert tasks.active == 0
