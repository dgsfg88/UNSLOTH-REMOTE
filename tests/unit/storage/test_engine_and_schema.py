"""Engine, PRAGMA, schema-shape and index/trigger presence tests (§4.6.1, §4.6.2)."""

from __future__ import annotations

import pytest
import sqlalchemy as sa

import unsloth_remote.storage.database as database_module
import unsloth_remote.storage.engine as engine_module
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.storage import Database
from unsloth_remote.storage.engine import read_pragmas
from unsloth_remote.storage.migrations import MIGRATIONS_DIR, checksum_of
from unsloth_remote.storage.models import INDEX_NAMES, TABLE_NAMES, TABLES, TRIGGER_NAMES

pytestmark = pytest.mark.unit


async def test_pragmas_are_the_frozen_set(database: Database) -> None:
    """WAL, foreign keys, busy timeout and synchronous are applied on connect."""
    pragmas = await database.read(read_pragmas)
    assert pragmas["journal_mode"] == "wal"
    assert pragmas["foreign_keys"] == 1
    assert pragmas["busy_timeout"] == 5000
    assert pragmas["synchronous"] == 1  # NORMAL
    assert pragmas["temp_store"] == 2  # MEMORY
    assert pragmas["wal_autocheckpoint"] == 1000


async def test_wal_mode_persists_in_the_file(database: Database, tmp_path) -> None:
    """WAL is a persistent file property, so a later raw open still reports it."""
    import sqlite3

    await database.settings_kv.set("probe", {"ok": True}, now=1)
    path = tmp_path / "data" / "unsloth_remote.db"
    connection = sqlite3.connect(path)
    try:
        mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        connection.close()
    assert str(mode).lower() == "wal"


