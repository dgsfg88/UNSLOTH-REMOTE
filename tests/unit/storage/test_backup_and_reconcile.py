"""Backup/integrity/WAL hooks (§4.6.1) and the startup reconciliation (§4.6.3)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import sqlalchemy as sa
from support import FrozenClock, SequentialIds, build_settings, open_database

from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.ports import AuditRecord, IdKind, MessageRecord, Outcome, SessionKey
from unsloth_remote.storage import (
    Database,
    ReconcileOptions,
    backup_name,
    backup_to,
    integrity_report,
    list_backups,
    next_backup_path,
    prune_backups,
    reconcile,
)
from unsloth_remote.storage.backup import checkpoint
from unsloth_remote.storage.records import EventRecord, MediaFileDraft

pytestmark = pytest.mark.unit

OWNER = 4242


# --------------------------------------------------------------------------- #
# backup and integrity
# --------------------------------------------------------------------------- #


async def test_integrity_report_is_clean_on_a_healthy_database(database: Database) -> None:
    """``quick`` and ``full`` both answer "ok" on a fresh database."""
    assert await database.read(lambda conn: integrity_report(conn, "quick")) == ()
    assert await database.read(lambda conn: integrity_report(conn, "full")) == ()
    assert await database.read(lambda conn: integrity_report(conn, "off")) == ()


async def test_vacuum_into_produces_a_readable_snapshot(database: Database, tmp_path) -> None:
    """``VACUUM INTO`` writes a consistent copy that can be opened separately."""
    await database.settings_kv.set("instance", {"id": 1}, now=1)
    target = tmp_path / "backups" / "snapshot.db"
    target.parent.mkdir(parents=True)

    saved = await database.read(lambda conn: backup_to(conn, target))
    assert saved == target
    assert target.exists()

    connection = sqlite3.connect(target)
    try:
        value = connection.execute(
            "SELECT value_json FROM settings WHERE key = 'instance'"
        ).fetchone()
    finally:
        connection.close()
    assert value is not None
    assert "id" in value[0]


async def test_backup_name_and_collision_suffix(tmp_path: Path) -> None:
    """The frozen name is ``unsloth_remote-YYYYMMDD-HHMM.db`` (+ ``-N`` on collision)."""
    now = FrozenClock().now()
    assert backup_name(now) == "unsloth_remote-20261212-1200.db"
    assert backup_name(now, sequence=2) == "unsloth_remote-20261212-1200-2.db"

    directory = tmp_path / "backups"
    first = next_backup_path(directory, now)
    assert first.name == "unsloth_remote-20261212-1200.db"
    first.write_bytes(b"x")
    second = next_backup_path(directory, now)
    assert second.name == "unsloth_remote-20261212-1200-1.db"


async def test_prune_keeps_the_newest_snapshots(tmp_path: Path) -> None:
    """``database.backup_keep`` retains the newest files and deletes the rest."""
    directory = tmp_path / "backups"
    directory.mkdir()
    now = FrozenClock().now()
    for sequence in range(4):
        (directory / backup_name(now, sequence=sequence)).write_bytes(b"x")
    (directory / "unrelated.txt").write_text("keep me", encoding="utf-8")

    removed = prune_backups(directory, 2)
    assert {path.name for path in removed} == {
        "unsloth_remote-20261212-1200.db",
        "unsloth_remote-20261212-1200-1.db",
    }
    remaining = list_backups(directory)
    assert [path.name for path in remaining] == [
        "unsloth_remote-20261212-1200-3.db",
        "unsloth_remote-20261212-1200-2.db",
    ]
    assert (directory / "unrelated.txt").exists()
    with pytest.raises(ValueError):
        prune_backups(directory, 0)


async def test_backup_is_taken_on_open_when_enabled(settings, clock, ids, tmp_path) -> None:
    """``database.backup_on_start`` snapshots an existing file before migrating."""
    first = await open_database(settings, clock, ids)
    await first.settings_kv.set("instance", {"id": 2}, now=1)
    await first.aclose()

    second = await Database.open(settings, clock=clock, ids=ids, backup=True, integrity="quick")
    try:
        backups = list_backups(settings.database.path.parent / "backups")
        assert len(backups) == 1
        connection = sqlite3.connect(backups[0])
        try:
            assert connection.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 1
        finally:
            connection.close()
    finally:
        await second.aclose()


async def test_integrity_failure_refuses_to_start_and_never_repairs(settings, clock, ids) -> None:
    """A corrupt file refuses to start; nothing is repaired or deleted."""
    path = settings.database.path
    path.parent.mkdir(parents=True, exist_ok=True)
    garbage = b"this is not a sqlite database" * 64
    path.write_bytes(garbage)

    with pytest.raises(UnslothRemoteError) as excinfo:
        await Database.open(settings, clock=clock, ids=ids, backup=False, integrity="quick")
    assert excinfo.value.code in {"storage_corrupt", "storage_unavailable"}
    assert path.read_bytes() == garbage
    assert not (path.parent / "backups").exists()


async def test_no_automatic_restore_exists() -> None:
    """There is no restore/repair entry point: recovery is a documented manual step."""
    from unsloth_remote.storage import backup as backup_module

    assert not hasattr(backup_module, "restore")


async def test_shutdown_checkpoint_runs(database: Database) -> None:
    """``aclose`` checkpoints the WAL and reports SQLite's counters."""
    await database.settings_kv.set("instance", {"id": 3}, now=1)
    result = await database.aclose(checkpoint=True)
    assert result is not None
    assert len(result) == 3
    assert database.now_epoch() > 0
    # A second close is a no-op.
    assert await database.aclose() is None


