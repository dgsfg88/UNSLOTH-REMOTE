"""Backup, integrity and WAL hooks (§4.6.1, §4.6.3 row 9).

Frozen behaviour:

* **Backup** is ``VACUUM INTO data/backups/unsloth_remote-YYYYMMDD-HHMM.db``, taken
  before migrating and on the daily schedule, with ``database.backup_keep``
  snapshots retained (oldest pruned first).
* **Integrity** is ``PRAGMA integrity_check`` (``database.integrity_check=full``) or
  ``PRAGMA quick_check`` (``quick``); the result is returned so the caller can log it
  or refuse to start. **No auto-repair, no auto-delete, no automatic restore** —
  nothing in this module ever writes to the live database file.
* **WAL** is checkpointed with ``PRAGMA wal_checkpoint(TRUNCATE)`` on shutdown, not
  on start (§4.6.3 row 9).

Every function takes an open connection owned by the caller (the single-writer
executor in ``database.Database``), is synchronous, and performs no I/O outside the
paths it is given.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Final, Literal, cast

import sqlalchemy as sa
from sqlalchemy import text

from unsloth_remote.storage import faults

#: ``unsloth_remote-YYYYMMDD-HHMM.db`` plus an optional ``-N`` collision suffix.
BACKUP_NAME_RE: Final[re.Pattern[str]] = re.compile(
    r"^unsloth_remote-(?P<stamp>\d{8}-\d{4})(?:-(?P<seq>\d+))?\.db$"
)

#: File-name prefix of every backup this product writes.
BACKUP_PREFIX: Final[str] = "unsloth_remote-"

IntegrityMode = Literal["off", "quick", "full"]

#: Maximum number of collision suffixes tried before giving up.
_MAX_SUFFIX: Final[int] = 100


def backup_name(now: datetime, *, sequence: int = 0) -> str:
    """Return the frozen backup file name for one instant.

    Args:
        now: UTC instant from the injected clock (the caller guarantees UTC).
        sequence: ``0`` for the first attempt, ``1..`` for a same-minute collision.

    Returns:
        ``unsloth_remote-YYYYMMDD-HHMM.db`` (or ``…-N.db`` for ``sequence > 0``).
    """
    stamp = now.strftime("%Y%m%d-%H%M")
    suffix = "" if sequence == 0 else f"-{sequence}"
    return f"{BACKUP_PREFIX}{stamp}{suffix}.db"


def backup_to(connection: sa.Connection, target: Path) -> Path:
    """Write a consistent snapshot of the live database with ``VACUUM INTO``.

    Args:
        connection: an open connection in ``AUTOCOMMIT`` isolation (the frozen
            engine always is; SQLite refuses ``VACUUM`` inside a transaction).
        target: destination file. Its parent directory must exist; it must not be
            the live database file, and an existing file is **not** overwritten
            (SQLite fails instead).

    Returns:
        ``target``, so a caller can log a redacted name.

    Failure modes:
        * :class:`~unsloth_remote.errors.UnslothRemoteError` ``storage_unavailable``
          when the snapshot cannot be written (missing directory, read-only disk,
          existing file). No partial file is left behind by SQLite, and the live
          database is never modified.
    """
    try:
        connection.execute(text("VACUUM INTO :target"), {"target": str(target)})
    except Exception as exc:  # noqa: BLE001 - normalised into the storage taxonomy
        raise faults.map_dbapi_error(exc, table="backup") from None
    return target


def next_backup_path(backup_dir: Path, now: datetime) -> Path:
    """Return the first free backup path for ``now``.

    Args:
        backup_dir: directory that holds the snapshots (created if missing).
        now: UTC instant from the injected clock.

    Returns:
        A path that does not exist yet.

    Failure modes:
        * ``storage_unavailable`` when the directory cannot be created or 100
          same-minute collisions exist (a clock that never advances).
    """
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise faults.storage_unavailable("backup directory cannot be created") from None
    for sequence in range(_MAX_SUFFIX):
        candidate = backup_dir / backup_name(now, sequence=sequence)
        if not candidate.exists():
            return candidate
    raise faults.storage_unavailable("too many backups share one timestamp")


def _backup_sort_key(path: Path) -> tuple[str, int]:
    """Return ``(stamp, sequence)`` parsed from a backup file name.

    Args:
        path: candidate file.

    Returns:
        A sortable key; a file that matches :data:`BACKUP_NAME_RE` keeps its UTC
        stamp and collision sequence, anything else sorts last (``("", 0)``). The
        sequence matters: ``…-1200-1.db`` is newer than ``…-1200.db``, which plain
        lexicographic order gets wrong because ``.`` sorts above ``-``.
    """
    match = BACKUP_NAME_RE.match(path.name)
    if match is None:
        return ("", 0)
    sequence = match.group("seq")
    return (match.group("stamp"), int(sequence) if sequence is not None else 0)


def list_backups(backup_dir: Path) -> tuple[Path, ...]:
    """List the product's backup files, newest first.

    Args:
        backup_dir: directory to scan; a missing directory yields ``()``.

    Returns:
        The matching files ordered by the UTC stamp and collision sequence in the
        name (``…-1200-2.db`` is newer than ``…-1200-1.db``), newest first, so the
        head is the newest snapshot.
    """
    if not backup_dir.is_dir():
        return ()
    found = [path for path in backup_dir.glob(f"{BACKUP_PREFIX}*.db") if path.is_file()]
    found.sort(key=_backup_sort_key, reverse=True)
    return tuple(found)


def prune_backups(backup_dir: Path, keep: int) -> tuple[Path, ...]:
    """Delete the oldest snapshots beyond ``database.backup_keep``.

    Args:
        backup_dir: directory that holds the snapshots.
        keep: number of newest snapshots to retain (``>= 1`` per configuration).

    Returns:
        The deleted paths, newest-deleted first. Empty when nothing was pruned.

    Failure modes:
        * A file that cannot be removed is skipped (best effort) and is not returned,
          so the caller never claims a deletion that did not happen.
    """
    if keep < 1:
        raise ValueError("backup_keep must be at least 1 (docs/INTERFACES.md 4.5.3)")
    backups = list_backups(backup_dir)
    removed: list[Path] = []
    for path in backups[keep:]:
        try:
            path.unlink()
        except OSError:
            continue
        removed.append(path)
    return tuple(removed)


def integrity_report(connection: sa.Connection, mode: IntegrityMode) -> tuple[str, ...]:
    """Run the configured integrity check and return its findings.

    Args:
        connection: an open connection.
        mode: ``off`` (no check), ``quick`` (``PRAGMA quick_check``) or ``full``
            (``PRAGMA integrity_check``).

    Returns:
        An empty tuple when the database is sound (SQLite answered ``ok``);
        otherwise one string per problem reported by SQLite, in SQLite's order. The
        strings never contain a row value — SQLite reports page and index names.

    Failure modes:
        * ``storage_corrupt`` when SQLite cannot read the file at all.
    """
    if mode == "off":
        return ()
    pragma = "PRAGMA integrity_check" if mode == "full" else "PRAGMA quick_check"
    try:
        rows = cast("Sequence[object]", connection.execute(text(pragma)).scalars().all())
    except Exception as exc:  # noqa: BLE001 - normalised into the storage taxonomy
        raise faults.map_dbapi_error(exc) from None
    findings: tuple[str, ...] = tuple(str(value) for value in rows)
    if findings == ("ok",):
        return ()
    return findings


def checkpoint(connection: sa.Connection, mode: str = "TRUNCATE") -> tuple[int, int, int]:
    """Checkpoint the write-ahead log on shutdown (§4.6.3 row 9).

    Args:
        connection: an open connection in ``AUTOCOMMIT`` isolation.
        mode: ``TRUNCATE`` (default), ``PASSIVE``, ``FULL`` or ``RESTART``.

    Returns:
        SQLite's ``(busy, log_frames, checkpointed_frames)`` triple.

    Failure modes:
        * ``ValueError`` for a mode outside the four SQLite accepts.
        * ``storage_busy`` when another connection holds the log open and the
          checkpoint cannot complete.
    """
    if mode not in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
        raise ValueError("unsupported wal_checkpoint mode")
    try:
        row = connection.execute(text(f"PRAGMA wal_checkpoint({mode})")).one()
    except Exception as exc:  # noqa: BLE001 - normalised into the storage taxonomy
        raise faults.map_dbapi_error(exc) from None
    return int(row[0]), int(row[1]), int(row[2])


__all__ = [
    "BACKUP_NAME_RE",
    "BACKUP_PREFIX",
    "IntegrityMode",
    "backup_name",
    "backup_to",
    "checkpoint",
    "integrity_report",
    "list_backups",
    "next_backup_path",
    "prune_backups",
]
