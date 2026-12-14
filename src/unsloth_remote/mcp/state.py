"""Process-local gateway volume controls (§3.5, §3.13, H-3, P7-4c/P7-4g).

Approval and question records are **not** kept here: since P7-4c the authoritative
record store is the storage-backed ``ApprovalService`` / ``QuestionService`` (SQLite,
P7-2), reached through :class:`~unsloth_remote.mcp.services.GatewayServices`. Since
P7-4g the pending caps (``max_pending_approvals``/``max_pending_questions``, §3.13)
and the rolling-hour interactive-card budget (M-2, ``gateway.approval_cards_per_hour``,
SR-28) are enforced there too, from the services' durable counts
(``pending_count`` / ``created_since``), so a restart, crash loop or out-of-band
decision cannot reset them.

This module keeps only the genuinely process-local controls:

* the per-tool and global request-rate windows (§3.5, §3.17) — short-window flood
  protection, not a record-volume cap; ``send_workspace_file`` shares the
  ``send_file`` bucket (§3.7.7, ADR-004);
* the server-wide blocking-wait permit (``gateway.max_concurrent_waits``, §3.13) and
  the fixed workspace-ingest permit (one whole-file read at a time, C6);
* the ``notify_user``/``send_file``/``send_workspace_file`` dedupe caches;
* best-effort pending counters for the process (§3.13 / ``get_status``).

The pending counters are a *non-authoritative* UI hint: a decision or expiry
performed out of band (Telegram callback, startup rehydration, another process) cannot
update them, and a restart starts them at zero. They never enforce a cap and never
override the durable counts; a cap refusal is decided solely by the services.

Concurrency
-----------
Every method is synchronous: on one event loop a check followed immediately by a
mutation is atomic without a lock, so a blocked approval cannot starve discovery.
"""

from __future__ import annotations

from unsloth_remote.config import GatewaySettings
from unsloth_remote.ports import Clock

from .limits import ConcurrencyGate, DedupeCache, PendingCounters, RateWindow

__all__ = ["WORKSPACE_INGEST_CONCURRENCY", "GatewayState"]

#: C6: at most one workspace ingest reads a whole file into memory at a time. One
#: resolver call buffers at most ``min(media.max_upload_bytes, gateway.max_artifact_bytes,
#: 50 MiB)`` bytes (≤ 50 MiB), so the process-wide workspace buffer is bounded too.
WORKSPACE_INGEST_CONCURRENCY: int = 1

#: §3.7.7: ``send_workspace_file`` shares the ``send_file`` 10/min bucket; no new
#: gateway rate-limit key exists.
_RATE_LIMIT_BUCKETS: dict[str, str] = {"send_workspace_file": "send_file"}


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
        "_global",
        "_per_tool",
        "clock",
        "counters",
        "notify_dedupe",
        "send_dedupe",
        "settings",
        "waits",
        "workspace_ingest",
    )

    def __init__(self, settings: GatewaySettings, clock: Clock) -> None:
        """Build the state store and its limiters (see the class docstring)."""
        self.settings = settings
        self.clock = clock
        self.counters = PendingCounters()
        self.waits = ConcurrencyGate(settings.max_concurrent_waits)
        self.workspace_ingest = ConcurrencyGate(WORKSPACE_INGEST_CONCURRENCY)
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
            tool: one of the seven tool names. ``send_workspace_file`` charges the
                ``send_file`` bucket (shared 10/min, §3.7.7).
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
        bucket = _RATE_LIMIT_BUCKETS.get(tool, tool)
        window = self._per_tool.get(bucket)
        if window is None:
            return None
        return window.take(now)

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

    def begin_workspace_ingest(self) -> bool:
        """Take the single workspace-ingest permit (C6 memory bound).

        Returns:
            ``True`` when the caller may read a workspace file, ``False`` when another
            ingest is reading one (the handler answers ``storage_busy`` with
            ``retry_after_s: 5`` and touches no file).
        Failure modes: none.
        """
        return self.workspace_ingest.try_acquire()

    def end_workspace_ingest(self) -> None:
        """Return the workspace-ingest permit. Never raises; clamps at zero."""
        self.workspace_ingest.release()
