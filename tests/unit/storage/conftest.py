"""Fixtures for the storage unit tests (§4.8.9: mocked, offline, deterministic)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest
from support import FrozenClock, SequentialIds, build_settings, open_database

from unsloth_remote.config import Settings
from unsloth_remote.storage import Database
from unsloth_remote.storage.records import Admission


@pytest.fixture
def clock() -> FrozenClock:
    """A frozen, deterministic clock."""
    return FrozenClock()


@pytest.fixture
def ids() -> SequentialIds:
    """A deterministic id generator producing frozen-format ids."""
    return SequentialIds()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """A settings snapshot whose database lives under ``tmp_path``."""
    return build_settings(tmp_path)


@pytest.fixture
async def database(
    settings: Settings, clock: FrozenClock, ids: SequentialIds
) -> AsyncIterator[Database]:
    """An opened, migrated database that is always closed at the end of the test."""
    db = await open_database(settings, clock, ids)
    try:
        yield db
    finally:
        await db.aclose()


@pytest.fixture
def make_approval(database: Database, clock: FrozenClock) -> Callable[..., Awaitable[Admission]]:
    """Return a factory that creates approvals with sensible frozen defaults."""

    async def factory(
        *,
        fingerprint: str = "fp-default",
        action: str = "delete checkpoint",
        summary: str = "Remove the checkpoint file",
        details: str | None = None,
        risk: str = "medium",
        ttl_s: int = 900,
        replay_window_s: int = 300,
        max_joiners: int = 8,
        owner_chat_id: int = 555,
        card_state: str = "sent",
        approval_id: str | None = None,
    ) -> Admission:
        return await database.approvals.create(
            action_fingerprint=fingerprint,
            action=action,
            summary=summary,
            details=details,
            risk=risk,
            owner_chat_id=owner_chat_id,
            card_sha256="a" * 64,
            card_chars=120,
            now=clock.epoch(),
            ttl_s=ttl_s,
            replay_window_s=replay_window_s,
            max_joiners=max_joiners,
            card_state=card_state,
            approval_id=approval_id,
        )

    return factory
