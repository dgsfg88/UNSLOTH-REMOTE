"""Artifact egress tests with an injected fake uploader (no real Telegram)."""

from __future__ import annotations

import hashlib
import io
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import fixture_builders as fb
import pytest
from media_support import OWNER_CHAT_ID, MediaEnv, media_env

from unsloth_remote.config import GatewaySettings, MediaSettings
from unsloth_remote.media.egress import (
    TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES,
    MediaArtifactEgress,
)
from unsloth_remote.ports import (
    EgressHandle,
    MediaIngestRequest,
    MediaKind,
    Origin,
    SendReceipt,
    UploadReceipt,
)

pytestmark = pytest.mark.unit

ORIGIN = Origin(
    module="media",
    corr_id="corr_0123456789abcdef",
    received_at=datetime(2026, 12, 12, 12, 0, tzinfo=UTC),
)


class FakeUploader:
    """Records uploads and returns a scripted receipt; never touches the network."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.receipts: list[UploadReceipt] = []
        self.raise_next: BaseException | None = None

    def queue(self, receipt: UploadReceipt) -> None:
        self.receipts.append(receipt)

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
        if self.raise_next is not None:
            exc = self.raise_next
            self.raise_next = None
            raise exc
        data = handle.stream.read()
        self.calls.append(
            {
                "chat_id": chat_id,
                "artifact_id": handle.artifact_id,
                "filename": filename,
                "mime": mime,
                "caption": caption,
                "deadline_s": deadline_s,
                "bytes": data,
                "size_bytes": handle.size_bytes,
                "sha256": handle.sha256,
                "has_path": hasattr(handle, "path"),
            }
        )
        if self.receipts:
            return self.receipts.pop(0)
        return UploadReceipt(ok=True, telegram_message_id=7001, error_code=None, retry_after_s=None)


def _request(data: bytes, owner: int = OWNER_CHAT_ID) -> MediaIngestRequest:
    return MediaIngestRequest(
        owner_chat_id=owner,
        declared_name=None,
        declared_mime=None,
        declared_size_bytes=None,
        source_update_id=None,
        stream=io.BytesIO(data),
        origin=ORIGIN,
    )


def _egress(
    env: MediaEnv,
    uploader: FakeUploader,
    *,
    with_repository: bool = True,
    settings_override: tuple[MediaSettings, GatewaySettings] | None = None,
) -> MediaArtifactEgress:
    settings = env.settings
    if settings_override is not None:
        media_settings_obj, gateway_settings = settings_override
        settings = env.settings.model_copy(
            update={"media": media_settings_obj, "gateway": gateway_settings}
        )
    return MediaArtifactEgress(
        store=env.store,
        uploader=uploader,
        clock=env.clock,
        ids=env.ids,
        settings=settings,
        repository=env.database.media if with_repository else None,
    )


async def test_send_file_valid_artifact_delivers_once(tmp_path: Path):
    data = fb.tiny_png()
    uploader = FakeUploader()
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(_request(data), origin=ORIGIN)
        egress = _egress(env, uploader)
        receipt = await egress.send(record.artifact_id, OWNER_CHAT_ID, "a caption", 60.0)
        assert receipt.ok is True
        assert receipt.status == "delivered"
        assert receipt.send_id.startswith("snd_")
        assert receipt.telegram_message_id == 7001
        assert receipt.error_code is None
        assert receipt.size_bytes == len(data)
        assert receipt.sha256 == hashlib.sha256(data).hexdigest()
        assert receipt.kind is MediaKind.image
        assert len(uploader.calls) == 1
        call = uploader.calls[0]
        assert call["chat_id"] == OWNER_CHAT_ID
        assert call["filename"] == f"{record.artifact_id}.png"
        assert call["mime"] == "image/png"
        assert call["caption"] == "a caption"
        assert call["bytes"] == data
        assert call["has_path"] is False


async def test_send_file_invalid_id_has_zero_store_or_fs_access(tmp_path: Path):
    uploader = FakeUploader()
    async with media_env(tmp_path) as env:
        egress = _egress(env, uploader)

        def boom(*_args, **_kwargs):
            raise AssertionError("store must not be called for a malformed id")

        env.store.get = boom  # type: ignore[method-assign]
        env.store.open_for_egress = boom  # type: ignore[method-assign]
        receipt = await egress.send("../escape.png", OWNER_CHAT_ID, None, 60.0)
        assert receipt.ok is False
        assert receipt.error_code == "invalid_argument"
        assert receipt.send_id.startswith("snd_")
        assert receipt.size_bytes is None and receipt.sha256 is None and receipt.kind is None
        assert uploader.calls == []


async def test_send_file_missing_or_foreign_artifact_fails_closed(tmp_path: Path):
    uploader = FakeUploader()
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        egress = _egress(env, uploader)
        missing = await egress.send("art_aaaaaaaaaaaaaaaaaaaaaa", OWNER_CHAT_ID, None, 60.0)
        assert missing.ok is False and missing.error_code == "artifact_missing"
        foreign = await egress.send(record.artifact_id, OWNER_CHAT_ID + 1, None, 60.0)
        assert foreign.ok is False and foreign.error_code == "artifact_missing"
        assert uploader.calls == []


async def test_send_file_oversized_artifact_refused(tmp_path: Path):
    uploader = FakeUploader()
    async with media_env(tmp_path) as env:
        # Ingest with default caps, then send through settings with a 5-byte upload cap.
        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        tiny_upload = env.settings.media.model_copy(update={"max_upload_bytes": 5})
        egress = _egress(
            env,
            uploader,
            settings_override=(tiny_upload, env.settings.gateway),
        )
        receipt = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 60.0)
        assert receipt.ok is False
        assert receipt.error_code == "artifact_too_large"
        assert receipt.size_bytes == record.size_bytes
        assert uploader.calls == []


async def test_send_file_checksum_mismatch_sends_nothing(tmp_path: Path):
    uploader = FakeUploader()
    async with media_env(tmp_path) as env:
        data = fb.tiny_png()
        record = await env.store.ingest(_request(data), origin=ORIGIN)
        row = await env.database.media.get(record.artifact_id)
        assert row is not None
        path = env.store.layout.path_for_rel(row.rel_path)
        tampered = bytearray(data)
        tampered[-1] ^= 0xFF
        path.write_bytes(bytes(tampered))

        egress = _egress(env, uploader)
        receipt = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 60.0)
        assert receipt.ok is False
        assert receipt.error_code == "artifact_checksum_mismatch"
        assert uploader.calls == []


async def test_send_file_quarantined_artifact_refused(tmp_path: Path):
    uploader = FakeUploader()
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        await env.store.quarantine(record.artifact_id, "media_type_rejected")
        egress = _egress(env, uploader)
        receipt = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 60.0)
        assert receipt.ok is False
        assert receipt.error_code == "artifact_missing"
        assert uploader.calls == []


async def test_send_file_dedupes_same_artifact_and_chat(tmp_path: Path):
    uploader = FakeUploader()
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        egress = _egress(env, uploader)
        first = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 60.0)
        second = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 60.0)
        assert first.ok is True and second.ok is True
        assert second.send_id == first.send_id
        assert second.status == "delivered"
        assert len(uploader.calls) == 1
        sends = await env.database.media.list_sends(record.artifact_id)
        assert len(sends) == 1
        assert sends[0].status == "delivered"
        assert sends[0].telegram_message_id == 7001


async def test_send_file_failed_send_retry_reuses_send_id(tmp_path: Path):
    uploader = FakeUploader()
    uploader.queue(
        UploadReceipt(
            ok=False,
            telegram_message_id=None,
            error_code="telegram_unavailable",
            retry_after_s=5,
        )
    )
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        egress = _egress(env, uploader)
        failed = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 60.0)
        assert failed.ok is False
        assert failed.error_code == "telegram_unavailable"
        assert failed.retry_after_s == 5
        sends = await env.database.media.list_sends(record.artifact_id)
        assert sends[0].status == "failed"
        assert sends[0].last_error_code == "telegram_unavailable"

        retried = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 60.0)
        assert retried.ok is True
        assert retried.send_id == failed.send_id
        assert len(uploader.calls) == 2
        sends = await env.database.media.list_sends(record.artifact_id)
        assert len(sends) == 1
        assert sends[0].status == "delivered"


async def test_send_file_telegram_rejected_is_terminal_and_returned(
    tmp_path: Path,
):
    uploader = FakeUploader()
    uploader.queue(
        UploadReceipt(
            ok=False, telegram_message_id=None, error_code="telegram_rejected", retry_after_s=None
        )
    )
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        egress = _egress(env, uploader)
        receipt = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 60.0)
        assert isinstance(receipt, SendReceipt)
        assert receipt.ok is False
        assert receipt.error_code == "telegram_rejected"


async def test_send_file_uploader_exception_becomes_internal_receipt(tmp_path: Path):
    uploader = FakeUploader()
    uploader.raise_next = RuntimeError("uploader exploded")
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        egress = _egress(env, uploader)
        receipt = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 60.0)
        assert receipt.ok is False
        assert receipt.error_code == "internal"
        sends = await env.database.media.list_sends(record.artifact_id)
        assert sends[0].status == "failed"


async def test_send_file_without_repository_still_works(tmp_path: Path):
    uploader = FakeUploader()
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        egress = _egress(env, uploader, with_repository=False)
        receipt = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 60.0)
        assert receipt.ok is True
        assert receipt.status == "delivered"
        assert len(uploader.calls) == 1


async def test_send_file_refuses_disallowed_stored_mime(tmp_path: Path):
    uploader = FakeUploader()
    async with media_env(tmp_path) as env:
        # Register a ready row whose stored MIME is outside the egress allowlist.
        from unsloth_remote.storage.records import MediaFileDraft

        artifact_id = "art_yyyyyyyyyyyyyyyyyyyyyy"
        draft = MediaFileDraft(
            artifact_id=artifact_id,
            sha256="b" * 64,
            size_bytes=3,
            detected_mime="application/octet-stream",
            kind="other",
            rel_path="incoming/2026/12/12/x.bin",
            owner_chat_id=OWNER_CHAT_ID,
            direction="ingress",
            created_at=int(env.clock.now().timestamp()),
            state="ready",
        )
        await env.database.media.create(draft)
        assert await env.store.get(artifact_id, OWNER_CHAT_ID) is not None
        egress = _egress(env, uploader)
        receipt = await egress.send(artifact_id, OWNER_CHAT_ID, None, 60.0)
        assert receipt.ok is False
        assert receipt.error_code == "media_type_rejected"
        assert uploader.calls == []


async def test_upload_limit_combines_settings_and_telegram_ceiling(tmp_path: Path):
    uploader = FakeUploader()
    async with media_env(tmp_path) as env:
        egress = _egress(env, uploader)
        assert egress.effective_upload_limit_bytes() <= TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES
        gateway = GatewaySettings(max_artifact_bytes=1234)
        egress_small = _egress(
            env,
            uploader,
            settings_override=(env.settings.media, gateway),
        )
        assert egress_small.effective_upload_limit_bytes() == 1234


def test_egress_never_touches_unsloth_remote_telegram_module():
    # Structural guard: media must not import telegram or execute input (G-3).
    import unsloth_remote.media.egress as egress_module
    import unsloth_remote.media.store as store_module
    import unsloth_remote.media.validators as validators_module

    for module in (egress_module, store_module, validators_module):
        source = Path(module.__file__ or "").read_text(encoding="utf-8")
        assert "import telegram" not in source
        assert "unsloth_remote.telegram" not in source
        assert "python_telegram" not in source
        assert "import subprocess" not in source
        assert "os.system(" not in source
        assert "shell=True" not in source
        assert "eval(" not in source
        assert "exec(" not in source
