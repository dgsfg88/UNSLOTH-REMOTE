"""Process-local volume controls of the gateway (P7-4c/P7-4g, §3.13).

Approval/question record transitions and the durable pending-cap/card-budget counts
live in the storage-backed ``ApprovalService``/``QuestionService`` and are covered by
the security integration suite and the MCP storage-backed tool tests; ``GatewayState``
owns only the non-persistent request-rate windows, the wait permit, the dedupe caches
and the non-authoritative pending counters.
"""

from __future__ import annotations

import pytest
from mcp_support import make_clock, make_settings

from unsloth_remote.config import GatewayRateLimits
from unsloth_remote.mcp.gateway_tools import _effective_wait
from unsloth_remote.mcp.limits import (
    ConcurrencyGate,
    DedupeCache,
    PendingCounters,
    RateWindow,
)
from unsloth_remote.mcp.state import GatewayState

# --------------------------------------------------------------------------- #
# Rate windows, card budget, concurrency gate
# --------------------------------------------------------------------------- #


def test_rate_window_admits_the_limit_then_reports_retry_after() -> None:
    window = RateWindow(2, window_s=60.0)
    assert window.take(100.0) is None
    assert window.take(101.0) is None
    assert window.take(102.0) == 58  # oldest (100.0) expires at 160.0
    assert window.take(161.0) is None


def test_rate_window_rejects_a_degenerate_configuration() -> None:
    with pytest.raises(ValueError):
        RateWindow(0)
    with pytest.raises(ValueError):
        RateWindow(1, window_s=0)


def test_state_no_longer_keeps_a_local_card_budget() -> None:
    """P7-4g: the hourly card budget is enforced from durable service counts."""
    state = GatewayState(make_settings(approval_cards_per_hour=2), make_clock())
    assert not hasattr(state, "check_card_budget")


def test_per_tool_and_global_windows_are_independent() -> None:
    settings = make_settings()
    state = GatewayState(settings, make_clock())
    for _ in range(settings.rate_limits.notify_user):
        assert state.check_tool_rate("notify_user", 100.0) is None
    assert state.check_tool_rate("notify_user", 100.5) == 60
    # Another tool still has its own budget.
    assert state.check_tool_rate("get_status", 100.5) is None


def test_global_window_bounds_every_tool() -> None:
    settings = make_settings(
        rate_limits=GatewayRateLimits(global_=3, get_status=10, notify_user=10)
    )
    state = GatewayState(settings, make_clock())
    assert state.check_tool_rate("get_status", 100.0) is None
    assert state.check_tool_rate("notify_user", 100.1) is None
    assert state.check_tool_rate("get_status", 100.2) is None
    assert state.check_tool_rate("send_file", 100.3) == 60


def test_concurrency_gate_refuses_past_the_cap_and_clamps_release() -> None:
    gate = ConcurrencyGate(1)
    assert gate.try_acquire() is True
    assert gate.try_acquire() is False
    gate.release()
    gate.release()
    assert gate.active == 0
    assert gate.try_acquire() is True


def test_concurrency_gate_rejects_a_degenerate_cap() -> None:
    with pytest.raises(ValueError):
        ConcurrencyGate(0)


def test_dedupe_cache_expires_with_the_clock() -> None:
    cache: DedupeCache[str] = DedupeCache(window_s=10.0)
    cache.put("k", "v", 100.0)
    assert cache.get("k", 105.0) == "v"
    assert cache.get("k", 111.0) is None
    assert len(cache) == 0


def test_dedupe_cache_can_be_disabled() -> None:
    cache: DedupeCache[str] = DedupeCache(window_s=0.0)
    cache.put("k", "v", 0.0)
    assert cache.get("k", 0.0) is None


def test_pending_counters_default_to_zero() -> None:
    counters = PendingCounters()
    assert counters.pending_total() == 0


@pytest.mark.parametrize(
    ("timeout_s", "margin_s", "expected"),
    [(60, 5, 55.0), (5, 5, 2.0), (240, 5, 235.0), (3, 2, 3.0), (1000, 10, 230.0)],
)
def test_effective_wait_keeps_the_frozen_margin(
    timeout_s: int, margin_s: int, expected: float
) -> None:
    assert _effective_wait(timeout_s, margin_s) == expected


def test_wait_permits_are_counted_and_released() -> None:
    state = GatewayState(make_settings(max_concurrent_waits=1), make_clock())
    assert state.begin_wait() is True
    assert state.begin_wait() is False
    assert state.counters.waits == 1
    state.end_wait()
    state.end_wait()
    assert state.counters.waits == 0
    assert state.begin_wait() is True


def test_workspace_file_shares_the_send_file_rate_bucket() -> None:
    settings = make_settings(
        rate_limits=GatewayRateLimits(global_=20, send_file=1, notify_user=5, get_status=5)
    )
    first = GatewayState(settings, make_clock())
    assert first.check_tool_rate("send_file", 100.0) is None
    assert first.check_tool_rate("send_workspace_file", 100.5) == 60

    second = GatewayState(settings, make_clock())
    assert second.check_tool_rate("send_workspace_file", 100.0) is None
    assert second.check_tool_rate("send_file", 100.5) == 60


def test_workspace_ingest_permit_is_bounded_and_released() -> None:
    state = GatewayState(make_settings(), make_clock())
    assert state.begin_workspace_ingest() is True
    assert state.begin_workspace_ingest() is False
    state.end_workspace_ingest()
    state.end_workspace_ingest()
    assert state.workspace_ingest.active == 0
    assert state.begin_workspace_ingest() is True
