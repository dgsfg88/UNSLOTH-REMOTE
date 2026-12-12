"""Restart persistence: every core row survives a close/reopen; migrations are idempotent.

Acceptance criterion 2 of task P2-6. The tests use the real SQLite engine, the real
migrations and the real repositories; only the clock, the id generator and the directory
are injected (``INTERFACES.md`` §4.6, §4.8.1/§4.8.2).
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from core_support import (
    TABLE_NAMES,
    build_settings,
    count_rows,
    make_runtime,
    open_database,
    schema_objects,
    table_columns,
)

from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import (
    AuditRecord,
    IdKind,
    MessageRecord,
    Outcome,
    SessionKey,
)
from unsloth_remote.storage import (
    INDEX_NAMES,
    SCHEMA_VERSION,
    TRIGGER_NAMES,
    Database,
    MediaFileDraft,
    apply_migrations,
)
from unsloth_remote.storage.records import EventRecord

pytestmark = pytest.mark.integration


async def _seed(database: Database, clock: ManualClock, ids: SequenceIdGenerator) -> dict[str, str]:
    """Write one row of every core kind and return the ids a reopen must find."""
    now = clock.epoch()

    persona = await database.personas.upsert(
        slug="assistant",
        display_name="Assistant",
        system_prompt="You are a careful local assistant.",
        params={"temperature": 0.2},
        enabled=True,
        is_default=True,
        now=now,
    )
    user = await database.users.upsert(555, chat_id=555, role="owner", now=now)
    session = await database.sessions.get_or_create(
        SessionKey(chat_id=555, thread_id=0, persona_slug="assistant")
    )

    user_message = await _append_message(database, ids, session.session_id, clock, "user", "hello")
    clock.advance(1)
    await _append_message(database, ids, session.session_id, clock, "assistant", "hi there")

    approval = await database.approvals.create(
        action_fingerprint="fp-" + "a" * 60,
        action="delete checkpoint",
        summary="Remove the checkpoint file",
        details=None,
        risk="medium",
        owner_chat_id=555,
        card_sha256="b" * 64,
        card_chars=120,
        now=clock.epoch(),
        ttl_s=900,
        replay_window_s=300,
        max_joiners=8,
        task_id="task-1",
    )
    assert approval.record is not None
    await database.approvals.decide(
        approval.record.approval_id,
        decision="approved",
        decided_by=555,
        now=clock.epoch(),
    )

    clock.advance(1)
    question = await database.questions.create(
        question="Deploy to the local GPU now?",
        options=["yes", "no"],
        allow_free_text=False,
        owner_chat_id=555,
        card_sha256="c" * 64,
        card_chars=80,
        now=clock.epoch(),
        ttl_s=900,
    )
    await database.questions.answer(
        question.question_id,
        text=None,
        choice_index=0,
        choice_text="yes",
        decided_by=555,
        now=clock.epoch(),
    )

    clock.advance(1)
    artifact = await database.media.create(
        MediaFileDraft(
            artifact_id=ids.new(IdKind.ARTIFACT),
            sha256="d" * 64,
            size_bytes=2048,
            detected_mime="image/png",
            kind="image",
            rel_path="media/2026/12/photo.png",
            owner_chat_id=555,
            direction="ingress",
            created_at=clock.epoch(),
        )
    )
    await database.media.mark_ready(
        artifact.artifact_id,
        detected_mime="image/png",
        sha256="d" * 64,
        size_bytes=2048,
        expires_at=clock.epoch() + 3600,
    )
    send = await database.media.reserve_send(
        artifact_id=artifact.artifact_id,
        owner_chat_id=555,
        now=clock.epoch(),
        dedupe_window_s=600,
        caption_sha256="e" * 64,
        caption_chars=7,
    )

    notification = await database.notifications.reserve(
        owner_chat_id=555,
        level="info",
        body_sha256="f" * 64,
        body_chars=12,
        now=clock.epoch(),
        dedupe_window_s=600,
        dedupe_key="job-started",
        task_id="task-1",
    )
    await database.notifications.mark_delivered(
        notification.notification_id, telegram_message_id=77, now=clock.epoch()
    )

    await database.settings_kv.set(
        "studio.versions", {"studio": "0.1.933-beta", "probed": 1}, now=clock.epoch()
    )

    audit = await database.audit.append(
        AuditRecord(
            audit_id=ids.new(IdKind.AUDIT),
            ts_ms=clock.epoch() * 1000,
            event="gateway.approval_decided",
            severity="info",
            origin_module="mcp",
            corr_id="corr_0123456789abcdef",
            tool="request_approval",
            token_id="tok_000000000001",
            mcp_session_id="urms_" + "0" * 32,
            task_id="task-1",
            approval_id=approval.record.approval_id,
            question_id=None,
            notification_id=None,
            artifact_id=None,
            send_id=None,
            decision="approved",
            decided_by=555,
            outcome=Outcome.ok,
            error_code=None,
            latency_ms=12,
            args_digest="9" * 64,
            sha256=None,
            size_bytes=None,
            schema_version=SCHEMA_VERSION,
        )
    )
    assert audit is None  # append returns None by contract

    token = await database.tokens.register(
        "tok_000000000001", generation=1, source="env", now=clock.epoch()
    )

    await database.events_journal.append(
        EventRecord(
            event_id=ids.new(IdKind.EVENT),
            name="gateway.notify.requested",
            seq=1,
            occurred_at=clock.epoch(),
            corr_id="corr_0123456789abcdef",
            causation_id=None,
            origin_module="mcp",
            payload_json='{"notification_id":"ntf_0000000000000001"}',
            created_at=clock.epoch(),
        )
    )

    return {
        "persona_id": persona.persona_id,
        "user_id": str(user.user_id),
        "session_id": session.session_id,
        "user_message_id": user_message,
        "approval_id": approval.record.approval_id,
        "question_id": question.question_id,
        "artifact_id": artifact.artifact_id,
        "send_id": send.send_id,
        "notification_id": notification.notification_id,
        "token_id": token.token_id,
    }


async def _append_message(
    database: Database,
    ids: SequenceIdGenerator,
    session_id: str,
    clock: ManualClock,
    role: str,
    content: str,
) -> str:
    """Append one message through the repository and return its id."""
    message_id = ids.new(IdKind.MESSAGE)
    await database.sessions.append_message(
        MessageRecord(
            message_id=message_id,
            session_id=session_id,
            role=role,
            content=content,
            content_chars=len(content),
            artifact_ids=(),
            model_id=None,
            studio_monitor_id=None,
            tokens_in=None,
            tokens_out=None,
            telegram_message_id=None,
            created_at=clock.now(),
        )
    )
    return message_id


async def test_every_core_row_survives_a_close_and_reopen(tmp_path: Path) -> None:
    settings = build_settings(tmp_path)
    clock = ManualClock()
    ids = SequenceIdGenerator()

    first = await open_database(settings, clock, ids, cwd=tmp_path)
    seeded = await _seed(first, clock, ids)
    assert first.schema_version == SCHEMA_VERSION == 1
    await first.aclose()

    reopened = await open_database(settings, ManualClock(), SequenceIdGenerator(), cwd=tmp_path)
    try:
        assert reopened.schema_version == SCHEMA_VERSION
        audit_columns = {name for name, _ in await table_columns(reopened, "audit_logs")}
        assert "exported_at" in audit_columns

        persona = await reopened.personas.get_by_id(seeded["persona_id"])
        assert persona is not None
        assert persona.slug == "assistant"
        assert persona.system_prompt.startswith("You are")

        user = await reopened.users.get(int(seeded["user_id"]))
        assert user is not None
        assert user.role == "owner"

        session = await reopened.sessions.get(seeded["session_id"])
        assert session is not None
        assert session.message_count == 2
        assert session.persona_id == seeded["persona_id"]
        history = await reopened.sessions.history(seeded["session_id"], limit=10)
        assert [(message.role, message.content) for message in history] == [
            ("user", "hello"),
            ("assistant", "hi there"),
        ]
        assert history[0].message_id == seeded["user_message_id"]

        approval = await reopened.approvals.get_row(seeded["approval_id"])
        assert approval is not None
        assert approval.state == "approved"
        assert approval.decided_by == 555
        assert approval.terminal_at is not None

        question = await reopened.questions.get_row(seeded["question_id"])
        assert question is not None
        assert question.state == "answered"
        assert question.answer_choice_text == "yes"

        artifact = await reopened.media.get(seeded["artifact_id"])
        assert artifact is not None
        assert artifact.state == "ready"
        assert artifact.size_bytes == 2048
        send = await reopened.media.get_send(seeded["send_id"])
        assert send is not None
        assert send.status == "queued"
        assert send.caption_sha256 == "e" * 64

        notification = await reopened.notifications.get(seeded["notification_id"])
        assert notification is not None
        assert notification.status == "delivered"
        assert notification.telegram_message_id == 77

        assert await reopened.settings_kv.get("studio.versions") == {
            "probed": 1,
            "studio": "0.1.933-beta",
        }

        assert await reopened.audit.count_rows() == 1
        assert await reopened.audit.count_pending_export() == 1
        pending = await reopened.audit.pending_export(limit=10)
        assert len(pending) == 1
        assert pending[0].decision == "approved"
        assert pending[0].decided_by == 555

        current = await reopened.tokens.current()
        assert current is not None
        assert current.token_id == seeded["token_id"]
        assert current.generation == 1

        assert await reopened.events_journal.count() == 1
        tail = await reopened.events_journal.tail(limit=5)
        assert tail[0].name == "gateway.notify.requested"
    finally:
        await reopened.aclose()


async def test_migrations_are_idempotent_and_the_frozen_schema_is_complete(
    tmp_path: Path,
) -> None:
    settings = build_settings(tmp_path)
    clock = ManualClock()
    ids = SequenceIdGenerator()
    database = await open_database(settings, clock, ids, cwd=tmp_path)
    try:
        tables = set(await schema_objects(database, "table"))
        assert set(TABLE_NAMES) <= tables
        assert len(await schema_objects(database, "table")) == len(TABLE_NAMES)

        indexes = set(await schema_objects(database, "index"))
        assert set(INDEX_NAMES) <= indexes

        triggers = set(await schema_objects(database, "trigger"))
        assert set(TRIGGER_NAMES) <= triggers

        recorded = await database.read(
            lambda connection: tuple(
                int(row[0])
                for row in connection.exec_driver_sql("SELECT version FROM schema_migrations")
            )
        )
        assert recorded == (1,)

        first = await database.write(
            lambda connection: apply_migrations(
                connection, now=clock.epoch(), monotonic=clock.monotonic
            )
        )
        second = await database.write(
            lambda connection: apply_migrations(
                connection, now=clock.epoch(), monotonic=clock.monotonic
            )
        )
        assert first.applied == ()
        assert first.already_applied == (1,)
        assert first.version == SCHEMA_VERSION
        assert second.applied == ()
        assert second.version == SCHEMA_VERSION
        assert await count_rows(database, "schema_migrations") == 1
    finally:
        await database.aclose()


async def test_runtime_restart_keeps_rows_and_reconciles_only_what_it_must(
    tmp_path: Path,
) -> None:
    settings = build_settings(tmp_path, rotation_grace_s=600)
    clock = ManualClock()
    ids = SequenceIdGenerator()
    first = make_runtime(settings, clock=clock, ids=ids, cwd=tmp_path)
    await first.start()
    database = first.db
    assert database is not None

    session = await database.sessions.get_or_create(
        SessionKey(chat_id=555, thread_id=0, persona_slug="assistant")
    )
    await _append_message(database, ids, session.session_id, clock, "user", "survive me")
    notification = await database.notifications.reserve(
        owner_chat_id=555,
        level="progress",
        body_sha256="1" * 64,
        body_chars=10,
        now=clock.epoch(),
        dedupe_window_s=600,
        dedupe_key="job-progress",
    )
    approval = await database.approvals.create(
        action_fingerprint="fp-" + "2" * 60,
        action="restart the training job",
        summary="Restart from the last checkpoint",
        details=None,
        risk="high",
        owner_chat_id=555,
        card_sha256="3" * 64,
        card_chars=100,
        now=clock.epoch(),
        ttl_s=900,
        replay_window_s=300,
        max_joiners=8,
    )
    assert approval.record is not None
    await first.stop()

    second_clock = ManualClock(clock.now() + timedelta(seconds=30))
    second = make_runtime(settings, clock=second_clock, ids=SequenceIdGenerator(), cwd=tmp_path)
    await second.start()
    try:
        report = second.reconcile_report
        assert report is not None
        # A queued notification can never be delivered after a restart (the outbox is
        # in-process), so it must be repaired; a still-valid approval must not be.
        assert report.notifications_failed == 1
        assert report.approvals_expired == 0
        assert "notifications.fail_queued" in report.steps
        assert "approvals.expire_due" in report.steps

        reopened = second.db
        assert reopened is not None
        record = await reopened.notifications.get(notification.notification_id)
        assert record is not None
        assert record.status == "failed"
        assert record.last_error_code == "restart"

        still_pending = await reopened.approvals.get_row(approval.record.approval_id)
        assert still_pending is not None
        assert still_pending.state == "pending"

        history = await reopened.sessions.history(session.session_id, limit=10)
        assert [message.content for message in history] == ["survive me"]
    finally:
        await second.stop()


async def test_the_settings_store_refuses_a_secret_shaped_key(
    database: Database, clock: ManualClock
) -> None:
    await database.settings_kv.set("studio.versions", {"studio": "0.1.933-beta"}, now=clock.epoch())

    for key in ("gateway_token", "telegram_bot_token", "studio_api_key", "owner_secret"):
        with pytest.raises(ValueError):
            await database.settings_kv.set(key, "must-not-be-stored", now=clock.epoch())

    stored = await database.settings_kv.get_all()
    assert stored == {"studio.versions": {"studio": "0.1.933-beta"}}
    assert await count_rows(database, "settings") == 1


async def test_a_send_record_cannot_name_a_missing_artifact(
    database: Database, clock: ManualClock
) -> None:
    with pytest.raises(UnslothRemoteError) as info:
        await database.media.reserve_send(
            artifact_id="art_" + "0" * 22,
            owner_chat_id=555,
            now=clock.epoch(),
            dedupe_window_s=600,
        )
    assert info.value.code == "storage_constraint"
    assert await count_rows(database, "media_sends") == 0


async def test_notification_dedupe_only_suppresses_a_live_row(
    database: Database, clock: ManualClock
) -> None:
    first = await database.notifications.reserve(
        owner_chat_id=555,
        level="info",
        body_sha256="a" * 64,
        body_chars=10,
        now=clock.epoch(),
        dedupe_window_s=600,
        dedupe_key="job-started",
    )
    second = await database.notifications.reserve(
        owner_chat_id=555,
        level="info",
        body_sha256="a" * 64,
        body_chars=10,
        now=clock.epoch(),
        dedupe_window_s=600,
        dedupe_key="job-started",
    )
    assert second.deduplicated is True
    assert second.notification_id == first.notification_id
    assert await count_rows(database, "notifications") == 1

    await database.notifications.mark_failed(
        first.notification_id, error_code="telegram_unavailable"
    )
    third = await database.notifications.reserve(
        owner_chat_id=555,
        level="info",
        body_sha256="a" * 64,
        body_chars=10,
        now=clock.epoch(),
        dedupe_window_s=600,
        dedupe_key="job-started",
    )
    assert third.deduplicated is False
    assert third.notification_id != first.notification_id
    assert await count_rows(database, "notifications") == 2
