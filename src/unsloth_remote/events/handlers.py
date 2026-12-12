"""The typed handler seam (§4.2.9) — registration only, no business handlers (P2-3).

``ports.EventHandler`` is the signature every consumer implements; this module adds the
one thing a wiring layer needs and nothing more: a frozen binding of *(names, handler,
queue size)* plus :func:`bind_handlers`, which registers a list of them on any
``ports.EventBus`` and returns the subscriptions so the composition root can close them
on shutdown.

There is deliberately **no** Telegram, Studio, media or security handler in this module
(§4.1.2 and the P2-3 scope): those live in their own modules and are bound by ``main``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from unsloth_remote.ports import EventBus, EventHandler, Subscription

__all__ = ["HandlerBinding", "bind_handlers"]


@dataclass(frozen=True, slots=True)
class HandlerBinding:
    """One ``(names, handler, queue_size)`` registration.

    Attributes:
        names: one frozen §4.3.2 event name or several; a name outside the frozen set is
            refused by ``EventBus.subscribe`` (a programming error).
        handler: the async callable of :class:`~unsloth_remote.ports.EventHandler`.
        queue_size: per-subscription queue length; ``None`` keeps ``events.queue_size``.

    Failure modes: none; a frozen value with no I/O.
    """

    names: tuple[str, ...]
    handler: EventHandler
    queue_size: int | None = None

    @classmethod
    def one(
        cls, name: str, handler: EventHandler, *, queue_size: int | None = None
    ) -> HandlerBinding:
        """Build a binding for a single event name.

        Args:
            name: a §4.3.2 event name.
            handler: the async callable.
            queue_size: optional per-subscription queue length.

        Returns:
            A :class:`HandlerBinding` whose ``names`` is a one-element tuple.

        Failure modes: none.
        """
        return cls(names=(name,), handler=handler, queue_size=queue_size)


def bind_handlers(bus: EventBus, bindings: Sequence[HandlerBinding]) -> tuple[Subscription, ...]:
    """Register every binding on ``bus`` in order.

    Args:
        bus: any :class:`~unsloth_remote.ports.EventBus` implementation.
        bindings: the handlers to register.

    Returns:
        The subscriptions, in the same order, so the caller can ``close()`` them during
        shutdown.

    Failure modes:
        * :class:`ValueError` from ``subscribe`` for an unknown event name, an empty name
          tuple or a non-positive ``queue_size`` — a wiring defect, raised at startup.
        A partially-applied registration is possible when a later binding is invalid: the
        caller should validate the whole list at startup, before serving traffic.
    """
    return tuple(
        bus.subscribe(binding.names, binding.handler, queue_size=binding.queue_size)
        for binding in bindings
    )
