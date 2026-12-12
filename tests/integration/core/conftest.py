"""Fixtures for the P2-6 core integration tests (offline, deterministic, temp dirs)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from core_support import START, build_settings, open_database

from unsloth_remote.config import Settings
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.storage import Database


@pytest.fixture
def clock() -> ManualClock:
    """A frozen, deterministic clock (``2026-12-12T12:00:00Z``)."""
    return ManualClock(START)


@pytest.fixture
def ids() -> SequenceIdGenerator:
    """A deterministic id generator producing frozen-format ids."""
    return SequenceIdGenerator()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """A settings snapshot whose data, logs and secrets live under ``tmp_path``."""
    return build_settings(tmp_path)


@pytest.fixture
async def database(
    settings: Settings, clock: ManualClock, ids: SequenceIdGenerator, tmp_path: Path
) -> AsyncIterator[Database]:
    """An opened, migrated real database, always closed at the end of the test."""
    db = await open_database(settings, clock, ids, cwd=tmp_path)
    try:
        yield db
    finally:
        await db.aclose()


@pytest.fixture
def release_gate() -> asyncio.Event:
    """An event a test can set to release a deliberately blocked coroutine."""
    return asyncio.Event()
