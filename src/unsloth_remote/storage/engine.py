"""SQLite engine construction and connection PRAGMAs (§4.6.1).

Frozen engine facts:

* **One engine**, created by :func:`build_engine` and owned by
  :class:`unsloth_remote.storage.database.Database`. Nothing is created at import
  time (§4.1.3: no module-level mutable state).
* **One single-writer executor** — ``database.write_executor_workers`` is validated
  to ``1`` by ``config``; the :class:`~unsloth_remote.storage.database.Database`
  runs *every* statement in a single-thread executor, which is the concrete form of
  the invariant (see the module docstring of ``database.py`` for why the executor
  is the authority rather than a pool size).
* **PRAGMAs at open**: ``journal_mode=WAL``, ``synchronous=<config>``,
  ``foreign_keys=ON``, ``busy_timeout=<config>``, ``temp_store=MEMORY``,
  ``wal_autocheckpoint=1000``. They are applied on every new DB-API connection, so
  the guarantees never depend on which connection a statement happens to use.
* **Transactions are explicit.** The engine runs in ``AUTOCOMMIT`` isolation so the
  storage layer can open exactly the transaction it wants with
  ``BEGIN IMMEDIATE`` (§4.6.2 requires that for the dedupe reads) and can run
  ``VACUUM INTO`` / ``PRAGMA wal_checkpoint(TRUNCATE)``, which SQLite refuses
  inside a transaction.

The driver is the stdlib ``sqlite3`` module through SQLAlchemy's **sync** SQLite
dialect, exactly as §4.6.1 freezes it: one engine, one single-writer executor, no
asyncio extension and therefore no ``greenlet`` dependency. ``pyproject.toml``
declares only ``SQLAlchemy`` (no ``[asyncio]`` extra, no ``aiosqlite``), so the
dependency set matches the frozen design. The ``async`` facade in ``database.py``
(``await Database.read``/``write``) is what the rest of the application programs
against; it is implemented with a single-thread executor, not with SQLAlchemy's
asyncio extension.
"""

from __future__ import annotations

from typing import Any, Final

import sqlalchemy as sa
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool

from unsloth_remote.config import DatabaseSettings

#: PRAGMAs that are always applied, in the frozen order (§4.6.1).
_ALWAYS_PRAGMAS: Final[tuple[str, ...]] = (
    "PRAGMA foreign_keys=ON",
    "PRAGMA temp_store=MEMORY",
    "PRAGMA wal_autocheckpoint=1000",
)


def pragma_statements(settings: DatabaseSettings) -> tuple[str, ...]:
    """Return the ordered PRAGMA statements for one connection.

    Args:
        settings: the frozen ``database.*`` settings snapshot.

    Returns:
        ``journal_mode``, ``synchronous``, ``foreign_keys``, ``busy_timeout``,
        ``temp_store`` and ``wal_autocheckpoint`` in a deterministic order. The
        values come from configuration; nothing is interpolated from user input
        (the settings model restricts them to literals and integers).
    """
    return (
        f"PRAGMA journal_mode={settings.journal_mode}",
        f"PRAGMA synchronous={settings.synchronous}",
        f"PRAGMA busy_timeout={settings.busy_timeout_ms}",
        *_ALWAYS_PRAGMAS,
    )


def _apply_pragmas(connection: Any, record: Any, settings: DatabaseSettings) -> None:
    """DB-API ``connect`` listener: apply the frozen PRAGMAs to a new connection.

    Args:
        connection: the DB-API connection SQLAlchemy just opened.
        record: the pool record (unused).
        settings: settings snapshot captured by :func:`build_engine`.

    Returns:
        ``None``. A PRAGMA failure raises, because starting without WAL or foreign
        keys would silently weaken a frozen invariant.
    """
    del record
    cursor = connection.cursor()
    try:
        for statement in pragma_statements(settings):
            cursor.execute(statement)
    finally:
        cursor.close()


def build_engine(settings: DatabaseSettings, *, path: Any) -> Engine:
    """Create the one SQLite engine for the process.

    Args:
        settings: frozen ``database.*`` settings.
        path: absolute path of the database file (resolved by the caller; the file
            may not exist yet).

    Returns:
        A SQLAlchemy :class:`~sqlalchemy.engine.Engine` in ``AUTOCOMMIT`` isolation
        with :class:`~sqlalchemy.pool.NullPool` (one connection per checkout, so a
        connection can never carry an old transaction into a new operation) and the
        frozen PRAGMAs applied on connect.

    Failure modes:
        * ``sqlalchemy.exc.OperationalError`` when the file cannot be created; the
          caller maps it with
          :func:`unsloth_remote.storage.faults.map_dbapi_error`.
    """
    engine = sa.create_engine(
        f"sqlite:///{path}",
        poolclass=NullPool,
        isolation_level="AUTOCOMMIT",
        connect_args={"timeout": settings.busy_timeout_ms / 1000.0},
    )
    event.listen(
        engine,
        "connect",
        lambda connection, record: _apply_pragmas(connection, record, settings),
    )
    return engine


def read_pragmas(connection: sa.Connection) -> dict[str, Any]:
    """Read back the live PRAGMA values of one connection (health and tests).

    Args:
        connection: an open connection.

    Returns:
        A mapping with ``journal_mode`` (lower case), ``synchronous``,
        ``foreign_keys``, ``busy_timeout``, ``temp_store`` and
        ``wal_autocheckpoint`` as SQLite reports them.

    Failure modes: a driver error propagates; this helper performs no mapping.
    """
    return {
        "journal_mode": str(connection.execute(text("PRAGMA journal_mode")).scalar()).lower(),
        "synchronous": int(connection.execute(text("PRAGMA synchronous")).scalar() or 0),
        "foreign_keys": int(connection.execute(text("PRAGMA foreign_keys")).scalar() or 0),
        "busy_timeout": int(connection.execute(text("PRAGMA busy_timeout")).scalar() or 0),
        "temp_store": int(connection.execute(text("PRAGMA temp_store")).scalar() or 0),
        "wal_autocheckpoint": int(
            connection.execute(text("PRAGMA wal_autocheckpoint")).scalar() or 0
        ),
    }


__all__ = ["build_engine", "pragma_statements", "read_pragmas"]
