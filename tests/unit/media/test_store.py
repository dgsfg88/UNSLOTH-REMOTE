"""FileMediaStore tests: ingest, layout, metadata, egress handle, cleanup."""

from __future__ import annotations

import hashlib
import io
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import fixture_builders as fb
import pytest
from media_support import OWNER_CHAT_ID, media_env

from unsloth_remote.config import GatewaySettings
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.media.storage import iter_regular_files
from unsloth_remote.media.store import FileMediaStore
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import (
    ArtifactState,
    MediaIngestRequest,
    MediaKind,
    Origin,
)
from unsloth_remote.storage.identifiers import ARTIFACT_ID

pytestmark = pytest.mark.unit

ORIGIN = Origin(
    module="media",
    corr_id="corr_0123456789abcdef",
    received_at=datetime(2026, 12, 12, 12, 0, tzinfo=UTC),
)


def _request(
    data: bytes,
    *,
    owner: int = OWNER_CHAT_ID,
    declared_name: str | None = None,
    declared_mime: str | None = None,
    declared_size_bytes: int | None = None,
    stream: object | None = None,
) -> MediaIngestRequest:
    return MediaIngestRequest(
        owner_chat_id=owner,
        declared_name=declared_name,
        declared_mime=declared_mime,
        declared_size_bytes=declared_size_bytes,
        source_update_id=None,
        stream=io.BytesIO(data) if stream is None else stream,
        origin=ORIGIN,
    )


async def test_ingest_png_stores_generated_path_and_metadata(tmp_path: Path):
    async with media_env(tmp_path) as env:
        data = fb.tiny_png()
        record = await env.store.ingest(
            _request(
                data,
                declared_name="../../evil/CON.png",
                declared_mime="text/html",
            ),
            origin=ORIGIN,
        )
        assert ARTIFACT_ID.fullmatch(record.artifact_id) is not None
        assert record.state is ArtifactState.ready
        assert record.detected_mime == "image/png"
        assert record.declared_mime == "text/html"
        assert record.kind is MediaKind.image
        assert record.size_bytes == len(data)
        assert record.sha256 == hashlib.sha256(data).hexdigest()
        assert record.expires_at is not None
        assert record.display_name is not None
        assert "/" not in record.display_name and "\\" not in record.display_name
        assert ".." not in record.display_name
        assert record.artifact_id not in (record.display_name or "")

        row = await env.database.media.get(record.artifact_id)
        assert row is not None
        assert row.state == "ready"
        assert row.direction == "ingress"
        assert row.rel_path == f"incoming/2026/12/12/{record.artifact_id}.png"
        path = env.store.layout.path_for_rel(row.rel_path)
        assert path.is_file()
        assert path.read_bytes() == data
        # User filename is metadata only and never part of the path.
        assert "evil" not in row.rel_path and "CON" not in row.rel_path
        # No file bytes in SQLite/WAL.
        db_files = [
            p
            for p in (env.settings.database.path, Path(str(env.settings.database.path) + "-wal"))
            if p.exists()
        ]
        for db_file in db_files:
            assert b"\x89PNG\r\n\x1a\n" not in db_file.read_bytes()
        # No staging leftovers.
        assert list(iter_regular_files(env.store.layout.tmp_root)) == []


async def test_ingest_text_json_and_audio_video(tmp_path: Path):
    async with media_env(tmp_path) as env:
        for data, expected_mime, expected_kind, ext in (
            (fb.text_bytes("hello\n"), "text/plain", MediaKind.document, "txt"),
            (fb.json_bytes({"x": 1}), "application/json", MediaKind.document, "json"),
            (fb.tiny_wav(), "audio/wav", MediaKind.audio, "wav"),
            (fb.tiny_mp4(), "video/mp4", MediaKind.video, "mp4"),
            (fb.tiny_pdf(), "application/pdf", MediaKind.document, "pdf"),
        ):
            record = await env.store.ingest(_request(data), origin=ORIGIN)
            assert record.detected_mime == expected_mime
            assert record.kind is expected_kind
            row = await env.database.media.get(record.artifact_id)
            assert row is not None and row.rel_path.endswith(f".{ext}")


async def test_ingest_wrong_magic_rejected_and_cleaned(tmp_path: Path):
    async with media_env(tmp_path) as env:
        with pytest.raises(UnslothRemoteError) as excinfo:
            await env.store.ingest(
                _request(fb.wrong_magic_binary(), declared_name="fake.png"), origin=ORIGIN
            )
        assert excinfo.value.code == "media_type_rejected"
        assert list(iter_regular_files(env.store.layout.incoming)) == []
        assert list(iter_regular_files(env.store.layout.tmp_root)) == []


