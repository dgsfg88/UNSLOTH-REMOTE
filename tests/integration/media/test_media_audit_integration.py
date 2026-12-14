"""Integration: media ingest -> egress -> sweep audit hook sequence (P8-2-B1c-M)."""

from __future__ import annotations

import io
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import fixture_builders as fb
import pytest
from media_support import OWNER_CHAT_ID, media_env

from unsloth_remote.media.egress import MediaArtifactEgress
from unsloth_remote.ports import (
    EgressHandle,
    MediaIngestRequest,
    Origin,
    UploadReceipt,
)

pytestmark = pytest.mark.integration

ORIGIN = Origin(
    module="media",
    corr_id="corr_fedcba9876543210",
    received_at=datetime(2026, 12, 12, 12, 0, tzinfo=UTC),
)


class RecordingHook:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, event: str, fields: Any) -> None:
        self.events.append((event, dict(fields)))


class IntegrationUploader:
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
        handle.stream.read()
        return UploadReceipt(ok=True, telegram_message_id=9001, error_code=None, retry_after_s=None)


async def test_ingest_send_sweep_emit_audit_sequence_ids_only(tmp_path: Path):
    hook = RecordingHook()
    data = fb.tiny_png()
    async with media_env(tmp_path, audit=hook) as env:
        record = await env.store.ingest(
            MediaIngestRequest(
                owner_chat_id=OWNER_CHAT_ID,
                declared_name="SECRET/filename.png",
                declared_mime="text/html",
                declared_size_bytes=None,
                source_update_id=None,
                stream=io.BytesIO(data),
                origin=ORIGIN,
            ),
            origin=ORIGIN,
        )
        egress = MediaArtifactEgress(
            store=env.store,
            uploader=IntegrationUploader(),
            clock=env.clock,
            ids=env.ids,
            settings=env.settings,
            repository=env.database.media,
            audit=hook,
        )
        receipt = await egress.send(record.artifact_id, OWNER_CHAT_ID, "SECRET caption", 30.0)
        assert receipt.ok is True
        env.clock.advance(169 * 3600)
        report = await env.store.sweep(env.clock.now())
        assert report.deleted == 1

    assert [event for event, _ in hook.events] == [
        "media.ingested",
        "media.egress.delivered",
        "media.swept",
    ]
    rendered = repr(hook.events)
    for needle in ("SECRET", "filename.png", str(tmp_path), "IHDR"):
        assert needle not in rendered
