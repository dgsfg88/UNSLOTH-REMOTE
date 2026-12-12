"""``audit_logs`` repository — append-only, with a one-way export marker (§4.8.4).

Two tiers, and only tier 1 lives here:

* **Tier 1** is the transactional row written in the same transaction as the state
  change. An append failure **fails the operation it belongs to**, which is why
  :meth:`AuditRepository.append` raises
  :class:`~unsloth_remote.errors.AuditAppendError` and nothing else (§4.2.7, Q-4.4).
* **Tier 2** is the JSONL export in ``security/audit``; it reads
  :meth:`AuditRepository.pending_export` and marks progress with
  :meth:`AuditRepository.mark_exported`. A failure there degrades health and never
  raises to this caller.

The database enforces append-only behaviour with three triggers (§4.6.2):

* ``trg_audit_no_delete`` — nothing may remove a row;
* ``trg_audit_no_update`` — every content column is immutable;
* ``trg_audit_export_once`` — ``exported_at`` moves exactly once, ``NULL`` →
  timestamp, and never back.

This repository therefore exposes **no delete and no content update**, by design.
"""

from __future__ import annotations

from typing import Final

import sqlalchemy as sa
from sqlalchemy import Connection, select, update
from sqlalchemy.exc import SQLAlchemyError

from unsloth_remote.errors import AuditAppendError, UnslothRemoteError
from unsloth_remote.ports import AuditRecord, Outcome
from unsloth_remote.storage import faults
from unsloth_remote.storage.models import audit_logs
from unsloth_remote.storage.repositories.base import Repository

#: Columns copied from :class:`~unsloth_remote.ports.AuditRecord` into the row.
_RECORD_COLUMNS: Final[tuple[str, ...]] = (
    "audit_id",
    "ts_ms",
    "event",
    "severity",
    "origin_module",
    "corr_id",
    "tool",
    "token_id",
    "mcp_session_id",
    "task_id",
    "approval_id",
    "question_id",
    "notification_id",
    "artifact_id",
    "send_id",
    "decision",
    "decided_by",
    "outcome",
    "error_code",
    "latency_ms",
    "args_digest",
    "sha256",
    "size_bytes",
    "schema_version",
)


class AuditRepository(Repository):
    """Append-only writer and export-queue reader for ``audit_logs``."""

    async def append(self, record: AuditRecord) -> None:
        """Append one tier-1 audit row.

        Args:
            record: the frozen :class:`~unsloth_remote.ports.AuditRecord`. It carries
                ids, digests and enums only; there is no body field in the type.

        Returns:
            ``None`` after the row is committed.

        Failure modes:
            * :class:`~unsloth_remote.errors.AuditAppendError` when the insert fails
              for **any** reason, including a duplicate ``audit_id`` and a storage
              error. The caller must fail the operation the row belongs to
              (an unaudited decision is not allowed, SR-32/M-9).
        """
        values = {column: getattr(record, column) for column in _RECORD_COLUMNS}

        def _op(conn: Connection) -> None:
            try:
                conn.execute(sa.insert(audit_logs).values(**values))
            except SQLAlchemyError:
                # The trigger messages ('append_only', 'export_marker') and any
                # constraint detail stay out of the caller's error: an audit failure
                # is terminal and must not become an oracle.
                raise faults.audit_append_failed() from None

        try:
            await self._db.write(_op)
        except AuditAppendError:
            raise
        except UnslothRemoteError:
            raise faults.audit_append_failed() from None

    async def pending_export(self, *, limit: int) -> tuple[AuditRecord, ...]:
        """Return the oldest rows whose tier-2 export has not succeeded yet.

        Args:
            limit: batch size, ``security.audit_export_batch`` (1–1000).

        Returns:
            Up to ``limit`` records ordered by ``ts_ms`` then ``audit_id``. The
            ``exported_at`` marker is not part of ``AuditRecord`` (the carrier is
            frozen without it), so it is not returned.

        Failure modes: mapped storage errors only.
        """

        def _op(conn: Connection) -> tuple[AuditRecord, ...]:
            rows = conn.execute(
                select(audit_logs)
                .where(audit_logs.c.exported_at.is_(None))
                .order_by(audit_logs.c.ts_ms, audit_logs.c.audit_id)
                .limit(limit)
            ).mappings()
            return tuple(
                AuditRecord(
                    audit_id=str(row["audit_id"]),
                    ts_ms=int(row["ts_ms"]),
                    event=str(row["event"]),
                    severity=str(row["severity"]),
                    origin_module=str(row["origin_module"]),
                    corr_id=None if row["corr_id"] is None else str(row["corr_id"]),
                    tool=None if row["tool"] is None else str(row["tool"]),
                    token_id=None if row["token_id"] is None else str(row["token_id"]),
                    mcp_session_id=(
                        None if row["mcp_session_id"] is None else str(row["mcp_session_id"])
                    ),
                    task_id=None if row["task_id"] is None else str(row["task_id"]),
                    approval_id=(None if row["approval_id"] is None else str(row["approval_id"])),
                    question_id=(None if row["question_id"] is None else str(row["question_id"])),
                    notification_id=(
                        None if row["notification_id"] is None else str(row["notification_id"])
                    ),
                    artifact_id=(None if row["artifact_id"] is None else str(row["artifact_id"])),
                    send_id=None if row["send_id"] is None else str(row["send_id"]),
                    decision=None if row["decision"] is None else str(row["decision"]),
                    decided_by=None if row["decided_by"] is None else int(row["decided_by"]),
                    outcome=Outcome(str(row["outcome"])),
                    error_code=None if row["error_code"] is None else str(row["error_code"]),
                    latency_ms=None if row["latency_ms"] is None else int(row["latency_ms"]),
                    args_digest=(None if row["args_digest"] is None else str(row["args_digest"])),
                    sha256=None if row["sha256"] is None else str(row["sha256"]),
                    size_bytes=None if row["size_bytes"] is None else int(row["size_bytes"]),
                    schema_version=int(row["schema_version"]),
                )
                for row in rows
            )

        return await self._db.read(_op)

    async def mark_exported(self, audit_ids: tuple[str, ...], *, now: int) -> int:
        """Move the one-way export marker for the rows that were flushed.

        Args:
            audit_ids: the ids the JSONL export wrote.
            now: epoch seconds stored in ``exported_at``.

        Returns:
            Number of markers moved. A row already marked is skipped by the guard, so
            a retried export is harmless.

        Failure modes:
            * ``storage_constraint`` when the trigger rejects the write — which can
              only happen if a caller tries to clear or replace the marker.
        """
        if not audit_ids:
            return 0
        statement = (
            update(audit_logs)
            .where(
                audit_logs.c.audit_id.in_(audit_ids),
                audit_logs.c.exported_at.is_(None),
            )
            .values(exported_at=now)
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount)

    async def count_pending_export(self) -> int:
        """Return the tier-2 export backlog size (``AuditHealth.export_backlog``)."""

        def _op(conn: Connection) -> int:
            return int(
                conn.execute(
                    select(sa.func.count())
                    .select_from(audit_logs)
                    .where(audit_logs.c.exported_at.is_(None))
                ).scalar()
                or 0
            )

        return await self._db.read(_op)

    async def count_rows(self) -> int:
        """Return the number of audit rows currently stored."""

        def _op(conn: Connection) -> int:
            return int(conn.execute(select(sa.func.count()).select_from(audit_logs)).scalar() or 0)

        return await self._db.read(_op)


__all__ = ["AuditRepository"]
