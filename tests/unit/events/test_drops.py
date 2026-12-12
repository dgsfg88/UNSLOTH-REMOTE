"""The one drop-counter rule shared by the bus and the journal (§4.3.3)."""

from __future__ import annotations

import pytest

from unsloth_remote.events import DROP_WINDOW_S, DropCounter

pytestmark = pytest.mark.unit


def test_counter_warns_on_every_threshold_multiple() -> None:
    """A WARNING is due exactly when the window count reaches the threshold."""
    counter = DropCounter(3, now=0.0)
    assert [counter.hit(now=0.0) for _ in range(4)] == [False, False, True, False]
    assert counter.total == 4
    assert counter.windowed == 4


def test_window_resets_after_a_minute() -> None:
    """The threshold is "in a minute": a slow trickle never warns."""
    counter = DropCounter(100, now=0.0)
    assert counter.hit(now=0.0) is False
    assert counter.hit(now=DROP_WINDOW_S + 1) is False
    assert counter.windowed == 1
    assert counter.total == 2


def test_window_accumulates_inside_the_minute() -> None:
    """Drops inside one window accumulate toward the threshold."""
    counter = DropCounter(2, now=0.0)
    assert counter.hit(now=0.0) is False
    assert counter.hit(now=1.0) is True
    assert counter.hit(now=30.0) is False
    assert counter.hit(now=59.0) is True


def test_counter_rejects_degenerate_configuration() -> None:
    """A zero threshold or a non-positive window is a configuration defect."""
    with pytest.raises(ValueError, match="threshold"):
        DropCounter(0)
    with pytest.raises(ValueError, match="window"):
        DropCounter(1, window_s=0)
