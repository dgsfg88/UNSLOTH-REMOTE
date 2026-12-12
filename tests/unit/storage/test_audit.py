"""Audit tests: append-only triggers, one-way export marker, tier-1 failure (§4.8.4)."""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from unsloth_remote.errors import AuditAppendError, UnslothRemoteError
from unsloth_remote.ports import AuditRecord, IdKind, Outcome
from unsloth_remote.storage import Database

pytestmark = pytest.mark.unit


def _record(database: Database, *, now_ms: int = 1_797_000_000_000, **overrides) -> AuditRecord:
    """Build a tier-1 audit record with frozen defaults plus any override."""
    fields = {
        "audit_id": database.new_id(IdKind.AUDIT),
        "ts_ms": now_ms,
        "event": "gateway.approval.decided",
        "severity": "info",
        "origin_module": "mcp",
        "corr_id": None,
        "tool": "request_approval",
        "token_id": "tok_000000000001",
        "mcp_session_id": None,
        "task_id": None,
        "approval_id": None,
        "question_id": None,
        "notification_id": None,
        "artifact_id": None,
        "send_id": None,
        "decision": "approved",
        "decided_by": 4242,
        "outcome": Outcome.ok,
        "error_code": None,
        "latency_ms": 12,
        "args_digest": "a" * 64,
        "sha256": None,
        "size_bytes": None,
        "schema_version": 1,
    }
    fields.update(overrides)
    return AuditRecord(**fields)  # type: ignore[arg-type]


async def test_append_stores_the_frozen_fields(database: Database) -> None:
    """A tier-1 append writes the record with every frozen column."""
    record = _record(database)
    await database.audit.append(record)
    rows = await database.audit.pending_export(limit=10)
    assert len(rows) == 1
    stored = rows[0]
    assert stored.audit_id == record.audit_id
    assert stored.event == record.event
    assert stored.outcome is Outcome.ok
    assert stored.decided_by == 4242
    assert stored.args_digest == "a" * 64
    assert stored.schema_version == 1


async def test_audit_row_has_no_body_column(database: Database) -> None:
    """§4.6.2/§4.6.4: the audit table has no column that could hold a body."""

    def _columns(conn: sa.Connection) -> tuple[str, ...]:
        rows = conn.execute(sa.text("PRAGMA table_info(audit_logs)")).all()
        return tuple(str(row[1]) for row in rows)

    columns = await database.read(_columns)
    for forbidden in ("content", "body", "message", "text", "card_text", "answer"):
        assert forbidden not in columns


async def test_delete_is_blocked_by_the_trigger(database: Database) -> None:
    """``trg_audit_no_delete`` aborts any delete."""
    record = _record(database)
    await database.audit.append(record)

    def _delete(conn: sa.Connection) -> None:
        conn.execute(sa.text("DELETE FROM audit_logs"))

    with pytest.raises(UnslothRemoteError):
        await database.write(_delete)
    assert await database.audit.count_rows() == 1


async def test_content_columns_are_immutable(database: Database) -> None:
    """``trg_audit_no_update`` blocks every content column."""
    record = _record(database)
    await database.audit.append(record)
    for column, value in (
        ("event", "tampered"),
        ("outcome", "dropped"),
        ("decided_by", 1),
        ("args_digest", "b" * 64),
    ):
        with pytest.raises(UnslothRemoteError):
            await database.write(
                lambda conn, column=column, value=value: conn.execute(
                    sa.text(f"UPDATE audit_logs SET {column} = :value"),
                    {"value": value},
                )
            )
    rows = await database.audit.pending_export(limit=1)
    assert rows[0].event == record.event
    assert rows[0].outcome is Outcome.ok


async def test_export_marker_moves_exactly_once(database: Database) -> None:
    """``exported_at`` is ``NULL`` → timestamp, and never back (defect D-1)."""
    first = _record(database, now_ms=1_797_000_000_000)
    second = _record(database, now_ms=1_797_000_001_000)
    await database.audit.append(first)
    await database.audit.append(second)
    assert await database.audit.count_pending_export() == 2

    assert await database.audit.mark_exported((first.audit_id,), now=1_797_000_100) == 1
    assert await database.audit.count_pending_export() == 1
    # Re-marking is a no-op, not an error.
    assert await database.audit.mark_exported((first.audit_id,), now=1_797_000_200) == 0
    # Clearing or replacing the marker is refused by the trigger.
    with pytest.raises(UnslothRemoteError):
        await database.write(
            lambda conn: conn.execute(sa.text("UPDATE audit_logs SET exported_at = NULL"))
        )
    with pytest.raises(UnslothRemoteError):
        await database.write(
            lambda conn: conn.execute(
                sa.text("UPDATE audit_logs SET exported_at = 5 WHERE exported_at IS NOT NULL")
            )
        )


async def test_pending_export_is_ordered_oldest_first(database: Database) -> None:
    """The export queue is ``ts_ms`` then ``audit_id``."""
    late = _record(database, now_ms=1_797_000_009_000)
    early = _record(database, now_ms=1_797_000_001_000)
    await database.audit.append(late)
    await database.audit.append(early)
    queued = await database.audit.pending_export(limit=10)
    assert [row.audit_id for row in queued] == [early.audit_id, late.audit_id]
    assert len(await database.audit.pending_export(limit=1)) == 1


async def test_duplicate_audit_id_is_a_tier1_failure(database: Database) -> None:
    """An append that cannot be recorded raises ``AuditAppendError`` (SR-32)."""
    record = _record(database)
    await database.audit.append(record)
    with pytest.raises(AuditAppendError) as excinfo:
        await database.audit.append(record)
    assert excinfo.value.code == "audit_append_failed"
    assert excinfo.value.is_terminal is True
    assert await database.audit.count_rows() == 1


async def test_invalid_outcome_is_rejected(database: Database) -> None:
    """The CHECK constraint refuses an outcome outside the frozen vocabulary."""
    record = _record(database, outcome="maybe")
    with pytest.raises(AuditAppendError):
        await database.audit.append(record)
    assert await database.audit.count_rows() == 0


async def test_audit_survives_a_restart(settings, clock, ids) -> None:
    """Rows and their export markers persist across a reopen."""
    database = await Database.open(settings, clock=clock, ids=ids, backup=False)
    record = _record(database)
    await database.audit.append(record)
    await database.audit.mark_exported((record.audit_id,), now=1)
    await database.aclose()

    reopened = await Database.open(settings, clock=clock, ids=ids, backup=False)
    try:
        assert await reopened.audit.count_rows() == 1
        assert await reopened.audit.count_pending_export() == 0
    finally:
        await reopened.aclose()
