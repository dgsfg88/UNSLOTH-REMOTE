"""Clock and IdGenerator tests (task P2-5, ``INTERFACES.md`` §4.8.1/§4.8.2).

Offline and deterministic: no network, no credentials, no sleeping beyond a 20 ms
deadline, and nothing depends on the machine's wall clock.
"""

from __future__ import annotations

import asyncio
import logging
import random
import string
from datetime import UTC, datetime, timedelta, timezone

import pytest

from unsloth_remote.monitoring.clock import (
    BACKWARDS_JUMP_TOLERANCE_S,
    ManualClock,
    SystemClock,
)
from unsloth_remote.monitoring.ids import (
    ID_PATTERNS,
    ID_PREFIXES,
    ID_WIDTHS,
    SequenceIdGenerator,
    SystemIdGenerator,
    matches,
)
from unsloth_remote.ports import IdKind

#: Fixed instant every clock test starts from (2026-12-12 12:00:00 UTC).
START = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

#: The logger the clock reports a backwards jump on.
CLOCK_LOGGER = "unsloth_remote.monitoring.clock"


class _Capture(logging.Handler):
    """Collect log records without depending on global logging configuration."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D102 - stdlib hook
        self.records.append(record)


# --------------------------------------------------------------------------- #
# SystemClock
# --------------------------------------------------------------------------- #


def test_system_clock_now_is_aware_utc() -> None:
    clock = SystemClock()
    moment = clock.now()
    assert moment.tzinfo is not None
    assert moment.tzinfo.utcoffset(moment) == timedelta(0)
    assert moment.utcoffset() == timedelta(0)
    # A UTC reading is within a day of this test's own UTC instant; never naive.
    assert abs((datetime.now(UTC) - moment).total_seconds()) < 86_400


def test_system_clock_monotonic_is_non_decreasing() -> None:
    clock = SystemClock()
    readings = [clock.monotonic() for _ in range(5)]
    assert all(isinstance(value, float) for value in readings)
    assert readings == sorted(readings)


def test_system_clock_rejects_a_naive_source() -> None:
    clock = SystemClock(wall=lambda: datetime(2026, 12, 12, 12, 0))
    with pytest.raises(ValueError, match="naive"):
        clock.now()


def test_system_clock_normalises_a_non_utc_aware_source() -> None:
    plus_two = timezone(timedelta(hours=2))
    offset = datetime(2026, 12, 12, 14, 0, tzinfo=plus_two)
    clock = SystemClock(wall=lambda: offset)
    moment = clock.now()
    assert moment.tzinfo is UTC
    assert moment == offset
    assert moment.hour == 12


async def test_system_clock_sleep_until_past_deadline_returns_immediately() -> None:
    clock = SystemClock()
    deadline = clock.monotonic() - 10.0
    await asyncio.wait_for(clock.sleep_until(deadline), timeout=1.0)


async def test_system_clock_sleep_until_reaches_the_deadline() -> None:
    clock = SystemClock()
    deadline = clock.monotonic() + 0.02
    await asyncio.wait_for(clock.sleep_until(deadline), timeout=5.0)
    assert clock.monotonic() >= deadline


async def test_system_clock_sleep_until_propagates_cancellation() -> None:
    clock = SystemClock()
    task = asyncio.create_task(clock.sleep_until(clock.monotonic() + 60.0))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_backwards_wall_clock_jump_is_a_warning() -> None:
    readings = [START, START - timedelta(seconds=30)]
    clock = SystemClock(wall=lambda: readings.pop(0))
    capture = _Capture()
    logger = logging.getLogger(CLOCK_LOGGER)
    previous_level = logger.level
    logger.addHandler(capture)
    logger.setLevel(logging.WARNING)
    try:
        clock.now()
        clock.now()
    finally:
        logger.removeHandler(capture)
        logger.setLevel(previous_level)

    assert len(capture.records) == 1
    record = capture.records[0]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == "clock.went_backwards"
    assert record.skew_ms == -30_000  # type: ignore[attr-defined]


def test_small_backwards_step_is_not_reported() -> None:
    small = timedelta(seconds=BACKWARDS_JUMP_TOLERANCE_S / 2)
    readings = [START, START - small]
    clock = SystemClock(wall=lambda: readings.pop(0))
    capture = _Capture()
    logger = logging.getLogger(CLOCK_LOGGER)
    previous_level = logger.level
    logger.addHandler(capture)
    logger.setLevel(logging.WARNING)
    try:
        clock.now()
        clock.now()
    finally:
        logger.removeHandler(capture)
        logger.setLevel(previous_level)
    assert capture.records == []


def test_backwards_warning_can_be_disabled() -> None:
    readings = [START, START - timedelta(hours=1)]
    clock = SystemClock(wall=lambda: readings.pop(0), warn_on_backwards=False)
    capture = _Capture()
    logger = logging.getLogger(CLOCK_LOGGER)
    previous_level = logger.level
    logger.addHandler(capture)
    logger.setLevel(logging.WARNING)
    try:
        clock.now()
        clock.now()
    finally:
        logger.removeHandler(capture)
        logger.setLevel(previous_level)
    assert capture.records == []


# --------------------------------------------------------------------------- #
# ManualClock
# --------------------------------------------------------------------------- #


def test_manual_clock_is_frozen_and_advances_both_readings() -> None:
    clock = ManualClock(START)
    assert clock.now() == START
    assert clock.monotonic() == 1000.0
    assert clock.epoch() == int(START.timestamp())

    moved = clock.advance(30)
    assert moved == START + timedelta(seconds=30)
    assert clock.now() == moved
    assert clock.monotonic() == 1030.0

    clock.advance(-5)
    assert clock.monotonic() == 1025.0


async def test_manual_clock_sleep_until_never_waits() -> None:
    clock = ManualClock(START)
    deadline = clock.monotonic() + 3600.0
    await asyncio.wait_for(clock.sleep_until(deadline), timeout=1.0)
    assert clock.monotonic() == deadline
    # A past deadline leaves the reading alone.
    await clock.sleep_until(0.0)
    assert clock.monotonic() == deadline


def test_manual_clock_rejects_naive_datetimes() -> None:
    with pytest.raises(ValueError, match="naive"):
        ManualClock(datetime(2026, 12, 12, 12, 0))
    clock = ManualClock(START)
    with pytest.raises(ValueError, match="naive"):
        clock.set_now(datetime(2026, 12, 12, 12, 0))


def test_manual_clock_set_now_keeps_monotonic() -> None:
    clock = ManualClock(START)
    clock.advance(10)
    monotonic = clock.monotonic()
    clock.set_now(START - timedelta(days=1))
    assert clock.now() == START - timedelta(days=1)
    assert clock.monotonic() == monotonic


# --------------------------------------------------------------------------- #
# Identifiers
# --------------------------------------------------------------------------- #


def test_id_tables_cover_every_kind() -> None:
    """A new ``IdKind`` member must not silently fall back to an unknown format."""
    assert set(ID_PATTERNS) == set(IdKind)
    assert set(ID_PREFIXES) == set(IdKind)
    assert set(ID_WIDTHS) == set(IdKind) - {IdKind.ARTIFACT}


@pytest.mark.parametrize("kind", list(IdKind))
def test_system_generator_matches_the_frozen_format(kind: IdKind) -> None:
    generator = SystemIdGenerator()
    for _ in range(50):
        value = generator.new(kind)
        assert isinstance(value, str)
        assert ID_PATTERNS[kind].fullmatch(value) is not None
        assert matches(kind, value)


@pytest.mark.parametrize("kind", [k for k in IdKind if k is not IdKind.ARTIFACT])
def test_hex_ids_have_the_frozen_width(kind: IdKind) -> None:
    value = SystemIdGenerator().new(kind)
    prefix, _, body = value.partition("_")
    assert prefix == ID_PREFIXES[kind]
    assert len(body) == ID_WIDTHS[kind]
    assert set(body) <= set(string.hexdigits.lower())


def test_token_id_is_twelve_hex_and_session_is_thirty_two() -> None:
    generator = SystemIdGenerator()
    assert len(generator.new(IdKind.TOKEN).partition("_")[2]) == 12
    assert len(generator.new(IdKind.MCP_SESSION).partition("_")[2]) == 32


def test_artifact_ids_are_long_enough_and_url_safe() -> None:
    generator = SystemIdGenerator()
    for _ in range(100):
        value = generator.new(IdKind.ARTIFACT)
        body = value.partition("_")[2]
        assert 22 <= len(body) <= 40
        assert set(body) <= set(string.ascii_letters + string.digits + "-_")


def test_artifact_pattern_bounds() -> None:
    assert not matches(IdKind.ARTIFACT, "art_" + "a" * 21)
    assert matches(IdKind.ARTIFACT, "art_" + "a" * 22)
    assert matches(IdKind.ARTIFACT, "art_" + "-_" * 20)
    assert not matches(IdKind.ARTIFACT, "art_" + "a" * 41)
    assert not matches(IdKind.ARTIFACT, "art_" + "!" * 22)


def test_ids_are_unique_within_a_kind() -> None:
    generator = SystemIdGenerator()
    values = {generator.new(IdKind.APPROVAL) for _ in range(5000)}
    assert len(values) == 5000


def test_ids_do_not_come_from_the_global_random_module() -> None:
    random.seed(2026)
    first = SystemIdGenerator().new(IdKind.EVENT)
    random.seed(2026)
    second = SystemIdGenerator().new(IdKind.EVENT)
    assert first != second


def test_two_generators_are_independent() -> None:
    """The generator holds no module-level counter, so two instances never share state."""
    first = SystemIdGenerator().new(IdKind.SESSION)
    second = SystemIdGenerator().new(IdKind.SESSION)
    assert first != second


@pytest.mark.parametrize("bad", ["approval", None, 42, object()])
def test_generator_refuses_a_non_idkind(bad: object) -> None:
    with pytest.raises(ValueError):
        SystemIdGenerator().new(bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        SequenceIdGenerator().new(bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        matches(bad, "apr_" + "0" * 16)  # type: ignore[arg-type]


def test_matches_never_raises_for_untrusted_values() -> None:
    assert matches(IdKind.APPROVAL, 123) is False
    assert matches(IdKind.APPROVAL, None) is False
    assert matches(IdKind.APPROVAL, "apr_" + "A" * 16) is False  # upper case hex
    assert matches(IdKind.APPROVAL, "apr_" + "0" * 15) is False
    assert matches(IdKind.APPROVAL, " qst_" + "0" * 16) is False


@pytest.mark.parametrize("kind", list(IdKind))
def test_sequence_generator_is_deterministic_and_format_correct(kind: IdKind) -> None:
    left = SequenceIdGenerator()
    right = SequenceIdGenerator()
    values = [left.new(kind) for _ in range(10)]
    assert values == [right.new(kind) for _ in range(10)]
    assert len(set(values)) == 10
    for value in values:
        assert matches(kind, value)


def test_sequence_generator_honours_its_start() -> None:
    generator = SequenceIdGenerator(start=5)
    assert generator.new(IdKind.EVENT) == "evt_0000000000000005"
    assert SequenceIdGenerator().new(IdKind.TOKEN) == "tok_000000000001"
    assert SequenceIdGenerator().new(IdKind.MCP_SESSION) == "urms_" + "0" * 31 + "1"
    assert SequenceIdGenerator().new(IdKind.ARTIFACT) == "art_" + "0" * 21 + "1"
