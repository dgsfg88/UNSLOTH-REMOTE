"""Tracking of in-flight handler tasks so shutdown cannot orphan one (task P3-1).

``python-telegram-bot`` runs each update inside a task of its own. ``Application.stop``
waits for the update queue to drain, but a handler blocked on slow I/O would make that
wait unbounded. The transport therefore records the task of every handler it starts and
has a bounded fallback: after the drain grace expires it cancels what is left.

The registry is deliberately tiny and transport-agnostic: it holds tasks, counts them
and cancels them. It never swallows :class:`asyncio.CancelledError` of its own caller
and it never logs — the caller owns the narrative.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager

__all__ = ["HandlerTasks"]


class HandlerTasks:
    """A set of the ``asyncio`` tasks currently running one of our handlers.

    Inputs: none. Outputs: :meth:`track_current` (a context manager), :meth:`active`,
    :meth:`cancel_all`.
    Failure modes: none; the class is loop-thread only and lock-free by design.
    """

    __slots__ = ("_tasks",)

    def __init__(self) -> None:
        """Create an empty registry. Failure modes: none."""
        self._tasks: set[asyncio.Task[object]] = set()

    @property
    def active(self) -> int:
        """Return how many handler tasks are running right now."""
        return len(self._tasks)

    @contextmanager
    def track_current(self) -> Iterator[None]:
        """Register the current task for the duration of the block.

        Yields:
            ``None``.

        Failure modes: none. Outside a running loop there is no current task and the
        block simply does nothing, which keeps direct unit-test calls possible.
        """
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            yield None
        finally:
            if task is not None:
                self._tasks.discard(task)

    async def cancel_all(self, *, timeout_s: float = 5.0) -> int:
        """Cancel every tracked task and wait briefly for them to finish.

        Args:
            timeout_s: how long to wait for the cancelled tasks to unwind.

        Returns:
            The number of tasks that had to be cancelled (``0`` on a clean shutdown).

        Failure modes: none surfaced — a task that ignores cancellation is left to the
        loop and reported only by the returned count. Propagates
        :class:`asyncio.CancelledError` of the caller.
        """
        pending = [task for task in self._tasks if not task.done()]
        if not pending:
            self._tasks.clear()
            return 0
        for task in pending:
            task.cancel()
        await asyncio.wait(pending, timeout=max(0.0, timeout_s))
        self._tasks.difference_update(pending)
        return len(pending)
