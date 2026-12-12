"""Envelope construction: ids, sequence, timestamps, correlation and causation (P2-3).

``ports.Event`` is frozen and every publisher fills the same nine fields. Doing that by
hand in twelve modules is how a ``seq`` becomes optional, a ``corr_id`` silently empty or
a payload type drift unnoticed. :class:`EventFactory` is the one place that builds an
envelope, and it refuses a bad pairing at the publisher instead of at a consumer.

The factory is **not** a bus method: ``publish`` must never raise (§4.3.3), while building
an event is exactly where a programming error should be loud (:class:`ValueError`,
§4.2.1). Publishing before the bus is started is supported; the factory only mints values.
"""

from __future__ import annotations

import re
from typing import Final

from unsloth_remote.ports import Clock, Event, IdGenerator, IdKind

from .types import payload_type, validate_payload

__all__ = ["CORR_ID_RE", "EventFactory"]

#: §4.8.2: ``corr_`` + 16 lower-case hex.
CORR_ID_RE: Final[re.Pattern[str]] = re.compile(r"^corr_[0-9a-f]{16}$")


class EventFactory:
    """Build frozen :class:`~unsloth_remote.ports.Event` envelopes.

    One instance per process (composition root, P2-5): ``seq`` is a per-process monotonic
    tie-breaker, so two factories would produce two interleaved sequences. It holds an
    integer counter and no I/O.
    """

    __slots__ = ("_clock", "_ids", "_seq")

    def __init__(self, *, clock: Clock, ids: IdGenerator) -> None:
        """Build a factory over the injected clock and id generator.

        Args:
            clock: ``ports.Clock``; the only source of ``occurred_at`` (§4.8.1).
            ids: ``ports.IdGenerator``; mints ``event_id`` as ``evt_`` + 16 hex (§4.8.2).

        Failure modes: none; nothing is created besides the counter.
        """
        self._clock = clock
        self._ids = ids
        self._seq = 0

    @property
    def seq(self) -> int:
        """The last ``seq`` handed out (``0`` before the first event)."""
        return self._seq

    @property
    def clock(self) -> Clock:
        """The injected clock (read-only; the factory never creates one)."""
        return self._clock

    def new(
        self,
        name: str,
        payload: object,
        *,
        corr_id: str,
        origin_module: str,
        causation_id: str | None = None,
        schema_version: int = 1,
    ) -> Event:
        """Mint one envelope.

        Args:
            name: a §4.3.2 event name.
            payload: the frozen payload instance registered for ``name``.
            corr_id: ``corr_`` + 16 hex, taken from the triggering
                :class:`~unsloth_remote.ports.Origin`.
            origin_module: the publishing module (``mcp``, ``telegram``, ``media`` …).
            causation_id: the event or request that caused this one, or ``None``.
            schema_version: payload schema version; starts at ``1``.

        Returns:
            A frozen :class:`~unsloth_remote.ports.Event` with a fresh ``event_id``, the
            next ``seq`` and ``occurred_at`` from the injected clock.

        Failure modes:
            * :class:`ValueError` for an unknown event name, a payload that is not the
              registered type, a malformed ``corr_id``, an empty ``origin_module``, an
              empty ``causation_id`` or a ``schema_version`` below ``1``.
        """
        payload_type(name)  # unknown name -> ValueError
        validate_payload(name, payload)
        if not CORR_ID_RE.match(corr_id):
            raise ValueError("corr_id must be 'corr_' plus 16 lower-case hex characters")
        if not origin_module:
            raise ValueError("origin_module cannot be empty")
        if causation_id is not None and not causation_id:
            raise ValueError("causation_id must be a non-empty string or None")
        if schema_version < 1:
            raise ValueError("schema_version starts at 1")
        occurred_at = self._clock.now()
        if occurred_at.tzinfo is None:
            raise ValueError("the injected clock returned a naive datetime (4.8.1)")
        self._seq += 1
        return Event(
            event_id=self._ids.new(IdKind.EVENT),
            name=name,
            occurred_at=occurred_at,
            seq=self._seq,
            corr_id=corr_id,
            causation_id=causation_id,
            origin_module=origin_module,
            payload=payload,
            schema_version=schema_version,
        )
