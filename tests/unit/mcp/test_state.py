"""Volume controls, one-window resolvability and record transitions (§3.9-§3.13)."""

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
from unsloth_remote.mcp.state import (
    EXPIRED_TIMEOUT,
    EXPIRED_TOKEN_ROTATED,
    GatewayState,
)
from unsloth_remote.ports import ApprovalState, RiskLevel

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


def test_card_budget_is_a_rolling_hour() -> None:
    state = GatewayState(make_settings(approval_cards_per_hour=2), make_clock())
    assert state.check_card_budget(1_000.0) is None
    assert state.check_card_budget(1_001.0) is None
    assert state.check_card_budget(1_002.0) == 3598
    assert state.check_card_budget(4_601.0) is None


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


# --------------------------------------------------------------------------- #
# Approval records: first decision wins, one window, delivery marking
# --------------------------------------------------------------------------- #


def _state(**overrides: object) -> GatewayState:
    return GatewayState(make_settings(**overrides), make_clock())


def _pending(state: GatewayState, fingerprint: str = "f" * 64):
    return state.create_approval(
        approval_id="apr_0000000000000001",
        action="Delete 3 old checkpoints",
        summary="Frees 12 GB.",
        details=None,
        risk=RiskLevel.high,
        fingerprint=fingerprint,
        card_sha256="c" * 64,
        task_id="train-run-7",
        mcp_session_id="urms_" + "a" * 32,
    )


def test_create_approval_counts_and_indexes_by_fingerprint() -> None:
    state = _state()
    record = _pending(state)
    assert record.pending is True
    assert state.counters.approvals == 1
    assert state.approval(record.approval_id) is record
    assert state.approval_by_fingerprint("f" * 64) is record
    assert state.approval("apr_ffffffffffffffff") is None


def test_first_decision_wins_and_later_ones_change_nothing() -> None:
    state = _state()
    record = _pending(state)
    assert state.decide_approval(record, state="approved", decided_by=7, reason=None) is True
    assert state.decide_approval(record, state="denied", decided_by=7, reason=None) is False
    assert record.state == "approved"
    assert state.counters.approvals == 0


def test_expiry_is_monotonic_and_counts_once() -> None:
    state = _state()
    record = _pending(state)
    assert state.expire_record(record, reason=EXPIRED_TIMEOUT) is True
    assert state.expire_record(record, reason=EXPIRED_TOKEN_ROTATED) is False
    assert record.state == "expired"
    assert record.expired_reason == EXPIRED_TIMEOUT
    assert state.counters.approvals == 0


def test_a_record_past_its_ttl_expires_lazily_on_read() -> None:
    clock = make_clock()
    state = GatewayState(make_settings(approval_ttl_s=60), clock)
    record = _pending(state)
    clock.advance(61)
    assert state.approval(record.approval_id) is record
    assert record.state == "expired"
    assert record.expired_reason == EXPIRED_TIMEOUT


def test_resolvable_state_applies_the_one_window_rule() -> None:
    clock = make_clock()
    state = GatewayState(make_settings(approval_ttl_s=60, approval_replay_window_s=300), clock)
    record = _pending(state)
    assert state.resolvable_state(record) == "pending"
    state.decide_approval(record, state="approved", decided_by=7, reason=None)
    assert state.resolvable_state(record) == "approved"
    assert state.resolvable_until(record) is not None
    clock.advance(299)
    assert state.resolvable_state(record) == "approved"
    clock.advance(2)
    # Past the window: byte-identical to an unknown id (H-1).
    assert state.resolvable_state(record) is None


def test_expired_records_stay_reportable_inside_their_window() -> None:
    clock = make_clock()
    state = GatewayState(make_settings(approval_ttl_s=60), clock)
    record = _pending(state)
    clock.advance(61)
    assert state.resolvable_state(record) == "expired"
    clock.advance(301)
    assert state.resolvable_state(record) is None


def test_claim_delivery_marks_the_first_report_only() -> None:
    state = _state()
    record = _pending(state)
    state.decide_approval(record, state="approved", decided_by=7, reason=None)
    assert state.claim_delivery(record) is True
    assert state.claim_delivery(record) is False
    assert record.delivery_count == 2
    assert record.delivered_at is not None


def test_joiners_increment_within_the_cap() -> None:
    state = _state(max_joiners_per_approval=2)
    record = _pending(state)
    assert state.join_approval(record) is True
    assert state.join_approval(record) is True
    assert state.join_approval(record) is False
    assert record.join_count == 2


def test_revocation_expires_every_pending_record() -> None:
    state = _state()
    approval = _pending(state)
    question = state.create_question(
        question_id="qst_0000000000000001",
        question="Keep run 6 or run 7?",
        options=("run-6", "run-7"),
        allow_free_text=False,
        card_sha256="c" * 64,
        task_id=None,
        mcp_session_id=None,
    )
    assert state.revoke_all() == 2
    assert approval.state == "expired"
    assert approval.expired_reason == EXPIRED_TOKEN_ROTATED
    assert question.state == "expired"
    assert state.counters.pending_total() == 0


# --------------------------------------------------------------------------- #
# Question records
# --------------------------------------------------------------------------- #


def test_first_answer_wins_and_blocks_a_second_one() -> None:
    state = _state()
    record = state.create_question(
        question_id="qst_0000000000000002",
        question="Which checkpoint should I keep?",
        options=("run-6", "run-7"),
        allow_free_text=False,
        card_sha256="c" * 64,
        task_id=None,
        mcp_session_id=None,
    )
    assert state.answer_question(record, text=None, choice_index=1, choice_text="run-7") is True
    assert state.answer_question(record, text="run-6", choice_index=0, choice_text="run-6") is False
    assert record.answer_choice == 1
    assert record.answer_choice_text == "run-7"
    assert state.counters.questions == 0


def test_question_expiry_is_lazy_and_monotonic() -> None:
    clock = make_clock()
    state = GatewayState(make_settings(question_ttl_s=60), clock)
    record = state.create_question(
        question_id="qst_0000000000000003",
        question="Continue?",
        options=(),
        allow_free_text=True,
        card_sha256="c" * 64,
        task_id=None,
        mcp_session_id=None,
    )
    clock.advance(61)
    assert state.question(record.question_id) is record
    assert record.state == "expired"
    assert record.expired_reason == EXPIRED_TIMEOUT
    assert state.answer_question(record, text="yes", choice_index=None, choice_text=None) is False


def test_wait_permits_are_counted_and_released() -> None:
    state = _state(max_concurrent_waits=1)
    assert state.begin_wait() is True
    assert state.begin_wait() is False
    assert state.counters.waits == 1
    state.end_wait()
    state.end_wait()
    assert state.counters.waits == 0
    assert state.begin_wait() is True


def test_decided_record_keeps_its_risk_enum() -> None:
    state = _state()
    record = _pending(state)
    assert isinstance(record.risk, RiskLevel)
    assert record.risk is RiskLevel.high
    state.decide_approval(record, state=ApprovalState.denied.value, decided_by=1, reason=None)
    assert record.decided is True
