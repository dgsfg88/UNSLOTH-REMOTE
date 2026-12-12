"""Shared pytest fixtures for the whole suite (task P2-6).

Only genuinely cross-area fixtures live here; each area keeps its own ``conftest.py``
for anything specific. Nothing in this file touches the network, Telegram, Studio, the
real clock or a real secret: the two fixtures below are deterministic fakes from
``unsloth_remote.monitoring`` (``INTERFACES.md`` §4.8.1/§4.8.2, §4.8.9).

Area conftests may define a fixture with the same short name (``clock``, ``ids``); that
local definition wins for its directory, which is why the shared names here are
explicitly qualified.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator

#: Fixed instant the shared fixtures start from (2026-12-12 12:00:00 UTC).
CORE_START = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


@pytest.fixture
def core_clock() -> ManualClock:
    """A deterministic, aware UTC clock shared by integration tests."""
    return ManualClock(CORE_START)


@pytest.fixture
def core_ids() -> SequenceIdGenerator:
    """A deterministic id generator producing frozen-format ids."""
    return SequenceIdGenerator()