async def test_ingest_declared_size_precheck_does_not_read_stream(tmp_path: Path):
    class ExplodingStream:
        def read(self, _size: int) -> bytes:
            raise AssertionError("stream must not be read after declared-size precheck")

    async with media_env(tmp_path, media_overrides={"max_download_bytes": 10}) as env:
        with pytest.raises(UnslothRemoteError) as excinfo:
            await env.store.ingest(
                _request(
                    b"",
                    declared_size_bytes=11,
                    stream=ExplodingStream(),
                ),
                origin=ORIGIN,
            )
        assert excinfo.value.code == "media_too_large"
        assert list(iter_regular_files(env.store.layout.tmp_root)) == []


async def test_ingest_stream_cap_aborts_and_cleans(tmp_path: Path):
    async with media_env(tmp_path, media_overrides={"max_download_bytes": 10}) as env:
        with pytest.raises(UnslothRemoteError) as excinfo:
            await env.store.ingest(_request(b"x" * 11), origin=ORIGIN)
        assert excinfo.value.code == "media_too_large"
        assert list(iter_regular_files(env.store.layout.tmp_root)) == []
        assert list(iter_regular_files(env.store.layout.incoming)) == []


async def test_ingest_async_stream_supported(tmp_path: Path):
    class AsyncChunks:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        def __aiter__(self):  # type: ignore[no-untyped-def]
            self._index = 0
            return self

        async def __anext__(self) -> bytes:
            if self._index >= len(self._chunks):
                raise StopAsyncIteration
            chunk = self._chunks[self._index]
            self._index += 1
            return chunk

    data = fb.tiny_png()
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(
            _request(b"", stream=AsyncChunks([data[:20], data[20:]])), origin=ORIGIN
        )
        assert record.size_bytes == len(data)
        assert record.sha256 == hashlib.sha256(data).hexdigest()


async def test_ingest_quota_exceeded(tmp_path: Path):
    async with media_env(tmp_path, quota_bytes=5) as env:
        with pytest.raises(UnslothRemoteError) as excinfo:
            await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        assert excinfo.value.code == "media_quota_exceeded"
        assert list(iter_regular_files(env.store.layout.incoming)) == []
        assert list(iter_regular_files(env.store.layout.tmp_root)) == []


async def test_sha256_stability_and_distinct_ids(tmp_path: Path):
    data = fb.tiny_png()
    async with media_env(tmp_path) as env:
        first = await env.store.ingest(_request(data), origin=ORIGIN)
        second = await env.store.ingest(_request(data), origin=ORIGIN)
        assert first.sha256 == second.sha256 == hashlib.sha256(data).hexdigest()
        assert first.artifact_id != second.artifact_id
        matches = await env.database.media.find_by_digest(sha256=first.sha256, size_bytes=len(data))
        assert {row.artifact_id for row in matches} == {first.artifact_id, second.artifact_id}


async def test_save_artifact_uses_outgoing_directory(tmp_path: Path):
    async with media_env(tmp_path) as env:
        record = await env.store.save_artifact(
            fb.tiny_pdf(), owner_chat_id=OWNER_CHAT_ID, declared_name="report.pdf"
        )
        row = await env.database.media.get(record.artifact_id)
        assert row is not None
        assert row.direction == "egress"
        assert row.rel_path == f"outgoing/2026/12/12/{record.artifact_id}.pdf"
        assert env.store.layout.path_for_rel(row.rel_path).is_file()


async def test_owner_scoped_lookup(tmp_path: Path):
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        assert await env.store.get(record.artifact_id, OWNER_CHAT_ID) is not None
        assert await env.store.get(record.artifact_id, OWNER_CHAT_ID + 1) is None
        assert await env.store.get("../../etc/passwd", OWNER_CHAT_ID) is None
        assert await env.store.get("art_short", OWNER_CHAT_ID) is None


async def test_open_for_egress_returns_verified_handle_without_path(tmp_path: Path):
    data = fb.tiny_png()
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(_request(data), origin=ORIGIN)
        assert await env.store.get(record.artifact_id, OWNER_CHAT_ID) is not None
        with env.store.open_for_egress(record.artifact_id, OWNER_CHAT_ID) as handle:
            assert not hasattr(handle, "path")
            assert handle.artifact_id == record.artifact_id
            assert handle.size_bytes == len(data)
            assert handle.sha256 == record.sha256
            assert handle.detected_mime == "image/png"
            assert handle.filename == f"{record.artifact_id}.png"
            assert isinstance(handle.fileno(), int)
            assert handle.stream.read() == data
        with pytest.raises(OSError):
            handle.fileno()


