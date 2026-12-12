"""Media tests: artifact metadata, SHA-256 fields, send dedupe, ref counting, sweep."""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.ports import IdKind
from unsloth_remote.storage import Database
from unsloth_remote.storage.records import MediaFileDraft

pytestmark = pytest.mark.unit

OWNER = 4242


async def _artifact(database: Database, clock, **overrides) -> str:
    """Register an artifact with frozen defaults plus any override."""
    artifact_id = str(overrides.pop("artifact_id", database.new_id(IdKind.ARTIFACT)))
    draft = MediaFileDraft(
        artifact_id=artifact_id,
        sha256=str(overrides.pop("sha256", "d" * 64)),
        size_bytes=int(overrides.pop("size_bytes", 1234)),
        detected_mime=str(overrides.pop("detected_mime", "image/png")),
        kind=str(overrides.pop("kind", "image")),
        rel_path=str(overrides.pop("rel_path", "2026/12/12/placeholder.png")),
        owner_chat_id=int(overrides.pop("owner_chat_id", OWNER)),
        direction=str(overrides.pop("direction", "ingress")),
        created_at=int(overrides.pop("created_at", clock.epoch())),
        **overrides,
    )
    record = await database.media.create(draft)
    assert record.artifact_id == artifact_id
    return artifact_id


async def test_create_stores_metadata_only(database: Database, clock) -> None:
    """A media row holds ids, digests, sizes and MIME strings — never bytes."""
    artifact_id = await _artifact(database, clock)
    record = await database.media.get(artifact_id)
    assert record is not None
    assert record.state == "ingesting"
    assert record.ref_count == 0
    assert record.sha256 == "d" * 64
    assert record.size_bytes == 1234
    assert record.detected_mime == "image/png"
    assert record.failure_code is None


async def test_mark_ready_is_a_one_way_transition(database: Database, clock) -> None:
    """``ingesting`` → ``ready`` happens once; a quarantined row is never revived."""
    artifact_id = await _artifact(database, clock)
    assert await database.media.mark_ready(
        artifact_id,
        detected_mime="image/png",
        sha256="e" * 64,
        size_bytes=4321,
        expires_at=clock.epoch() + 3600,
    )
    assert not await database.media.mark_ready(
        artifact_id,
        detected_mime="image/png",
        sha256="e" * 64,
        size_bytes=4321,
        expires_at=clock.epoch() + 7200,
    )
    record = await database.media.get(artifact_id)
    assert record is not None
    assert record.state == "ready"
    assert record.size_bytes == 4321
    assert record.expires_at == clock.epoch() + 3600


async def test_quarantine_records_the_failure_code(database: Database, clock) -> None:
    """A rejected artifact is quarantined with a §4.4.2 code and cannot be promoted."""
    artifact_id = await _artifact(database, clock)
    assert await database.media.quarantine(artifact_id, failure_code="media_type_rejected")
    assert not await database.media.mark_ready(
        artifact_id,
        detected_mime="image/png",
        sha256="e" * 64,
        size_bytes=1,
        expires_at=1,
    )
    record = await database.media.get(artifact_id)
    assert record is not None
    assert record.state == "quarantined"
    assert record.failure_code == "media_type_rejected"


async def test_invalid_enum_is_rejected_by_the_check(database: Database, clock) -> None:
    """The CHECK constraint, not just Python, refuses an unknown kind."""
    draft = MediaFileDraft(
        artifact_id=str(database.new_id(IdKind.ARTIFACT)),
        sha256="f" * 64,
        size_bytes=1,
        detected_mime="application/octet-stream",
        kind="executable",
        rel_path="2026/12/12/x.bin",
        owner_chat_id=OWNER,
        direction="ingress",
        created_at=clock.epoch(),
    )
    with pytest.raises(UnslothRemoteError) as excinfo:
        await database.media.create(draft)
    assert excinfo.value.code == "storage_constraint"


async def test_malformed_artifact_id_is_rejected(database: Database, clock) -> None:
    """An artifact id outside §4.8.2 never reaches a primary key."""
    with pytest.raises(ValueError):
        await _artifact(database, clock, artifact_id="art_short")


