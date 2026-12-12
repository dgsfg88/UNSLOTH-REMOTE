"""Typed storage failures built from the shared taxonomy (``errors.py`` §4.4.2).

This module does not define a new taxonomy; it gives the storage layer one place
to construct the five storage codes plus ``audit_append_failed`` and to translate a
SQLAlchemy/DB-API exception into the right one. Messages are internal one-line
descriptions (they may name a table or a column, never a value, a path, SQL text or
a secret); the owner-facing sentence always comes from ``errors.py``.
"""

from __future__ import annotations

from typing import Final

from sqlalchemy.exc import DatabaseError as SADatabaseError
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError

from unsloth_remote.errors import AuditAppendError, UnslothRemoteError

#: SQLite primary result codes we map (``sqlite3`` extended codes are masked).
_SQLITE_BUSY: Final[frozenset[int]] = frozenset({5, 6})  # SQLITE_BUSY, SQLITE_LOCKED
_SQLITE_CORRUPT: Final[frozenset[int]] = frozenset({11, 26})  # CORRUPT, NOTADB


def storage_unavailable(message: str = "storage is unavailable") -> UnslothRemoteError:
    """Build the retryable ``storage_unavailable`` error.

    Args:
        message: internal description; no path, no value, no SQL.

    Returns:
        A :class:`UnslothRemoteError` with ``retryable=True`` (§4.4.2).
    """
    return UnslothRemoteError("storage_unavailable", message=message)


def storage_busy(
    message: str = "database is locked", *, retry_after_s: int = 1
) -> UnslothRemoteError:
    """Build the retryable ``storage_busy`` error.

    Args:
        message: internal description.
        retry_after_s: hint mirrored into the user-facing sentence.

    Returns:
        A :class:`UnslothRemoteError` with ``retryable=True``.
    """
    return UnslothRemoteError("storage_busy", message=message, retry_after_s=retry_after_s)


def storage_corrupt(message: str = "database failed its integrity check") -> UnslothRemoteError:
    """Build the terminal ``storage_corrupt`` error (§4.4.2).

    Args:
        message: internal description; never a file path.

    Returns:
        A :class:`UnslothRemoteError` with ``retryable=False``.
    """
    return UnslothRemoteError("storage_corrupt", message=message)


def migration_failed(message: str, *, version: int | None = None) -> UnslothRemoteError:
    """Build the terminal ``storage_migration_failed`` error (§4.6.1).

    Args:
        message: internal description; no SQL text.
        version: the offending version, mirrored into ``context``.

    Returns:
        A :class:`UnslothRemoteError` with ``retryable=False``.
    """
    context = {"version": str(version)} if version is not None else None
    return UnslothRemoteError("storage_migration_failed", message=message, context=context)


def constraint_violated(message: str, *, table: str | None = None) -> UnslothRemoteError:
    """Build the terminal ``storage_constraint`` error.

    Args:
        message: internal description naming the invariant, not the value.
        table: table whose constraint failed, mirrored into ``context``.

    Returns:
        A :class:`UnslothRemoteError` with ``retryable=False`` (§4.4.2).
    """
    context = {"table": table} if table is not None else None
    return UnslothRemoteError("storage_constraint", message=message, context=context)


def audit_append_failed(message: str = "audit append failed") -> AuditAppendError:
    """Build the tier-1 ``audit_append_failed`` error (``AuditSink.append``).

    Args:
        message: internal description; never a record body.

    Returns:
        An :class:`~unsloth_remote.errors.AuditAppendError`, which must fail the
        operation it belongs to (§4.2.7, §4.8.4).
    """
    return AuditAppendError(message)


def map_dbapi_error(exc: BaseException, *, table: str | None = None) -> UnslothRemoteError:
    """Translate a SQLAlchemy/DB-API failure into a §4.4.2 storage error.

    Args:
        exc: the exception raised by the driver or SQLAlchemy.
        table: optional table name for the ``context`` of a constraint failure.

    Returns:
        ``storage_busy`` for a locked database, ``storage_corrupt`` for a malformed
        file, ``storage_constraint`` for an integrity violation, and
        ``storage_unavailable`` otherwise. Never returns a non-storage code, so a
        caller can always treat the result as a storage failure.
    """
    if isinstance(exc, IntegrityError):
        return constraint_violated("a storage invariant was violated", table=table)
    if isinstance(exc, (OperationalError, SADatabaseError, DBAPIError)):
        code = _sqlite_code(exc)
        text_value = str(getattr(exc, "orig", exc)).lower()
        if code in _SQLITE_BUSY or "database is locked" in text_value:
            return storage_busy()
        if code in _SQLITE_CORRUPT or "malformed" in text_value or "not a database" in text_value:
            return storage_corrupt()
        if "unable to open database" in text_value or "disk i/o" in text_value:
            return storage_unavailable("database file cannot be opened")
        if "readonly" in text_value or "read-only" in text_value:
            return storage_unavailable("database file is read-only")
        if "constraint failed" in text_value or "constraint" in text_value:
            return constraint_violated("a storage invariant was violated", table=table)
        return storage_unavailable()
    return storage_unavailable()


def _sqlite_code(exc: BaseException) -> int:
    """Return the SQLite primary result code carried by an exception, or ``-1``.

    Args:
        exc: driver exception.

    Returns:
        ``sqlite_errorcode & 0xFF`` when available (so extended codes map to their
        primary code), otherwise ``-1``. Never raises.
    """
    orig = getattr(exc, "orig", None)
    for candidate in (orig, exc):
        code = getattr(candidate, "sqlite_errorcode", None)
        if isinstance(code, int):
            return code & 0xFF
    return -1


__all__ = [
    "audit_append_failed",
    "constraint_violated",
    "map_dbapi_error",
    "migration_failed",
    "storage_busy",
    "storage_corrupt",
    "storage_unavailable",
]
