"""Integration: workspace resolver + FileMediaStore + egress + fake uploader."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import fixture_builders as fb
import pytest
from media_support import OWNER_CHAT_ID, media_env

from unsloth_remote.media.egress import MediaArtifactEgress
from unsloth_remote.media.workspace import WorkspaceFileIngress
from unsloth_remote.ports import EgressHandle, UploadReceipt

pytestmark = pytest.mark.integration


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


async def test_workspace_ingest_then_send_end_to_end(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    data = fb.tiny_pdf()
    source = root / "report.pdf"
    source.write_bytes(data)
    uploader = IntegrationUploader()

    async with media_env(tmp_path) as env:
        ingress = WorkspaceFileIngress(
            roots=[root],
            store=env.store,
            settings=env.settings,
            owner_chat_id=OWNER_CHAT_ID,
        )
        record = await ingress.ingest("report.pdf")
        assert record.detected_mime == "application/pdf"
        assert record.sha256 == hashlib.sha256(data).hexdigest()
        assert record.size_bytes == len(data)
        assert await env.store.get(record.artifact_id, OWNER_CHAT_ID) is not None
        assert await env.store.get(record.artifact_id, 999) is None

        egress = MediaArtifactEgress(
            store=env.store,
            uploader=uploader,
            clock=env.clock,
            ids=env.ids,
            settings=env.settings,
            repository=env.database.media,
        )
        receipt = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 30.0)
        assert receipt.ok is True
        assert receipt.status == "delivered"
        assert len(uploader.calls) == 1
        assert uploader.calls[0]["payload"] == data
        assert uploader.calls[0]["filename"] == f"{record.artifact_id}.pdf"
        assert uploader.calls[0]["mime"] == "application/pdf"
