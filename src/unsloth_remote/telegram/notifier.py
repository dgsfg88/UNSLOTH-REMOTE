"""``notify_user`` transport: the gateway's ``NotificationPort`` (task P7-1).

What this module owns
---------------------

One thing: turning an already-sanitised :class:`~unsloth_remote.ports.NotifyRequest`
into a :class:`~unsloth_remote.ports.NotifyReceipt` without ever letting a delivery
problem become an exception. Studio sends nothing from here; the gateway
(``mcp/tools``, §3.18) resolves a tool call into a request and awaits the receipt.

The four rules, and where they live
-----------------------------------

1. **Plain text, chunked and rate limited.** Delivery goes through
   :func:`.messages.deliver`, so ``telegram.message_chunk_chars``, the per-chat
   token bucket and the single bounded ``RetryAfter`` retry are the *same* rules the
   command and ``/chat`` replies use — this module never re-implements them.
   ``parse_mode`` stays ``None`` and previews stay off (§4.8.7 L-4), and no markup,
   truncation or re-wrapping is applied to ``req.text``.
2. **Idempotency.** ``(dedupe_key, owner_chat_id)`` is remembered for
   :data:`NOTIFY_DEDUPE_TTL_S` (600 s, §3.7.1) in a bounded monotonic cache. A repeat
   returns the **first** ``notification_id`` with the stored status and sends
   nothing. Without a ``dedupe_key`` every call sends, which is the caller's choice
   (§3.7.1). The gateway also dedupes in memory before calling us; this cache is the
   transport-level guarantee and the only one that can report the *amended* status
   after a queued delivery succeeds.
3. **``delivered`` / ``queued`` / ``failed``.** ``delivered`` means Telegram accepted
   every piece inside the caller's budget. ``queued`` means the transport was
   transiently unavailable (or out of budget) and the request was accepted into the
   **bounded, process-local outbox** (``telegram.outbox_retry_window_s`` = 120 s,
   Q-4.6): the body lives in memory only, is retried by one worker task, and is
   dropped at expiry or when the transport is closed (§4.6.3: a queued record
   becomes failed on restart). A terminal failure is ``ok=False`` with the §4.4.2
   code, which is how the gateway turns it into a tool error.
4. **Never raise for a delivery failure.** Every failure — refused bucket, flood
   control, blocked bot, network error, deadline — returns a receipt (§3.18,
   §3.6.1 rule 2). Only :class:`asyncio.CancelledError` propagates.

Deadline
--------

``deadline_s`` is a **budget in seconds** for this call (``ports.py``: "a monotonic
budget for this call"), not an absolute instant: the gateway passes 2 s (§3.5). The
whole delivery attempt runs inside :func:`asyncio.timeout`, so a slow socket or a
long ``RetryAfter`` wait cannot hold the tool call past the budget; the attempt is
cancelled and the notification takes the ``queued`` path instead.

Logging
-------

Records carry ``notification_id``, ``task_id``, ``corr_id``, ``level``, ``status``,
``error_code`` and the outcome. They never carry ``req.text``, never carry the
``dedupe_key`` (model-supplied text), and never carry a token — the transport's log
pipeline redacts shapes as well (§4.8.5). The body exists only in the request and,
while queued, in this object's bounded outbox.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

from unsloth_remote.monitoring.logging import ComponentLogger, get_logger
from unsloth_remote.ports import NotificationPort, NotifyReceipt, NotifyRequest

from .audit import AuditHook, emit_audit
from .messages import (
    DEFAULT_CHUNK_CHARS,
    TELEGRAM_MAX_MESSAGE_CHARS,
    DeliveryResult,
    MessageSender,
    deliver,
)
from .rate_limit import RateLimiter

__all__ = [
    "NOTIFY_DEDUPE_MAX_ENTRIES",
    "NOTIFY_DEDUPE_TTL_S",
    "NOTIFY_SEND_TIMEOUT_S",
    "OUTBOX_MAX_ENTRIES",
    "OUTBOX_RETRY_DELAY_S",
    "OUTBOX_WINDOW_S",
    "STATUS_DELIVERED",
    "STATUS_FAILED",
    "STATUS_QUEUED",
    "CachedNotification",
    "NotificationDedupe",
    "TelegramNotificationPort",
]

#: ``delivered`` — Telegram accepted every piece inside the budget (§3.7.1).
STATUS_DELIVERED: Final[str] = "delivered"

#: ``queued`` — accepted into the bounded in-process outbox (§3.7.1, Q-4.6).
STATUS_QUEUED: Final[str] = "queued"

#: ``failed`` — nothing was delivered and nothing was queued. Not a §3.7.1 return
#: value; it is the receipt's own status for ``ok=False`` and matches the
#: ``notifications.status`` column of §4.6.2.
STATUS_FAILED: Final[str] = "failed"

#: The dedupe window of §3.7.1 ("repeating it within 10 minutes"), which is
#: ``gateway.notify_dedupe_window_s``. Process-local, as Q-4.11 allows.
NOTIFY_DEDUPE_TTL_S: Final[float] = 600.0

#: Hard bound on remembered dedupe keys, so a caller sending unique keys cannot
#: grow the map: the oldest entry is evicted first.
NOTIFY_DEDUPE_MAX_ENTRIES: Final[int] = 1024

#: Budget of one delivery attempt. §3.5 makes ``notify_user`` a bounded send
#: (2 s) rather than a wait, and ``mcp/gateway_tools.py`` passes the same value.
NOTIFY_SEND_TIMEOUT_S: Final[float] = 2.0

#: Life of a queued notification: ``telegram.outbox_retry_window_s`` (§4.5.3).
#: Never persisted; a restart drops it (Q-4.6, §4.6.3).
OUTBOX_WINDOW_S: Final[float] = 120.0

#: Hard bound on queued notifications, so a broken transport cannot accumulate
#: unbounded message bodies in memory.
OUTBOX_MAX_ENTRIES: Final[int] = 32

#: How often the outbox worker retries. Small enough to be useful inside the 120 s
#: window, large enough not to hammer a transport that is already failing.
OUTBOX_RETRY_DELAY_S: Final[float] = 2.0

#: The §4.4.2 codes that are worth retrying later (``retryable=True``); every other
#: code is terminal for this request and is reported as ``failed``.
_RETRYABLE: Final[frozenset[str]] = frozenset({"telegram_unavailable", "telegram_rate_limited"})

#: A dedupe identity: the caller's key plus the chat it was routed to (§3.7.1).
DedupeKey = tuple[str, int]

_LOG: Final[ComponentLogger] = get_logger("telegram")


@dataclass(frozen=True, slots=True)
class CachedNotification:
    """The outcome remembered for one ``(dedupe_key, owner_chat_id)``.

    Args:
        notification_id: the id of the **first** request that used the key; a
            duplicate returns this one, never its own.
        status: ``delivered`` or ``queued`` as last known — amended to ``delivered``
            when the outbox later succeeds, so a repeat reports the current truth.
        telegram_message_id: the id of the last Telegram message, when known.

    Frozen: the cache stores a value, and an amendment replaces it.
    """

    notification_id: str
    status: str
    telegram_message_id: int | None = None


class NotificationDedupe:
    """A bounded, monotonic TTL map of ``(dedupe_key, chat)`` to its outcome.

    Args:
        ttl_s: how long a key is remembered (§3.7.1: 600 s). A non-positive value
            would recall nothing, so it is clamped to 1 s.
        max_entries: hard bound; the oldest entry is evicted first.
        clock: monotonic seconds source, injected so tests never sleep.

    The structure mirrors :class:`~.dedupe.UpdateDeduper`: insertion-ordered, bounded,
    process-local, and empty after a restart — which Q-4.6 accepts, because the
    persistent guarantee is the ``notifications`` row, not this cache.

    Failure modes: none; no method performs I/O or raises.
    """

    __slots__ = ("_clock", "_entries", "_max_entries", "_ttl_s")

    def __init__(
        self,
        ttl_s: float = NOTIFY_DEDUPE_TTL_S,
        *,
        max_entries: int = NOTIFY_DEDUPE_MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create the cache (see the class docstring). Failure modes: none."""
        self._ttl_s = max(1.0, float(ttl_s))
        self._max_entries = max(1, int(max_entries))
        self._clock = clock
        self._entries: OrderedDict[DedupeKey, tuple[CachedNotification, float]] = OrderedDict()

    @property
    def ttl_s(self) -> float:
        """The effective dedupe window in seconds."""
        return self._ttl_s

    @staticmethod
    def key(dedupe_key: str | None, owner_chat_id: int) -> DedupeKey | None:
        """Build the cache key, or ``None`` when the caller sent no key.

        Args:
            dedupe_key: ``NotifyRequest.dedupe_key``; ``None`` or blank means "no
                idempotency", so every call sends (§3.7.1).
            owner_chat_id: the chat the request is routed to.

        Returns:
            ``(dedupe_key, owner_chat_id)`` or ``None``. Failure modes: none.
        """
        if dedupe_key is None or not dedupe_key.strip():
            return None
        return (dedupe_key, int(owner_chat_id))

    def lookup(self, key: DedupeKey | None) -> CachedNotification | None:
        """Return the remembered outcome for ``key``, or ``None``.

        Args:
            key: a :meth:`key` result; ``None`` is always a miss.

        Returns:
            The cached value while it is inside the window. Failure modes: none.
        """
        if key is None:
            return None
        now = self._clock()
        self._prune(now)
        entry = self._entries.get(key)
        return None if entry is None else entry[0]

    def remember(self, key: DedupeKey | None, value: CachedNotification) -> None:
        """Record the outcome of a fresh request, starting (or restarting) its window.

        Args:
            key: a :meth:`key` result; ``None`` is a no-op.
            value: the outcome to return to duplicates.

        Returns: ``None``. Failure modes: none.
        """
        if key is None:
            return
        now = self._clock()
        self._entries.pop(key, None)
        self._entries[key] = (value, now)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def amend(self, key: DedupeKey | None, value: CachedNotification) -> None:
        """Replace the cached outcome of a key **without** extending its window.

        Args:
            key: a :meth:`key` result; ``None`` or unknown is a no-op.
            value: the newer outcome (a queued notification that was delivered).

        Returns: ``None``. Failure modes: none.
        """
        if key is None:
            return
        entry = self._entries.get(key)
        if entry is not None:
            self._entries[key] = (value, entry[1])

    def forget(self, key: DedupeKey | None) -> None:
        """Forget one key, so a caller that failed before sending can retry it.

        Args:
            key: a :meth:`key` result; ``None`` is a no-op.

        Returns: ``None``. Failure modes: none.
        """
        if key is not None:
            self._entries.pop(key, None)

    def clear(self) -> None:
        """Drop every remembered key (transport restart). Never raises."""
        self._entries.clear()

    def __len__(self) -> int:
        """Return the number of remembered keys (never above ``max_entries``)."""
        return len(self._entries)

    def _prune(self, now: float) -> None:
        """Drop entries whose window has closed.

        Args:
            now: current monotonic seconds.

        Returns: ``None``. Failure modes: none; insertion time is monotonic, so the
        loop stops at the first live entry.
        """
        cutoff = now - self._ttl_s
        while self._entries:
            key, (_value, recorded) = next(iter(self._entries.items()))
            if recorded > cutoff:
                return
            del self._entries[key]


