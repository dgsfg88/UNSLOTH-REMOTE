"""Resolution latch: single resolution, many waiters, deadlines and cancellation."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from event_support import FrozenClock

from unsloth_remote.events import LATCH_KEY_RE, SingleResolutionLatch
from unsloth_remote.ports import (
    Answer,
    ApprovalState,
    Decision,
    DeliveryStatus,
)

pytestmark = pytest.mark.unit

APPROVAL = "apr_0123456789abcdef"
QUESTION = "qst_0123456789abcdef"
DECIDED_AT = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


def _decision() -> Decision:
    """One approved decision."""
    return Decision(
        state=ApprovalState.approved,
        decided_at=DECIDED_AT,
        decided_by=555,
        reason=None,
        delivery=DeliveryStatus.first,
    )


def _answer() -> Answer:
    """One free-text answer."""
    return Answer(
        text="yes",
        choice_index=None,
        choice_text=None,
        answered_at=DECIDED_AT,
        delivery=DeliveryStatus.first,
    )


@pytest.fixture
def latch(clock: FrozenClock) -> SingleResolutionLatch:
    """An empty latch over the frozen clock."""
    return SingleResolutionLatch(clock=clock)


def test_key_shape_is_the_frozen_one() -> None:
    """Only ``apr_``/``qst_`` ids are latch keys (§4.8.2)."""
    assert LATCH_KEY_RE.match(APPROVAL)
    assert LATCH_KEY_RE.match(QUESTION)
    assert not LATCH_KEY_RE.match("apr_0123456789ABCDEF")
    assert not LATCH_KEY_RE.match("fp_0123456789abcdef")
    assert not LATCH_KEY_RE.match("not-an-id")


def test_rejects_an_invalid_key_before_the_await(
    latch: SingleResolutionLatch, clock: FrozenClock
) -> None:
    """A malformed key raises at call time, not inside a forgotten coroutine."""
    with pytest.raises(ValueError, match="apr_"):
        latch.wait("fingerprint", clock.monotonic() + 1)
    with pytest.raises(ValueError, match="apr_"):
        latch.resolve("fingerprint", _decision())


def test_rejects_a_degenerate_max_keys(clock: FrozenClock) -> None:
    """A zero ceiling is a wiring defect."""
    with pytest.raises(ValueError, match="max_keys"):
        SingleResolutionLatch(clock=clock, max_keys=0)


async def test_value_resolved_before_the_wait_is_returned(
    latch: SingleResolutionLatch, clock: FrozenClock
) -> None:
    """Storage-first (§4.2.7): a decision made before the wait still resolves it."""
    decision = _decision()
    latch.resolve(APPROVAL, decision)
    assert await latch.wait(APPROVAL, clock.monotonic() + 1) is decision
    assert latch.resolved(APPROVAL) is True


async def test_wait_blocks_until_resolve(latch: SingleResolutionLatch, clock: FrozenClock) -> None:
    """A waiter that starts before the decision receives it when it lands."""
    waiter = asyncio.create_task(latch.wait(APPROVAL, clock.monotonic() + 5))
    await asyncio.sleep(0)
    assert not waiter.done()
    assert latch.pending == 1
    decision = _decision()
    latch.resolve(APPROVAL, decision)
    assert await asyncio.wait_for(waiter, 1) is decision


async def test_every_waiter_receives_the_same_single_value(
    latch: SingleResolutionLatch, clock: FrozenClock
) -> None:
    """All current waiters resolve on one decision, and late ones too."""
    deadline = clock.monotonic() + 5
    waiters = [asyncio.create_task(latch.wait(APPROVAL, deadline)) for _ in range(3)]
    await asyncio.sleep(0)
    decision = _decision()
    latch.resolve(APPROVAL, decision)
    results = await asyncio.wait_for(asyncio.gather(*waiters), 1)
    assert all(result is decision for result in results)
    assert await latch.wait(APPROVAL, deadline) is decision


async def test_answers_and_decisions_share_the_latch(
    latch: SingleResolutionLatch, clock: FrozenClock
) -> None:
    """A question key resolves with an ``Answer``; keys never collide."""
    deadline = clock.monotonic() + 5
    approval_waiter = asyncio.create_task(latch.wait(APPROVAL, deadline))
    answer_waiter = asyncio.create_task(latch.wait(QUESTION, deadline))
    await asyncio.sleep(0)
    latch.resolve(QUESTION, _answer())
    assert await asyncio.wait_for(answer_waiter, 1) == _answer()
    assert not approval_waiter.done()
    latch.resolve(APPROVAL, _decision())
    assert await asyncio.wait_for(approval_waiter, 1) == _decision()


async def test_deadline_returns_none_without_an_error(
    latch: SingleResolutionLatch, clock: FrozenClock
) -> None:
    """A pending record at the deadline yields ``None`` — never an exception."""
    assert await latch.wait(APPROVAL, clock.monotonic() + 0.01) is None
    assert latch.pending == 1
    assert latch.resolved(APPROVAL) is False


async def test_a_past_deadline_returns_the_retained_value_immediately(
    latch: SingleResolutionLatch, clock: FrozenClock
) -> None:
    """A deadline already passed still reports a value that is retained."""
    decision = _decision()
    latch.resolve(APPROVAL, decision)
    assert await latch.wait(APPROVAL, clock.monotonic() - 10) is decision
    assert await latch.wait(QUESTION, clock.monotonic() - 10) is None


async def test_cancelled_waiter_leaves_the_record_pending(
    latch: SingleResolutionLatch, clock: FrozenClock
) -> None:
    """Cancellation propagates and consumes nothing (§4.2.7)."""
    task = asyncio.create_task(latch.wait(APPROVAL, clock.monotonic() + 30))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert latch.resolved(APPROVAL) is False
    decision = _decision()
    latch.resolve(APPROVAL, decision)
    assert await latch.wait(APPROVAL, clock.monotonic() + 1) is decision


async def test_resolving_twice_keeps_the_first_value(
    latch: SingleResolutionLatch, clock: FrozenClock
) -> None:
    """Single resolution: a second decision never overwrites the first."""
    first = _decision()
    second = Decision(
        state=ApprovalState.denied,
        decided_at=DECIDED_AT,
        decided_by=555,
        reason=None,
        delivery=DeliveryStatus.repeat,
    )
    latch.resolve(APPROVAL, first)
    latch.resolve(APPROVAL, second)
    assert await latch.wait(APPROVAL, clock.monotonic() + 1) is first


async def test_forget_drops_the_retained_value(
    latch: SingleResolutionLatch, clock: FrozenClock
) -> None:
    """After ``forget`` a new wait holds to its deadline instead of replaying a value."""
    latch.resolve(APPROVAL, _decision())
    latch.forget(APPROVAL)
    assert latch.resolved(APPROVAL) is False
    assert await latch.wait(APPROVAL, clock.monotonic() + 0.01) is None


async def test_forget_does_not_strand_a_blocked_waiter(
    latch: SingleResolutionLatch, clock: FrozenClock
) -> None:
    """A waiter already blocked still resolves when the value arrives after ``forget``."""
    waiter = asyncio.create_task(latch.wait(APPROVAL, clock.monotonic() + 5))
    await asyncio.sleep(0)
    latch.forget(APPROVAL)
    decision = _decision()
    latch.resolve(APPROVAL, decision)
    assert await asyncio.wait_for(waiter, 1) is decision


def test_forget_is_silent_for_an_unknown_key(latch: SingleResolutionLatch) -> None:
    """``forget`` never raises, including for a key that was never used."""
    latch.forget("apr_ffffffffffffffff")
    assert len(latch) == 0


async def test_counters_track_retained_and_pending_keys(
    latch: SingleResolutionLatch, clock: FrozenClock
) -> None:
    """``retained``/``pending``/``resolved`` are the health readings."""
    latch.resolve(APPROVAL, _decision())
    waiter = asyncio.create_task(latch.wait(QUESTION, clock.monotonic() + 0.01))
    await asyncio.sleep(0)
    assert latch.retained == 2
    assert latch.pending == 1
    assert len(latch) == 2
    await waiter
    assert latch.pending == 1
