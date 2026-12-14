"""Integration tests for the tier-2 audit export (task P8-2-B2).

The suite drives the real temporary SQLite stack, the real pending-export repository and
the real filesystem/ACL path (no real credentials, no network, frozen clock):

* bounded batch export, deterministic ordering, backlog and no hot-path file I/O;
* daily UTC rotation, ``fsync`` on rotation/close, retention of whole expired files only;
* owner-only directory/file ACL and refusal of an unsafe/tampered path;
* unwritable directory degradation, startup check and recovery;
* idempotent reruns, marker-failure recovery, restart scan and partial-tail repair;
* no secret in the exported file or the path-free ``AuditHealth`` snapshot.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
from pathlib import Path
from typing import Any

import pytest
from audit_support import (
    AUDIT_START,
    BODY_MARKER,
    SYNTHETIC_GATEWAY_TOKEN,
    SYNTHETIC_TELEGRAM_TOKEN,
    audit_settings,
    make_audit_record,
    read_jsonl,
)

from unsloth_remote.config import CONFIG_SECRET_FILE_PERMISSIONS, ConfigError
from unsloth_remote.errors import AuditAppendError, UnslothRemoteError
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import AuditHealth
from unsloth_remote.security import audit as audit_module
from unsloth_remote.security.audit import (
    AUDIT_REASON_ACL_INVALID,
    AUDIT_REASON_DIR_UNWRITABLE,
    AuditExporter,
    audit_file_name,
)
from unsloth_remote.security.secrets import verify_secret_file_permissions
from unsloth_remote.storage import Database

pytestmark = pytest.mark.integration


async def _open(
    tmp_path: Path,
    *,
    audit_dir: Path | None = None,
    batch: int = 200,
    retention_days: int = 30,
    fsync_on_rotate: bool = True,
) -> tuple[Database, ManualClock, SequenceIdGenerator]:
    clock = ManualClock(AUDIT_START)
    ids = SequenceIdGenerator()
    settings = audit_settings(
        tmp_path,
        audit_dir=audit_dir,
        batch=batch,
        retention_days=retention_days,
        fsync_on_rotate=fsync_on_rotate,
    )
    database = await Database.open(settings, clock=clock, ids=ids)
    return database, clock, ids


def _exporter(
    database: Database,
    *,
    audit_dir: Path | None = None,
    batch: int = 200,
    retention_days: int = 30,
    interval_s: float = 3600.0,
) -> AuditExporter:
    settings = audit_settings(
        Path(database.settings.database.path).parent.parent,
        audit_dir=audit_dir,
        batch=batch,
        retention_days=retention_days,
    )
    return AuditExporter(
        database,
        settings.security,
        cwd=settings.app.data_dir.parent,
        export_interval_s=interval_s,
        retry_backoff_s=0.0,
        max_batches_per_flush=16,
    )


# --------------------------------------------------------------------------- #
# Batch export, ordering, backlog and hot path
# --------------------------------------------------------------------------- #


async def test_batch_export_is_ordered_bounded_and_updates_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, clock, ids = await _open(tmp_path, batch=2)
    audit_dir = tmp_path / "audit"
    exporter = _exporter(database, audit_dir=audit_dir, batch=2)
    try:
        records = [make_audit_record(ids, clock, ts_offset_ms=offset) for offset in (5, 1, 4, 2, 3)]
        for record in records:
            await exporter.append(record)

        # Tier-1 append must not open/create the export file on the caller's path.
        assert not audit_dir.exists()
        health = exporter.health()
        assert isinstance(health, AuditHealth)
        assert health.rows_written == 5
        assert health.export_backlog == 5
        assert health.degraded is False
        assert health.last_rotation_at is None

        limits: list[int] = []
        original = database.audit.pending_export

        async def tracking_pending(*, limit: int) -> tuple[Any, ...]:
            limits.append(limit)
            return await original(limit=limit)

        monkeypatch.setattr(database.audit, "pending_export", tracking_pending)

        first = await exporter.flush_once(max_batches=2)
        assert first.ok is True
        assert first.batches == 2
        assert first.exported == 4
        assert first.marked == 4
        assert first.error_code is None
        assert limits == [2, 2]
        assert exporter.health().export_backlog == 1
        assert exporter.health().last_rotation_at == clock.now()
        assert exporter.last_export_at == clock.now()
        assert exporter.writable is True

        path = audit_dir / audit_file_name(clock.now().date())
        rows = read_jsonl(path)
        assert len(rows) == 4
        expected_ids = [r.audit_id for r in sorted(records, key=lambda r: (r.ts_ms, r.audit_id))]
        assert [row["audit_id"] for row in rows] == expected_ids[:4]

        second = await exporter.flush_once()
        assert second.ok is True
        assert second.exported == 1
        assert second.marked == 1
        assert limits == [2, 2, 2]
        rows = read_jsonl(path)
        assert [row["audit_id"] for row in rows] == expected_ids
        assert await database.audit.count_pending_export() == 0
        assert exporter.health().export_backlog == 0
    finally:
        await exporter.stop()
        await database.aclose(checkpoint=False)


# --------------------------------------------------------------------------- #
# Daily rotation, fsync and retention
# --------------------------------------------------------------------------- #


async def test_daily_rotation_fsyncs_old_file_and_writes_new_utc_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, clock, ids = await _open(tmp_path)
    exporter = _exporter(database, audit_dir=tmp_path / "audit")
    calls: list[int] = []
    real_fsync = os.fsync

    def counting_fsync(fd: int) -> None:
        calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(audit_module.os, "fsync", counting_fsync)
    try:
        first_records = [make_audit_record(ids, clock, ts_offset_ms=i) for i in range(2)]
        for record in first_records:
            await exporter.append(record)
        assert (await exporter.flush_once()).ok is True
        day1 = tmp_path / "audit" / audit_file_name(clock.now().date())
        assert day1.exists()
        day1_text = day1.read_text(encoding="utf-8")
        assert len(read_jsonl(day1)) == 2
        assert calls, "a successful batch write/rotation must fsync"

        clock.advance(86400)
        new_record = make_audit_record(ids, clock)
        await exporter.append(new_record)
        assert (await exporter.flush_once()).ok is True

        day2 = tmp_path / "audit" / audit_file_name(clock.now().date())
        assert day2 != day1
        assert day2.exists()
        assert day1.read_text(encoding="utf-8") == day1_text
        assert [row["audit_id"] for row in read_jsonl(day2)] == [new_record.audit_id]
        assert exporter.health().last_rotation_at == clock.now()

        before_stop = len(calls)
        await exporter.stop()
        assert len(calls) > before_stop, "closing the current file must fsync"
    finally:
        await exporter.stop()
        await database.aclose(checkpoint=False)


async def test_retention_deletes_only_whole_expired_audit_files(tmp_path: Path) -> None:
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir(parents=True)
    old = audit_dir / "audit-2026-10-01.jsonl"
    recent = audit_dir / "audit-2026-12-01.jsonl"
    future = audit_dir / "audit-2026-12-20.jsonl"
    unrelated = audit_dir / "audit-notes.jsonl"
    wrong_ext = audit_dir / "notes.txt"
    malformed = audit_dir / "audit-2026-1-1.jsonl"
    subdir = audit_dir / "audit-2026-02-01.jsonl"
    for path in (old, recent, future, unrelated, wrong_ext, malformed):
        path.write_text('{"audit_id":"aud_x"}\n', encoding="utf-8")
    subdir.mkdir()

    database, clock, ids = await _open(tmp_path, retention_days=30)
    exporter = _exporter(database, audit_dir=audit_dir, retention_days=30)
    try:
        await exporter.append(make_audit_record(ids, clock))
        result = await exporter.flush_once()

        assert result.ok is True
        assert not old.exists()
        assert recent.exists()
        assert future.exists()
        assert unrelated.exists()
        assert wrong_ext.exists()
        assert malformed.exists()
        assert subdir.is_dir()
        current = audit_dir / audit_file_name(clock.now().date())
        assert current.exists()
        assert len(read_jsonl(current)) == 1
        assert exporter.health().degraded is False
    finally:
        await exporter.stop()
        await database.aclose(checkpoint=False)


# --------------------------------------------------------------------------- #
# Owner-only ACL and unsafe path handling
# --------------------------------------------------------------------------- #


async def test_created_audit_directory_and_file_are_owner_only(tmp_path: Path) -> None:
    audit_dir = tmp_path / "audit"
    database, clock, ids = await _open(tmp_path)
    exporter = _exporter(database, audit_dir=audit_dir)
    try:
        await exporter.append(make_audit_record(ids, clock))
        assert (await exporter.flush_once()).ok is True

        # Raises if the directory or file grants group/other or another principal.
        verify_secret_file_permissions(audit_dir)
        verify_secret_file_permissions(audit_dir / audit_file_name(clock.now().date()))
    finally:
        await exporter.stop()
        await database.aclose(checkpoint=False)


async def test_existing_audit_file_with_bad_acl_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audit_dir = tmp_path / "audit"
    database, clock, ids = await _open(tmp_path)
    exported_name = audit_file_name(clock.now().date())
    first = _exporter(database, audit_dir=audit_dir)
    try:
        await first.append(make_audit_record(ids, clock))
        assert (await first.flush_once()).ok is True
    finally:
        await first.stop()

    real_verify = audit_module.verify_secret_file_permissions

    def reject_jsonl(path: Path | str, **kwargs: Any) -> None:
        if Path(path).name.endswith(".jsonl"):
            raise ConfigError(
                CONFIG_SECRET_FILE_PERMISSIONS,
                field="security.secret_file",
                message="simulated non-owner-only audit file",
            )
        real_verify(path, **kwargs)

    monkeypatch.setattr(audit_module, "verify_secret_file_permissions", reject_jsonl)
    second = _exporter(database, audit_dir=audit_dir)
    try:
        await second.append(make_audit_record(ids, clock))
        result = await second.flush_once()

        assert result.ok is False
        assert result.error_code == AUDIT_REASON_ACL_INVALID
        health = second.health()
        assert health.degraded is True
        assert health.reason_code == AUDIT_REASON_ACL_INVALID
        assert second.writable is False
        assert len(read_jsonl(audit_dir / exported_name)) == 1
        assert await database.audit.count_pending_export() == 1
    finally:
        await second.stop()
        await database.aclose(checkpoint=False)


async def test_audit_dir_symlink_is_refused(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link = tmp_path / "audit-link"
    try:
        link.symlink_to(real_dir, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is not permitted on this host")
    database, clock, ids = await _open(tmp_path, audit_dir=link)
    exporter = _exporter(database, audit_dir=link)
    try:
        await exporter.append(make_audit_record(ids, clock))
        result = await exporter.flush_once()
        assert result.ok is False
        assert result.error_code == AUDIT_REASON_DIR_UNWRITABLE
        assert exporter.health().degraded is True
        assert list(real_dir.iterdir()) == []
        assert await database.audit.count_pending_export() == 1
    finally:
        await exporter.stop()
        await database.aclose(checkpoint=False)


# --------------------------------------------------------------------------- #
# Unwritable directory, startup check and failure recovery
# --------------------------------------------------------------------------- #


async def test_start_degrades_on_unwritable_dir_and_recovers(tmp_path: Path) -> None:
    not_a_directory = tmp_path / "audit"
    not_a_directory.write_text("this is a file, not a directory", encoding="utf-8")
    database, clock, ids = await _open(tmp_path)
    exporter = _exporter(database, audit_dir=not_a_directory)
    try:
        await exporter.append(make_audit_record(ids, clock))
        await exporter.start()  # must not raise: tier-2 degrades (Q-4.4)

        health = exporter.health()
        assert health.degraded is True
        assert health.reason_code == AUDIT_REASON_DIR_UNWRITABLE
        assert health.last_rotation_at is None
        assert health.export_backlog == 1
        assert exporter.writable is False
        assert exporter.last_error_code == AUDIT_REASON_DIR_UNWRITABLE
        assert await database.audit.count_pending_export() == 1

        # Fix the path; the next cycle recovers without duplicates.
        not_a_directory.unlink()
        not_a_directory.mkdir()
        recovered = await exporter.flush_once()
        assert recovered.ok is True
        assert recovered.exported == 1
        health = exporter.health()
        assert health.degraded is False
        assert health.reason_code is None
        assert exporter.writable is True
        assert await database.audit.count_pending_export() == 0
        path = not_a_directory / audit_file_name(clock.now().date())
        assert len(read_jsonl(path)) == 1
    finally:
        await exporter.stop()
        await database.aclose(checkpoint=False)


async def test_backlog_is_reported_before_flush_without_io(tmp_path: Path) -> None:
    database, clock, ids = await _open(tmp_path, batch=2)
    audit_dir = tmp_path / "audit"
    exporter = _exporter(database, audit_dir=audit_dir, batch=2)
    try:
        for index in range(3):
            await exporter.append(make_audit_record(ids, clock, ts_offset_ms=index))
        assert not audit_dir.exists()
        assert exporter.health().export_backlog == 3
        assert exporter.health().rows_written == 3

        result = await exporter.flush_once(max_batches=1)
        assert result.ok is True
        assert result.exported == 2
        assert result.batches == 1
        assert exporter.health().export_backlog == 1
        assert await database.audit.count_pending_export() == 1
    finally:
        await exporter.stop()
        await database.aclose(checkpoint=False)


# --------------------------------------------------------------------------- #
# Idempotency, marker failure recovery and partial-line repair
# --------------------------------------------------------------------------- #


async def test_rerun_is_idempotent_and_new_instance_skips_existing_ids(tmp_path: Path) -> None:
    database, clock, ids = await _open(tmp_path, batch=2)
    audit_dir = tmp_path / "audit"
    exporter = _exporter(database, audit_dir=audit_dir, batch=2)
    try:
        for index in range(3):
            await exporter.append(make_audit_record(ids, clock, ts_offset_ms=index))
        assert (await exporter.flush_once()).ok is True
        path = audit_dir / audit_file_name(clock.now().date())
        before = path.read_text(encoding="utf-8")

        again = await exporter.flush_once()
        assert again.ok is True
        assert again.exported == 0
        assert again.marked == 0
        assert path.read_text(encoding="utf-8") == before
    finally:
        await exporter.stop()

    restarted = _exporter(database, audit_dir=audit_dir, batch=2)
    try:
        rerun = await restarted.flush_once()
        assert rerun.ok is True
        assert rerun.exported == 0
        assert path.read_text(encoding="utf-8") == before
        assert await database.audit.count_pending_export() == 0
    finally:
        await restarted.stop()
        await database.aclose(checkpoint=False)


async def test_marker_failure_recovery_does_not_duplicate_and_survives_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, clock, ids = await _open(tmp_path)
    audit_dir = tmp_path / "audit"
    exporter = _exporter(database, audit_dir=audit_dir)
    original_mark = database.audit.mark_exported

    async def failing_mark(audit_ids: tuple[str, ...], *, now: int) -> int:
        raise UnslothRemoteError("storage_unavailable", message="simulated marker failure")

    try:
        for index in range(2):
            await exporter.append(make_audit_record(ids, clock, ts_offset_ms=index))
        monkeypatch.setattr(database.audit, "mark_exported", failing_mark)

        failed = await exporter.flush_once()
        assert failed.ok is False
        assert failed.exported == 2  # the lines were written and fsynced
        assert failed.marked == 0
        assert failed.error_code == "storage_unavailable"
        assert exporter.health().degraded is True
        assert exporter.health().reason_code == "storage_unavailable"
        assert await database.audit.count_pending_export() == 2
        path = audit_dir / audit_file_name(clock.now().date())
        assert len(read_jsonl(path)) == 2

        # Simulate a process restart: a new exporter scans the file, skips the
        # already-written ids and only moves the markers.
        monkeypatch.setattr(database.audit, "mark_exported", original_mark)
        restarted = _exporter(database, audit_dir=audit_dir)
        try:
            recovered = await restarted.flush_once()
            assert recovered.ok is True
            assert recovered.exported == 0
            assert recovered.marked == 2
            assert len(read_jsonl(path)) == 2
            assert await database.audit.count_pending_export() == 0
            assert restarted.health().degraded is False
        finally:
            await restarted.stop()

        # The original exporter's own retry is also idempotent.
        retry = await exporter.flush_once()
        assert retry.ok is True
        assert retry.exported == 0
        assert len(read_jsonl(path)) == 2
    finally:
        await exporter.stop()
        await database.aclose(checkpoint=False)


async def test_partial_trailing_line_is_trimmed_before_append(tmp_path: Path) -> None:
    database, clock, ids = await _open(tmp_path)
    audit_dir = tmp_path / "audit"
    first = _exporter(database, audit_dir=audit_dir)
    try:
        first_record = make_audit_record(ids, clock, ts_offset_ms=0)
        await first.append(first_record)
        assert (await first.flush_once()).ok is True
    finally:
        await first.stop()
    path = audit_dir / audit_file_name(clock.now().date())
    complete_line = path.read_text(encoding="utf-8")
    with path.open("ab") as handle:
        handle.write(b'{"audit_id":"aud_partial"')

    second = _exporter(database, audit_dir=audit_dir)
    try:
        second_record = make_audit_record(ids, clock, ts_offset_ms=1)
        await second.append(second_record)
        result = await second.flush_once()
        assert result.ok is True
        rows = read_jsonl(path)
        assert [row["audit_id"] for row in rows] == [
            first_record.audit_id,
            second_record.audit_id,
        ]
        text = path.read_text(encoding="utf-8")
        assert text.startswith(complete_line)
        assert "aud_partial" not in text
    finally:
        await second.stop()
        await database.aclose(checkpoint=False)


# --------------------------------------------------------------------------- #
# Tier-1 semantics, health content and stop behaviour
# --------------------------------------------------------------------------- #


async def test_tier1_append_failure_propagates_and_health_tracks_success_only(
    tmp_path: Path,
) -> None:
    database, clock, ids = await _open(tmp_path)
    exporter = _exporter(database, audit_dir=tmp_path / "audit")
    record = make_audit_record(ids, clock)
    try:
        await exporter.append(record)
        assert exporter.health().rows_written == 1
        assert exporter.health().export_backlog == 1

        with pytest.raises(AuditAppendError):
            await exporter.append(record)

        assert exporter.health().rows_written == 1
        assert exporter.health().export_backlog == 1
    finally:
        await exporter.stop()
        await database.aclose(checkpoint=False)


async def test_health_and_export_file_contain_no_path_body_or_secret(tmp_path: Path) -> None:
    database, clock, ids = await _open(tmp_path)
    audit_dir = tmp_path / "audit"
    exporter = _exporter(database, audit_dir=audit_dir)
    try:
        record = make_audit_record(
            ids,
            clock,
            task_id=SYNTHETIC_GATEWAY_TOKEN,
            send_id=SYNTHETIC_TELEGRAM_TOKEN,
            error_code="none",
        )
        await exporter.append(record)
        # A failed cycle must not leak a path or secret into health either.
        await exporter.flush_once()
        health = exporter.health()
        rendered = repr(health) + str(health)
        assert str(audit_dir) not in rendered
        assert SYNTHETIC_GATEWAY_TOKEN not in rendered
        assert SYNTHETIC_TELEGRAM_TOKEN not in rendered
        assert BODY_MARKER not in rendered
        assert {field.name for field in dataclasses.fields(health)} == {
            "rows_written",
            "export_backlog",
            "last_rotation_at",
            "degraded",
            "reason_code",
        }

        path = audit_dir / audit_file_name(clock.now().date())
        raw = path.read_text(encoding="utf-8")
        assert SYNTHETIC_GATEWAY_TOKEN not in raw
        assert SYNTHETIC_TELEGRAM_TOKEN not in raw
        assert BODY_MARKER not in raw
        rows = read_jsonl(path)
        assert len(rows) == 1
        assert "body" not in rows[0]
        assert rows[0]["token_id"] == "tok_0123456789ab"
        assert rows[0]["task_id"] == "***"
    finally:
        await exporter.stop()
        await database.aclose(checkpoint=False)


async def test_stop_flushes_pending_rows_and_leaves_no_exporter_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, clock, ids = await _open(tmp_path)
    audit_dir = tmp_path / "audit"
    exporter = _exporter(database, audit_dir=audit_dir, interval_s=3600.0)
    calls: list[int] = []
    real_fsync = os.fsync

    def counting_fsync(fd: int) -> None:
        calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(audit_module.os, "fsync", counting_fsync)
    try:
        await exporter.start()
        await exporter.append(make_audit_record(ids, clock))
        await exporter.stop()

        assert exporter.writable is False
        assert exporter.health().export_backlog == 0
        path = audit_dir / audit_file_name(clock.now().date())
        assert len(read_jsonl(path)) == 1
        assert calls, "stop must fsync the audit file"
        leftovers = [
            task
            for task in asyncio.all_tasks()
            if task.get_name() == "unsloth-audit-exporter" and not task.done()
        ]
        assert leftovers == []
    finally:
        await exporter.stop()
        await database.aclose(checkpoint=False)
