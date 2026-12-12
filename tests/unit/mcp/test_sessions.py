"""MCP session table: minting, LRU eviction, idle expiry, never a 404 (H-2/H-4)."""

from __future__ import annotations

import re

import pytest
from mcp_support import make_clock

from unsloth_remote.mcp.sessions import SESSION_PREFIX, SessionLimitError, SessionRegistry
from unsloth_remote.monitoring.ids import SequenceIdGenerator


def _registry(*, max_sessions: int = 16, idle_s: float = 900.0):
    clock = make_clock()
    return (
        SessionRegistry(
            max_sessions=max_sessions,
            idle_s=idle_s,
            clock=clock,
            ids=SequenceIdGenerator(),
        ),
        clock,
    )


def test_absent_session_mints_a_frozen_format_id() -> None:
    registry, _clock = _registry()
    session_id, minted = registry.acquire(None, is_initialize=True)
    assert minted is True
    assert session_id.startswith(SESSION_PREFIX)
    assert re.fullmatch(r"urms_[0-9a-f]{32}", session_id)
    assert registry.count() == 1


def test_a_known_session_is_reused_without_minting() -> None:
    registry, _clock = _registry()
    session_id, _ = registry.acquire(None, is_initialize=True)
    again, minted = registry.acquire(session_id, is_initialize=False)
    assert (again, minted) == (session_id, False)
    assert registry.count() == 1


@pytest.mark.parametrize(
    "presented", ["urms_" + "f" * 32, "not-a-session", "", "urms_SHORT", "apr_0000000000000001"]
)
def test_unknown_or_malformed_sessions_are_tolerated_never_refused(presented: str) -> None:
    registry, _clock = _registry()
    session_id, minted = registry.acquire(presented, is_initialize=False)
    assert minted is True
    assert session_id != presented
    assert registry.count() == 1


def test_the_cap_evicts_the_least_recently_used_idle_session() -> None:
    registry, clock = _registry(max_sessions=2)
    first, _ = registry.acquire(None, is_initialize=True)
    clock.advance(1)
    second, _ = registry.acquire(None, is_initialize=True)
    assert registry.count() == 2
    clock.advance(1)
    third, minted = registry.acquire(None, is_initialize=True)
    assert minted is True
    assert registry.count() == 2
    assert third not in {first, second}
    # `first` was the least recently used, so it is the one evicted; its id is now
    # treated as unknown and re-minted rather than answered with 404.
    again, re_minted = registry.acquire(first, is_initialize=False)
    assert re_minted is True
    assert registry.count() == 2


def test_a_busy_table_refuses_a_non_initialize_request() -> None:
    registry, _clock = _registry(max_sessions=1)
    session_id, _ = registry.acquire(None, is_initialize=True)
    registry.begin(session_id)
    with pytest.raises(SessionLimitError):
        registry.acquire(None, is_initialize=False)


def test_initialize_is_never_refused_even_when_every_session_is_busy() -> None:
    registry, _clock = _registry(max_sessions=1)
    session_id, _ = registry.acquire(None, is_initialize=True)
    registry.begin(session_id)
    new_id, minted = registry.acquire(None, is_initialize=True)
    assert minted is True
    assert new_id != session_id
    assert registry.count() == 1


def test_idle_sessions_expire_and_are_invisible_to_the_caller() -> None:
    registry, clock = _registry(idle_s=60)
    session_id, _ = registry.acquire(None, is_initialize=True)
    clock.advance(61)
    assert registry.prune() == 1
    assert registry.count() == 0
    again, minted = registry.acquire(session_id, is_initialize=False)
    assert minted is True


def test_an_in_flight_session_is_never_expired() -> None:
    registry, clock = _registry(idle_s=60)
    session_id, _ = registry.acquire(None, is_initialize=True)
    registry.begin(session_id)
    clock.advance(120)
    assert registry.prune() == 0
    registry.end(session_id)
    clock.advance(61)
    assert registry.prune() == 1


def test_begin_and_end_are_forgiving_for_an_evicted_session() -> None:
    registry, _clock = _registry(max_sessions=1)
    session_id, _ = registry.acquire(None, is_initialize=True)
    registry.acquire(None, is_initialize=True)  # evicts `session_id`
    registry.begin(session_id)
    registry.end(session_id)
    assert registry.count() == 1


def test_a_degenerate_configuration_is_refused() -> None:
    with pytest.raises(ValueError):
        SessionRegistry(max_sessions=0, idle_s=60, clock=make_clock(), ids=SequenceIdGenerator())
    with pytest.raises(ValueError):
        SessionRegistry(max_sessions=1, idle_s=0, clock=make_clock(), ids=SequenceIdGenerator())
