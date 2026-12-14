"""E2E: ``send_workspace_file`` with the real resolver, store, egress and fake Telegram.

These tests bind a real gateway listener and drive it through the real MCP client.
The workspace resolver, ``FileMediaStore``, SQLite metadata and ``MediaArtifactEgress``
are the real implementations; only the Telegram uploader is an in-memory recorder, so
the PNG bytes are genuinely resolved, stored, verified and handed to egress.
"""

from __future__ import annotations

import hashlib
import json
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest
from gateway_support import (
    OWNER_CHAT_ID,
    FakeStatusPort,
    capture_logs,
    make_clock,
    make_services,
    make_settings,
    mcp_session,
    record_text,
    running_gateway,
)

from unsloth_remote.config import (
    AppSettings,
    DatabaseSettings,
    GatewaySettings,
    MediaSettings,
    Settings,
)
from unsloth_remote.media.egress import MediaArtifactEgress
from unsloth_remote.media.store import FileMediaStore
from unsloth_remote.media.workspace import WorkspaceFileIngress
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import EgressHandle, UploadReceipt
from unsloth_remote.storage import Database

pytestmark = pytest.mark.e2e

WORKSPACE_ERROR_MESSAGES = {
    "workspace_root_not_configured": (
        "Error: no workspace root is configured or usable. Ask the owner to set "
        "media.workspace_roots; do not retry."
    ),
    "workspace_path_outside_root": (
        "Error: the path is outside the configured workspace roots. Use only files inside "
        "them; do not retry."
    ),
    "workspace_path_not_found": (
        "Error: the workspace file was not found. Check the path inside the configured "
        "root; do not retry."
    ),
    "telegram_unavailable": (
        "Error: Telegram is not reachable; nothing was delivered. Retry after 5s."
    ),
}


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)


def tiny_png() -> bytes:
    """A valid 1x1 RGB PNG built in memory (no binary fixture is checked in)."""
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00")
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


class RecordingUploader:
    """In-memory ``TelegramFileUploader`` that records bytes and scripted receipts."""

    def __init__(self, receipts: list[UploadReceipt] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._receipts = list(receipts or [])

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
                "payload": payload,
                "caption": caption,
                "filename": filename,
                "mime": mime,
                "deadline_s": deadline_s,
            }
        )
        if self._receipts:
            return self._receipts.pop(0)
        return UploadReceipt(
            ok=True,
            telegram_message_id=9_000 + len(self.calls),
            error_code=None,
            retry_after_s=None,
        )


