"""Integration tests: SQLite repository + FileMediaStore + egress + fake uploader."""

from __future__ import annotations

import hashlib
import io
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import fixture_builders as fb
import pytest
from media_support import (
    OWNER_CHAT_ID,
    START,
    build_settings,
    media_env,
    new_clock,
    open_database,
)

from unsloth_remote.config import GatewaySettings
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.media.egress import MediaArtifactEgress
from unsloth_remote.media.store import FileMediaStore
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import (
    ArtifactState,
    EgressHandle,
    MediaIngestRequest,
    Origin,
    UploadReceipt,
)
from unsloth_remote.storage import Database

pytestmark = pytest.mark.integration

ORIGIN = Origin(
    module="media",
    corr_id="corr_fedcba9876543210",
    received_at=datetime(2026, 12, 12, 12, 0, tzinfo=UTC),
)


class IntegrationUploader:
    """Deterministic in-memory uploader that reads the verified handle."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def upload(
        self,
        chat_id: int,
        handle: EgressHandle,
        *,
        caption: str | None,
        filename: str,
        mime: str,
        deadline_s: float,
    ) -> UploadReceipt:
        payload = handle.stream.read()
        self.calls.append(
            {
                "chat_id": chat_id,
                "filename": filename,
                "mime": mime,
                "caption": caption,
                "deadline_s": deadline_s,
                "payload": payload,
            }
        )
        return UploadReceipt(
            ok=True,
            telegram_message_id=9000 + len(self.calls),
            error_code=None,
            retry_after_s=None,
        )


def _request(data: bytes, *, declared_name: str | None = None) -> MediaIngestRequest:
    return MediaIngestRequest(
        owner_chat_id=OWNER_CHAT_ID,
        declared_name=declared_name,
        declared_mime=None,
        declared_size_bytes=None,
        source_update_id=None,
        stream=io.BytesIO(data),
        origin=ORIGIN,
    )


async def test_ingest_then_send_then_sweep_end_to_end(tmp_path: Path):
    data = fb.tiny_png()
    uploader = IntegrationUploader()
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(
            _request(data, declared_name="holiday.CON.png"), origin=ORIGIN
        )
        assert record.state is ArtifactState.ready
        assert record.detected_mime == "image/png"
        assert record.sha256 == hashlib.sha256(data).hexdigest()

        egress = MediaArtifactEgress(
            store=env.store,
            uploader=uploader,
            clock=env.clock,
            ids=env.ids,
            settings=env.settings,
            repository=env.database.media,
        )
        first = await egress.send(record.artifact_id, OWNER_CHAT_ID, "caption", 30.0)
        assert first.ok is True and first.status == "delivered"
        assert first.telegram_message_id == 9001
        second = await egress.send(record.artifact_id, OWNER_CHAT_ID, "caption", 30.0)
        assert second.send_id == first.send_id
        assert len(uploader.calls) == 1
        assert uploader.calls[0]["payload"] == data
        assert uploader.calls[0]["filename"] == f"{record.artifact_id}.png"

        # The delivered artifact has no pending ref; expiry deletes it.
        env.clock.advance(169 * 3600)
        report = await env.store.sweep(env.clock.now())
        assert report.deleted == 1
        assert await env.store.get(record.artifact_id, OWNER_CHAT_ID) is None
        row = await env.database.media.get(record.artifact_id)
        assert row is not None and row.state == "deleted"
        send_records = await env.database.media.list_sends(record.artifact_id)
        assert send_records == ()  # expired dedupe row swept


async def test_send_dedupe_survives_database_restart(tmp_path: Path):
    data = fb.tiny_pdf()
    settings = build_settings(tmp_path)
    uploader = IntegrationUploader()

    clock = new_clock()
    ids = SequenceIdGenerator()
    database = await open_database(settings, clock, ids, cwd=tmp_path)
    try:
        store = FileMediaStore(
            settings=settings, repository=database.media, clock=clock, ids=ids, cwd=tmp_path
        )
        record = await store.ingest(_request(data), origin=ORIGIN)
        egress = MediaArtifactEgress(
            store=store,
            uploader=uploader,
            clock=clock,
            ids=ids,
            settings=settings,
            repository=database.media,
        )
        first = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 30.0)
        assert first.ok is True
        assert len(uploader.calls) == 1
    finally:
        await database.aclose(checkpoint=False)

    # Reopen the same database; a fresh id sequence must still dedupe the live send.
    clock2 = new_clock(START)
    ids2 = SequenceIdGenerator(start=99)
    database2: Database = await open_database(settings, clock2, ids2, cwd=tmp_path)
    try:
        store2 = FileMediaStore(
            settings=settings, repository=database2.media, clock=clock2, ids=ids2, cwd=tmp_path
        )
        egress2 = MediaArtifactEgress(
            store=store2,
            uploader=uploader,
            clock=clock2,
            ids=ids2,
            settings=settings,
            repository=database2.media,
        )
        second = await egress2.send(record.artifact_id, OWNER_CHAT_ID, None, 30.0)
        assert second.ok is True
        assert second.send_id == first.send_id
        assert len(uploader.calls) == 1
    finally:
        await database2.aclose(checkpoint=False)


async def test_zip_bomb_ingest_leaves_no_rows_or_files(tmp_path: Path):
    async with media_env(tmp_path) as env:
        with pytest.raises(UnslothRemoteError) as excinfo:
            await env.store.ingest(_request(fb.zip_ratio_bomb()), origin=ORIGIN)
        assert excinfo.value.code == "media_quarantined"
        assert (
            await env.database.media.find_by_digest(
                sha256=hashlib.sha256(fb.zip_ratio_bomb()).hexdigest(),
                size_bytes=len(fb.zip_ratio_bomb()),
            )
            == ()
        )
        assert list(env.store.layout.incoming.iterdir()) == []
        # temp root must be clean too
        assert list(env.store.layout.tmp_root.iterdir()) == []


async def test_ingest_owner_isolation_with_database(tmp_path: Path):
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(_request(fb.tiny_wav()), origin=ORIGIN)
        row = await env.database.media.get(record.artifact_id)
        assert row is not None and row.owner_chat_id == OWNER_CHAT_ID
        assert await env.store.get(record.artifact_id, OWNER_CHAT_ID + 1) is None
        uploader = IntegrationUploader()
        egress = MediaArtifactEgress(
            store=env.store,
            uploader=uploader,
            clock=env.clock,
            ids=env.ids,
            settings=env.settings,
            repository=env.database.media,
        )
        receipt = await egress.send(record.artifact_id, OWNER_CHAT_ID + 1, None, 30.0)
        assert receipt.ok is False
        assert receipt.error_code == "artifact_missing"
        assert uploader.calls == []


async def test_ingest_ttl_and_reference_hold_with_gateway_settings(tmp_path: Path):
    gateway = GatewaySettings(artifact_dedupe_window_s=86400)
    async with media_env(tmp_path, media_overrides={"artifact_ttl_h": 1}, gateway=gateway) as env:
        record = await env.store.ingest(_request(fb.tiny_mp4()), origin=ORIGIN)
        reservation = await env.database.media.reserve_send(
            artifact_id=record.artifact_id,
            owner_chat_id=OWNER_CHAT_ID,
            now=int(env.clock.now().timestamp()),
            dedupe_window_s=86400,
        )
        env.clock.advance(3601)
        report = await env.store.sweep(env.clock.now())
        assert report.deleted == 0
        assert report.skipped_referenced == 1
        assert await env.database.media.mark_send_failed(
            reservation.send_id, error_code="telegram_unavailable"
        )
        report = await env.store.sweep(env.clock.now())
        assert report.deleted == 1
