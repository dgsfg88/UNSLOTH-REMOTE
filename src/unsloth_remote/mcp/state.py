"""Process-local gateway volume controls (§3.5, §3.13, H-3, P7-4c).

Approval and question records are **not** kept here: since P7-4c the authoritative
record store is the storage-backed ``ApprovalService`` / ``QuestionService`` (SQLite,
P7-2), reached through :class:`~unsloth_remote.mcp.services.GatewayServices`. This
module keeps only the non-persistent volume controls that are legitimately
process-local:

* the per-tool and global request-rate windows (§3.5, §3.17);
* the rolling-hour interactive-card budget (M-2, ``gateway.approval_cards_per_hour``);
* the server-wide blocking-wait permit (``gateway.max_concurrent_waits``, §3.13);
* the ``notify_user``/``send_file`` dedupe caches;
* best-effort pending counters for the process (§3.13 / ``get_status``).

The pending counters are a *non-persistent* approximation: a decision or expiry
performed out of band (Telegram callback, startup rehydration, another process) cannot
update them, and a restart starts them at zero. They therefore never determine record
state and never grant authority; they are volume hints only. The storage repository
exposes durable counts (``count_pending`` / ``count_created_since``) that a
security/lifecycle follow-up can wire in if exact caps are required across restarts.

Concurrency
-----------
Every method is synchronous: on one event loop a check followed immediately by a
mutation is atomic without a lock, so a blocked approval cannot starve discovery.
"""

from __future__ import annotations

from unsloth_remote.config import GatewaySettings
from unsloth_remote.ports import Clock

from .limits import ConcurrencyGate, DedupeCache, PendingCounters, RateWindow

__all__ = ["GatewayState"]


class GatewayState:
    """Process-local gateway volume controls (see the module docstring).

    Args:
        settings: the frozen ``gateway.*`` block (caps, windows, budgets).
        clock: the process clock; monotonic readings drive the rate windows.

    Failure modes: :class:`ValueError` from a limiter when a cap is not positive —
    configuration validation already refuses those values, so it can only be a
    programming error.
    """

    __slots__ = (
        "_cards",
        "_global",
        "_per_tool",
        "clock",
        "counters",
        "notify_dedupe",
        "send_dedupe",
        "settings",
        "waits",
    )

    def __init__(self, settings: GatewaySettings, clock: Clock) -> None:
        """Build the state store and its limiters (see the class docstring)."""
        self.settings = settings
        self.clock = clock
        self.counters = PendingCounters()
        self.waits = ConcurrencyGate(settings.max_concurrent_waits)
        limits = settings.rate_limits
        self._per_tool: dict[str, RateWindow] = {
            "notify_user": RateWindow(limits.notify_user),
            "request_approval": RateWindow(limits.request_approval),
            "wait_for_approval": RateWindow(limits.wait_for_approval),
            "ask_user": RateWindow(limits.ask_user),
            "send_file": RateWindow(limits.send_file),
            "get_status": RateWindow(limits.get_status),
        }
        self._global = RateWindow(limits.global_)
        self._cards = RateWindow(settings.approval_cards_per_hour, window_s=3600.0)
        self.notify_dedupe: DedupeCache[tuple[str, str]] = DedupeCache(
            window_s=float(settings.notify_dedupe_window_s)
        )
        self.send_dedupe: DedupeCache[tuple[str, str]] = DedupeCache(
            window_s=float(settings.artifact_dedupe_window_s)
        )

    # ------------------------------------------------------------------ #
    # volume controls (§3.5, §3.13)
    # ------------------------------------------------------------------ #

    def check_tool_rate(self, tool: str, now: float) -> int | None:
        """Charge one request against the per-tool and global windows.

        Args:
            tool: one of the six tool names.
            now: a monotonic reading in seconds.

        Returns:
            ``None`` when admitted, else the ``retry_after_s`` hint for
            ``rate_limited``.
        Failure modes: none. The global window is charged first so one abusive tool
        cannot spend another tool's budget.
        """
        global_retry = self._global.take(now)
        if global_retry is not None:
            return global_retry
        window = self._per_tool.get(tool)
        if window is None:
            return None
        return window.take(now)

    def check_card_budget(self, now: float) -> int | None:
        """Charge one interactive card against the rolling-hour guard (M-2).

        Args:
            now: a monotonic reading in seconds.

        Returns:
            ``None`` when a card may be rendered, else ``retry_after_s``.
        Failure modes: none. Over the cap no card is created and nothing is queued.
        """
        return self._cards.take(now)

    def begin_wait(self) -> bool:
        """Take one server-wide blocking-wait permit (§3.13).

        Returns:
            ``True`` when the caller may block, ``False`` at
            ``gateway.max_concurrent_waits`` (the caller then answers
            ``pending_limit_reached`` with ``retry_after_s: 30``).
        Failure modes: none.
        """
        acquired = self.waits.try_acquire()
        if acquired:
            self.counters.waits += 1
        return acquired

    def end_wait(self) -> None:
        """Return a blocking-wait permit. Never raises; clamps at zero."""
        self.waits.release()
        if self.counters.waits > 0:
            self.counters.waits -= 1
