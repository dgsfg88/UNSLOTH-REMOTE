"""``MediaArtifactEgress`` wired to the real ``TelegramFileUploader`` (task P5-8b).

The media layer verifies and opens a real file descriptor through ``FileMediaStore``;
the Telegram uploader sends that exact open stream through a recording bot. Nothing
touches Telegram: the bot records the bytes and returns a message id (or a scripted
Bot API error), proving the frozen Q-4.3 split end to end offline.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import fixture_builders as fb
import pytest
from media_support import OWNER_CHAT_ID, media_env
from telegram.error import BadRequest, Forbidden

from unsloth_remote.media.egress import MediaArtifactEgress
from unsloth_remote.ports import MediaIngestRequest, Origin
from unsloth_remote.telegram.files import TelegramFileUploader

pytestmark = pytest.mark.integration

FIXED_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
CAPTION = "Here is your exported report."
ORIGIN = Origin(module="media", corr_id="corr_0123456789abcdef", received_at=FIXED_NOW)


class SentMessage:
    """Opaque message stand-in carrying the Bot API message id."""

    def __init__(self, message_id: int) -> None:
        self.message_id = message_id


class RecordingUploadBot:
    """Records ``send_document`` calls (reading the open stream like PTB does)."""

    def __init__(self, fail: BaseException | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._fail = fail

    async def send_document(self, chat_id: int, document: object, **kwargs: Any) -> object:
        data = document.read() if hasattr(document, "read") else None
        self.calls.append({"chat_id": chat_id, "bytes": data, **kwargs})
        if self._fail is not None:
            raise self._fail
        return SentMessage(7001)


def ingest_request(data: bytes) -> MediaIngestRequest:
    """Build one inbound media request around ``data``."""
    return MediaIngestRequest(
        owner_chat_id=OWNER_CHAT_ID,
        declared_name=None,
        declared_mime=None,
        declared_size_bytes=None,
        source_update_id=None,
        stream=io.BytesIO(data),
        origin=ORIGIN,
    )


def make_egress(env: Any, uploader: TelegramFileUploader) -> MediaArtifactEgress:
    """Wire the real media egress over the real store, repository and uploader."""
    return MediaArtifactEgress(
        store=env.store,
        uploader=uploader,
        clock=env.clock,
        ids=env.ids,
        settings=env.settings,
        repository=env.database.media,
    )


async def test_send_file_passes_the_verified_open_stream_to_the_uploader(tmp_path: Path) -> None:
    data = fb.tiny_png()
    bot = RecordingUploadBot()
    uploader = TelegramFileUploader(bot, logger=_NullLogger())  # type: ignore[arg-type]
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(ingest_request(data), origin=ORIGIN)
        egress = make_egress(env, uploader)

        receipt = await egress.send(record.artifact_id, OWNER_CHAT_ID, CAPTION, 60.0)

        assert receipt.ok is True
        assert receipt.status == "delivered"
        assert receipt.telegram_message_id == 7001
        assert receipt.size_bytes == len(data)
        [call] = bot.calls
        assert call["chat_id"] == OWNER_CHAT_ID
        assert call["bytes"] == data
        assert call["filename"] == f"{record.artifact_id}.png"
        assert call["caption"] == CAPTION
        assert 0 < call["write_timeout"] <= 60.0
        stored = await env.database.media.get_send(receipt.send_id)
        assert stored is not None
        assert stored.telegram_message_id == 7001


async def test_a_too_large_bot_error_is_reported_and_the_send_row_fails(tmp_path: Path) -> None:
    data = fb.tiny_png()
    bot = RecordingUploadBot(fail=BadRequest("File is too big"))
    uploader = TelegramFileUploader(bot, logger=_NullLogger())  # type: ignore[arg-type]
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(ingest_request(data), origin=ORIGIN)
        egress = make_egress(env, uploader)

        receipt = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 30.0)

        assert receipt.ok is False
        assert receipt.status == "failed"
        assert receipt.error_code == "telegram_too_large"
        rows = await env.database.media.list_sends(record.artifact_id)
        assert len(rows) == 1
        assert rows[0].status == "failed"
        assert rows[0].last_error_code == "telegram_too_large"


async def test_a_forbidden_bot_error_is_rejected_without_a_second_upload(tmp_path: Path) -> None:
    data = fb.tiny_png()
    bot = RecordingUploadBot(fail=Forbidden("bot was blocked by the user"))
    uploader = TelegramFileUploader(bot, logger=_NullLogger())  # type: ignore[arg-type]
    async with media_env(tmp_path) as env:
        record = await env.store.ingest(ingest_request(data), origin=ORIGIN)
        egress = make_egress(env, uploader)

        receipt = await egress.send(record.artifact_id, OWNER_CHAT_ID, None, 30.0)

        assert receipt.ok is False
        assert receipt.error_code == "telegram_rejected"
        assert len(bot.calls) == 1


class _NullLogger:
    """A no-op logger satisfying the ComponentLogger keyword surface."""

    def debug(self, event: str, **fields: Any) -> None:
        pass

    def info(self, event: str, **fields: Any) -> None:
        pass

    def warning(self, event: str, **fields: Any) -> None:
        pass

    def error(self, event: str, **fields: Any) -> None:
        pass
