"""Audit integrity: append-only triggers, one-way export marker, no secret/body columns.

Acceptance criterion 4 of task P2-6 and ``SECURITY.md`` §9.1: the audit is append-only
at the database level, the export marker moves exactly once, and the row shape has no
place to put a secret, a token or a message body.
"""

from __future__ import annotations

import pytest
from core_support import TABLE_NAMES, count_rows, schema_objects, table_columns

from unsloth_remote.errors import AuditAppendError, UnslothRemoteError
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import AuditRecord, IdKind, Outcome
from unsloth_remote.storage import SCHEMA_VERSION, TRIGGER_NAMES, Database
from unsloth_remote.storage.models import AUDIT_IMMUTABLE_COLUMNS

pytestmark = pytest.mark.integration


def _record(ids: SequenceIdGenerator, clock: ManualClock, **overrides: object) -> AuditRecord:
    """Build one valid audit record with a deterministic id."""
    values: dict[str, object] = {
        "audit_id": ids.new(IdKind.AUDIT),
        "ts_ms": clock.epoch() * 1000,
        "event": "gateway.approval_decided",
        "severity": "info",
        "origin_module": "mcp",
        "corr_id": "corr_0123456789abcdef",
        "tool": "request_approval",
        "token_id": "tok_000000000001",
        "mcp_session_id": "urms_" + "0" * 32,
        "task_id": "task-1",
        "approval_id": "apr_" + "0" * 16,
        "question_id": None,
        "notification_id": None,
        "artifact_id": None,
        "send_id": None,
        "decision": "approved",
        "decided_by": 555,
        "outcome": Outcome.ok,
        "error_code": None,
        "latency_ms": 12,
        "args_digest": "9" * 64,
        "sha256": None,
        "size_bytes": None,
        "schema_version": SCHEMA_VERSION,
    }
    values.update(overrides)
    return AuditRecord(**values)  # type: ignore[arg-type]


async def _append(database: Database, record: AuditRecord) -> None:
    """Append one row through the real repository."""
    await database.audit.append(record)


async def test_the_audit_is_append_only_and_the_triggers_are_installed(
    database: Database, clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    triggers = set(await schema_objects(database, "trigger"))
    assert set(TRIGGER_NAMES) <= triggers

    await _append(database, _record(ids, clock))
    assert await count_rows(database, "audit_logs") == 1

    with pytest.raises(UnslothRemoteError) as update_info:
        await database.write(
            lambda connection: connection.exec_driver_sql(
                "UPDATE audit_logs SET outcome = 'failed'"
            )
        )
    assert update_info.value.code == "storage_constraint"

    with pytest.raises(UnslothRemoteError) as delete_info:
        await database.write(
            lambda connection: connection.exec_driver_sql("DELETE FROM audit_logs")
        )
    assert delete_info.value.code == "storage_constraint"

    assert await count_rows(database, "audit_logs") == 1
    rows = await database.audit.pending_export(limit=10)
    assert len(rows) == 1
    assert rows[0].outcome is Outcome.ok
    assert rows[0].decision == "approved"
    assert rows[0].decided_by == 555


async def test_every_content_column_is_immutable(
    database: Database, clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    await _append(database, _record(ids, clock))

    for column in AUDIT_IMMUTABLE_COLUMNS:
        if column == "audit_id":
            continue
        with pytest.raises(UnslothRemoteError) as info:
            await database.write(
                lambda connection, column=column: connection.exec_driver_sql(
                    f"UPDATE audit_logs SET {column} = {column}"
                )
            )
        assert info.value.code == "storage_constraint", column


async def test_the_export_marker_moves_once_and_never_back(
    database: Database, clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    first_id = ids.new(IdKind.AUDIT)
    second_id = ids.new(IdKind.AUDIT)
    await _append(database, _record(ids, clock, audit_id=first_id))
    await _append(database, _record(ids, clock, audit_id=second_id))

    pending = await database.audit.pending_export(limit=10)
    assert {record.audit_id for record in pending} == {first_id, second_id}
    assert await database.audit.count_pending_export() == 2

    assert await database.audit.mark_exported((first_id,), now=clock.epoch()) == 1
    assert await database.audit.mark_exported((first_id,), now=clock.epoch()) == 0
    assert await database.audit.count_pending_export() == 1

    # Re-marking is a no-op; clearing or replacing the marker is refused by the trigger.
    with pytest.raises(UnslothRemoteError) as cleared:
        await database.write(
            lambda connection: connection.exec_driver_sql(
                "UPDATE audit_logs SET exported_at = NULL WHERE audit_id = ?", (first_id,)
            )
        )
    assert cleared.value.code == "storage_constraint"

    with pytest.raises(UnslothRemoteError) as replaced:
        await database.write(
            lambda connection: connection.exec_driver_sql(
                "UPDATE audit_logs SET exported_at = ? WHERE audit_id = ?",
                (clock.epoch() + 5, first_id),
            )
        )
    assert replaced.value.code == "storage_constraint"

    remaining = await database.audit.mark_exported((second_id,), now=clock.epoch())
    assert remaining == 1
    assert await database.audit.count_pending_export() == 0
    assert await database.audit.count_rows() == 2


async def test_a_duplicate_append_fails_the_operation(
    database: Database, clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    record = _record(ids, clock)
    await _append(database, record)

    with pytest.raises(AuditAppendError):
        await database.audit.append(record)
    assert await count_rows(database, "audit_logs") == 1


async def test_the_row_shape_has_no_secret_or_body_column(database: Database) -> None:
    columns = await table_columns(database, "audit_logs")
    names = tuple(name for name, _ in columns)
    # The frozen order: every immutable column except schema_version, then the one-way
    # export marker, then the stamped schema version.
    assert names == (*AUDIT_IMMUTABLE_COLUMNS[:-1], "exported_at", "schema_version")
    assert names[0] == "audit_id"
    assert names[-2] == "exported_at"
    assert names[-1] == "schema_version"

    lowered = {name.lower() for name in names}
    for forbidden in (
        "token",
        "secret",
        "password",
        "api_key",
        "body",
        "content",
        "text",
        "message",
        "card_text",
        "answer_text",
        "caption",
        "reason",
    ):
        assert forbidden not in lowered
    # No BLOB anywhere: media bytes live on the filesystem (§4.6.1).
    assert all("blob" not in declared.lower() for _, declared in columns)
    assert {"token_id", "args_digest", "sha256"} <= set(names)


async def test_no_table_stores_bytes_a_token_value_or_a_notification_body(
    database: Database,
) -> None:
    """Schema-level security: no BLOB anywhere, no token value, no notification body."""
    for table in TABLE_NAMES:
        columns = await table_columns(database, table)
        for name, declared in columns:
            assert "blob" not in declared.lower(), (table, name)

    token_columns = {name for name, _ in await table_columns(database, "gateway_tokens")}
    assert token_columns == {
        "token_id",
        "generation",
        "state",
        "source",
        "issued_at",
        "retired_at",
        "note",
    }
    assert "token" not in token_columns

    notification_columns = {name for name, _ in await table_columns(database, "notifications")}
    assert notification_columns == {
        "notification_id",
        "dedupe_key",
        "owner_chat_id",
        "level",
        "task_id",
        "body_sha256",
        "body_chars",
        "status",
        "telegram_message_id",
        "attempts",
        "last_error_code",
        "created_at",
        "delivered_at",
        "expires_at",
    }

    settings_columns = {name for name, _ in await table_columns(database, "settings")}
    assert settings_columns == {"key", "value_json", "updated_at", "schema_version"}
