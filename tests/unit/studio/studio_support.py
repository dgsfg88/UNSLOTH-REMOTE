"""Shared, offline fakes for the Studio bridge tests (task P4-1).

Nothing here touches a real Studio, a real port or a real credential: the "key" is a
documented-shape placeholder and every response comes from an
``httpx.MockTransport`` script. The clock is
:class:`~unsloth_remote.monitoring.clock.ManualClock`, whose ``sleep_until``
teleports, so a backoff test asserts the timeline instead of waiting for it.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr

from unsloth_remote.config import LoggingSettings, SecuritySettings, Settings, StudioSettings
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.monitoring.logging import configure_logging
from unsloth_remote.studio import StudioClient

#: Fake Studio key in the documented ``sk-unsloth-`` shape (§4.8.5), so a redaction
#: test has something real to mask and a reviewer sees no live credential.
STUDIO_KEY = "sk-unsloth-" + "Q7w8E9r0" * 5

#: The loopback base URL a validated configuration would carry (§4.5.3 default).
BASE_URL = "http://127.0.0.1:8888"

#: A real ``x-unsloth-monitor-id`` value observed in ``STUDIO_API`` §4.3 (E19).
MONITOR_ID = "apireq_d6d8e065fc1342e0ac31f95a9b39fce9"

#: Fixed instant the deterministic clock starts from.
START = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

#: Frozen monotonic reading the clock starts from (so "now - deadline" never inverts).
START_MONO = 1000.0

_SSE_BODY = (
    b'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n'
    b'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"content":"OK"}}]}\n\n'
    b'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)


def studio_settings(**overrides: Any) -> StudioSettings:
    """Build a valid ``StudioSettings`` with the fake key.

    Args:
        **overrides: field values replacing the defaults (``max_retries``,
            ``read_timeout_s`` …).

    Returns:
        A frozen :class:`~unsloth_remote.config.StudioSettings`.

    Failure modes: :class:`pydantic.ValidationError` for an out-of-range value.
    """
    values: dict[str, Any] = {"base_url": BASE_URL, "api_key": SecretStr(STUDIO_KEY)}
    values.update(overrides)
    return StudioSettings(**values)


def full_settings(*, level: str = "INFO") -> Settings:
    """Build a complete ``Settings`` tree for :func:`configure_logging`.

    Args:
        level: ``logging.level``; ``DEBUG`` is needed to see a successful attempt
            record, because a success is logged at DEBUG.

    Returns:
        A frozen :class:`~unsloth_remote.config.Settings`.

    Failure modes: :class:`pydantic.ValidationError` for an invalid field.
    """
    return Settings(
        studio=studio_settings(),
        security=SecuritySettings(),
        logging=LoggingSettings(level=level, console=True, file=Path("logs/app.jsonl")),
    )


@contextmanager
def capture_logs(level: str = "INFO") -> Iterator[StringIO]:
    """Install the real logging pipeline over a captured stream for one test.

    Args:
        level: ``logging.level`` for the capture (``DEBUG`` shows success records).

    Yields:
        The stream; parse it with :func:`records`.

    Failure modes: none; the pipeline is always closed.
    """
    stream = StringIO()
    setup = configure_logging(full_settings(level=level), console_stream=stream, file_output=False)
    try:
        yield stream
    finally:
        setup.close()


def records(stream: StringIO) -> list[dict[str, Any]]:
    """Parse captured JSON log lines into dictionaries."""
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def scripted(
    *steps: httpx.Response | BaseException,
) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    """Build a transport that replays ``steps`` in order and records every request.

    Args:
        *steps: responses to return, or exceptions to raise, in attempt order. A
            response object is reused as-is; build a new one per step so
            ``is_closed`` assertions stay meaningful.

    Returns:
        ``(transport, requests)``; ``requests`` grows as the client is exercised.

    Failure modes: an extra call beyond the script raises
    :class:`AssertionError` — an unexpected retry must fail the test loudly.
    """
    requests: list[httpx.Request] = []
    queue: list[httpx.Response | BaseException] = list(steps)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if not queue:
            raise AssertionError("the transport was called more often than the script allows")
        step = queue.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    return httpx.MockTransport(handler), requests


def json_response(
    status: int, payload: Any = None, *, headers: Mapping[str, str] | None = None
) -> httpx.Response:
    """Build a JSON response, optionally with extra headers."""
    merged = {"content-type": "application/json"}
    merged.update(headers or {})
    return httpx.Response(status, json=payload, headers=merged)


def sse_response(*, headers: Mapping[str, str] | None = None) -> httpx.Response:
    """Build a ``200`` ``text/event-stream`` response with the verified SSE framing."""
    merged = {"content-type": "text/event-stream; charset=utf-8", "cache-control": "no-cache"}
    merged.update(headers or {})
    return httpx.Response(200, stream=BodyStream(_SSE_BODY), headers=merged)


class BrokenStream(httpx.AsyncByteStream):
    """A stream that yields one chunk and then breaks, as a dropped SSE connection does."""

    def __init__(self, first: bytes = b'data: {"a":1}\n\n') -> None:
        """Store the chunk to deliver before the failure. Failure modes: none."""
        self._first = first

    async def __aiter__(self) -> AsyncIterator[bytes]:  # type: ignore[override]
        """Yield one chunk, then raise the transport error httpx raises on a reset."""
        yield self._first
        raise httpx.ReadError("connection lost")


class BodyStream(httpx.AsyncByteStream):
    """A real (unread) body stream, so ``is_closed`` behaves as it does on a socket.

    ``httpx.Response(content=…)`` is read and closed by ``Response.__init__``, which
    would make a "the handle closes the stream" assertion vacuous. A response built with
    ``stream=BodyStream(…)`` starts open, exactly like a network response.
    """

    def __init__(self, *chunks: bytes) -> None:
        """Store the chunks to deliver in order. Failure modes: none."""
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:  # type: ignore[override]
        """Yield each chunk, then end the body."""
        for chunk in self._chunks:
            yield chunk


def make_client(
    *steps: httpx.Response | BaseException,
    clock: ManualClock | None = None,
    rand: Callable[[], float] | None = None,
    settings: StudioSettings | None = None,
    **kwargs: Any,
) -> tuple[StudioClient, list[httpx.Request]]:
    """Build a client over a scripted transport, a manual clock and fixed jitter.

    Args:
        *steps: the transport script (see :func:`scripted`).
        clock: the injected clock; defaults to a fresh :class:`ManualClock`.
        rand: the jitter source; defaults to ``lambda: 1.0`` so a backoff is exactly
            its nominal value.
        settings: the ``studio.*`` section; defaults to :func:`studio_settings`.
        **kwargs: forwarded to :class:`~unsloth_remote.studio.StudioClient`.

    Returns:
        ``(client, requests)``. The caller closes the client.

    Failure modes: none.
    """
    transport, requests = scripted(*steps)
    client = StudioClient(
        settings if settings is not None else studio_settings(),
        clock=clock if clock is not None else ManualClock(START, monotonic=START_MONO),
        ids=SequenceIdGenerator(),
        transport=transport,
        rand=rand if rand is not None else (lambda: 1.0),
        **kwargs,
    )
    return client, requests


@asynccontextmanager
async def opened(
    *steps: httpx.Response | BaseException, **kwargs: Any
) -> AsyncIterator[tuple[StudioClient, list[httpx.Request]]]:
    """Like :func:`make_client`, but always closes the client."""
    client, requests = make_client(*steps, **kwargs)
    try:
        yield client, requests
    finally:
        await client.aclose()
