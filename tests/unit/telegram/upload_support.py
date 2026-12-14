"""Shared fakes for the P5-8b ``TelegramFileUploader`` tests (offline, no Bot API).

A fake :class:`EgressHandle` exposes the protocol shape with a sentinel ``path``
property that fails loudly if the uploader ever tries to touch a filesystem path, a
recording bot that mimics PTB reading the stream into memory and answers with a
message id (or a scripted exception), a structured logger, and a monotonic clock.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from typing import Any

OWNER_CHAT_ID = 4_242_424_242
ARTIFACT_ID = "art_0123456789abcdefghijklmnop"
FILENAME = f"{ARTIFACT_ID}.bin"
MIME = "application/octet-stream"
CAPTION_MARKER = "CAPTION-BODY-MARKER-do-not-log-7a1e"
FILE_MARKER = b"FILE-BYTES-MARKER-do-not-log-3b2c"
TOKEN_MARKER = "123456789:" + "A1b2C3d4" * 4 + "xyz"
PATH_MARKER = r"C:\Users\owner\private\secrets\artifact.bin"


class RecordingLogger:
    """``ComponentLogger`` stand-in that keeps every record in memory."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict[str, Any]]] = []

    def debug(self, event: str, **fields: Any) -> None:
        self.records.append(("debug", event, fields))

    def info(self, event: str, **fields: Any) -> None:
        self.records.append(("info", event, fields))

    def warning(self, event: str, **fields: Any) -> None:
        self.records.append(("warning", event, fields))

    def error(self, event: str, **fields: Any) -> None:
        self.records.append(("error", event, fields))

    @property
    def events(self) -> list[str]:
        return [event for _level, event, _fields in self.records]

    def fields_for(self, event: str) -> dict[str, Any]:
        for _level, name, fields in reversed(self.records):
            if name == event:
                return fields
        raise AssertionError(f"no log record for {event!r}; saw {self.events}")

    def rendered(self) -> str:
        return repr(self.records)


class FakeClock:
    """Deterministic monotonic clock for deadlines and the rate limiter."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class FakeHandle:
    """The ``EgressHandle`` surface; touching ``path`` fails the test."""

    def __init__(
        self,
        data: bytes = FILE_MARKER,
        *,
        artifact_id: str = ARTIFACT_ID,
        filename: str = FILENAME,
        detected_mime: str = MIME,
    ) -> None:
        self.artifact_id = artifact_id
        self.size_bytes = len(data)
        self.sha256 = "0" * 64
        self.filename = filename
        self.detected_mime = detected_mime
        self.stream = io.BytesIO(data)
        # A file object's ``name`` can be a real filesystem path; the uploader must
        # never derive anything from it.
        self.stream.name = PATH_MARKER  # type: ignore[attr-defined]
        self.path_touched = False

    @property
    def path(self) -> str:
        """Sentinel: any access is a contract violation (no path attribute may be used)."""
        self.path_touched = True
        raise AssertionError("uploader must not access a filesystem path")

    def fileno(self) -> int:
        raise AssertionError("uploader must not call fileno")

    def __enter__(self) -> FakeHandle:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        self.stream.close()


@dataclass(frozen=True, slots=True)
class SentMessage:
    """A Bot API ``Message`` stand-in: the uploader only reads ``message_id``."""

    message_id: int


class FakeUploadBot:
    """Record ``send_document`` calls and raise one scripted outcome per call, in order.

    Like PTB, each call reads the whole passed stream into memory before returning or
    raising, so a retry must rewind the descriptor to upload the same bytes.
    """

    def __init__(
        self,
        *outcomes: BaseException | object | None,
        repeat: BaseException | object | None = None,
        first_message_id: int = 9001,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._outcomes = list(outcomes)
        self._repeat = repeat
        self._next_id = first_message_id

    async def send_document(
        self,
        chat_id: int,
        document: object,
        **kwargs: Any,
    ) -> object:
        data = document.read() if hasattr(document, "read") else None
        self.calls.append(
            {
                "chat_id": chat_id,
                "document": document,
                "document_name": getattr(document, "name", None),
                "bytes": data,
                **kwargs,
            }
        )
        outcome = self._outcomes.pop(0) if self._outcomes else self._repeat
        if outcome is None:
            message = SentMessage(self._next_id)
            self._next_id += 1
            return message
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class BlockingUploadBot:
    """A bot whose ``send_document`` never returns, to prove deadline/cancel behaviour."""

    def __init__(self) -> None:
        import asyncio

        self.calls = 0
        self.started = asyncio.Event()
        self._gate = asyncio.Event()

    async def send_document(self, chat_id: int, document: object, **kwargs: Any) -> object:
        self.calls += 1
        self.started.set()
        await self._gate.wait()
        return SentMessage(1)  # pragma: no cover - the gate is never opened


@dataclass
class FakeApplication:
    """An ``Application``-like wrapper exposing ``.bot`` for lazy resolution tests."""

    bot: Any


@dataclass
class UploadEnv:
    """Bundle of the recording collaborators one upload test needs."""

    bot: Any = field(default_factory=FakeUploadBot)
    log: RecordingLogger = field(default_factory=RecordingLogger)
    clock: FakeClock = field(default_factory=FakeClock)
    sleeps: list[float] = field(default_factory=list)


def make_upload(
    *,
    handle_data: bytes = FILE_MARKER,
    deadline_s: float = 5.0,
) -> tuple[FakeHandle, bytes, float]:
    """Build a handle, its bytes and the budget for one upload call."""
    handle = FakeHandle(handle_data)
    return handle, handle_data, deadline_s
