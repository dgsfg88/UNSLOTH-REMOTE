"""Forward-only migration runner for the frozen schema (§4.6.1, §4.6.2).

Policy, exactly as frozen:

* One file per change, ``storage/migrations/NNNN_name.sql``, zero-padded and
  monotonic. The SQL files are the single source of truth for the schema.
* One transaction per migration; the version row is written in the same
  transaction, so a failed migration changes nothing (``storage_migration_failed``).
* ``schema_migrations`` is authoritative. Each row keeps ``version``, ``name``,
  ``checksum`` (sha256 of the file), ``applied_at`` and ``duration_ms``.
* A recorded version that is missing on disk, edited on disk (checksum mismatch)
  or newer than this code refuses to start. Nothing is ever repaired, deleted or
  re-run automatically.
* No new dependency: the runner uses the stdlib ``sqlite3.complete_statement`` to
  split a script, which understands ``CREATE TRIGGER ... BEGIN ... END;`` bodies.

The runner is a **sync** module executed inside the single-writer thread by
:class:`unsloth_remote.storage.database.Database`; it never opens its own
connection and never runs at import time.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from sqlalchemy import Connection, text

from unsloth_remote.errors import UnslothRemoteError

#: Directory that ships the ``NNNN_*.sql`` files next to this module.
MIGRATIONS_DIR: Final[Path] = Path(__file__).resolve().parent

#: ``0001_initial.sql`` — the frozen naming rule (§4.6.1).
MIGRATION_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(?P<version>\d{4})_(?P<name>[a-z0-9_]+)\.sql$"
)

#: Created before the first migration because the runner needs it to exist.
BOOTSTRAP_SQL: Final[str] = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    checksum TEXT NOT NULL,
    applied_at INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL
)
"""


@dataclass(frozen=True, slots=True)
class MigrationFile:
    """One discovered migration.

    Attributes:
        version: zero-padded integer version (``1`` for ``0001_initial.sql``).
        name: the file's name part, without version or extension.
        path: absolute path of the SQL file.
        checksum: sha256 hex digest of the file bytes.
        sql: the file's decoded text, used when the migration is applied.
    """

    version: int
    name: str
    path: Path
    checksum: str
    sql: str


@dataclass(frozen=True, slots=True)
class MigrationResult:
    """Outcome of one :func:`apply_migrations` call.

    Attributes:
        applied: versions applied by this call, ascending (empty on a no-op).
        already_applied: versions that were recorded before this call.
        version: highest version recorded after this call (0 for an empty set).
    """

    applied: tuple[int, ...]
    already_applied: tuple[int, ...]
    version: int


def _failure(message: str, *, version: int | None = None) -> UnslothRemoteError:
    """Build a ``storage_migration_failed`` error.

    Args:
        message: internal one-line description; never contains SQL text, a path or
            a secret.
        version: offending migration version, mirrored into ``context``.

    Returns:
        A terminal :class:`UnslothRemoteError` (``retryable=False``).
    """
    context = {"version": str(version)} if version is not None else None
    return UnslothRemoteError("storage_migration_failed", message=message, context=context)


def checksum_of(path: Path) -> str:
    """Return the sha256 hex digest of a migration file's bytes.

    Args:
        path: file to hash.

    Returns:
        Lower-case hex digest.

    Raises:
        OSError: the file cannot be read (wrapped by the caller as
            ``storage_migration_failed``).
    """
    return hashlib.sha256(path.read_bytes()).hexdigest()


def discover_migrations(directory: Path | None = None) -> tuple[MigrationFile, ...]:
    """Discover and validate the migration files on disk.

    Args:
        directory: directory to scan; defaults to :data:`MIGRATIONS_DIR`.

    Returns:
        The migrations ordered by version. Empty when the directory holds no
        ``NNNN_*.sql`` file (a packaging defect, but not this function's error).

    Raises:
        UnslothRemoteError: ``storage_migration_failed`` when a file name does not
            match the frozen pattern, two files share a version, or the versions
            are not a contiguous run starting at 1.
    """
    base = MIGRATIONS_DIR if directory is None else directory
    files: list[MigrationFile] = []
    if not base.is_dir():
        return ()
    for path in sorted(base.glob("*.sql")):
        match = MIGRATION_PATTERN.match(path.name)
        if match is None:
            raise _failure("migration file name does not match NNNN_name.sql")
        version = int(match.group("version"))
        files.append(
            MigrationFile(
                version=version,
                name=match.group("name"),
                path=path,
                checksum=checksum_of(path),
                sql=path.read_text(encoding="utf-8"),
            )
        )
    files.sort(key=lambda item: item.version)
    seen: set[int] = set()
    for item in files:
        if item.version in seen:
            raise _failure("two migrations share a version", version=item.version)
        seen.add(item.version)
    expected = list(range(1, len(files) + 1))
    actual = [item.version for item in files]
    if actual != expected:
        missing = sorted(set(expected) - set(actual))
        missing_version: int | None = missing[0] if missing else None
        raise _failure("migration versions are not contiguous from 0001", version=missing_version)
    return tuple(files)


