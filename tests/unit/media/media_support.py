"""Shared deterministic helpers for media tests (no network, no real Telegram)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from unsloth_remote.config import (
    AppSettings,
    DatabaseSettings,
    GatewaySettings,
    MediaSettings,
    Settings,
)
from unsloth_remote.media.audit import MediaAuditHook
from unsloth_remote.media.store import FileMediaStore
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import IdKind
from unsloth_remote.storage import Database

START = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
OWNER_CHAT_ID = 4_242_424_242


def media_settings(tmp_path: Path, **overrides: Any) -> MediaSettings:
    """Build MediaSettings rooted under ``tmp_path/data`` with optional overrides."""
    data_dir = tmp_path / "data"
    values: dict[str, Any] = {
        "root": data_dir / "media",
        "tmp_root": data_dir / "tmp",
    }
    values.update(overrides)
    return MediaSettings(**values)


def build_settings(
    tmp_path: Path,
    *,
    media: MediaSettings | None = None,
    gateway: GatewaySettings | None = None,
) -> Settings:
    """Build an immutable Settings snapshot rooted at ``tmp_path``."""
    data_dir = tmp_path / "data"
    return Settings(
        app=AppSettings(
            data_dir=data_dir,
            log_dir=tmp_path / "logs",
            secrets_dir=tmp_path / "secrets",
        ),
        database=DatabaseSettings(
            path=data_dir / "unsloth_remote.db",
            backup_on_start=False,
            integrity_check="quick",
        ),
        media=media if media is not None else media_settings(tmp_path),
        gateway=gateway if gateway is not None else GatewaySettings(),
    )


async def open_database(
    settings: Settings,
    clock: ManualClock,
    ids: SequenceIdGenerator,
    *,
    cwd: Path | None = None,
) -> Database:
    """Open a migrated SQLite database under ``tmp_path``."""
    return await Database.open(
        settings, clock=clock, ids=ids, cwd=cwd, backup=False, integrity="quick"
    )


def new_clock(now: datetime = START) -> ManualClock:
    """Return a deterministic manual clock."""
    return ManualClock(now)


def new_ids() -> SequenceIdGenerator:
    """Return a deterministic §4.8.2 id generator."""
    return SequenceIdGenerator()


def id_of(ids: SequenceIdGenerator, kind: IdKind = IdKind.ARTIFACT) -> str:
    """Mint one deterministic id of the given kind."""
    return ids.new(kind)


@dataclass(slots=True)
class MediaEnv:
    """One migrated database + FileMediaStore rooted under ``tmp_path``."""

    store: FileMediaStore
    database: Database
    clock: ManualClock
    ids: SequenceIdGenerator
    settings: Settings
    tmp_path: Path


@asynccontextmanager
async def media_env(
    tmp_path: Path,
    *,
    media_overrides: Mapping[str, Any] | None = None,
    gateway: GatewaySettings | None = None,
    quota_bytes: int | None = None,
    now: datetime = START,
    audit: MediaAuditHook | None = None,
) -> AsyncIterator[MediaEnv]:
    """Open a migrated database and a FileMediaStore, closing both on exit."""
    overrides = dict(media_overrides or {})
    settings = build_settings(
        tmp_path,
        media=media_settings(tmp_path, **overrides),
        gateway=gateway,
    )
    clock = ManualClock(now)
    ids = SequenceIdGenerator()
    database = await open_database(settings, clock, ids, cwd=tmp_path)
    store = FileMediaStore(
        settings=settings,
        repository=database.media,
        clock=clock,
        ids=ids,
        cwd=tmp_path,
        quota_bytes=quota_bytes,
        audit=audit,
    )
    try:
        yield MediaEnv(
            store=store,
            database=database,
            clock=clock,
            ids=ids,
            settings=settings,
            tmp_path=tmp_path,
        )
    finally:
        await database.aclose(checkpoint=False)