async def test_checkpoint_pragma_is_available(database: Database) -> None:
    """The checkpoint helper is callable directly (used by the shutdown hook)."""
    counters = await database.read(lambda conn: checkpoint(conn, "PASSIVE"))
    assert len(counters) == 3
    with pytest.raises(ValueError):
        await database.read(lambda conn: checkpoint(conn, "NOPE"))


# --------------------------------------------------------------------------- #
# startup reconciliation (§4.6.3)
# --------------------------------------------------------------------------- #


async def _seed_in_flight_work(database: Database, clock) -> dict[str, str]:
    """Seed one of every "process died with work in flight" condition."""
    now = clock.epoch()
    expired = await database.approvals.create(
        action_fingerprint="fp-expired",
        action="a",
        summary="s",
        details=None,
        risk="low",
        owner_chat_id=OWNER,
        card_sha256="a" * 64,
        card_chars=10,
        now=now,
        ttl_s=1,
        replay_window_s=300,
        max_joiners=8,
    )
    card_failed = await database.approvals.create(
        action_fingerprint="fp-card",
        action="b",
        summary="s",
        details=None,
        risk="low",
        owner_chat_id=OWNER,
        card_sha256="b" * 64,
        card_chars=10,
        now=now,
        ttl_s=900,
        replay_window_s=300,
        max_joiners=8,
        card_state="failed",
    )
    pending = await database.approvals.create(
        action_fingerprint="fp-pending",
        action="c",
        summary="s",
        details=None,
        risk="low",
        owner_chat_id=OWNER,
        card_sha256="c" * 64,
        card_chars=10,
        now=now,
        ttl_s=900,
        replay_window_s=300,
        max_joiners=8,
    )

    notification_id = str(database.new_id(IdKind.NOTIFICATION))
    await database.notifications.reserve(
        owner_chat_id=OWNER,
        level="info",
        body_sha256="d" * 64,
        body_chars=10,
        now=now,
        dedupe_window_s=600,
        notification_id=notification_id,
    )

    artifact_id = str(database.new_id(IdKind.ARTIFACT))
    await database.media.create(
        MediaFileDraft(
            artifact_id=artifact_id,
            sha256="e" * 64,
            size_bytes=10,
            detected_mime="image/png",
            kind="image",
            rel_path="2026/12/12/a.png",
            owner_chat_id=OWNER,
            direction="egress",
            created_at=now,
            state="ready",
            expires_at=now + 600,
        )
    )
    send = await database.media.reserve_send(
        artifact_id=artifact_id,
        owner_chat_id=OWNER,
        now=now,
        dedupe_window_s=600,
    )
    # A stale reference on top of the real one, to prove step 8 recomputes it.
    await database.media.bump_ref(artifact_id)

    await database.events_journal.append(
        EventRecord(
            event_id=str(database.new_id(IdKind.EVENT)),
            name="app.started",
            seq=1,
            occurred_at=now - 100_000,
            corr_id=None,
            causation_id=None,
            origin_module="main",
            payload_json="{}",
            created_at=now - 100_000,
        )
    )
    await database.audit.append(
        AuditRecord(
            audit_id=str(database.new_id(IdKind.AUDIT)),
            ts_ms=now * 1000,
            event="app.started",
            severity="info",
            origin_module="main",
            corr_id=None,
            tool=None,
            token_id=None,
            mcp_session_id=None,
            task_id=None,
            approval_id=None,
            question_id=None,
            notification_id=None,
            artifact_id=None,
            send_id=None,
            decision=None,
            decided_by=None,
            outcome=Outcome.ok,
            error_code=None,
            latency_ms=None,
            args_digest=None,
            sha256=None,
            size_bytes=None,
            schema_version=1,
        )
    )

    assert expired.record is not None
    assert card_failed.record is not None
    assert pending.record is not None
    return {
        "expired": expired.record.approval_id,
        "card_failed": card_failed.record.approval_id,
        "pending": pending.record.approval_id,
        "notification": notification_id,
        "send": send.send_id,
        "artifact": artifact_id,
    }


