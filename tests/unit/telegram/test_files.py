"""``TelegramFileUploader``: stream-only upload, deadline, error codes, redaction (P5-8b).

Every test drives the uploader with a recording bot, a fake :class:`EgressHandle`
(whose ``path`` sentinel fails if touched), a frozen monotonic clock and a recording
logger: no Bot API call, no token, no network, no real file.
"""

from __future__ import annotations

import asyncio
import time
import warnings
from datetime import timedelta
from typing import Any

import pytest
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut
from telegram.warnings import PTBDeprecationWarning
from upload_support import (
    ARTIFACT_ID,
    CAPTION_MARKER,
    FILE_MARKER,
    FILENAME,
    MIME,
    OWNER_CHAT_ID,
    PATH_MARKER,
    TOKEN_MARKER,
    BlockingUploadBot,
    FakeApplication,
    FakeClock,
    FakeHandle,
    FakeUploadBot,
    RecordingLogger,
)

from unsloth_remote.ports import UploadReceipt
from unsloth_remote.telegram.files import TelegramFileUploader
from unsloth_remote.telegram.rate_limit import RateLimiter

pytestmark = pytest.mark.unit

ALLOWED_LOG_KEYS = frozenset(
    {
        "artifact_id",
        "size_bytes",
        "telegram_message_id",
        "error_code",
        "retry_after_s",
        "error_class",
        "waited",
        "outcome",
    }
)


