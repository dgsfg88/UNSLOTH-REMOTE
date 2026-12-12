"""SQLite storage layer — the frozen schema, migrations, repositories and hooks.

The contract is ``docs/INTERFACES.md`` §4.6 (FROZEN-2.0): 14 tables, 29 named
indexes, three append-only audit triggers, forward-only migrations, WAL with a
single writer, and no binary blob or secret anywhere.

There is **no module-level state**: no engine, no connection, no executor and no
singleton. The composition root creates exactly one
:class:`~unsloth_remote.storage.database.Database` with the frozen settings snapshot
and the injected ``Clock``/``IdGenerator``, and passes it to the modules that need
persistence.

Entry points:

* :class:`~unsloth_remote.storage.database.Database` — ``open`` / ``aclose``, the
  single-writer executor, reads and transactions.
* :func:`~unsloth_remote.storage.reconcile.reconcile` — the §4.6.3 startup repairs.
* :mod:`unsloth_remote.storage.backup` — ``VACUUM INTO``, integrity checks, WAL
  checkpoint and backup retention.
* :mod:`unsloth_remote.storage.migrations` — the forward-only runner.
"""

from __future__ import annotations

from .backup import (
    backup_name,
    backup_to,
    checkpoint,
    integrity_report,
    list_backups,
    next_backup_path,
    prune_backups,
)
from .database import Database
from .migrations import MigrationResult, apply_migrations, discover_migrations
from .models import INDEX_NAMES, SCHEMA_VERSION, TABLE_NAMES, TRIGGER_NAMES
from .reconcile import ReconcileOptions, reconcile
from .records import (
    ADMISSION_CREATED,
    ADMISSION_JOINED,
    ADMISSION_REFUSED,
    ADMISSION_REPLAYED,
    Admission,
    AnswerOutcome,
    ApprovalRecord,
    DecisionOutcome,
    DeliveryMark,
    EventRecord,
    GatewayTokenRecord,
    MediaFileDraft,
    MediaFileRecord,
    MediaSendRecord,
    NotificationRecord,
    NotificationReservation,
    PersonaRecord,
    QuestionRecord,
    ReconciliationReport,
    SendReservation,
    SettingRecord,
    UserRecord,
)

__all__ = [
    "ADMISSION_CREATED",
    "ADMISSION_JOINED",
    "ADMISSION_REFUSED",
    "ADMISSION_REPLAYED",
    "Admission",
    "AnswerOutcome",
    "ApprovalRecord",
    "Database",
    "DecisionOutcome",
    "DeliveryMark",
    "EventRecord",
    "GatewayTokenRecord",
    "INDEX_NAMES",
    "MediaFileDraft",
    "MediaFileRecord",
    "MediaSendRecord",
    "MigrationResult",
    "NotificationRecord",
    "NotificationReservation",
    "PersonaRecord",
    "QuestionRecord",
    "ReconcileOptions",
    "ReconciliationReport",
    "SCHEMA_VERSION",
    "SendReservation",
    "SettingRecord",
    "TABLE_NAMES",
    "TRIGGER_NAMES",
    "UserRecord",
    "apply_migrations",
    "backup_name",
    "backup_to",
    "checkpoint",
    "discover_migrations",
    "integrity_report",
    "list_backups",
    "next_backup_path",
    "prune_backups",
    "reconcile",
]