async def test_reconcile_repairs_every_frozen_case(database: Database, clock) -> None:
    """Steps 1–8 run in order and report what they changed."""
    ids = await _seed_in_flight_work(database, clock)
    clock.advance(2)

    report = await reconcile(
        database,
        ReconcileOptions(now=clock.epoch(), events_ttl_s=3_600, events_max_rows=0),
    )

    assert report.approvals_expired == 1
    assert report.approvals_card_failed == 1
    assert report.notifications_failed == 1
    assert report.sends_failed == 1
    assert report.audit_requeued == 1
    assert report.events_pruned == 1
    assert report.media_refs_cleared == 1
    assert report.steps[0] == "approvals.expire_due"
    assert report.steps[-1] == "media.reconcile_refs"

    expired = await database.approvals.get_row(ids["expired"])
    assert expired is not None
    assert expired.state == "expired"
    assert expired.expired_reason == "timeout"

    card_failed = await database.approvals.get_row(ids["card_failed"])
    assert card_failed is not None
    assert card_failed.state == "expired"
    assert card_failed.expired_reason == "undeliverable"

    pending = await database.approvals.get_row(ids["pending"])
    assert pending is not None
    assert pending.state == "pending"  # a healthy pending record is left alone

    notification = await database.notifications.get(ids["notification"])
    assert notification is not None
    assert notification.status == "failed"
    assert notification.last_error_code == "restart"

    send = await database.media.get_send(ids["send"])
    assert send is not None
    assert send.status == "failed"
    assert send.last_error_code == "restart"

    artifact = await database.media.get(ids["artifact"])
    assert artifact is not None
    assert artifact.ref_count == 0

    assert await database.events_journal.count() == 0
    assert await database.audit.count_pending_export() == 1


async def test_reconcile_is_idempotent(database: Database, clock) -> None:
    """A second pass finds nothing to repair."""
    await _seed_in_flight_work(database, clock)
    clock.advance(2)
    options = ReconcileOptions(now=clock.epoch(), events_ttl_s=3_600)
    first = await reconcile(database, options)
    assert first.approvals_expired == 1

    second = await reconcile(database, options)
    assert second.approvals_expired == 0
    assert second.approvals_card_failed == 0
    assert second.notifications_failed == 0
    assert second.sends_failed == 0
    assert second.events_pruned == 0
    assert second.media_refs_cleared == 0


async def test_revocation_mode_expires_everything_pending(database: Database, clock) -> None:
    """With ``rotation_grace_s = 0`` the pass revokes before the listener opens (H-3)."""
    ids = await _seed_in_flight_work(database, clock)
    clock.advance(2)
    report = await reconcile(
        database,
        ReconcileOptions(now=clock.epoch(), revoke_pending=True, events_ttl_s=0),
    )
    assert report.approvals_revoked == 2  # the card-failed row was still pending
    assert report.approvals_card_failed == 0  # revocation runs before the card step
    pending = await database.approvals.get_row(ids["pending"])
    assert pending is not None
    assert pending.state == "expired"
    assert pending.expired_reason == "token_rotated"
    card_failed = await database.approvals.get_row(ids["card_failed"])
    assert card_failed is not None
    assert card_failed.expired_reason == "token_rotated"
    assert await database.approvals.count_pending() == 0


async def test_revocation_reports_the_exact_expired_record_ids(database: Database, clock) -> None:
    """The caller audits each revoked record, so the report must name the exact ids."""
    now = clock.epoch()
    pending_approval = await database.approvals.create(
        action_fingerprint="fp-revoke",
        action="a",
        summary="s",
        details=None,
        risk="high",
        owner_chat_id=OWNER,
        card_sha256="1" * 64,
        card_chars=10,
        now=now,
        ttl_s=900,
        replay_window_s=300,
        max_joiners=8,
    )
    decided_approval = await database.approvals.create(
        action_fingerprint="fp-decided",
        action="b",
        summary="s",
        details=None,
        risk="low",
        owner_chat_id=OWNER,
        card_sha256="2" * 64,
        card_chars=10,
        now=now,
        ttl_s=900,
        replay_window_s=300,
        max_joiners=8,
    )
    question = await database.questions.create(
        question="Continue?",
        options=None,
        allow_free_text=True,
        owner_chat_id=OWNER,
        card_sha256="3" * 64,
        card_chars=10,
        now=now,
        ttl_s=900,
    )
    assert pending_approval.record is not None
    assert decided_approval.record is not None
    await database.approvals.decide(
        decided_approval.record.approval_id,
        decision="approved",
        decided_by=OWNER,
        now=now,
    )

    report = await reconcile(
        database,
        ReconcileOptions(now=now, revoke_pending=True, events_ttl_s=0),
    )

    assert report.approvals_revoked == 1
    assert report.questions_revoked == 1
    assert report.revoked_approval_ids == (pending_approval.record.approval_id,)
    assert report.revoked_question_ids == (question.question_id,)
    assert decided_approval.record.approval_id not in report.revoked_approval_ids


