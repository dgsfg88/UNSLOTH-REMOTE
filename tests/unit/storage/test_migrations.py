"""Migration policy tests (§4.6.1): forward-only, checksummed, refuse-on-newer."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import sqlalchemy as sa
from support import build_settings, open_database

from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.storage import Database
from unsloth_remote.storage.migrations import (
    MIGRATIONS_DIR,
    apply_migrations,
    discover_migrations,
    iter_statements,
)

pytestmark = pytest.mark.unit


async def _apply(database: Database, directory: Path | None = None, now: int = 1) -> object:
    """Run the runner inside a write transaction (test helper)."""
    return await database.write(
        lambda conn: apply_migrations(
            conn, now=now, monotonic=database.clock.monotonic, directory=directory
        )
    )


async def _count(database: Database, sql: str) -> int:
    """Run a scalar count query (test helper)."""
    return await database.read(lambda conn: int(conn.execute(sa.text(sql)).scalar() or 0))


def test_discovery_matches_the_shipped_files() -> None:
    """``0001_initial.sql`` is discovered, checksummed and parsed into statements."""
    migrations = discover_migrations()
    assert [item.version for item in migrations] == [1]
    assert migrations[0].name == "initial"
    assert len(migrations[0].checksum) == 64
    statements = list(iter_statements(migrations[0].sql))
    triggers = [statement for statement in statements if "CREATE TRIGGER" in statement]
    assert len(triggers) == 3
    # 13 tables are created by migration 1 (schema_migrations is the runner bootstrap).
    assert len([s for s in statements if "CREATE TABLE" in s]) == 13
    index_statements = [s for s in statements if "CREATE INDEX" in s or "CREATE UNIQUE INDEX" in s]
    assert len(index_statements) == 29


async def test_migration_is_idempotent(database: Database) -> None:
    """Re-running the runner on an up-to-date database changes nothing."""
    result = await _apply(database)
    assert result.applied == ()  # type: ignore[attr-defined]
    assert result.version == 1  # type: ignore[attr-defined]
    assert await _count(database, "SELECT COUNT(*) FROM schema_migrations") == 1


async def test_open_is_idempotent_across_restarts(settings, clock, ids) -> None:
    """Opening the same file twice applies nothing the second time and keeps data."""
    first = await open_database(settings, clock, ids)
    await first.settings_kv.set("instance", {"id": 7}, now=10)
    await first.aclose()

    second = await open_database(settings, clock, ids)
    try:
        assert second.schema_version == 1
        assert await second.settings_kv.get("instance") == {"id": 7}
        assert await _count(second, "SELECT COUNT(*) FROM schema_migrations") == 1
    finally:
        await second.aclose()


async def test_empty_existing_file_is_migrated(settings, clock, ids) -> None:
    """A zero-byte file is safe to migrate."""
    path = settings.database.path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")

    database = await open_database(settings, clock, ids)
    try:
        assert database.schema_version == 1
        assert (
            await _count(
                database,
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
                " AND name NOT LIKE 'sqlite_%'",
            )
            == 14
        )
    finally:
        await database.aclose()


async def test_edited_migration_is_refused(database: Database, tmp_path: Path) -> None:
    """A recorded migration whose file changed refuses to run (checksum guard)."""
    directory = tmp_path / "edited"
    directory.mkdir()
    (directory / "0001_initial.sql").write_text(
        "CREATE TABLE tampered (id INTEGER PRIMARY KEY);", encoding="utf-8"
    )
    with pytest.raises(UnslothRemoteError) as excinfo:
        await _apply(database, directory)
    assert excinfo.value.code == "storage_migration_failed"
    assert database.schema_version == 1
    assert (
        await _count(
            database,
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='tampered'",
        )
        == 0
    )


async def test_database_newer_than_code_is_refused(database: Database) -> None:
    """A row for a version this build does not ship refuses to start."""

    def _insert_future(conn: sa.Connection) -> None:
        conn.execute(
            sa.text(
                "INSERT INTO schema_migrations (version, name, checksum, applied_at,"
                " duration_ms) VALUES (99, 'future', 'x', 1, 1)"
            )
        )

    await database.write(_insert_future)
    with pytest.raises(UnslothRemoteError) as excinfo:
        await _apply(database)
    assert excinfo.value.code == "storage_migration_failed"
    assert excinfo.value.context["version"] == "99"


def test_bad_file_name_is_refused(tmp_path: Path) -> None:
    """A migration file outside the ``NNNN_name.sql`` pattern is a startup error."""
    directory = tmp_path / "bad"
    directory.mkdir()
    (directory / "initial.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(UnslothRemoteError) as excinfo:
        discover_migrations(directory)
    assert excinfo.value.code == "storage_migration_failed"


def test_gap_in_versions_is_refused(tmp_path: Path) -> None:
    """Versions must be a contiguous run from 0001."""
    directory = tmp_path / "gap"
    directory.mkdir()
    (directory / "0001_a.sql").write_text("SELECT 1;", encoding="utf-8")
    (directory / "0003_c.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(UnslothRemoteError) as excinfo:
        discover_migrations(directory)
    assert excinfo.value.code == "storage_migration_failed"


def test_incomplete_script_is_rejected() -> None:
    """A truncated script raises instead of silently skipping a statement."""
    with pytest.raises(ValueError):
        list(iter_statements("CREATE TABLE t (id INTEGER PRIMARY KEY)"))


def test_trigger_body_is_one_statement() -> None:
    """The splitter keeps ``BEGIN … END;`` trigger bodies intact."""
    script = (
        "CREATE TRIGGER t BEFORE DELETE ON x BEGIN SELECT RAISE(ABORT, 'x'); END;\n"
        "CREATE INDEX i ON x (y);\n"
    )
    statements = list(iter_statements(script))
    assert len(statements) == 2
    assert statements[0].endswith("END;")
    assert statements[1].startswith("CREATE INDEX")


async def test_missing_migration_directory_is_refused(database: Database, tmp_path: Path) -> None:
    """An empty migration directory cannot silently pass as "up to date"."""
    with pytest.raises(UnslothRemoteError) as excinfo:
        await _apply(database, tmp_path / "absent")
    assert excinfo.value.code == "storage_migration_failed"


def test_shipped_directory_is_the_package_directory() -> None:
    """The runner reads the files that ship next to it (packaging invariant)."""
    assert (MIGRATIONS_DIR / "0001_initial.sql").is_file()


def test_sqlite_side_file_naming(tmp_path: Path) -> None:
    """SQLite creates ``-wal`` beside the database once WAL is on (probe only)."""
    path = tmp_path / "wal.db"
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE t (id INTEGER)")
        connection.execute("INSERT INTO t VALUES (1)")
        connection.commit()
        assert Path(f"{path}-wal").exists()
    finally:
        connection.close()


def test_test_settings_keep_the_frozen_defaults(tmp_path: Path) -> None:
    """The helper only relaxes backup/check; the single-writer invariants stay."""
    settings = build_settings(tmp_path)
    assert settings.database.journal_mode == "WAL"
    assert settings.database.write_executor_workers == 1
    assert settings.database.backup_on_start is False
    assert settings.database.busy_timeout_ms == 5000
