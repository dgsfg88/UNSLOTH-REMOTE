"""The per-chat token bucket (task P3-5, ``docs/INTERFACES.md`` §4.8.6).

Every test drives a frozen clock, so "refill" is arithmetic, never a sleep.
"""

from __future__ import annotations

import pytest
from telegram_support import FakeClock

from unsloth_remote.telegram.chat import MAX_REPLY_CHUNKS
from unsloth_remote.telegram.rate_limit import (
    DEFAULT_BURST,
    DEFAULT_MESSAGES_PER_MINUTE,
    MAX_TRACKED_CHATS,
    RateLimiter,
)

pytestmark = pytest.mark.unit


def make(*, burst: int = 2, per_minute: int = 60, max_entries: int = 64) -> RateLimiter:
    """Build a limiter over a frozen clock (1 token per second by default)."""
    return RateLimiter(
        burst=burst, per_minute=per_minute, max_entries=max_entries, clock=FakeClock()
    )


def test_the_defaults_are_conservative_and_cover_one_long_answer() -> None:
    """The burst must not throttle our own chunked answer, and the rate stays low."""
    assert DEFAULT_BURST >= MAX_REPLY_CHUNKS
    assert DEFAULT_BURST <= 30
    assert 1 <= DEFAULT_MESSAGES_PER_MINUTE <= 60
    assert MAX_TRACKED_CHATS >= 64


def test_a_fresh_bucket_allows_a_full_burst_then_refuses() -> None:
    """Exactly ``burst`` messages pass; the next one is refused with a delay."""
    bucket = make(burst=3, per_minute=60)
    for _ in range(3):
        assert bucket.consume(7).allowed is True
    refused = bucket.consume(7)
    assert refused.allowed is False
    assert refused.retry_after_s == pytest.approx(1.0)
    assert refused.remaining == 0.0


def test_a_refusal_does_not_spend_a_token() -> None:
    """A denied call leaves the bucket where it was: half a token stays half."""
    clock = FakeClock()
    bucket = RateLimiter(burst=1, per_minute=60, clock=clock)
    assert bucket.consume(1).allowed is True
    clock.advance(0.5)
    half = bucket.consume(1)
    assert half.allowed is False
    assert half.retry_after_s == pytest.approx(0.5)
    assert half.remaining == pytest.approx(0.5)
    clock.advance(0.5)
    assert bucket.consume(1).allowed is True


def test_the_bucket_refills_at_the_documented_rate_and_never_overfills() -> None:
    """One token per second at 60/minute, capped at the burst after a long idle."""
    clock = FakeClock()
    bucket = RateLimiter(burst=2, per_minute=60, clock=clock)
    bucket.consume(1)
    bucket.consume(1)
    assert bucket.consume(1).allowed is False
    clock.advance(1.0)
    assert bucket.consume(1).allowed is True
    assert bucket.consume(1).allowed is False

    clock.advance(3600.0)
    assert bucket.consume(1).allowed is True
    assert bucket.consume(1).allowed is True
    assert bucket.consume(1).allowed is False


def test_the_minute_rate_is_what_the_constructor_says() -> None:
    """``per_minute`` round-trips (42/minute stays 42/minute)."""
    bucket = RateLimiter(per_minute=42, burst=5, clock=FakeClock())
    assert bucket.per_minute == 42
    assert bucket.burst == 5


def test_chats_are_independent() -> None:
    """One chat exhausting its bucket cannot throttle another."""
    bucket = make(burst=1, per_minute=60)
    assert bucket.consume(1).allowed is True
    assert bucket.consume(2).allowed is True
    assert bucket.consume(1).allowed is False


def test_the_map_is_bounded_and_evicts_the_least_recently_used_chat() -> None:
    """A scan from many chat ids cannot grow the map, and the evicted chat starts fresh."""
    bucket = make(burst=1, per_minute=60, max_entries=2)
    assert bucket.consume(1).allowed is True
    assert bucket.consume(2).allowed is True
    assert len(bucket) == 2
    assert bucket.consume(3).allowed is True
    assert len(bucket) == 2
    # 1 was the least recently used, so it was evicted and gets a full bucket again;
    # 2 and 3 keep their spent state.
    assert bucket.consume(1).allowed is True
    assert bucket.consume(3).allowed is False


def test_a_backwards_clock_never_creates_tokens() -> None:
    """Monotonic time cannot go backwards; an injected fake that does refills nothing."""
    clock = FakeClock(start=1000.0)
    bucket = RateLimiter(burst=1, per_minute=60, clock=clock)
    assert bucket.consume(1).allowed is True
    clock.now = 990.0
    assert bucket.consume(1).allowed is False
    clock.now = 1001.0
    assert bucket.consume(1).allowed is True


def test_reset_forgets_every_bucket() -> None:
    """A transport restart starts from a full burst (Q-4.11: in memory, resets)."""
    bucket = make(burst=1, per_minute=60)
    bucket.consume(1)
    assert bucket.consume(1).allowed is False
    bucket.reset()
    assert len(bucket) == 0
    assert bucket.consume(1).allowed is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"per_minute": 0},
        {"burst": 0},
        {"max_entries": 0},
        {"per_minute": -5, "burst": 1},
    ],
)
def test_out_of_range_bounds_are_refused(kwargs: dict[str, int]) -> None:
    """A wiring mistake fails at construction, never in front of a user."""
    with pytest.raises(ValueError):
        RateLimiter(**kwargs, clock=FakeClock())