class AuditRecorder:
    """Minimal audit hook recording ``(event, fields)`` pairs."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, event: str, fields: Any) -> None:
        self.events.append((event, dict(fields)))

    def rows(self, name: str) -> list[dict[str, Any]]:
        return [fields for event, fields in self.events if event == name]


def _settings(tmp_path: Path, root: Path, gateway: GatewaySettings) -> Settings:
    data_dir = tmp_path / "data"
    return Settings(
        app=AppSettings(
            data_dir=data_dir,
            log_dir=tmp_path / "logs",
            secrets_dir=tmp_path / "secrets",
        ),
        database=DatabaseSettings(
            path=data_dir / "unsloth_remote.db",
            backup_on_start=False,
            integrity_check="quick",
        ),
        media=MediaSettings(
            root=data_dir / "media",
            tmp_root=data_dir / "tmp",
            workspace_roots=[root],
        ),
        gateway=gateway,
    )


class RealMediaEnv:
    """Real database + store + egress + resolver wired into ``GatewayServices``."""

    def __init__(
        self,
        *,
        database: Database,
        ingress: WorkspaceFileIngress,
        uploader: RecordingUploader,
        services: Any,
    ) -> None:
        self.database = database
        self.ingress = ingress
        self.uploader = uploader
        self.services = services

    async def aclose(self) -> None:
        await self.database.aclose(checkpoint=False)


async def _open_media_env(
    tmp_path: Path,
    root: Path,
    *,
    receipts: list[UploadReceipt] | None = None,
) -> tuple[RealMediaEnv, Any, Any]:
    gateway_settings = make_settings()
    settings = _settings(tmp_path, root, gateway_settings)
    clock = make_clock()
    ids = SequenceIdGenerator()
    database = await Database.open(
        settings, clock=clock, ids=ids, cwd=tmp_path, backup=False, integrity="quick"
    )
    store = FileMediaStore(
        settings=settings, repository=database.media, clock=clock, ids=ids, cwd=tmp_path
    )
    ingress = WorkspaceFileIngress(
        roots=[root], store=store, settings=settings, owner_chat_id=OWNER_CHAT_ID
    )
    uploader = RecordingUploader(receipts)
    egress = MediaArtifactEgress(
        store=store,
        uploader=uploader,
        clock=clock,
        ids=ids,
        settings=settings,
        repository=database.media,
    )
    services = make_services(
        settings=gateway_settings,
        clock=clock,
        workspace=ingress,
        artifact=egress,
        status=FakeStatusPort(),
    )
    return (
        RealMediaEnv(database=database, ingress=ingress, uploader=uploader, services=services),
        gateway_settings,
        clock,
    )


def _workspace_error(result: Any) -> dict[str, Any]:
    assert result.is_error is True
    assert result.structured_content is not None
    structured = dict(result.structured_content)
    assert set(structured) == {"error"}
    error = structured["error"]
    assert isinstance(error, dict)
    return dict(error)


async def test_real_png_is_ingested_stored_and_sent_through_egress(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    data = tiny_png()
    source = root / "chart.png"
    source.write_bytes(data)
    audit = AuditRecorder()

    env, gateway_settings, clock = await _open_media_env(tmp_path, root)
    try:
        async with running_gateway(
            settings=gateway_settings, services=env.services, clock=clock, audit=audit
        ) as gateway:
            async with mcp_session(gateway) as session:
                result = await session.call_tool(
                    "send_workspace_file",
                    {"path": str(source), "caption": "Chart ready", "kind": "document"},
                )
        record = await env.database.media.get(str(result.structured_content["artifact_id"]))  # type: ignore[index]
    finally:
        await env.aclose()

    assert result.is_error is False
    assert result.content[0].text.startswith("Delivered. send_id snd_")  # type: ignore[union-attr]
    assert result.structured_content is not None
    structured = dict(result.structured_content)
    assert set(structured) == {
        "status",
        "send_id",
        "artifact_id",
        "size_bytes",
        "sha256",
        "kind",
        "caption",
        "server_time",
    }
    assert structured["status"] == "delivered"
    assert structured["size_bytes"] == len(data)
    assert structured["sha256"] == hashlib.sha256(data).hexdigest()
    # The stored detected kind wins over the advisory hint.
    assert structured["kind"] == "image"
    assert structured["caption"] == "Chart ready"
    assert structured["server_time"].endswith("Z")
    artifact_id = structured["artifact_id"]
    assert str(artifact_id).startswith("art_")

    assert len(env.uploader.calls) == 1
    upload = env.uploader.calls[0]
    assert upload["chat_id"] == OWNER_CHAT_ID
    assert upload["payload"] == data
    assert upload["mime"] == "image/png"
    assert upload["caption"] == "Chart ready"
    assert upload["filename"] == f"{artifact_id}.png"
    assert upload["deadline_s"] == 60.0

    assert record is not None
    assert record.artifact_id == artifact_id
    assert record.direction == "egress"
    assert record.detected_mime == "image/png"
    assert record.sha256 == hashlib.sha256(data).hexdigest()
    assert record.display_name == "chart.png"

    # Path and original filename never appear in the result or the audit row.
    response_text = result.content[0].text + json.dumps(structured)  # type: ignore[union-attr]
    assert str(source) not in response_text
    assert "chart.png" not in response_text
    rows = audit.rows("gateway.call.audited")
    assert rows
    row = rows[-1]
    assert row["tool"] == "send_workspace_file"
    assert row["outcome"] == "ok"
    assert row["error_code"] is None
    assert row["artifact_id"] == artifact_id
    assert row["sha256"] == hashlib.sha256(data).hexdigest()
    assert row["size_bytes"] == len(data)
    assert len(str(row["args_digest"])) == 64
    everything = repr(audit.events)
    assert str(source) not in everything
    assert "chart.png" not in everything
    assert data.decode("latin-1") not in everything


async def test_egress_failure_returns_artifact_id_and_send_file_retry_needs_no_reingest(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    data = tiny_png()
    source = root / "report.png"
    source.write_bytes(data)
    receipts = [
        UploadReceipt(
            ok=False,
            telegram_message_id=None,
            error_code="telegram_unavailable",
            retry_after_s=30,
        )
    ]
    env, gateway_settings, clock = await _open_media_env(tmp_path, root, receipts=receipts)
    try:
        async with running_gateway(
            settings=gateway_settings, services=env.services, clock=clock
        ) as gateway:
            async with mcp_session(gateway) as session:
                failed = await session.call_tool(
                    "send_workspace_file", {"path": str(source), "caption": "Report"}
                )
                error = _workspace_error(failed)
                assert error["code"] == "telegram_unavailable"
                assert error["retryable"] is True
                assert error["retry_after_s"] == 5
                assert error["message"] == WORKSPACE_ERROR_MESSAGES["telegram_unavailable"]
                assert error["next_action"] == (
                    "Retry `send_file` with the returned `artifact_id` after 5s; do not re-ingest."
                )
                artifact_id = error["artifact_id"]
                assert str(artifact_id).startswith("art_")
                assert error["sha256"] == hashlib.sha256(data).hexdigest()
                assert error["size_bytes"] == len(data)
                failed_text = failed.content[0].text + json.dumps(error)  # type: ignore[union-attr]
                assert str(source) not in failed_text
                assert "report.png" not in failed_text

                # Remove the workspace file: the retry below must use the stored
                # artifact and must never re-read the workspace.
                source.unlink()
                retried = await session.call_tool("send_file", {"artifact_id": artifact_id})
    finally:
        await env.aclose()

    assert len(env.uploader.calls) == 2
    assert env.uploader.calls[0]["payload"] == data
    assert env.uploader.calls[1]["payload"] == data
    assert env.uploader.calls[1]["filename"] == f"{artifact_id}.png"
    assert retried.is_error is False
    assert retried.content[0].text.startswith("Delivered.")  # type: ignore[union-attr]
    assert retried.structured_content is not None
    assert retried.structured_content["status"] == "delivered"


async def test_outside_root_and_missing_root_errors_over_the_real_transport(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(tiny_png())
    env, gateway_settings, clock = await _open_media_env(tmp_path, root)
    try:
        async with running_gateway(
            settings=gateway_settings, services=env.services, clock=clock
        ) as gateway:
            async with mcp_session(gateway) as session:
                outside_result = await session.call_tool(
                    "send_workspace_file", {"path": str(outside)}
                )
                missing_result = await session.call_tool(
                    "send_workspace_file", {"path": str(root / "absent.png")}
                )
    finally:
        await env.aclose()

    for result, code in (
        (outside_result, "workspace_path_outside_root"),
        (missing_result, "workspace_path_not_found"),
    ):
        error = _workspace_error(result)
        assert error["code"] == code
        assert error["message"] == WORKSPACE_ERROR_MESSAGES[code]
        assert error["retryable"] is False
        assert error["retry_after_s"] is None
        assert isinstance(error["next_action"], str)
        assert "artifact_id" not in error
        assert str(tmp_path) not in result.content[0].text  # type: ignore[union-attr]
    assert env.uploader.calls == []


async def test_workspace_file_schema_failure_over_real_client_is_zero_fs_and_no_log_path(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    env, gateway_settings, clock = await _open_media_env(tmp_path, root)
    try:
        with capture_logs() as records:
            async with running_gateway(
                settings=gateway_settings, services=env.services, clock=clock
            ) as gateway:
                async with mcp_session(gateway) as session:
                    result = await session.call_tool(
                        "send_workspace_file",
                        {"path": "x" * 4097, "caption": "Report"},
                    )
    finally:
        await env.aclose()

    error = _workspace_error(result)
    assert error["code"] == "invalid_argument"
    assert error["retryable"] is False
    assert error["retry_after_s"] is None
    assert error["next_action"]
    assert env.uploader.calls == []
    ours = [record for record in records if record.name.startswith("unsloth_remote")]
    joined = "\n".join(record_text(record) for record in ours)
    assert "x" * 4097 not in joined
    assert str(tmp_path) not in joined
    assert result.content[0].text is not None  # type: ignore[union-attr]
