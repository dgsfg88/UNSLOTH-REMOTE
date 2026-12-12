"""Cached ``get_status`` snapshot (``ports.StatusPort``, implemented here).

§3.7.6 is strict about two things and this module is where they are honoured:

1. **No synchronous Studio HTTP inside the tool call.** The Studio block comes from a
   cached health snapshot (`<= 30 s` old, ``None`` when never probed); when Studio or
   Telegram is down the report says so and still answers with ``isError: false``.
2. **Pending counts only.** The snapshot reports how many approvals/questions are
   pending and never a decision or a decided record, so ``get_status`` cannot become
   the side channel that defeats the one-window rule (H-1). It carries no token id and
   no chat id.

The provider is assembled by the composition root with read-only callables, so no
count is recomputed by scanning records on the request path.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from unsloth_remote.ports import (
    Clock,
    GatewayStatus,
    GatewayStatusGateway,
    GatewayStatusStudio,
    GatewayStatusTelegram,
    StudioSnapshot,
    TelegramHealth,
)

__all__ = ["GatewayStatusProvider"]


@dataclass(frozen=True, slots=True)
class GatewayStatusProvider:
    """The default :class:`~unsloth_remote.ports.StatusPort` implementation.

    Args:
        version: the gateway's semantic version (``unsloth_remote.__version__``).
        clock: the process clock; a monotonic reading is not enough for a timestamp.
        started_mono: the :meth:`Clock.monotonic` reading taken when the listener bound.
        pending_approvals: callable returning the live pending-approval count.
        pending_questions: callable returning the live pending-question count.
        sessions: callable returning the number of live MCP sessions.
        telegram: callable returning the last-known Telegram health, or ``None``.
        studio: callable returning the cached Studio snapshot, or ``None``.

    Failure modes: :meth:`snapshot` never raises. A callable that raises is treated as
    "unknown" (``False``/``None``) and never fails the tool call (§3.7.6).
    """

    version: str
    clock: Clock
    started_mono: float
    pending_approvals: Callable[[], int]
    pending_questions: Callable[[], int]
    sessions: Callable[[], int]
    telegram: Callable[[], TelegramHealth | None] | None = None
    studio: Callable[[], StudioSnapshot | None] | None = None

    def snapshot(self) -> GatewayStatus:
        """Build the status snapshot from cached values only.

        Inputs: none. Outputs: a :class:`~unsloth_remote.ports.GatewayStatus` with the
        gateway, Telegram and Studio blocks of §3.7.6.
        Failure modes: never raises — a failing callable degrades to ``False``/``None``.
        """
        now = self.clock.now()
        uptime = max(0, int(self.clock.monotonic() - self.started_mono))
        telegram = self._telegram()
        studio = self._studio()
        return GatewayStatus(
            gateway=GatewayStatusGateway(
                version=self.version,
                uptime_s=uptime,
                pending_approvals=_count(self.pending_approvals),
                pending_questions=_count(self.pending_questions),
                sessions=_count(self.sessions),
            ),
            telegram=GatewayStatusTelegram(
                reachable=bool(telegram.reachable) if telegram is not None else False,
                last_ok_at=telegram.last_ok_at if telegram is not None else None,
                outbox=int(telegram.outbox) if telegram is not None else 0,
            ),
            studio=GatewayStatusStudio(
                reachable=studio.reachable if studio is not None else None,
                model_loaded=studio.model_loaded if studio is not None else None,
                load_in_flight=studio.load_in_flight if studio is not None else None,
                observed_at=studio.observed_at if studio is not None else None,
            ),
            updated_at=now,
        )

    def _telegram(self) -> TelegramHealth | None:
        """Read the cached Telegram health, degrading to ``None``. Never raises."""
        source = self.telegram
        if source is None:
            return None
        try:
            return source()
        except Exception:
            return None

    def _studio(self) -> StudioSnapshot | None:
        """Read the cached Studio snapshot, degrading to ``None``. Never raises."""
        source = self.studio
        if source is None:
            return None
        try:
            return source()
        except Exception:
            return None


def _count(source: Callable[[], int]) -> int:
    """Read one counter, degrading to ``0``.

    Inputs: a zero-argument callable. Outputs: its non-negative integer value, or
    ``0`` when it raises or returns something unusable. Failure modes: none.
    """
    try:
        return max(0, int(source()))
    except Exception:
        return 0
