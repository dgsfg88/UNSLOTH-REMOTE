"""Forward-only SQLite migrations (``docs/INTERFACES.md`` §4.6.1).

The package holds the authoritative schema as ``NNNN_name.sql`` files plus the
runner in :mod:`unsloth_remote.storage.migrations.runner`. Nothing is executed at
import time and no connection is created here.
"""

from __future__ import annotations

from .runner import (
    BOOTSTRAP_SQL,
    MIGRATION_PATTERN,
    MIGRATIONS_DIR,
    MigrationFile,
    MigrationResult,
    apply_migrations,
    checksum_of,
    discover_migrations,
    iter_statements,
)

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