async def test_a_normal_reconcile_reports_no_revoked_record_ids(database: Database, clock) -> None:
    """Without ``revoke_pending`` the revocation id lists stay empty."""
    await _seed_in_flight_work(database, clock)
    report = await reconcile(database, ReconcileOptions(now=clock.epoch(), events_ttl_s=0))
    assert report.revoked_approval_ids == ()
    assert report.revoked_question_ids == ()


async def test_reconcile_closes_retention_when_asked(database: Database, clock) -> None:
    """The optional closing step runs after everything else."""
    report = await reconcile(
        database,
        ReconcileOptions(now=clock.epoch(), close_retention_s=86_400),
    )
    assert "retention.close" in report.steps


async def test_reconcile_never_deletes_decided_records(database: Database, clock) -> None:
    """A decided record stays visible inside its window (SR-27/SR-40)."""
    admission = await database.approvals.create(
        action_fingerprint="fp-decided",
        action="a",
        summary="s",
        details=None,
        risk="low",
        owner_chat_id=OWNER,
        card_sha256="a" * 64,
        card_chars=10,
        now=clock.epoch(),
        ttl_s=900,
        replay_window_s=300,
        max_joiners=8,
    )
    assert admission.record is not None
    await database.approvals.decide(
        admission.record.approval_id,
        decision="approved",
        decided_by=OWNER,
        now=clock.epoch(),
    )
    await reconcile(database, ReconcileOptions(now=clock.epoch() + 5))
    stored = await database.approvals.get_row(admission.record.approval_id)
    assert stored is not None
    assert stored.state == "approved"
    assert stored.decided_by == OWNER


async def test_reconcile_survives_a_restart(settings, clock, ids) -> None:
    """A pending decision made while nobody waited is still there after a restart."""
    database = await open_database(settings, clock, ids)
    await database.approvals.create(
        action_fingerprint="fp-restart",
        action="a",
        summary="s",
        details=None,
        risk="low",
        owner_chat_id=OWNER,
        card_sha256="a" * 64,
        card_chars=10,
        now=clock.epoch(),
        ttl_s=900,
        replay_window_s=300,
        max_joiners=8,
    )
    await database.aclose()

    reopened = await open_database(settings, clock, ids)
    try:
        report = await reconcile(reopened, ReconcileOptions(now=clock.epoch()))
        assert report.approvals_expired == 0
        pending = await reopened.approvals.list_pending(now=clock.epoch())
        assert len(pending) == 1
    finally:
        await reopened.aclose()


def test_sessions_table_has_no_body_columns() -> None:
    """Q-4.7: a chat body is allowed only in ``messages.content``."""
    from unsloth_remote.storage.models import messages, sessions

    session_columns = {column.name for column in sessions.columns}
    assert "content" not in session_columns
    assert "content" in {column.name for column in messages.columns}


async def test_unrelated_sql_is_rejected_by_the_schema(database: Database) -> None:
    """A missing required column is a constraint failure, not a silent write."""
    with pytest.raises(UnslothRemoteError):
        await database.write(
            lambda conn: conn.execute(
                sa.text(
                    "INSERT INTO gateway_approvals (approval_id) VALUES ('apr_0123456789abcdef')"
                )
            )
        )


def test_message_helper_roundtrip_uses_messages_table(tmp_path: Path) -> None:
    """``MessageRecord`` is the frozen carrier for the ``messages`` row (shape check)."""
    record = MessageRecord(
        message_id="msg_0123456789abcdef",
        session_id="ses_0123456789abcdef",
        role="user",
        content="hi",
        content_chars=2,
        artifact_ids=(),
        model_id=None,
        studio_monitor_id=None,
        tokens_in=None,
        tokens_out=None,
        telegram_message_id=None,
        created_at=FrozenClock().now(),
    )
    assert record.content_chars == len(record.content)
    assert SessionKey(chat_id=1, thread_id=0, persona_slug="assistant").thread_id == 0
    assert isinstance(SequentialIds().new(IdKind.SESSION), str)
    assert build_settings(tmp_path).database.path.name == "unsloth_remote.db"