class RecordingSleep:
    """A sleep stand-in that records the wait and advances an injected clock."""

    def __init__(self, clock: FakeClock, *, advance: bool = True) -> None:
        self.sleeps: list[float] = []
        self._clock = clock
        self._advance = advance

    async def __call__(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if self._advance:
            self._clock.advance(seconds)


def retry_after(seconds: int) -> RetryAfter:
    """Build a PTB ``RetryAfter`` without PTB 22.8's own deprecation warning."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", PTBDeprecationWarning)
        return RetryAfter(timedelta(seconds=seconds))


def make_uploader(
    bot: Any,
    *,
    clock: FakeClock | None = None,
    limiter: RateLimiter | None = None,
    logger: RecordingLogger | None = None,
    sleep: Any | None = None,
) -> TelegramFileUploader:
    """Build an uploader over the recording collaborators."""
    return TelegramFileUploader(
        bot,
        limiter=limiter,
        clock=clock if clock is not None else FakeClock(),
        sleep=sleep,
        logger=logger if logger is not None else RecordingLogger(),  # type: ignore[arg-type]
    )


async def run_upload(
    uploader: TelegramFileUploader,
    handle: FakeHandle | None = None,
    *,
    caption: str | None = "Report ready",
    filename: str = FILENAME,
    mime: str = MIME,
    deadline_s: float = 5.0,
) -> UploadReceipt:
    """Call ``upload`` the way ``MediaArtifactEgress`` does."""
    target = handle if handle is not None else FakeHandle()
    return await uploader.upload(
        OWNER_CHAT_ID,
        target,
        caption=caption,
        filename=filename,
        mime=mime,
        deadline_s=deadline_s,
    )


# --------------------------------------------------------------------------- #
# Success and exact arguments
# --------------------------------------------------------------------------- #


async def test_success_uploads_the_open_stream_as_a_document() -> None:
    handle = FakeHandle()
    bot, log, clock = FakeUploadBot(), RecordingLogger(), FakeClock()
    uploader = make_uploader(bot, clock=clock, logger=log)

    receipt = await run_upload(uploader, handle, caption="Report ready", deadline_s=5.0)

    assert receipt == UploadReceipt(
        ok=True, telegram_message_id=9001, error_code=None, retry_after_s=None
    )
    [call] = bot.calls
    assert call["chat_id"] == OWNER_CHAT_ID
    assert call["document"] is handle.stream  # the open stream, never a path
    assert call["bytes"] == FILE_MARKER
    assert call["filename"] == FILENAME  # generated filename, not stream.name (a path)
    assert call["document_name"] == PATH_MARKER
    assert call["caption"] == "Report ready"
    assert call["parse_mode"] is None
    # Deadline caps every PTB timeout to the remaining budget.
    for key in ("read_timeout", "write_timeout", "connect_timeout"):
        assert 0 < call[key] <= 5.0
        assert call[key] == pytest.approx(5.0)
    assert handle.path_touched is False
    fields = log.fields_for("telegram.file_uploaded")
    assert fields["artifact_id"] == ARTIFACT_ID
    assert fields["size_bytes"] == len(FILE_MARKER)
    assert fields["telegram_message_id"] == 9001


async def test_caption_is_passed_verbatim_and_omitted_when_none() -> None:
    bot = FakeUploadBot()
    uploader = make_uploader(bot)
    handle = FakeHandle()
    caption = "  *report* <b>raw</b>\nDone  "

    await run_upload(uploader, handle, caption=caption)
    await run_upload(uploader, FakeHandle(), caption=None)

    assert bot.calls[0]["caption"] == caption
    assert bot.calls[0]["parse_mode"] is None
    assert "caption" not in bot.calls[1]


async def test_empty_filename_is_not_sent() -> None:
    bot = FakeUploadBot()
    uploader = make_uploader(bot)

    receipt = await run_upload(uploader, filename="")

    assert receipt.ok is True
    assert "filename" not in bot.calls[0]


async def test_missing_message_id_is_still_a_success_with_a_warning() -> None:
    bot = FakeUploadBot(object())
    log = RecordingLogger()
    uploader = make_uploader(bot, logger=log)

    receipt = await run_upload(uploader)

    assert receipt.ok is True
    assert receipt.telegram_message_id is None
    assert "telegram.file_upload_no_message_id" in log.events


# --------------------------------------------------------------------------- #
# Lazy bot resolution
# --------------------------------------------------------------------------- #


async def test_bot_provider_is_resolved_lazily_and_reported_unavailable_until_ready() -> None:
    bot = FakeUploadBot()
    state: dict[str, Any] = {"bot": None}
    resolutions = 0

    def provider() -> Any:
        nonlocal resolutions
        resolutions += 1
        return state["bot"]

    log = RecordingLogger()
    uploader = make_uploader(provider, logger=log)

    first = await run_upload(uploader)
    assert first.ok is False
    assert first.error_code == "telegram_unavailable"
    assert log.fields_for("telegram.file_upload_bot_unavailable")["error_code"] == (
        "telegram_unavailable"
    )
    assert bot.calls == []

    state["bot"] = bot
    second = await run_upload(uploader)
    assert second.ok is True
    assert second.telegram_message_id == 9001
    assert resolutions == 2


async def test_no_bot_at_all_reports_unavailable_without_raising() -> None:
    log = RecordingLogger()
    uploader = make_uploader(None, logger=log)

    receipt = await run_upload(uploader)

    assert receipt.ok is False
    assert receipt.telegram_message_id is None
    assert receipt.error_code == "telegram_unavailable"
    assert receipt.retry_after_s is None
    assert "telegram.file_upload_bot_unavailable" in log.events


async def test_application_like_provider_uses_its_bot() -> None:
    bot = FakeUploadBot()
    uploader = make_uploader(lambda: FakeApplication(bot))

    receipt = await run_upload(uploader)

    assert receipt.ok is True
    assert len(bot.calls) == 1


async def test_bot_provider_keyword_alias_is_accepted_and_not_combined_with_bot() -> None:
    bot = FakeUploadBot()
    uploader = TelegramFileUploader(bot_provider=lambda: bot, logger=RecordingLogger())  # type: ignore[arg-type]

    receipt = await run_upload(uploader)

    assert receipt.ok is True
    assert len(bot.calls) == 1
    with pytest.raises(ValueError):
        TelegramFileUploader(bot, bot_provider=lambda: bot)


async def test_a_raising_provider_is_unavailable_and_logs_no_message() -> None:
    def provider() -> Any:
        raise RuntimeError(f"provider failure {TOKEN_MARKER}")

    log = RecordingLogger()
    uploader = make_uploader(provider, logger=log)

    receipt = await run_upload(uploader)

    assert receipt.ok is False
    assert receipt.error_code == "telegram_unavailable"
    failed = log.fields_for("telegram.file_upload_bot_provider_failed")
    assert failed["error_class"] == "RuntimeError"
    assert TOKEN_MARKER not in log.rendered()
    assert "provider failure" not in log.rendered()


# --------------------------------------------------------------------------- #
# Deadline
# --------------------------------------------------------------------------- #


async def test_deadline_caps_the_ptb_timeouts_to_the_remaining_budget() -> None:
    bot = FakeUploadBot()
    uploader = make_uploader(bot, clock=FakeClock(start=1000.0))

    receipt = await run_upload(uploader, deadline_s=2.5)

    assert receipt.ok is True
    [call] = bot.calls
    assert call["read_timeout"] == pytest.approx(2.5)
    assert call["write_timeout"] == pytest.approx(2.5)
    assert call["connect_timeout"] == pytest.approx(2.5)
    assert call["write_timeout"] <= 2.5


@pytest.mark.parametrize("deadline_s", [0.0, -1.0])
async def test_a_spent_budget_does_not_touch_the_bot(deadline_s: float) -> None:
    bot, log = FakeUploadBot(), RecordingLogger()
    uploader = make_uploader(bot, logger=log)

    receipt = await run_upload(uploader, deadline_s=deadline_s)

    assert receipt.ok is False
    assert receipt.error_code == "telegram_unavailable"
    assert bot.calls == []
    assert "telegram.file_upload_deadline" in log.events


async def test_the_deadline_bounds_a_stalled_upload() -> None:
    bot = BlockingUploadBot()
    uploader = make_uploader(bot)

    started = time.monotonic()
    receipt = await run_upload(uploader, deadline_s=0.05)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert receipt.ok is False
    assert receipt.error_code == "telegram_unavailable"
    assert bot.calls == 1


# --------------------------------------------------------------------------- #
# RetryAfter policy
# --------------------------------------------------------------------------- #


async def test_retry_after_within_budget_retries_once_and_rewinds_the_stream() -> None:
    clock = FakeClock()
    sleep = RecordingSleep(clock)
    bot, log = FakeUploadBot(retry_after(1), None), RecordingLogger()
    uploader = make_uploader(bot, clock=clock, logger=log, sleep=sleep)
    handle = FakeHandle()

    receipt = await run_upload(uploader, handle, deadline_s=10.0)

    assert receipt.ok is True
    assert receipt.telegram_message_id == 9001
    assert len(bot.calls) == 2
    assert sleep.sleeps == [1.0]
    # The retry re-uploads the exact same bytes (the stream was rewound) and its
    # timeouts are capped to the budget remaining after the wait.
    assert [call["bytes"] for call in bot.calls] == [FILE_MARKER, FILE_MARKER]
    assert bot.calls[1]["read_timeout"] == pytest.approx(9.0)
    assert bot.calls[0]["read_timeout"] == pytest.approx(10.0)
    assert log.fields_for("telegram.file_upload_flooded")["waited"] is True
    assert "telegram.file_uploaded" in log.events


async def test_retry_after_retry_is_attempted_at_most_once() -> None:
    clock = FakeClock()
    sleep = RecordingSleep(clock)
    bot = FakeUploadBot(retry_after(1), retry_after(2), None)
    uploader = make_uploader(bot, clock=clock, sleep=sleep)

    receipt = await run_upload(uploader, deadline_s=10.0)

    assert receipt.ok is False
    assert receipt.error_code == "telegram_unavailable"
    assert receipt.retry_after_s == 2
    assert len(bot.calls) == 2
    assert sleep.sleeps == [1.0]


async def test_retry_after_outside_the_budget_is_not_waited() -> None:
    clock = FakeClock()
    sleep = RecordingSleep(clock)
    bot, log = FakeUploadBot(retry_after(5), None), RecordingLogger()
    uploader = make_uploader(bot, clock=clock, logger=log, sleep=sleep)

    receipt = await run_upload(uploader, deadline_s=1.0)

    assert receipt.ok is False
    assert receipt.error_code == "telegram_unavailable"
    assert receipt.retry_after_s == 5
    assert sleep.sleeps == []
    assert len(bot.calls) == 1
    flooded = log.fields_for("telegram.file_upload_flooded")
    assert flooded["waited"] is False
    assert flooded["retry_after_s"] == 5


async def test_retry_after_beyond_the_max_wait_is_surfaced_even_with_a_large_budget() -> None:
    clock = FakeClock()
    sleep = RecordingSleep(clock)
    bot = FakeUploadBot(retry_after(60), None)
    uploader = make_uploader(bot, clock=clock, sleep=sleep)

    receipt = await run_upload(uploader, deadline_s=120.0)

    assert receipt.ok is False
    assert receipt.error_code == "telegram_unavailable"
    assert receipt.retry_after_s == 60
    assert sleep.sleeps == []
    assert len(bot.calls) == 1


async def test_an_unrewindable_stream_is_not_retried_after_retry_after() -> None:
    class NonSeekableStream:
        def __init__(self, data: bytes) -> None:
            self._data = data
            self._offset = 0

        def read(self) -> bytes:
            chunk = self._data[self._offset :]
            self._offset = len(self._data)
            return chunk

    class StreamHandle(FakeHandle):
        def __init__(self) -> None:
            super().__init__()
            self.stream = NonSeekableStream(FILE_MARKER)  # type: ignore[assignment]

    clock = FakeClock()
    sleep = RecordingSleep(clock)
    bot = FakeUploadBot(retry_after(1), None)
    uploader = make_uploader(bot, clock=clock, sleep=sleep)

    receipt = await run_upload(uploader, StreamHandle(), deadline_s=10.0)

    assert receipt.ok is False
    assert receipt.error_code == "telegram_unavailable"
    assert receipt.retry_after_s == 1
    assert len(bot.calls) == 1
    assert sleep.sleeps == []


# --------------------------------------------------------------------------- #
# Failure mapping
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (Forbidden("bot was blocked by the user"), "telegram_rejected"),
        (BadRequest("Chat not found"), "telegram_rejected"),
        (BadRequest("Can't parse document"), "telegram_rejected"),
        (BadRequest("File is too big"), "telegram_too_large"),
        (BadRequest("Request Entity Too Large"), "telegram_too_large"),
        (BadRequest("File size exceeds the maximum"), "telegram_too_large"),
        (NetworkError("connection reset"), "telegram_unavailable"),
        (TimedOut("timed out"), "telegram_unavailable"),
        (RuntimeError("unexpected transport bug"), "telegram_unavailable"),
    ],
)
async def test_failures_map_to_the_frozen_upload_codes(error: BaseException, expected: str) -> None:
    bot, log = FakeUploadBot(error), RecordingLogger()
    uploader = make_uploader(bot, logger=log)

    receipt = await run_upload(uploader)

    assert receipt == UploadReceipt(
        ok=False, telegram_message_id=None, error_code=expected, retry_after_s=None
    )
    fields = log.fields_for("telegram.file_upload_failed")
    assert fields["error_code"] == expected
    assert fields["artifact_id"] == ARTIFACT_ID
    assert fields["size_bytes"] == len(FILE_MARKER)
    assert fields["error_class"] == type(error).__name__


# --------------------------------------------------------------------------- #
# Cancellation
# --------------------------------------------------------------------------- #


async def test_cancellation_propagates() -> None:
    bot = BlockingUploadBot()
    log = RecordingLogger()
    uploader = make_uploader(bot, logger=log)
    handle = FakeHandle()

    task = asyncio.create_task(
        uploader.upload(
            OWNER_CHAT_ID,
            handle,
            caption="c",
            filename=FILENAME,
            mime=MIME,
            deadline_s=5.0,
        )
    )
    await bot.started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert bot.calls == 1
    assert "telegram.file_upload_failed" not in log.events


# --------------------------------------------------------------------------- #
# Rate limiter
# --------------------------------------------------------------------------- #


async def test_limiter_spends_one_token_per_upload_and_reports_refusal() -> None:
    clock = FakeClock()
    limiter = RateLimiter(burst=2, per_minute=60, clock=clock)
    bot, log = FakeUploadBot(), RecordingLogger()
    uploader = make_uploader(bot, clock=clock, limiter=limiter, logger=log)

    first = await run_upload(uploader, FakeHandle())
    second = await run_upload(uploader, FakeHandle())
    third = await run_upload(uploader, FakeHandle())

    assert first.ok is True
    assert second.ok is True
    assert third.ok is False
    assert third.error_code == "telegram_unavailable"
    assert isinstance(third.retry_after_s, int) and third.retry_after_s >= 1
    assert len(bot.calls) == 2
    throttled = log.fields_for("telegram.file_upload_throttled")
    assert throttled["error_code"] == "telegram_unavailable"
    assert throttled["retry_after_s"] == third.retry_after_s


# --------------------------------------------------------------------------- #
# Logging hygiene
# --------------------------------------------------------------------------- #


async def test_no_caption_bytes_token_or_path_reaches_a_log_record() -> None:
    caption = f"{CAPTION_MARKER} {TOKEN_MARKER} {PATH_MARKER}"
    log = RecordingLogger()
    bot = FakeUploadBot(NetworkError(f"raw transport detail {TOKEN_MARKER}"))
    uploader = make_uploader(bot, logger=log)
    handle = FakeHandle(FILE_MARKER)

    receipt = await run_upload(uploader, handle, caption=caption)

    assert receipt.ok is False
    rendered = log.rendered()
    assert caption not in rendered
    assert CAPTION_MARKER not in rendered
    assert FILE_MARKER.decode() not in rendered
    assert TOKEN_MARKER not in rendered
    assert PATH_MARKER not in rendered
    assert "raw transport detail" not in rendered
    for _level, _event, fields in log.records:
        assert set(fields) <= ALLOWED_LOG_KEYS
        assert "caption" not in fields
        assert "filename" not in fields
        assert "path" not in fields
        assert "document" not in fields
        assert "text" not in fields


async def test_success_log_carries_only_ids_sizes_and_codes() -> None:
    log = RecordingLogger()
    uploader = make_uploader(FakeUploadBot(), logger=log)

    await run_upload(uploader, FakeHandle(), caption=f"secret {CAPTION_MARKER}")

    [(_level, event, fields)] = log.records
    assert event == "telegram.file_uploaded"
    assert set(fields) <= ALLOWED_LOG_KEYS
    assert fields["artifact_id"] == ARTIFACT_ID
    assert fields["size_bytes"] == len(FILE_MARKER)
    assert fields["telegram_message_id"] == 9001
    assert fields["outcome"] == "ok"
    assert CAPTION_MARKER not in log.rendered()