async def test_open_for_egress_malformed_id_does_no_filesystem_access(tmp_path: Path, monkeypatch):
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        await env.store.get(record.artifact_id, OWNER_CHAT_ID)

        def boom(*_args, **_kwargs):
            raise AssertionError("filesystem must not be touched for a malformed id")

        monkeypatch.setattr("unsloth_remote.media.store.os.open", boom)
        monkeypatch.setattr("unsloth_remote.media.store.os.lstat", boom)
        with pytest.raises(UnslothRemoteError) as excinfo:
            env.store.open_for_egress("../escape.png", OWNER_CHAT_ID)
        assert excinfo.value.code == "invalid_argument"


async def test_open_for_egress_foreign_owner_and_tampered_bytes(tmp_path: Path):
    data = fb.tiny_png()
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(_request(data), origin=ORIGIN)
        await env.store.get(record.artifact_id, OWNER_CHAT_ID)
        with pytest.raises(UnslothRemoteError) as excinfo:
            env.store.open_for_egress(record.artifact_id, OWNER_CHAT_ID + 1)
        assert excinfo.value.code == "artifact_missing"

        row = await env.database.media.get(record.artifact_id)
        assert row is not None
        path = env.store.layout.path_for_rel(row.rel_path)
        # Same-length tamper is caught by the re-hash.
        tampered = bytearray(data)
        tampered[-1] ^= 0xFF
        path.write_bytes(bytes(tampered))
        with pytest.raises(UnslothRemoteError) as excinfo:
            env.store.open_for_egress(record.artifact_id, OWNER_CHAT_ID)
        assert excinfo.value.code == "artifact_checksum_mismatch"

        # Truncation is also a checksum/size mismatch.
        path.write_bytes(data[:-5])
        with pytest.raises(UnslothRemoteError) as excinfo:
            env.store.open_for_egress(record.artifact_id, OWNER_CHAT_ID)
        assert excinfo.value.code in ("artifact_checksum_mismatch", "artifact_missing")

        # Missing file is artifact_missing.
        path.unlink()
        with pytest.raises(UnslothRemoteError) as excinfo:
            env.store.open_for_egress(record.artifact_id, OWNER_CHAT_ID)
        assert excinfo.value.code == "artifact_missing"


async def test_open_for_egress_rejects_tampered_rel_path_and_symlink(tmp_path: Path):
    async with media_env(tmp_path) as env:
        # A row whose rel_path escapes the media root (tampered metadata).
        artifact_id = "art_zzzzzzzzzzzzzzzzzzzzzz"
        from unsloth_remote.storage.records import MediaFileDraft

        draft = MediaFileDraft(
            artifact_id=artifact_id,
            sha256="a" * 64,
            size_bytes=1,
            detected_mime="image/png",
            kind="image",
            rel_path="../outside.txt",
            owner_chat_id=OWNER_CHAT_ID,
            direction="ingress",
            created_at=int(env.clock.now().timestamp()),
            state="ready",
        )
        await env.database.media.create(draft)
        assert await env.store.get(artifact_id, OWNER_CHAT_ID) is not None
        with pytest.raises(UnslothRemoteError) as excinfo:
            env.store.open_for_egress(artifact_id, OWNER_CHAT_ID)
        assert excinfo.value.code == "artifact_missing"

        # Replacement by a symlink is rejected (when the platform allows symlinks).
        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        await env.store.get(record.artifact_id, OWNER_CHAT_ID)
        row = await env.database.media.get(record.artifact_id)
        assert row is not None
        path = env.store.layout.path_for_rel(row.rel_path)
        outside = tmp_path / "outside.bin"
        outside.write_bytes(fb.tiny_png())
        path.unlink()
        try:
            os.symlink(outside, path)
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation is not permitted on this platform/user")
        with pytest.raises(UnslothRemoteError) as excinfo:
            env.store.open_for_egress(record.artifact_id, OWNER_CHAT_ID)
        assert excinfo.value.code == "artifact_missing"


async def test_quarantine_blocks_egress_and_unknown_raises(tmp_path: Path):
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        await env.store.quarantine(record.artifact_id, "media_type_rejected")
        reloaded = await env.store.get(record.artifact_id, OWNER_CHAT_ID)
        assert reloaded is not None and reloaded.state is ArtifactState.quarantined
        with pytest.raises(UnslothRemoteError) as excinfo:
            env.store.open_for_egress(record.artifact_id, OWNER_CHAT_ID)
        assert excinfo.value.code == "artifact_missing"
        with pytest.raises(UnslothRemoteError) as excinfo:
            await env.store.quarantine("art_aaaaaaaaaaaaaaaaaaaaaa", "media_type_rejected")
        assert excinfo.value.code == "artifact_missing"
        with pytest.raises(UnslothRemoteError) as excinfo:
            await env.store.quarantine("../bad", "media_type_rejected")
        assert excinfo.value.code == "artifact_missing"