def _is_only_comments(statement: str) -> bool:
    """Report whether a statement chunk carries no SQL, only ``--`` comments.

    Args:
        statement: chunk produced by :func:`iter_statements`.

    Returns:
        ``True`` when every non-empty line starts with ``--``.
    """
    for line in statement.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("--"):
            return False
    return True


def iter_statements(script: str) -> Iterator[str]:
    """Split a migration script into executable statements.

    Uses :func:`sqlite3.complete_statement`, which treats a ``CREATE TRIGGER``
    body as a single statement, so the append-only triggers survive.

    Args:
        script: full text of one migration file.

    Yields:
        Each statement, trailing whitespace stripped.

    Raises:
        ValueError: the script ends with an incomplete statement. Block comments
            are not supported in migrations for this reason; use ``--`` comments.
    """
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statement = buffer.strip()
            buffer = ""
            if statement and not _is_only_comments(statement):
                yield statement
    tail = buffer.strip()
    if tail and not _is_only_comments(tail):
        raise ValueError("migration script ends with an incomplete SQL statement")


def _recorded(conn: Connection) -> dict[int, tuple[str, str]]:
    """Read the recorded migrations.

    Args:
        conn: connection inside the migration transaction.

    Returns:
        ``{version: (name, checksum)}`` for every recorded row.
    """
    rows = conn.execute(text("SELECT version, name, checksum FROM schema_migrations")).all()
    return {int(row[0]): (str(row[1]), str(row[2])) for row in rows}


def apply_migrations(
    conn: Connection,
    *,
    now: int,
    monotonic: Callable[[], float],
    directory: Path | None = None,
) -> MigrationResult:
    """Bring the database to the code's schema version.

    Args:
        conn: an open connection owned by the caller, already inside
            ``BEGIN IMMEDIATE``. The caller commits or rolls back; every migration
            and its ``schema_migrations`` row therefore land atomically.
        now: epoch seconds recorded as ``applied_at``.
        monotonic: monotonic clock (injected ``Clock.monotonic``) used to measure
            ``duration_ms``; the domain never calls ``time`` directly.
        directory: migration directory override (tests only).

    Returns:
        A :class:`MigrationResult` describing what was applied.

    Raises:
        UnslothRemoteError: ``storage_migration_failed`` when a file is malformed,
            a recorded migration is missing or edited, the database is newer than
            the code, or a statement fails. The transaction is rolled back by the
            caller, so a failed migration changes nothing.
    """
    migrations = discover_migrations(directory)
    if not migrations:
        raise _failure("no migration files were found; the package is incomplete")

    conn.execute(text(BOOTSTRAP_SQL))
    recorded = _recorded(conn)

    highest_disk = migrations[-1].version
    newer = sorted(version for version in recorded if version > highest_disk)
    if newer:
        raise _failure("the database schema is newer than this build", version=newer[0])

    by_version = {item.version: item for item in migrations}
    for version, (name, checksum) in sorted(recorded.items()):
        item = by_version.get(version)
        if item is None:
            raise _failure("a recorded migration is missing from disk", version=version)
        if item.checksum != checksum:
            raise _failure("a recorded migration was edited after it was applied", version=version)
        if item.name != name:
            raise _failure("a recorded migration was renamed after it was applied", version=version)

    applied: list[int] = []
    for item in migrations:
        if item.version in recorded:
            continue
        started = monotonic()
        try:
            for statement in iter_statements(item.sql):
                conn.execute(text(statement))
        except Exception as exc:  # noqa: BLE001 - re-raised as a typed storage error
            raise _failure(
                f"migration {item.version:04d} failed: {type(exc).__name__}",
                version=item.version,
            ) from None
        duration_ms = int((monotonic() - started) * 1000)
        conn.execute(
            text(
                "INSERT INTO schema_migrations (version, name, checksum, applied_at, duration_ms)"
                " VALUES (:version, :name, :checksum, :applied_at, :duration_ms)"
            ),
            {
                "version": item.version,
                "name": item.name,
                "checksum": item.checksum,
                "applied_at": now,
                "duration_ms": max(duration_ms, 0),
            },
        )
        applied.append(item.version)

    already = tuple(sorted(recorded))
    version = max((*already, *applied), default=0)
    return MigrationResult(applied=tuple(applied), already_applied=already, version=version)


__all__ = [
    "BOOTSTRAP_SQL",
    "MIGRATIONS_DIR",
    "MIGRATION_PATTERN",
    "MigrationFile",
    "MigrationResult",
    "apply_migrations",
    "checksum_of",
    "discover_migrations",
    "iter_statements",
]
