"""Media audit-hook tests (P8-2-B1c-M): events, ids only, failure isolation."""

from __future__ import annotations

import asyncio
import hashlib
import io
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import fixture_builders as fb
import pytest
from media_support import OWNER_CHAT_ID, MediaEnv, media_env

from unsloth_remote.config import GatewaySettings
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.media.audit import emit_media_audit
from unsloth_remote.media.egress import MediaArtifactEgress
from unsloth_remote.media.workspace import WorkspaceFileIngress
from unsloth_remote.ports import (
    EgressHandle,
    MediaIngestRequest,
    Origin,
    UploadReceipt,
)

pytestmark = pytest.mark.unit

ORIGIN = Origin(
    module="media",
    corr_id="corr_0123456789abcdef",
    received_at=datetime(2026, 12, 12, 12, 0, tzinfo=UTC),
)

_FORBIDDEN_KEYS = {
    "path",
    "rel_path",
    "filename",
    "declared_name",
    "display_name",
    "caption",
    "body",
    "data",
    "bytes",
    "content",
}


class RecordingHook:
    """Synchronous audit hook that records ``(event, fields)`` pairs."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, event: str, fields: Any) -> None:
        self.events.append((event, dict(fields)))

    def clear(self) -> None:
        self.events.clear()


class FakeUploader:
    """Deterministic uploader for egress audit tests (no network)."""

    def __init__(self) -> None:
        self.calls = 0
        self.receipts: list[UploadReceipt] = []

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
        handle.stream.read()
        self.calls += 1
        if self.receipts:
            return self.receipts.pop(0)
        return UploadReceipt(ok=True, telegram_message_id=7001, error_code=None, retry_after_s=None)


def _request(
    data: bytes,
    *,
    owner: int = OWNER_CHAT_ID,
    declared_name: str | None = None,
    declared_size_bytes: int | None = None,
) -> MediaIngestRequest:
    return MediaIngestRequest(
        owner_chat_id=owner,
        declared_name=declared_name,
        declared_mime=None,
        declared_size_bytes=declared_size_bytes,
        source_update_id=None,
        stream=io.BytesIO(data),
        origin=ORIGIN,
    )


def _egress(env: MediaEnv, uploader: FakeUploader, hook: RecordingHook) -> MediaArtifactEgress:
    return MediaArtifactEgress(
        store=env.store,
        uploader=uploader,
        clock=env.clock,
        ids=env.ids,
        settings=env.settings,
        repository=env.database.media,
        audit=hook,
    )


def _assert_no_forbidden_values(fields: dict[str, Any], *needles: str) -> None:
    assert _FORBIDDEN_KEYS.isdisjoint(fields.keys())
    rendered = repr(fields)
    for needle in needles:
        assert needle not in rendered


async def test_ingest_success_emits_ids_only_event(tmp_path: Path):
    hook = RecordingHook()
    data = fb.tiny_png()
    async with media_env(tmp_path, audit=hook) as env:
        record = await env.store.ingest(
            _request(data, declared_name="../../evil/secret photo.png"),
            origin=ORIGIN,
        )
    assert hook.events == [
        (
            "media.ingested",
            {
                "artifact_id": record.artifact_id,
                "sha256": record.sha256,
                "size_bytes": len(data),
                "detected_mime": "image/png",
                "direction": "ingress",
                "outcome": "ok",
            },
        )
    ]
    _fields = hook.events[0][1]
    _assert_no_forbidden_values(_fields, "evil", "secret", "photo.png", str(tmp_path))
    assert record.sha256 == hashlib.sha256(data).hexdigest()


async def test_rejected_ingest_emits_error_code_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    hook = RecordingHook()
    async with media_env(tmp_path, audit=hook) as env:
        with pytest.raises(UnslothRemoteError) as excinfo:
            await env.store.ingest(
                _request(fb.wrong_magic_binary(), declared_name="../../evil/payload.bin"),
                origin=ORIGIN,
            )
        assert excinfo.value.code == "media_type_rejected"
    assert hook.events == [
        (
            "media.ingest_failed",
            {
                "error_code": "media_type_rejected",
                "direction": "ingress",
                "outcome": "failed",
            },
        )
    ]
    _assert_no_forbidden_values(hook.events[0][1], "evil", "payload.bin", str(tmp_path), "wrong")
    assert "payload.bin" not in caplog.text


async def test_declared_size_precheck_rejection_is_audited(tmp_path: Path):
    hook = RecordingHook()
    async with media_env(tmp_path, audit=hook, media_overrides={"max_download_bytes": 4}) as env:
        with pytest.raises(UnslothRemoteError) as excinfo:
            await env.store.ingest(_request(b"", declared_size_bytes=5), origin=ORIGIN)
        assert excinfo.value.code == "media_too_large"
    assert hook.events == [
        (
            "media.ingest_failed",
            {"error_code": "media_too_large", "direction": "ingress", "outcome": "failed"},
        )
    ]


async def test_sweep_emits_counts_and_outcome(tmp_path: Path):
    hook = RecordingHook()
    gateway = GatewaySettings(artifact_dedupe_window_s=86400)
    async with media_env(
        tmp_path,
        media_overrides={"artifact_ttl_h": 1},
        gateway=gateway,
        audit=hook,
    ) as env:
        first = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        second = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        reservation = await env.database.media.reserve_send(
            artifact_id=second.artifact_id,
            owner_chat_id=OWNER_CHAT_ID,
            now=int(env.clock.now().timestamp()),
            dedupe_window_s=86400,
        )
        assert reservation.deduplicated is False
        hook.clear()
        env.clock.advance(3601)
        report = await env.store.sweep(env.clock.now())
    assert report.deleted == 1
    assert report.skipped_referenced == 1
    assert report.failures == 0
    assert hook.events == [
        (
            "media.swept",
            {
                "deleted": 1,
                "expired": 2,
                "skipped": 1,
                "failed": 0,
                "freed_bytes": first.size_bytes,
                "outcome": "ok",
            },
        )
    ]
    _assert_no_forbidden_values(hook.events[0][1], str(tmp_path), first.artifact_id)


async def test_egress_delivered_emits_outcome_without_caption(tmp_path: Path):
    hook = RecordingHook()
    uploader = FakeUploader()
    data = fb.tiny_png()
    async with media_env(tmp_path, audit=hook) as env:
        record = await env.store.ingest(_request(data), origin=ORIGIN)
        hook.clear()
        egress = _egress(env, uploader, hook)
        receipt = await egress.send(record.artifact_id, OWNER_CHAT_ID, "SECRET caption body", 60.0)
    assert receipt.ok is True and receipt.status == "delivered"
    assert hook.events == [
        (
            "media.egress.delivered",
            {
                "send_id": receipt.send_id,
                "artifact_id": record.artifact_id,
                "status": "delivered",
                "error_code": None,
                "size_bytes": len(data),
                "sha256": record.sha256,
            },
        )
    ]
    _assert_no_forbidden_values(hook.events[0][1], "SECRET", "caption body", str(tmp_path))


async def test_egress_queued_dedupe_emits_queued_event(tmp_path: Path):
    hook = RecordingHook()
    uploader = FakeUploader()
    async with media_env(tmp_path, audit=hook) as env:
        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        reservation = await env.database.media.reserve_send(
            artifact_id=record.artifact_id,
            owner_chat_id=OWNER_CHAT_ID,
            now=int(env.clock.now().timestamp()),
            dedupe_window_s=600,
        )
        hook.clear()
        egress = _egress(env, uploader, hook)
        receipt = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 60.0)
    assert receipt.ok is True and receipt.status == "queued"
    assert receipt.send_id == reservation.send_id
    assert uploader.calls == 0
    assert hook.events == [
        (
            "media.egress.queued",
            {
                "send_id": reservation.send_id,
                "artifact_id": record.artifact_id,
                "status": "queued",
                "error_code": None,
                "size_bytes": record.size_bytes,
                "sha256": record.sha256,
            },
        )
    ]


async def test_egress_failed_and_invalid_id_never_leak_path(tmp_path: Path):
    hook = RecordingHook()
    uploader = FakeUploader()
    async with media_env(tmp_path, audit=hook) as env:
        egress = _egress(env, uploader, hook)

        invalid = await egress.send("../secret/path.txt", OWNER_CHAT_ID, "SECRET cap", 60.0)
        assert invalid.ok is False and invalid.error_code == "invalid_argument"
        assert hook.events[-1] == (
            "media.egress.failed",
            {
                "send_id": invalid.send_id,
                "artifact_id": None,
                "status": "failed",
                "error_code": "invalid_argument",
                "size_bytes": None,
                "sha256": None,
            },
        )
        _assert_no_forbidden_values(
            hook.events[-1][1], "secret", "path.txt", "SECRET", str(tmp_path)
        )

        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        hook.clear()
        uploader.queue(
            UploadReceipt(
                ok=False,
                telegram_message_id=None,
                error_code="telegram_unavailable",
                retry_after_s=5,
            )
        )
        failed = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 60.0)
        assert failed.ok is False and failed.error_code == "telegram_unavailable"
        assert hook.events == [
            (
                "media.egress.failed",
                {
                    "send_id": failed.send_id,
                    "artifact_id": record.artifact_id,
                    "status": "failed",
                    "error_code": "telegram_unavailable",
                    "size_bytes": record.size_bytes,
                    "sha256": record.sha256,
                },
            )
        ]
        # Failed send audit must not include the caption or the file name.
        _assert_no_forbidden_values(hook.events[0][1], str(tmp_path), f"{record.artifact_id}.png")


async def test_failing_hook_never_breaks_ingest_sweep_or_send(tmp_path: Path):
    calls: list[str] = []

    def failing_hook(event: str, fields: Any) -> None:
        calls.append(event)
        raise RuntimeError("audit sink exploded")

    uploader = FakeUploader()
    async with media_env(tmp_path, audit=failing_hook) as env:
        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        egress = _egress_for(env, uploader, failing_hook)
        receipt = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 60.0)
        env.clock.advance(169 * 3600)
        report = await env.store.sweep(env.clock.now())
    assert receipt.ok is True
    assert report.deleted == 1
    assert calls == ["media.ingested", "media.egress.delivered", "media.swept"]


def _egress_for(env: MediaEnv, uploader: FakeUploader, hook: Any) -> MediaArtifactEgress:
    return MediaArtifactEgress(
        store=env.store,
        uploader=uploader,
        clock=env.clock,
        ids=env.ids,
        settings=env.settings,
        repository=env.database.media,
        audit=hook,
    )


async def test_hook_failure_swallowed_but_cancellation_propagates(tmp_path: Path):
    def bad_hook(event: str, fields: Any) -> None:
        raise RuntimeError("boom")

    def cancelled_hook(event: str, fields: Any) -> None:
        raise asyncio.CancelledError

    # Ordinary hook failure is swallowed by the helper itself.
    emit_media_audit(bad_hook, "media.ingested", {"artifact_id": "art_x"})
    with pytest.raises(asyncio.CancelledError):
        emit_media_audit(cancelled_hook, "media.ingested", {"artifact_id": "art_x"})

    # A cancelled download stream propagates and emits no failed-ingest event.
    class CancellingStream:
        def read(self, _size: int) -> bytes:
            raise asyncio.CancelledError

    hook = RecordingHook()
    async with media_env(tmp_path, audit=hook) as env:
        with pytest.raises(asyncio.CancelledError):
            await env.store.ingest(
                MediaIngestRequest(
                    owner_chat_id=OWNER_CHAT_ID,
                    declared_name=None,
                    declared_mime=None,
                    declared_size_bytes=None,
                    source_update_id=None,
                    stream=CancellingStream(),
                    origin=ORIGIN,
                ),
                origin=ORIGIN,
            )
    assert hook.events == []


async def test_workspace_ingest_audit_has_no_path_or_filename(tmp_path: Path):
    hook = RecordingHook()
    root = tmp_path / "workspace"
    root.mkdir()
    data = fb.tiny_pdf()
    source = root / "secret-report.pdf"
    source.write_bytes(data)
    async with media_env(tmp_path, audit=hook) as env:
        ingress = WorkspaceFileIngress(
            roots=[root],
            store=env.store,
            settings=env.settings,
            owner_chat_id=OWNER_CHAT_ID,
        )
        record = await ingress.ingest("secret-report.pdf")
        assert hook.events == [
            (
                "media.ingested",
                {
                    "artifact_id": record.artifact_id,
                    "sha256": record.sha256,
                    "size_bytes": len(data),
                    "detected_mime": "application/pdf",
                    "direction": "egress",
                    "outcome": "ok",
                },
            )
        ]
        _assert_no_forbidden_values(
            hook.events[0][1],
            "secret-report.pdf",
            "report",
            str(root),
            str(tmp_path / "workspace"),
            str(source),
        )

        hook.clear()
        with pytest.raises(UnslothRemoteError) as excinfo:
            await ingress.ingest("../outside-secret.txt")
        assert excinfo.value.code == "workspace_path_outside_root"
    assert hook.events == [
        (
            "media.ingest_failed",
            {
                "error_code": "workspace_path_outside_root",
                "direction": "egress",
                "outcome": "failed",
            },
        )
    ]
    _assert_no_forbidden_values(hook.events[0][1], "outside-secret", str(tmp_path))


async def test_audit_hook_property_can_be_set_late(tmp_path: Path):
    hook = RecordingHook()
    async with media_env(tmp_path) as env:
        assert env.store.audit_hook is None
        env.store.audit_hook = hook
        assert env.store.audit_hook is hook
        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        assert hook.events[-1][0] == "media.ingested"
        assert hook.events[-1][1]["artifact_id"] == record.artifact_id