@dataclass(slots=True)
class _Pending:
    """One queued notification: its request, when it expires and how often it tried."""

    request: NotifyRequest
    expires_at: float
    attempts: int = 0


class TelegramNotificationPort(NotificationPort):
    """``notify_user`` transport over the existing Telegram send path (P7-1).

    Args:
        owner_chat_id: the single owner chat every notification targets. Routing is
            this value, never a request field: §3.12 makes ``task_id`` a label and
            the chat a configuration value.
        sender: the Bot API surface — ``Application.bot`` or ``context.bot``, i.e.
            anything satisfying :class:`~.messages.MessageSender`.
        chunk_chars: characters per message; ``telegram.message_chunk_chars`` at the
            wiring site (default :data:`~.messages.DEFAULT_CHUNK_CHARS`).
        limiter: the per-chat token bucket. Pass the transport's own
            (:attr:`.bot.TelegramBot.limiter`) so a notification and a command reply
            share one budget; the default is a private bucket.
        dedupe_ttl_s: idempotency window, §3.7.1 (default 600 s).
        dedupe_max_entries: bound on the dedupe map.
        outbox_window_s: life of a queued notification, §4.5.3
            (``telegram.outbox_retry_window_s``, default 120 s). ``0`` disables
            queueing: a transient failure is then reported as ``failed``.
        outbox_max_entries: bound on queued notifications.
        send_timeout_s: budget of one attempt when the outbox retries; the first
            attempt uses the caller's ``deadline_s``.
        clock: monotonic seconds source for dedupe and outbox expiry.
        logger: optional component logger; defaults to the ``telegram`` component.
        audit: optional synchronous audit hook (P8-2-B1c-T). It receives
            ``telegram.notification.delivered`` / ``queued`` / ``failed`` with
            ``notification_id``, ``status``, ``error_code`` and ``outcome`` only —
            never the message text. Outbox final outcomes emit the same events. A
            failing hook is swallowed; :class:`asyncio.CancelledError` propagates.

    Inputs: :meth:`submit` with a sanitised request and a budget. Outputs: a
    receipt, plus :attr:`pending`, :meth:`drain` and :meth:`aclose` for shutdown and
    health.

    Failure modes: construction raises :class:`ValueError` for a chat id of 0, a
    chunk size outside ``1..4096``, or a negative window/timeout — a wiring error
    must fail in front of the operator. :meth:`submit` never raises for a delivery
    failure; it propagates :class:`asyncio.CancelledError`.

    Not thread-safe; one instance is driven by one asyncio loop.
    """

    __slots__ = (
        "_audit",
        "_chunk_chars",
        "_clock",
        "_closed",
        "_dedupe",
        "_drain_lock",
        "_limiter",
        "_log",
        "_outbox",
        "_outbox_max_entries",
        "_outbox_window_s",
        "_owner_chat_id",
        "_send_timeout_s",
        "_sender",
        "_worker",
    )

    def __init__(
        self,
        owner_chat_id: int,
        sender: MessageSender,
        *,
        chunk_chars: int = DEFAULT_CHUNK_CHARS,
        limiter: RateLimiter | None = None,
        dedupe_ttl_s: float = NOTIFY_DEDUPE_TTL_S,
        dedupe_max_entries: int = NOTIFY_DEDUPE_MAX_ENTRIES,
        outbox_window_s: float = OUTBOX_WINDOW_S,
        outbox_max_entries: int = OUTBOX_MAX_ENTRIES,
        send_timeout_s: float = NOTIFY_SEND_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
        logger: ComponentLogger | None = None,
        audit: AuditHook | None = None,
    ) -> None:
        """Create the port (see the class docstring). Failure modes: ``ValueError``."""
        if isinstance(owner_chat_id, bool) or not isinstance(owner_chat_id, int):
            raise ValueError("owner_chat_id must be a Telegram chat id")
        if owner_chat_id == 0:
            raise ValueError("owner_chat_id must not be 0")
        width = int(chunk_chars)
        if not 1 <= width <= TELEGRAM_MAX_MESSAGE_CHARS:
            raise ValueError(f"chunk_chars must be within 1..{TELEGRAM_MAX_MESSAGE_CHARS}")
        window = float(outbox_window_s)
        timeout = float(send_timeout_s)
        if window < 0:
            raise ValueError("outbox_window_s must be >= 0")
        if timeout <= 0:
            raise ValueError("send_timeout_s must be > 0")
        self._owner_chat_id = owner_chat_id
        self._audit = audit
        self._sender = sender
        self._chunk_chars = width
        self._limiter = limiter
        self._clock = clock
        self._dedupe = NotificationDedupe(dedupe_ttl_s, max_entries=dedupe_max_entries, clock=clock)
        self._outbox_window_s = window
        self._outbox_max_entries = max(1, int(outbox_max_entries))
        self._send_timeout_s = timeout
        self._log = logger if logger is not None else _LOG
        self._outbox: OrderedDict[str, _Pending] = OrderedDict()
        self._worker: asyncio.Task[None] | None = None
        # Serialises two drains (a manual shutdown flush and the worker's timer):
        # without it both could send the same queued notification while awaiting.
        self._drain_lock = asyncio.Lock()
        self._closed = False

    # -- inspection --------------------------------------------------------- #

    @property
    def owner_chat_id(self) -> int:
        """The configured destination chat (the only one this port ever sends to)."""
        return self._owner_chat_id

    @property
    def pending(self) -> int:
        """How many notifications are waiting in the outbox (health, §3.7.6)."""
        return len(self._outbox)

    @property
    def dedupe(self) -> NotificationDedupe:
        """The idempotency cache in use (exposed for diagnostics and tests)."""
        return self._dedupe

    # -- NotificationPort --------------------------------------------------- #

    async def submit(self, req: NotifyRequest, deadline_s: float) -> NotifyReceipt:
        """Deliver one sanitised notification and report the outcome (§3.7.1).

        Args:
            req: the gateway's request. ``text`` is already sanitised, sentinel-free,
                secret-scanned and length-capped; this method adds no markup and
                never re-wraps it.
            deadline_s: budget in seconds for the delivery attempt (§3.5: 2 s).

        Returns:
            A :class:`~unsloth_remote.ports.NotifyReceipt`:

            * ``ok=True, status="delivered"`` when every piece was accepted inside
              the budget (``telegram_message_id`` is the last piece);
            * ``ok=True, status="queued"`` when the transport was transiently
              unavailable (or the budget was already spent) and the request was
              accepted into the bounded outbox;
            * ``ok=False, status="failed"`` with ``error_code`` for a terminal
              failure, an outbox that is disabled or full, or an unexpected seam
              error — never a raised exception.

            A repeated ``dedupe_key`` returns the first receipt and sends nothing.

        Failure modes: none for a delivery failure (§3.18); propagates
        :class:`asyncio.CancelledError`.
        """
        key = self._dedupe.key(req.dedupe_key, self._owner_chat_id)
        cached = self._dedupe.lookup(key)
        if cached is not None:
            self._log.info(
                "telegram.notification.deduplicated",
                **_trace(req),
                status=cached.status,
                dedupe_hit=True,
                outcome="ok",
            )
            return NotifyReceipt(
                ok=True,
                notification_id=cached.notification_id,
                status=cached.status,
                telegram_message_id=cached.telegram_message_id,
                error_code=None,
                retry_after_s=None,
            )

        if req.owner_chat_id != self._owner_chat_id:
            # Routing is configuration, never a request field (§3.12). The message
            # still goes to the configured owner — never to the id in the request —
            # and the disagreement is reported, because it means two configs drifted.
            self._log.warning(
                "telegram.notification.chat_mismatch", **_trace(req), outcome="rerouted"
            )

        result = await self._attempt(req, deadline_s)
        if result.delivered:
            receipt = NotifyReceipt(
                ok=True,
                notification_id=req.notification_id,
                status=STATUS_DELIVERED,
                telegram_message_id=result.message_id,
                error_code=None,
                retry_after_s=None,
            )
            self._dedupe.remember(
                key,
                CachedNotification(req.notification_id, STATUS_DELIVERED, result.message_id),
            )
            self._log.info(
                "telegram.notification.delivered",
                **_trace(req),
                status=STATUS_DELIVERED,
                dedupe_hit=False,
                outcome="ok",
            )
            self._audit_outcome(req.notification_id, STATUS_DELIVERED, None, "ok")
            return receipt

        code = result.error_code or "telegram_unavailable"
        if code in _RETRYABLE and self._enqueue(req):
            receipt = NotifyReceipt(
                ok=True,
                notification_id=req.notification_id,
                status=STATUS_QUEUED,
                telegram_message_id=None,
                error_code=None,
                retry_after_s=None,
            )
            self._dedupe.remember(key, CachedNotification(req.notification_id, STATUS_QUEUED, None))
            self._log.warning(
                "telegram.notification.queued",
                **_trace(req),
                status=STATUS_QUEUED,
                error_code=code,
                retry_after_s=result.retry_after_s,
                outcome="queued",
            )
            self._audit_outcome(req.notification_id, STATUS_QUEUED, code, "queued")
            return receipt

        self._log.warning(
            "telegram.notification.failed",
            **_trace(req),
            status=STATUS_FAILED,
            error_code=code,
            retry_after_s=result.retry_after_s,
            outcome="failed",
        )
        self._audit_outcome(req.notification_id, STATUS_FAILED, code, "failed")
        return NotifyReceipt(
            ok=False,
            notification_id=req.notification_id,
            status=STATUS_FAILED,
            telegram_message_id=None,
            error_code=code,
            retry_after_s=result.retry_after_s,
        )

    # -- outbox ------------------------------------------------------------- #

    async def drain(self) -> tuple[str, ...]:
        """Attempt every queued notification once, oldest first.

        Returns:
            The ``notification_id`` values that were delivered by this pass.

        Called by the worker task every :data:`OUTBOX_RETRY_DELAY_S`, and directly by
        shutdown code or a test that does not want to wait for the timer. Drains are
        serialised, so a manual flush cannot race the worker into sending one
        notification twice. An entry whose window has closed is dropped and logged
        (its record must be reconciled to ``failed`` by the storage layer, §4.6.3); a
        terminal failure drops it immediately — retrying a blocked bot for two
        minutes helps nobody.

        Failure modes: none surfaced; :class:`asyncio.CancelledError` propagates.
        """
        async with self._drain_lock:
            return await self._drain_locked()

    async def _drain_locked(self) -> tuple[str, ...]:
        """Attempt every queued notification once; the caller holds the drain lock.

        Returns:
            The ``notification_id`` values that were delivered by this pass.

        Failure modes: none surfaced; :class:`asyncio.CancelledError` propagates.
        """
        delivered: list[str] = []
        now = self._clock()
        for notification_id in tuple(self._outbox):
            pending = self._outbox.get(notification_id)
            if pending is None:  # pragma: no cover - only this method mutates the map
                continue
            if now >= pending.expires_at:
                self._drop(notification_id, reason="expired", error_code=None)
                continue
            pending.attempts += 1
            result = await self._attempt(pending.request, self._send_timeout_s)
            if result.delivered:
                self._outbox.pop(notification_id, None)
                delivered.append(notification_id)
                self._amend(pending.request, result)
                self._log.info(
                    "telegram.notification.retry_delivered",
                    **_trace(pending.request),
                    status=STATUS_DELIVERED,
                    attempts=pending.attempts,
                    outcome="ok",
                )
                self._audit_outcome(notification_id, STATUS_DELIVERED, None, "ok")
            elif (result.error_code or "") not in _RETRYABLE:
                self._drop(notification_id, reason="terminal", error_code=result.error_code)
        return tuple(delivered)

    async def aclose(self) -> tuple[str, ...]:
        """Stop the worker and drop every queued notification (restart rule, §4.6.3).

        Returns:
            The ``notification_id`` values that were still queued. The caller (the
            composition root) is the one that can mark their rows ``failed``; this
            port owns no storage.

        Idempotent: a second call finds nothing and stops no task. Failure modes:
        none surfaced; a failing worker is logged.
        """
        self._closed = True
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            await asyncio.wait({worker})
            if not worker.cancelled() and worker.exception() is not None:
                self._log.warning("telegram.notification.worker_failed", outcome="failed")
        dropped = tuple(self._outbox)
        self._outbox.clear()
        if dropped:
            self._log.warning(
                "telegram.notification.outbox_dropped",
                dropped=len(dropped),
                outcome="failed",
            )
            for notification_id in dropped:
                self._audit_outcome(notification_id, STATUS_FAILED, None, "failed")
        return dropped

    # -- internals ---------------------------------------------------------- #

    async def _attempt(self, req: NotifyRequest, budget_s: float) -> DeliveryResult:
        """Run one bounded delivery attempt and classify its failure.

        Args:
            req: the request to send.
            budget_s: seconds allowed for this attempt; non-positive means "no time
                left", so nothing is sent and the request is treated as a transient
                failure.

        Returns:
            The :class:`~.messages.DeliveryResult`; a timeout becomes
            ``telegram_unavailable`` so the caller can queue it.

        Failure modes: none surfaced apart from :class:`asyncio.CancelledError`; an
        unexpected seam error becomes ``internal`` and is logged by class name only.
        """
        budget = max(0.0, float(budget_s))
        if budget <= 0:
            self._log.warning("telegram.notification.deadline", **_trace(req), outcome="expired")
            return DeliveryResult(delivered=False, error_code="telegram_unavailable")
        try:
            async with asyncio.timeout(budget):
                return await deliver(
                    self._sender,
                    self._owner_chat_id,
                    req.text,
                    limit=self._chunk_chars,
                    limiter=self._limiter,
                    notices=False,
                    logger=self._log,
                )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            # The budget is a delivery window, not a wait: the attempt is abandoned.
            self._log.warning("telegram.notification.deadline", **_trace(req), outcome="expired")
            return DeliveryResult(delivered=False, error_code="telegram_unavailable")
        except Exception as error:  # noqa: BLE001 - a port must never raise (§3.18)
            self._log.warning(
                "telegram.notification.failed_unexpected",
                **_trace(req),
                error_class=type(error).__name__,
                outcome="failed",
            )
            return DeliveryResult(delivered=False, error_code="internal")

    def _enqueue(self, req: NotifyRequest) -> bool:
        """Accept one notification into the bounded outbox.

        Args:
            req: the request to retry later.

        Returns:
            ``True`` when it was accepted, ``False`` when queueing is disabled
            (``outbox_window_s == 0``) or the outbox is full — the caller then
            reports ``failed`` instead of pretending it was queued.

        Failure modes: none.
        """
        if self._closed or self._outbox_window_s <= 0:
            return False
        if len(self._outbox) >= self._outbox_max_entries:
            return False
        now = self._clock()
        self._outbox[req.notification_id] = _Pending(
            request=req, expires_at=now + self._outbox_window_s
        )
        self._ensure_worker()
        return True

    def _ensure_worker(self) -> None:
        """Start the retry worker if it is not running. Failure modes: none."""
        if self._closed:
            return
        if self._worker is not None and not self._worker.done():
            return
        try:
            self._worker = asyncio.get_running_loop().create_task(self._run_worker())
        except RuntimeError:  # pragma: no cover - submit() always runs in a loop
            self._worker = None

    async def _run_worker(self) -> None:
        """Retry queued notifications until the outbox is empty (§3.7.1's 120 s).

        Failure modes: none surfaced; :meth:`drain` absorbs every delivery failure,
        and :meth:`aclose` cancels this task.
        """
        try:
            while self._outbox:
                await asyncio.sleep(OUTBOX_RETRY_DELAY_S)
                await self.drain()
        except asyncio.CancelledError:
            raise
        finally:
            self._worker = None
            # A request enqueued between the loop condition and this line would
            # otherwise be orphaned: the caller saw a live worker and started none.
            if self._outbox and not self._closed:
                self._ensure_worker()

    def _drop(self, notification_id: str, *, reason: str, error_code: str | None) -> None:
        """Remove one queued notification and record why.

        Args:
            notification_id: the id to forget.
            reason: ``expired`` or ``terminal``.
            error_code: the §4.4.2 code that ended it, when there is one.

        Returns: ``None``. Failure modes: none; the log line carries no body.
        """
        pending = self._outbox.pop(notification_id, None)
        if pending is None:  # pragma: no cover - callers pass live ids
            return
        self._log.warning(
            "telegram.notification.dropped",
            **_trace(pending.request),
            reason=reason,
            error_code=error_code,
            attempts=pending.attempts,
            outcome="failed",
        )
        self._audit_outcome(notification_id, STATUS_FAILED, error_code, "failed")

    def _audit_outcome(
        self,
        notification_id: str,
        status: str,
        error_code: str | None,
        outcome: str,
    ) -> None:
        """Emit one notification outcome to the injected audit hook (ids/enums only).

        Args:
            notification_id: the notification being reported.
            status: ``delivered``, ``queued`` or ``failed``; also the event suffix.
            error_code: the §4.4.2 code, when there is one.
            outcome: ``ok``, ``queued`` or ``failed``.

        Returns: ``None``. Failure modes: none surfaced; a hook failure is swallowed
        and :class:`asyncio.CancelledError` propagates.
        """
        emit_audit(
            self._audit,
            f"telegram.notification.{status}",
            {
                "notification_id": notification_id,
                "status": status,
                "error_code": error_code,
                "outcome": outcome,
            },
        )

    def _amend(self, req: NotifyRequest, result: DeliveryResult) -> None:
        """Record that a queued notification was finally delivered.

        Args:
            req: the request that was retried.
            result: its successful outcome.

        Returns: ``None``. Failure modes: none.
        """
        key = self._dedupe.key(req.dedupe_key, self._owner_chat_id)
        self._dedupe.amend(
            key, CachedNotification(req.notification_id, STATUS_DELIVERED, result.message_id)
        )


def _trace(req: NotifyRequest) -> dict[str, Any]:
    """Return the log fields every notification record carries.

    Args:
        req: the request being handled.

    Returns:
        ``notification_id``, ``task_id``, ``corr_id`` and ``level`` — the
        traceability fields of §3.7.1/§4.8.3. Never ``text`` and never the
        ``dedupe_key``: both are caller-supplied text, and a log line is the one
        place a body must not survive (§4.2.3 note, Q-4.6/Q-4.7).

    Failure modes: none.
    """
    return {
        "notification_id": req.notification_id,
        "task_id": req.task_id,
        "corr_id": req.origin.corr_id,
        "level": req.level.value,
    }