async def test_find_by_digest_and_window(database: Database, clock) -> None:
    """Inbound dedupe looks up ``(sha256, size)`` inside the caller's window."""
    first = await _artifact(database, clock, sha256="1" * 64, size_bytes=10)
    clock.advance(60)
    second = await _artifact(database, clock, sha256="1" * 64, size_bytes=10)
    assert await database.media.find_by_digest(sha256="1" * 64, size_bytes=10) != ()
    recent = await database.media.find_by_digest(
        sha256="1" * 64, size_bytes=10, since=clock.epoch() - 30
    )
    assert [record.artifact_id for record in recent] == [second]
    assert first != second


async def test_send_reservation_dedupes_a_live_row(database: Database, clock) -> None:
    """One live ``(artifact, chat)`` row returns the same ``send_id`` (§3.15)."""
    artifact_id = await _artifact(database, clock, state="ready", expires_at=clock.epoch() + 600)
    first = await database.media.reserve_send(
        artifact_id=artifact_id,
        owner_chat_id=OWNER,
        now=clock.epoch(),
        dedupe_window_s=600,
        caption_sha256="9" * 64,
        caption_chars=12,
    )
    second = await database.media.reserve_send(
        artifact_id=artifact_id,
        owner_chat_id=OWNER,
        now=clock.epoch() + 1,
        dedupe_window_s=600,
    )
    assert first.deduplicated is False
    assert second.deduplicated is True
    assert second.send_id == first.send_id
    record = await database.media.get(artifact_id)
    assert record is not None
    assert record.ref_count == 1


async def test_failed_send_allows_a_retry_with_the_same_id(database: Database, clock) -> None:
    """A ``failed`` row never suppresses a retry and the retry reuses the id (§3.7.5)."""
    artifact_id = await _artifact(database, clock, state="ready", expires_at=clock.epoch() + 600)
    reservation = await database.media.reserve_send(
        artifact_id=artifact_id,
        owner_chat_id=OWNER,
        now=clock.epoch(),
        dedupe_window_s=600,
    )
    assert await database.media.mark_send_failed(
        reservation.send_id, error_code="telegram_rejected"
    )
    record = await database.media.get(artifact_id)
    assert record is not None
    assert record.ref_count == 0

    retry = await database.media.reserve_send(
        artifact_id=artifact_id,
        owner_chat_id=OWNER,
        now=clock.epoch() + 5,
        dedupe_window_s=600,
    )
    assert retry.deduplicated is False
    assert retry.send_id != reservation.send_id  # a fresh record, same artifact
    assert (
        await database.media.requeue_send(retry.send_id, now=clock.epoch() + 6, dedupe_window_s=600)
        is False
    )  # a queued row is not requeued
    assert await database.media.mark_send_failed(retry.send_id, error_code="telegram_unavailable")
    assert await database.media.requeue_send(
        retry.send_id, now=clock.epoch() + 7, dedupe_window_s=600
    )
    requeued = await database.media.get_send(retry.send_id)
    assert requeued is not None
    assert requeued.status == "queued"
    assert requeued.attempts == 3  # reserve, fail, requeue


async def test_delivered_send_releases_the_reference(database: Database, clock) -> None:
    """A completed upload clears ``ref_count`` and stamps ``last_sent_at``."""
    artifact_id = await _artifact(database, clock, state="ready", expires_at=clock.epoch() + 600)
    reservation = await database.media.reserve_send(
        artifact_id=artifact_id,
        owner_chat_id=OWNER,
        now=clock.epoch(),
        dedupe_window_s=600,
    )
    assert await database.media.mark_send_delivered(
        reservation.send_id, telegram_message_id=99, now=clock.epoch() + 2
    )
    send = await database.media.get_send(reservation.send_id)
    assert send is not None
    assert send.status == "delivered"
    assert send.telegram_message_id == 99
    assert send.delivered_at == clock.epoch() + 2
    record = await database.media.get(artifact_id)
    assert record is not None
    assert record.ref_count == 0
    assert record.last_sent_at == clock.epoch() + 2
    # A delivered row still dedupes inside its window.
    again = await database.media.reserve_send(
        artifact_id=artifact_id,
        owner_chat_id=OWNER,
        now=clock.epoch() + 3,
        dedupe_window_s=600,
    )
    assert again.deduplicated is True