async def test_all_fourteen_tables_exist(database: Database) -> None:
    """Every frozen table is present and nothing else was invented."""

    def _tables(conn: sa.Connection) -> tuple[str, ...]:
        rows = conn.execute(
            sa.text(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ).scalars()
        return tuple(str(name) for name in rows)

    names = await database.read(_tables)
    assert set(names) == set(TABLE_NAMES)
    assert len(names) == 14


async def test_all_twenty_nine_indexes_exist(database: Database) -> None:
    """The 29 frozen index names exist, including the partial ones."""

    def _indexes(conn: sa.Connection) -> tuple[str, ...]:
        rows = conn.execute(
            sa.text(
                "SELECT name FROM sqlite_master WHERE type='index'"
                " AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ).scalars()
        return tuple(str(name) for name in rows)

    names = await database.read(_indexes)
    assert set(names) == set(INDEX_NAMES)
    assert len(INDEX_NAMES) == 29


async def test_partial_indexes_are_partial(database: Database) -> None:
    """The three partial unique indexes and the export index carry a WHERE clause."""

    def _sql(conn: sa.Connection) -> dict[str, str]:
        rows = conn.execute(
            sa.text("SELECT name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")
        ).all()
        return {str(row[0]): str(row[1]) for row in rows}

    sql = await database.read(_sql)
    assert "WHERE state = 'pending'" in sql["ux_approvals_pending_fp"]
    assert "WHERE is_default = 1" in sql["ux_personas_default"]
    assert "WHERE state = 'current'" in sql["ux_tokens_current"]
    assert "WHERE exported_at IS NULL" in sql["ix_audit_pending_export"]


async def test_three_audit_triggers_exist(database: Database) -> None:
    """The append-only enforcement is in the database, not only in code."""

    def _triggers(conn: sa.Connection) -> tuple[str, ...]:
        rows = conn.execute(
            sa.text("SELECT name FROM sqlite_master WHERE type='trigger' ORDER BY name")
        ).scalars()
        return tuple(str(name) for name in rows)

    names = await database.read(_triggers)
    assert set(names) == set(TRIGGER_NAMES)
    assert len(TRIGGER_NAMES) == 3


async def test_no_blob_column_anywhere(database: Database) -> None:
    """§4.6.1: no BLOB column exists anywhere; media bytes live on the filesystem."""

    def _types(conn: sa.Connection) -> dict[str, tuple[str, ...]]:
        result: dict[str, tuple[str, ...]] = {}
        for table in TABLE_NAMES:
            rows = conn.execute(sa.text(f"PRAGMA table_info({table})")).all()
            result[table] = tuple(str(row[2]).upper() for row in rows)
        return result

    types = await database.read(_types)
    for table, declared in types.items():
        assert declared, f"{table} has no columns"
        for column_type in declared:
            assert "BLOB" not in column_type, f"{table} declares a BLOB column"


async def test_no_secret_or_card_text_column_exists(database: Database) -> None:
    """No table has a column that could hold a secret value, card text or a body."""

    def _columns(conn: sa.Connection) -> dict[str, tuple[str, ...]]:
        result: dict[str, tuple[str, ...]] = {}
        for table in TABLE_NAMES:
            rows = conn.execute(sa.text(f"PRAGMA table_info({table})")).all()
            result[table] = tuple(str(row[1]) for row in rows)
        return result

    columns = await database.read(_columns)
    forbidden = {
        "token",
        "token_value",
        "secret",
        "password",
        "api_key",
        "card_text",
        "body",
        "message_body",
        "content_bytes",
    }
    for table, names in columns.items():
        assert not (set(names) & forbidden), f"{table} has a forbidden column"
    # The one deliberate body exception (Q-4.7) exists only on ``messages``.
    assert "content" in columns["messages"]
    for table, names in columns.items():
        if table != "messages":
            assert "content" not in names, f"{table} stores a message body"


async def test_metadata_matches_the_live_schema(database: Database) -> None:
    """``models.py`` mirrors the migration: same columns, order and nullability."""

    def _columns(conn: sa.Connection) -> dict[str, tuple[tuple[str, int, int], ...]]:
        result: dict[str, tuple[tuple[str, int, int], ...]] = {}
        for table in TABLE_NAMES:
            rows = conn.execute(sa.text(f"PRAGMA table_info({table})")).all()
            result[table] = tuple((str(row[1]), int(row[3]), int(row[5])) for row in rows)
        return result

    live = await database.read(_columns)
    for name in TABLE_NAMES:
        table = TABLES[name]
        live_columns = live[name]
        assert [column[0] for column in live_columns] == [c.name for c in table.columns], name
        for (column_name, not_null, primary_key), column in zip(
            live_columns, table.columns, strict=True
        ):
            if primary_key:
                # SQLite reports notnull=0 for a TEXT PRIMARY KEY; the PK is the guard.
                continue
            assert not_null == (0 if column.nullable else 1), f"{name}.{column_name}"


async def test_foreign_keys_are_enforced(database: Database, clock) -> None:
    """A message row cannot reference a missing session (FK is ON)."""
    from unsloth_remote.ports import MessageRecord

    message = MessageRecord(
        message_id="msg_0000000000000001",
        session_id="ses_00000000000000ff",
        role="user",
        content="hello",
        content_chars=5,
        artifact_ids=(),
        model_id=None,
        studio_monitor_id=None,
        tokens_in=None,
        tokens_out=None,
        telegram_message_id=None,
        created_at=clock.now(),
    )
    with pytest.raises(UnslothRemoteError) as excinfo:
        await database.sessions.append_message(message)
    assert excinfo.value.code == "storage_constraint"


async def test_check_constraints_reject_invalid_enums(database: Database, clock) -> None:
    """Every frozen enum is enforced by a CHECK, not only by a Python guard."""

    def _insert_bad_role(conn: sa.Connection) -> None:
        conn.execute(
            sa.text(
                "INSERT INTO users (user_id, chat_id, role, first_seen_at, last_seen_at,"
                " is_blocked, schema_version) VALUES (1, 2, 'root', 0, 0, 0, 1)"
            )
        )

    with pytest.raises(UnslothRemoteError) as excinfo:
        await database.write(_insert_bad_role)
    assert excinfo.value.code == "storage_constraint"


async def test_migrations_recorded_with_checksum(database: Database) -> None:
    """``schema_migrations`` is authoritative and stores a checksum per version."""

    def _rows(conn: sa.Connection) -> tuple[tuple[int, str, str], ...]:
        rows = conn.execute(
            sa.text("SELECT version, name, checksum FROM schema_migrations ORDER BY version")
        ).all()
        return tuple((int(row[0]), str(row[1]), str(row[2])) for row in rows)

    rows = await database.read(_rows)
    expected_checksum = checksum_of(MIGRATIONS_DIR / "0001_initial.sql")
    assert rows == ((1, "initial", expected_checksum),)
    assert database.schema_version == 1


def test_no_module_level_engine_or_executor() -> None:
    """§4.1.3: no engine, executor or connection exists at import time."""
    for module in (engine_module, database_module):
        for value in vars(module).values():
            assert not isinstance(value, sa.Engine), f"{module.__name__} holds an Engine"


async def test_database_uses_the_injected_snapshot(database: Database, settings) -> None:
    """The engine path comes from the settings snapshot, never from a re-read env."""
    assert database.settings is settings
    assert database.path == settings.database.path
    assert database.backup_dir == settings.app.data_dir / "backups"


async def test_the_executor_is_a_single_writer(database: Database) -> None:
    """Every statement runs in one worker, so concurrent writes cannot interleave."""
    assert database.settings.database.write_executor_workers == 1


async def test_concurrent_writes_are_serialized(database: Database) -> None:
    """Many concurrent transactions all commit, one at a time, without deadlock."""
    import asyncio

    async def _write(index: int) -> None:
        await database.settings_kv.set(f"probe.{index}", {"i": index}, now=index)

    await asyncio.gather(*(_write(index) for index in range(25)))

    def _count(conn: sa.Connection) -> int:
        return int(
            conn.execute(sa.text("SELECT COUNT(*) FROM settings WHERE key LIKE 'probe.%'")).scalar()
            or 0
        )

    assert await database.read(_count) == 25
