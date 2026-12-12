"""The chat path wired to the real logging pipeline and a fake Studio (task P4-3).

This is an integration test in the §4.8.9 sense: ``studio.chat`` + ``studio.api_client`` +
``studio.models`` + ``monitoring.logging``/``monitoring.redaction`` cooperate against a fake
Studio served by ``httpx.MockTransport``. It proves the seam the Telegram ``/chat`` command
(P3-4) and the phone-chat policy (Q-4.8) will build on:

* one non-streaming turn and one streamed turn both complete, with usage, ids and the
  ``x-unsloth-monitor-id`` crossing the boundary;
* the request the fake receives is tool-free (``mcp_enabled: false``, no ``tools``/
  ``tool_choice``/``enable_tools``) and the stream carries ``X-Unsloth-Events: 1``;
* closing the stream mid-answer is the cancel path: the fake sees its body stream closed,
  the client sends no second request, and there is no ``/api/inference/cancel`` call;
* down / rejected key / route drift / missing model / malformed stream are five different
  typed answers, and none of them contains Studio's message text;
* the log records carry ids and counts only — never the credential, the prompt or the
  answer.

No network, no real Studio, no credential.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from unsloth_remote.config import LoggingSettings, SecuritySettings, Settings, StudioSettings
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.monitoring.logging import LoggingSetup, configure_logging
from unsloth_remote.ports import ChatChunk, ChatMessage, ChatRequest, Origin, TokenUsage
from unsloth_remote.studio import StudioClient, StudioError
from unsloth_remote.studio.chat import (
    CHAT_ROUTE,
    EVENTS_HEADER,
    EVENTS_HEADER_VALUE,
    SSE_DONE,
    StudioChat,
    StudioNoModelError,
)

pytestmark = pytest.mark.integration

STUDIO_KEY = "sk-unsloth-" + "Q7w8E9r0" * 5
BASE_URL = "http://127.0.0.1:8888"
MONITOR_ID = "apireq_d6d8e065fc1342e0ac31f95a9b39fce9"
ID_QWEN = "HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive"
COMPLETION_ID = "chatcmpl-e2acbfb8db9e"
CREATED = 1797068356
ORIGIN = Origin(
    module="telegram",
    corr_id="corr_0123456789abcdef",
    received_at=datetime(2026, 12, 12, 12, 0, tzinfo=UTC),
)
SSE_HEADERS = {
    "content-type": "text/event-stream; charset=utf-8",
    "cache-control": "no-cache",
    "x-accel-buffering": "no",
}
MODEL_NOT_FOUND_404: dict[str, Any] = {
    "error": {
        "message": (
            "The model 'unsloth/does-not-exist' is not downloaded on this server. "
            "Available models: HauhauCS/Gemma-4-E4B-Uncensored-HauhauCS-Aggressive."
        ),
        "type": "not_found_error",
        "param": "model",
        "code": "model_not_found",
    }
}
OPENAI_401: dict[str, Any] = {
    "error": {
        "message": "Not authenticated",
        "type": "authentication_error",
        "param": None,
        "code": None,
    }
}


def _frame(payload: dict[str, Any]) -> bytes:
    """Encode one ``data: <json>`` frame with its terminating blank line."""
    return b"data: " + json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n\n"


def _content(text: str) -> bytes:
    """One content frame (id/model/created exactly as E13 sent them)."""
    return _frame(
        {
            "id": COMPLETION_ID,
            "object": "chat.completion.chunk",
            "created": CREATED,
            "model": ID_QWEN,
            "choices": [{"index": 0, "delta": {"content": text}}],
        }
    )


def _role() -> bytes:
    """The role-only first frame of every verified stream."""
    return _frame(
        {
            "id": COMPLETION_ID,
            "object": "chat.completion.chunk",
            "created": CREATED,
            "model": ID_QWEN,
            "choices": [{"index": 0, "delta": {"role": "assistant"}}],
        }
    )


def _finish(reason: str = "stop") -> bytes:
    """The terminal chat frame."""
    return _frame(
        {
            "id": COMPLETION_ID,
            "object": "chat.completion.chunk",
            "created": CREATED,
            "model": ID_QWEN,
            "choices": [{"index": 0, "delta": {}, "finish_reason": reason}],
        }
    )


def _usage() -> bytes:
    """The E14 usage chunk (``choices: []``, ``usage``, ``timings``)."""
    return _frame(
        {
            "id": COMPLETION_ID,
            "object": "chat.completion.chunk",
            "created": CREATED,
            "model": ID_QWEN,
            "choices": [],
            "usage": {
                "prompt_tokens": 14,
                "completion_tokens": 2,
                "total_tokens": 16,
                "prompt_tokens_details": {"cached_tokens": 0, "audio_tokens": 0},
            },
            "timings": {"prompt_n": 14, "predicted_n": 2},
        }
    )


def _done() -> bytes:
    """The terminal ``data: [DONE]`` payload."""
    return b"data: " + SSE_DONE.encode("utf-8") + b"\n\n"


def _completion(content: str = "OK") -> dict[str, Any]:
    """The E11 non-streaming body."""
    return {
        "id": COMPLETION_ID,
        "object": "chat.completion",
        "created": CREATED,
        "model": ID_QWEN,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": content,
                    "refusal": None,
                    "reasoning_content": None,
                    "tool_calls": None,
                    "audio": None,
                },
                "finish_reason": "stop",
                "logprobs": None,
            }
        ],
        "usage": {
            "prompt_tokens": 16,
            "completion_tokens": 2,
            "total_tokens": 18,
            "prompt_tokens_details": {"cached_tokens": 0, "audio_tokens": 0},
            "completion_tokens_details": {
                "reasoning_tokens": 0,
                "audio_tokens": 0,
                "accepted_prediction_tokens": 0,
                "rejected_prediction_tokens": 0,
            },
        },
        "system_fingerprint": None,
    }


class RecordingSse(httpx.AsyncByteStream):
    """An SSE body that records how much it delivered and whether it was closed.

    ``__aiter__`` awaits between frames, so a client that closes mid-answer really does
    interrupt the producer (which is what "cancel by closing the connection" means).
    """

    def __init__(self, *chunks: bytes) -> None:
        """Store the chunks. Failure modes: none."""
        self._chunks = chunks
        self.delivered = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:  # type: ignore[override]
        """Yield each chunk after a scheduling point."""
        for chunk in self._chunks:
            await asyncio.sleep(0)
            self.delivered += 1
            yield chunk

    async def aclose(self) -> None:
        """Record that the client closed the connection."""
        self.closed = True


class FakeStudio:
    """A stand-in for the one route this task may call, plus the resident probe.

    Every other path is a ``404`` ``{"detail": …}`` (route drift), and every request is
    recorded so a test can assert what was (and was not) sent.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.credentials: list[str] = []
        self.bodies: list[dict[str, Any]] = []
        self.event_headers: list[str | None] = []
        self.streams: list[RecordingSse] = []
        self.down = False
        self.reject_key = False
        self.no_model = False
        self.hide_chat_route = False
        self.malformed_sse = False
        self.resident = True
        self.stream_frames: tuple[bytes, ...] = (
            _role(),
            _content("OK"),
            _finish(),
            _done(),
        )

    def transport(self) -> httpx.MockTransport:
        """Build the offline transport over :meth:`_handle`."""
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        route = request.url.path
        self.calls.append((request.method, route))
        self.credentials.append(request.headers.get("authorization", ""))
        if self.reject_key:
            return httpx.Response(401, json=OPENAI_401, headers={"www-authenticate": "Bearer"})
        if (request.method, route) == ("POST", CHAT_ROUTE):
            return self._chat(request)
        if (request.method, route) == ("GET", "/api/inference/loaded-models"):
            data = (
                [{"id": ID_QWEN, "object": "model", "created": CREATED, "loaded": True}]
                if self.resident
                else []
            )
            return httpx.Response(200, json={"object": "list", "data": data})
        return httpx.Response(404, json={"detail": "API endpoint not found"})

    def _chat(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert isinstance(body, dict)
        self.bodies.append(body)
        self.event_headers.append(request.headers.get(EVENTS_HEADER.lower()))
        if self.hide_chat_route:
            return httpx.Response(404, json={"detail": "API endpoint not found"})
        if self.no_model:
            return httpx.Response(404, json=MODEL_NOT_FOUND_404)
        if not body.get("stream"):
            return httpx.Response(
                200,
                json=_completion(),
                headers={
                    "content-type": "application/json",
                    "x-unsloth-monitor-id": MONITOR_ID,
                },
            )
        frames = list(self.stream_frames)
        if self.malformed_sse:
            frames.insert(1, b"data: {not-json}\n\n")
        elif body.get("stream_options", {}).get("include_usage"):
            frames.insert(len(frames) - 1, _usage())
        body_stream = RecordingSse(*frames)
        self.streams.append(body_stream)
        headers = dict(SSE_HEADERS)
        headers["x-unsloth-monitor-id"] = MONITOR_ID
        return httpx.Response(200, stream=body_stream, headers=headers)

    @property
    def routes(self) -> list[str]:
        """The routes the fake answered, in call order."""
        return [route for _method, route in self.calls]


def _settings(*, level: str = "DEBUG") -> Settings:
    """A complete settings tree for the real logging pipeline."""
    return Settings(
        studio=StudioSettings(base_url=BASE_URL, api_key=SecretStr(STUDIO_KEY)),
        security=SecuritySettings(),
        logging=LoggingSettings(level=level, console=True, file=Path("logs/app.jsonl")),
    )


@pytest.fixture
def capture() -> Any:
    """Install the real logging pipeline over a captured stream."""
    setups: list[LoggingSetup] = []
    streams: list[StringIO] = []

    def _configure(level: str = "DEBUG") -> StringIO:
        stream = StringIO()
        streams.append(stream)
        setups.append(
            configure_logging(_settings(level=level), console_stream=stream, file_output=False)
        )
        return stream

    yield _configure
    for setup in setups:
        setup.close()


def _records(stream: StringIO) -> list[dict[str, Any]]:
    """Parse captured JSON log lines into dictionaries."""
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def _chat_client(studio: FakeStudio, settings: StudioSettings) -> tuple[StudioClient, StudioChat]:
    """Build the real client (over the fake transport) and the chat service."""
    client = StudioClient(
        settings,
        clock=ManualClock(),
        ids=SequenceIdGenerator(),
        transport=studio.transport(),
        rand=lambda: 1.0,
    )
    return client, StudioChat(client, settings)


def _turn() -> ChatRequest:
    """One phone turn: a system persona line plus the user's message."""
    return ChatRequest(
        messages=(
            ChatMessage(role="system", content="You are terse."),
            ChatMessage(role="user", content="Reply with exactly OK"),
        ),
        model_id=ID_QWEN,
        max_tokens=8,
        temperature=0.0,
    )


def _read_timeout(request: httpx.Request) -> float:
    """Return the read timeout httpx recorded for one request."""
    timeout = request.extensions.get("timeout")
    assert isinstance(timeout, dict)
    return float(timeout["read"])


# --------------------------------------------------------------------------- #
# Happy paths
# --------------------------------------------------------------------------- #


async def test_a_phone_turn_completes_and_the_fake_sees_a_tool_free_request(
    capture: Any,
) -> None:
    """One POST, one typed result, the resident probe, and logs without text or key."""
    stream = capture()
    studio = FakeStudio()
    settings = _settings().studio
    client, chat = _chat_client(studio, settings)
    try:
        result = await chat.complete(_turn(), origin=ORIGIN)
        resident = await chat.loaded_models(corr_id=ORIGIN.corr_id)
    finally:
        await client.aclose()

    assert result.content == "OK"
    assert result.finish_reason == "stop"
    assert result.usage == TokenUsage(prompt=16, completion=2, total=18)
    assert result.model_id == ID_QWEN
    assert result.monitor_id == MONITOR_ID
    assert result.created_id == COMPLETION_ID
    assert [row.model_id for row in resident] == [ID_QWEN]

    # The payload is the phone-chat one: tool-free, with the load-scale read budget.
    body = studio.bodies[0]
    assert body["mcp_enabled"] is False
    assert body["stream"] is False
    assert body["max_tokens"] == 8
    assert [message["role"] for message in body["messages"]] == ["system", "user"]
    for forbidden in ("tools", "tool_choice", "enable_tools"):
        assert forbidden not in body
    assert studio.routes == [CHAT_ROUTE, "/api/inference/loaded-models"]
    assert studio.credentials == [f"Bearer {STUDIO_KEY}"] * 2
    assert not any("cancel" in route for route in studio.routes)

    attempts = [item for item in _records(stream) if item.get("event") == "studio.request"]
    assert len(attempts) == 2
    assert {item["corr_id"] for item in attempts} == {ORIGIN.corr_id}
    assert all(item["outcome"] == "ok" for item in attempts)
    assert all(item.get("reason") is None for item in attempts)
    chat_records = [item for item in _records(stream) if item.get("event") == "studio.chat"]
    assert len(chat_records) == 1
    assert chat_records[0]["content_chars"] == 2
    assert chat_records[0]["usage_total"] == 18
    assert chat_records[0]["studio_monitor_id"] == MONITOR_ID
    assert STUDIO_KEY not in stream.getvalue()
    assert "Reply with exactly OK" not in stream.getvalue()
    assert "You are terse." not in stream.getvalue()


async def test_a_streamed_turn_is_assembled_and_requests_the_event_channel(capture: Any) -> None:
    """A full stream with usage: deltas, final result, and the §6.2 header on the wire."""
    capture()
    studio = FakeStudio()
    settings = _settings().studio
    client, chat = _chat_client(studio, settings)
    request = ChatRequest(
        messages=(ChatMessage(role="user", content="Reply with exactly OK"),),
        model_id=ID_QWEN,
        max_tokens=8,
        include_usage=True,
        thread_id="ur7c1f0d2a",
    )
    try:
        async with chat.stream(request, origin=ORIGIN) as handle:
            chunks: list[ChatChunk] = [chunk async for chunk in handle]
            result = handle.result
    finally:
        await client.aclose()

    assert studio.event_headers == [EVENTS_HEADER_VALUE]
    body = studio.bodies[0]
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
    assert body["mcp_enabled"] is False
    assert body["thread_id"] == "ur7c1f0d2a"
    assert studio.calls == [("POST", CHAT_ROUTE)]

    assert [chunk.delta_text for chunk in chunks] == ["OK", "", ""]
    assert chunks[-1].usage == TokenUsage(prompt=14, completion=2, total=16)
    assert result is not None
    assert result.content == "OK"
    assert result.finish_reason == "stop"
    assert result.monitor_id == MONITOR_ID
    assert result.created_id == COMPLETION_ID
    assert handle.completed is True
    assert handle.closed is True
    assert studio.streams[0].delivered == 5  # role, content, finish, usage, [DONE]
    assert studio.streams[0].closed is True


async def test_closing_mid_stream_disconnects_and_calls_no_cancel_route(capture: Any) -> None:
    """§4.4/E15: closing the connection is the cancel; nothing else is sent."""
    capture()
    studio = FakeStudio()
    studio.stream_frames = (
        (_role(),)
        + tuple(_content(part) for part in "ABCDEFGHIJ")
        + (
            _finish(),
            _done(),
        )
    )
    settings = _settings().studio
    client, chat = _chat_client(studio, settings)
    try:
        handle = chat.stream(_turn(), origin=ORIGIN)
        async with handle:
            first = await anext(handle)
            assert first.delta_text == "A"
        assert handle.completed is False
    finally:
        await client.aclose()

    assert len(studio.calls) == 1
    assert studio.routes == [CHAT_ROUTE]
    assert studio.streams[0].closed is True
    assert studio.streams[0].delivered < 12  # the answer was interrupted, not drained
    assert not any("cancel" in route for route in studio.routes)
    assert not any("active-generations" in route for route in studio.routes)


# --------------------------------------------------------------------------- #
# Failure paths
# --------------------------------------------------------------------------- #


async def test_a_model_that_is_not_downloaded_is_typed_without_studio_text(capture: Any) -> None:
    """§4.1: ``404 model_not_found`` becomes ``studio_no_model`` for both entry points."""
    capture()
    studio = FakeStudio()
    studio.no_model = True
    settings = _settings().studio
    client, chat = _chat_client(studio, settings)
    try:
        with pytest.raises(StudioNoModelError) as complete_error:
            await chat.complete(_turn(), origin=ORIGIN)
        with pytest.raises(StudioNoModelError) as stream_error:
            async with chat.stream(_turn(), origin=ORIGIN):
                pass  # pragma: no cover - the request never opens
    finally:
        await client.aclose()

    for caught in (complete_error, stream_error):
        assert caught.value.code == "studio_no_model"
        assert caught.value.retryable is False
        assert caught.value.model_id == ID_QWEN
        assert "Available models" not in caught.value.user_message
        assert "HauhauCS/Gemma" not in caught.value.user_message
    assert len(studio.calls) == 2


async def test_down_rejected_and_drifted_are_three_different_answers(capture: Any) -> None:
    """The three "it did not work" cases must never collapse into one message."""
    capture()
    settings = _settings().studio

    down = FakeStudio()
    down.down = True
    client, chat = _chat_client(down, settings)
    try:
        with pytest.raises(StudioError) as down_error:
            await chat.complete(_turn(), origin=ORIGIN)
    finally:
        await client.aclose()

    rejected = FakeStudio()
    rejected.reject_key = True
    client, chat = _chat_client(rejected, settings)
    try:
        with pytest.raises(StudioError) as rejected_error:
            await chat.complete(_turn(), origin=ORIGIN)
    finally:
        await client.aclose()

    drifted = FakeStudio()
    drifted.hide_chat_route = True
    client, chat = _chat_client(drifted, settings)
    try:
        with pytest.raises(StudioError) as drift_error:
            await chat.complete(_turn(), origin=ORIGIN)
    finally:
        await client.aclose()

    assert down_error.value.code == "studio_unavailable"
    assert down_error.value.reason == "connect_failed"
    assert rejected_error.value.code == "studio_auth_rejected"
    assert rejected_error.value.retryable is False
    assert drift_error.value.code == "studio_route_missing"
    assert not isinstance(drift_error.value, StudioNoModelError)
    assert len(down.calls) == 0  # nothing reached the server
    assert len(rejected.calls) == 1
    assert len(drifted.calls) == 1


async def test_a_malformed_stream_is_one_terminal_error_and_closes_the_connection(
    capture: Any,
) -> None:
    """A garbled frame is ``studio_stream_error``; it is not retried and leaks no bytes."""
    capture()
    studio = FakeStudio()
    studio.malformed_sse = True
    settings = _settings().studio
    client, chat = _chat_client(studio, settings)
    try:
        with pytest.raises(StudioError) as caught:
            async with chat.stream(_turn(), origin=ORIGIN) as handle:
                async for _chunk in handle:
                    pass
    finally:
        await client.aclose()

    assert caught.value.code == "studio_stream_error"
    assert caught.value.reason == "payload_invalid"
    assert caught.value.route == CHAT_ROUTE
    assert "not-json" not in str(caught.value)
    assert len(studio.calls) == 1
    assert studio.streams[0].closed is True
    assert studio.credentials == [f"Bearer {STUDIO_KEY}"]