async def test_referenced_artifacts_are_not_cleanup_candidates(database: Database, clock) -> None:
    """An artifact with a pending send is never swept (MC-11)."""
    artifact_id = await _artifact(database, clock, state="ready", expires_at=clock.epoch() + 10)
    reservation = await database.media.reserve_send(
        artifact_id=artifact_id,
        owner_chat_id=OWNER,
        now=clock.epoch(),
        dedupe_window_s=600,
    )
    clock.advance(20)
    assert await database.media.cleanup_candidates(now=clock.epoch(), limit=10) == ()
    await database.media.mark_send_delivered(
        reservation.send_id, telegram_message_id=1, now=clock.epoch()
    )
    candidates = await database.media.cleanup_candidates(now=clock.epoch(), limit=10)
    assert [record.artifact_id for record in candidates] == [artifact_id]


async def test_ref_count_never_goes_negative(database: Database, clock) -> None:
    """``release_ref`` is guarded, so a double release cannot underflow."""
    artifact_id = await _artifact(database, clock)
    assert await database.media.bump_ref(artifact_id) == 1
    assert await database.media.release_ref(artifact_id) == 0
    assert await database.media.release_ref(artifact_id) == 0


async def test_ref_count_is_recomputed_from_queued_sends(database: Database, clock) -> None:
    """A stale reference is cleared at startup (§4.6.3 row 8, MC-11)."""
    artifact_id = await _artifact(database, clock, state="ready", expires_at=clock.epoch() + 600)
    await database.media.bump_ref(artifact_id)
    await database.media.bump_ref(artifact_id)
    assert await database.media.reconcile_refs(now=clock.epoch()) == 1
    record = await database.media.get(artifact_id)
    assert record is not None
    assert record.ref_count == 0
    assert await database.media.reconcile_refs(now=clock.epoch()) == 0


async def test_send_requires_an_existing_artifact(database: Database, clock) -> None:
    """The FK is the authority: a send record can never name a missing artifact."""
    with pytest.raises(UnslothRemoteError) as excinfo:
        await database.media.reserve_send(
            artifact_id="art_" + "z" * 22,
            owner_chat_id=OWNER,
            now=clock.epoch(),
            dedupe_window_s=600,
        )
    assert excinfo.value.code == "storage_constraint"


async def test_artifact_with_send_history_is_restricted(database: Database, clock) -> None:
    """``media_sends`` uses ``ON DELETE RESTRICT``: history blocks a hard delete."""
    artifact_id = await _artifact(database, clock, state="ready", expires_at=clock.epoch() + 600)
    await database.media.reserve_send(
        artifact_id=artifact_id,
        owner_chat_id=OWNER,
        now=clock.epoch(),
        dedupe_window_s=600,
    )

    def _delete(conn: sa.Connection) -> None:
        conn.execute(
            sa.text("DELETE FROM media_files WHERE artifact_id = :id"), {"id": artifact_id}
        )

    with pytest.raises(UnslothRemoteError) as excinfo:
        await database.write(_delete)
    assert excinfo.value.code == "storage_constraint"


async def test_send_sweep_and_artifact_state(database: Database, clock) -> None:
    """Expired send rows are swept; the artifact row is only marked deleted."""
    artifact_id = await _artifact(database, clock, state="ready", expires_at=clock.epoch() + 600)
    reservation = await database.media.reserve_send(
        artifact_id=artifact_id,
        owner_chat_id=OWNER,
        now=clock.epoch(),
        dedupe_window_s=10,
    )
    clock.advance(11)
    assert await database.media.sweep_expired_sends(now=clock.epoch()) == 1
    assert await database.media.get_send(reservation.send_id) is None
    assert await database.media.mark_deleted(artifact_id) is True
    record = await database.media.get(artifact_id)
    assert record is not None
    assert record.state == "deleted"
    assert await database.media.list_sends(artifact_id) == ()


async def test_queued_sends_become_failed_on_restart(database: Database, clock) -> None:
    """§4.6.3 row 5: a queued send cannot claim to be in flight after a restart."""
    artifact_id = await _artifact(database, clock, state="ready", expires_at=clock.epoch() + 600)
    reservation = await database.media.reserve_send(
        artifact_id=artifact_id,
        owner_chat_id=OWNER,
        now=clock.epoch(),
        dedupe_window_s=600,
    )
    assert await database.media.fail_queued_sends() == 1
    send = await database.media.get_send(reservation.send_id)
    assert send is not None
    assert send.status == "failed"
    assert send.last_error_code == "restart"
