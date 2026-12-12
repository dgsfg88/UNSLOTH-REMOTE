"""MCP session table: minting, LRU eviction and idle expiry (§3.2.4, SECURITY §2.3).

A session is **serialization and audit correlation only** — never identity (§3.12). The
frozen rules this module implements are all consequences of one fact: Studio reacts to
``404`` on the MCP path by declaring the session terminated and *replaying the call
once* (P1-3 §5.2), which would duplicate an approval card. Therefore:

* an unknown, expired or malformed ``Mcp-Session-Id`` is **tolerated**: a fresh
  ``urms_`` id is minted and the request is processed normally (H-2);
* ``DELETE`` for an unknown session answers ``204`` and is never an error;
* ``initialize`` is **never** refused for the session cap (H-4): the least-recently-used
  *idle* session is evicted instead, and only a non-``initialize`` request that cannot
  get a slot is answered ``429 session_limit`` with ``Retry-After: 5``;
* idle expiry is invisible to the caller, so we may set it longer (900 s) than Studio's
  own 300 s reaper: we are never the side that drops a session Studio still holds.

The registry is in memory by design: sessions are not persisted and nothing depends on
one surviving a restart (§3.2.4).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from unsloth_remote.monitoring.ids import matches
from unsloth_remote.ports import Clock, IdGenerator, IdKind

__all__ = ["SessionLimitError", "SessionRegistry", "mint_session_id"]

#: Prefix of a gateway-minted session id (``urms_`` + 32 hex, §4.8.2).
SESSION_PREFIX: Final[str] = "urms_"


def mint_session_id(ids: IdGenerator) -> str:
    """Mint one fresh session id through the shared generator (Q-4.5).

    Inputs: the injected :class:`~unsloth_remote.ports.IdGenerator`.
    Outputs: ``urms_`` + 32 hex characters.
    Failure modes: none.
    """
    return ids.new(IdKind.MCP_SESSION)


class SessionLimitError(Exception):
    """No session slot was available and the request was not ``initialize`` (§3.2.4).

    The HTTP layer answers ``429`` + ``{"error":"session_limit"}`` + ``Retry-After: 5``.
    """


@dataclass(slots=True)
class _Session:
    """One live session: when it was last used and how many requests are in flight."""

    session_id: str
    last_seen: float
    inflight: int = 0


class SessionRegistry:
    """Track up to ``max_sessions`` MCP sessions, evicting idle ones (§3.2.4).

    Args:
        max_sessions: ``gateway.max_sessions`` (default 16).
        idle_s: ``gateway.session_idle_s`` (default 900).
        clock: the process clock; idle expiry is measured on the monotonic reading so a
            wall-clock jump cannot expire a live session.
        ids: the shared id generator.

    Failure modes: :class:`ValueError` for a non-positive cap or idle window, which the
    configuration layer already refuses.
    """

    __slots__ = ("_clock", "_idle_s", "_ids", "_max", "_sessions")

    def __init__(self, *, max_sessions: int, idle_s: float, clock: Clock, ids: IdGenerator) -> None:
        """Build the registry (see the class docstring)."""
        if max_sessions <= 0:
            raise ValueError("max_sessions must be positive")
        if idle_s <= 0:
            raise ValueError("session_idle_s must be positive")
        self._max = int(max_sessions)
        self._idle_s = float(idle_s)
        self._clock = clock
        self._ids = ids
        self._sessions: dict[str, _Session] = {}

    def acquire(self, presented: str | None, *, is_initialize: bool) -> tuple[str, bool]:
        """Resolve the session for one request.

        Args:
            presented: the ``Mcp-Session-Id`` header value, or ``None``.
            is_initialize: whether the request body is an ``initialize`` call, which is
                exempt from the session cap (H-4).

        Returns:
            ``(session_id, minted)``; ``minted`` is ``True`` when a new id was issued and
            the response must carry it.

        Failure modes: :class:`SessionLimitError` when the table is full, every session
        is busy and this is not an ``initialize`` request. An unknown or malformed id is
        never an error — a new one is minted (H-2).
        """
        now = self._clock.monotonic()
        self.prune(now)
        if (
            presented is not None
            and matches(IdKind.MCP_SESSION, presented)
            and presented in self._sessions
        ):
            self._sessions[presented].last_seen = now
            return presented, False

        session_id = mint_session_id(self._ids)
        while session_id in self._sessions:  # pragma: no cover - 128-bit collision
            session_id = mint_session_id(self._ids)
        if len(self._sessions) >= self._max and not self._evict_one(allow_busy=is_initialize):
            raise SessionLimitError
        self._sessions[session_id] = _Session(session_id=session_id, last_seen=now)
        return session_id, True

    def begin(self, session_id: str) -> None:
        """Mark one request in flight for ``session_id`` (makes it non-idle).

        Inputs: the session id. Outputs: ``None``. Failure modes: none; an unknown id
        (already evicted) is ignored rather than recreating state.
        """
        entry = self._sessions.get(session_id)
        if entry is None:
            return
        entry.inflight += 1
        entry.last_seen = self._clock.monotonic()

    def end(self, session_id: str) -> None:
        """Mark one request finished for ``session_id``. Never raises; clamps at zero."""
        entry = self._sessions.get(session_id)
        if entry is None:
            return
        entry.inflight = max(0, entry.inflight - 1)
        entry.last_seen = self._clock.monotonic()

    def prune(self, now: float | None = None) -> int:
        """Drop idle sessions older than ``session_idle_s``.

        Args:
            now: an optional monotonic reading; the clock is read when omitted.

        Returns:
            How many sessions were dropped. An in-flight session is never dropped, and
            expiry is invisible to the caller because an unknown id is tolerated.
        Failure modes: none.
        """
        moment = self._clock.monotonic() if now is None else now
        cutoff = moment - self._idle_s
        expired = [
            session_id
            for session_id, entry in self._sessions.items()
            if entry.inflight == 0 and entry.last_seen <= cutoff
        ]
        for session_id in expired:
            del self._sessions[session_id]
        return len(expired)

    def count(self) -> int:
        """Return the number of live sessions (``get_status.gateway.sessions``)."""
        return len(self._sessions)

    def reset(self) -> None:
        """Forget every session, for a restart of the same server object (D-1).

        Inputs: none. Outputs: ``None``.
        Failure modes: none. Sessions are not persisted and nothing depends on one
        surviving a restart (§3.2.4), and an id we no longer know is tolerated by
        :meth:`acquire` (H-2) — so clearing the table on a re-start can never turn a
        request into a ``404``. Call it only when the listener is not serving.
        """
        self._sessions.clear()

    def _evict_one(self, *, allow_busy: bool) -> bool:
        """Evict the least-recently-used session.

        Inputs: ``allow_busy`` — ``True`` for ``initialize``, which may evict a session
        that still has a request in flight rather than refuse the call (H-4).
        Outputs: ``True`` when a session was evicted.
        Failure modes: none; an empty table returns ``False``.
        """
        candidates = [
            entry for entry in self._sessions.values() if allow_busy or entry.inflight == 0
        ]
        if not candidates:
            return False
        victim = min(candidates, key=lambda entry: entry.last_seen)
        del self._sessions[victim.session_id]
        return True
