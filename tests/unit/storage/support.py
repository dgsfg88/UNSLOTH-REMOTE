"""Shared fakes and factories for the storage unit tests.

Nothing here talks to the network, Telegram or Studio: the clock is frozen, the id
generator is deterministic and every database lives under pytest's ``tmp_path``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from unsloth_remote.config import AppSettings, DatabaseSettings, Settings
from unsloth_remote.ports import IdKind
from unsloth_remote.storage import Database

#: Fixed instant every test starts from (2026-12-12 12:00:00 UTC).
START = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

#: Prefix per §4.8.2 id kind.
_PREFIXES: dict[IdKind, str] = {
    IdKind.TOKEN: "tok",
    IdKind.APPROVAL: "apr",
    IdKind.QUESTION: "qst",
    IdKind.NOTIFICATION: "ntf",
    IdKind.SEND: "snd",
    IdKind.ARTIFACT: "art",
    IdKind.MCP_SESSION: "urms",
    IdKind.CORRELATION: "corr",
    IdKind.EVENT: "evt",
    IdKind.AUDIT: "aud",
    IdKind.SESSION: "ses",
    IdKind.MESSAGE: "msg",
    IdKind.PERSONA: "per",
}


class FrozenClock:
    """A deterministic ``ports.Clock`` implementation.

    Implements the three frozen methods plus :meth:`advance` so a test can move
    wall-clock and monotonic time together.
    """

    def __init__(self, now: datetime = START) -> None:
        self._now = now
        self._monotonic = 1000.0

    def now(self) -> datetime:
        """Return the frozen instant (UTC, aware)."""
        return self._now

    def monotonic(self) -> float:
        """Return the frozen monotonic reading (seconds)."""
        return self._monotonic

    async def sleep_until(self, deadline: float) -> None:
        """Advance the monotonic reading to ``deadline`` without sleeping."""
        self._monotonic = max(self._monotonic, deadline)

    def advance(self, seconds: int) -> None:
        """Move the frozen clock forward by ``seconds``."""
        self._now = self._now + timedelta(seconds=seconds)
        self._monotonic += seconds

    def epoch(self) -> int:
        """Return the frozen instant as epoch seconds (what the schema stores)."""
        return int(self._now.timestamp())


class SequentialIds:
    """A deterministic ``ports.IdGenerator`` producing §4.8.2-shaped ids."""

    def __init__(self) -> None:
        self._counters: dict[str, int] = {}

    def new(self, kind: IdKind) -> str:
        """Return the next id for ``kind`` in the frozen format."""
        prefix = _PREFIXES[kind]
        value = self._counters.get(prefix, 0) + 1
        self._counters[prefix] = value
        if kind is IdKind.ARTIFACT:
            return f"art_{value:022d}"
        if kind is IdKind.TOKEN:
            return f"tok_{value:012x}"
        if kind is IdKind.MCP_SESSION:
            return f"urms_{value:032x}"
        return f"{prefix}_{value:016x}"


def build_settings(tmp_path: Path) -> Settings:
    """Build an immutable settings snapshot rooted at ``tmp_path``.

    Args:
        tmp_path: pytest's per-test temporary directory.

    Returns:
        A valid ``Settings`` tree with backups and non-quick checks disabled so tests
        do not depend on file-system timing. Everything else keeps the frozen
        defaults.
    """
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
    )


async def open_database(
    settings: Settings,
    clock: FrozenClock,
    ids: SequentialIds,
    *,
    backup: bool = False,
    integrity: str | None = None,
) -> Database:
    """Open a database for a test.

    Args:
        settings: the settings snapshot.
        clock: the frozen clock.
        ids: the deterministic generator.
        backup: take a ``VACUUM INTO`` snapshot on open.
        integrity: override ``database.integrity_check``.

    Returns:
        An opened :class:`~unsloth_remote.storage.Database`.
    """
    return await Database.open(
        settings,
        clock=clock,
        ids=ids,
        backup=backup,
        integrity=integrity,  # type: ignore[arg-type]
    )