async def test_sweep_ttl_deletes_expired_artifact(tmp_path: Path):
    data = fb.tiny_png()
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(_request(data), origin=ORIGIN)
        row = await env.database.media.get(record.artifact_id)
        assert row is not None
        path = env.store.layout.path_for_rel(row.rel_path)
        assert path.is_file()

        report = await env.store.sweep(env.clock.now())
        assert report.deleted == 0 and report.freed_bytes == 0

        env.clock.advance(168 * 3600 + 5)
        report = await env.store.sweep(env.clock.now())
        assert report.deleted == 1
        assert report.freed_bytes == len(data)
        assert report.failures == 0
        assert not path.exists()
        assert await env.store.get(record.artifact_id, OWNER_CHAT_ID) is None
        row_after = await env.database.media.get(record.artifact_id)
        assert row_after is not None and row_after.state == "deleted"


async def test_sweep_skips_referenced_artifact(tmp_path: Path):
    data = fb.tiny_png()
    gateway = GatewaySettings(artifact_dedupe_window_s=86400)
    async with media_env(
        tmp_path,
        media_overrides={"artifact_ttl_h": 1},
        gateway=gateway,
    ) as env:
        record = await env.store.ingest(_request(data), origin=ORIGIN)
        reservation = await env.database.media.reserve_send(
            artifact_id=record.artifact_id,
            owner_chat_id=OWNER_CHAT_ID,
            now=int(env.clock.now().timestamp()),
            dedupe_window_s=86400,
        )
        assert reservation.deduplicated is False
        row = await env.database.media.get(record.artifact_id)
        assert row is not None
        path = env.store.layout.path_for_rel(row.rel_path)

        env.clock.advance(3601)
        report = await env.store.sweep(env.clock.now())
        assert report.deleted == 0
        assert report.skipped_referenced == 1
        assert path.is_file()

        env.clock.advance(86400)
        report = await env.store.sweep(env.clock.now())
        assert report.deleted == 1
        assert not path.exists()


async def test_sweep_temporary_ttl_and_quota_lru(tmp_path: Path):
    async with media_env(tmp_path) as env:
        ts = int(env.clock.now().timestamp())
        old_temp = env.store.layout.tmp_root / "old.tmp"
        young_temp = env.store.layout.tmp_root / "young.tmp"
        old_temp.write_bytes(b"old")
        young_temp.write_bytes(b"young")
        os.utime(old_temp, (ts - 7200, ts - 7200))
        os.utime(young_temp, (ts - 10, ts - 10))

        report = await env.store.sweep(env.clock.now())
        assert report.deleted == 1
        assert report.freed_bytes == 3
        assert not old_temp.exists() and young_temp.exists()

        first = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        env.clock.advance(10)
        second = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        size = first.size_bytes
        env.store.quota_bytes = size
        report = await env.store.sweep(env.clock.now())
        assert report.deleted >= 1
        assert await env.store.get(first.artifact_id, OWNER_CHAT_ID) is None
        assert await env.store.get(second.artifact_id, OWNER_CHAT_ID) is not None


async def test_sweep_ignores_symlink_outside_root(tmp_path: Path):
    async with media_env(tmp_path) as env:
        outside = tmp_path / "outside.txt"
        outside.write_bytes(b"keep me")
        link = env.store.layout.incoming / "art_aaaaaaaaaaaaaaaaaaaaaa.txt"
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation is not permitted on this platform/user")
        env.clock.advance(48 * 3600)
        await env.store.sweep(env.clock.now())
        assert outside.exists()
        assert link.is_symlink()


async def test_file_media_store_constructor_creates_layout(tmp_path: Path):
    from media_support import build_settings, new_clock, open_database

    from unsloth_remote.config import Settings

    settings: Settings = build_settings(tmp_path)
    clock = new_clock()
    ids = SequenceIdGenerator()
    database = await open_database(settings, clock, ids, cwd=tmp_path)
    try:
        store = FileMediaStore(
            settings=settings, repository=database.media, clock=clock, ids=ids, cwd=tmp_path
        )
        assert store.layout.incoming.is_dir()
        assert store.layout.outgoing.is_dir()
        assert store.layout.temporary.is_dir()
        assert store.layout.thumbnails.is_dir()
        assert store.layout.tmp_root.is_dir()
    finally:
        await database.aclose(checkpoint=False)


async def test_expiry_uses_artifact_ttl_setting(tmp_path: Path):
    async with media_env(tmp_path, media_overrides={"artifact_ttl_h": 2}) as env:
        record = await env.store.ingest(_request(fb.tiny_png()), origin=ORIGIN)
        expected = env.clock.now() + timedelta(hours=2)
        assert record.expires_at == expected
