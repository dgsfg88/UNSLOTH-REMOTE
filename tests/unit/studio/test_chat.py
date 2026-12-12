"""Behaviour of the Studio chat path: one completion, one SSE stream, close-to-cancel (P4-3).

Every test is offline: responses come from an ``httpx.MockTransport`` script, the clock is
a :class:`~unsloth_remote.monitoring.clock.ManualClock` that teleports instead of sleeping,
and the credential is the documented-shape placeholder of ``studio_support``. The payloads
are copied from the verified evidence in ``docs/STUDIO_API.md`` §4 (E11 non-streaming, E13
plain stream, E14 usage chunk, E19 headers), including the keys this module deliberately
ignores (``refusal``, ``reasoning_content``, ``audio``, ``timings``), so a parser that starts
reading them by accident still has to pass through the same tests.

The brief's cases are all present: non-streaming success, stream chunks, ``[DONE]``, a usage
chunk, ``finish_reason``, empty content, 401, 404 ``model_not_found``, malformed SSE, an
abrupt close, cancellation/close, the ``X-Unsloth-Events`` header, the ``mcp_enabled:false``
payload and "no secret in the logs" — plus the three guarantees the contract adds: no tool
loop is ever requested, closing is the only cancel operation, and nothing is left running.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from studio_support import (
    MONITOR_ID,
    START,
    STUDIO_KEY,
    BodyStream,
    BrokenStream,
    capture_logs,
    json_response,
    make_client,
    studio_settings,
)

from unsloth_remote.config import StudioSettings
from unsloth_remote.ports import (
    ChatChunk,
    ChatMessage,
    ChatRequest,
    ChatResult,
    LoadedModel,
    Origin,
    TokenUsage,
)
from unsloth_remote.studio import StudioError
from unsloth_remote.studio.chat import (
    CHAT_ROUTE,
    EVENTS_HEADER,
    EVENTS_HEADER_VALUE,
    SSE_DONE,
    ChatDelta,
    ChatStream,
    SseFrameDecoder,
    StudioChat,
    StudioNoModelError,
)

pytestmark = pytest.mark.unit

#: The two downloaded ids of E8; ``model`` is informational, so either may be sent.
ID_QWEN = "HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive"

#: ``chatcmpl-`` + 12 hex, observed in E11/E13.
COMPLETION_ID = "chatcmpl-e2acbfb8db9e"

#: ``created`` as the installed build sent it (E11) — a Unix epoch, not a date.
CREATED = 1797068356

#: The triggering origin a Telegram command would build (§4.4.3).
ORIGIN = Origin(module="telegram", corr_id="corr_0123456789abcdef", received_at=START)

#: Verbatim §2.2 envelope for a rejected key.
OPENAI_401: dict[str, Any] = {
    "error": {
        "message": "Not authenticated",
        "type": "authentication_error",
        "param": None,
        "code": None,
    }
}

#: Verbatim §4.1 ``404`` for an id that is not downloaded (long message abbreviated).
MODEL_NOT_FOUND_404: dict[str, Any] = {
    "error": {
        "message": (
            "The model 'unsloth/does-not-exist' is not downloaded on this server. "
            "Available models: HauhauCS/Gemma-4-E4B-Uncensored-HauhauCS-Aggressive. "
            "Download more in Unsloth Studio, or list them with GET /v1/models."
        ),
        "type": "not_found_error",
        "param": "model",
        "code": "model_not_found",
    }
}

#: Verbatim E11 non-streaming body, every key included.
COMPLETION: dict[str, Any] = {
    "id": COMPLETION_ID,
    "object": "chat.completion",
    "created": CREATED,
    "model": ID_QWEN,
    "choices": [
        {
            "index": 0,
            "message": {
                "role": "assistant",
                "content": "OK",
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

#: The usage object E14 sent, with the extra ``timings`` member left in place.
USAGE_CHUNK_USAGE: dict[str, Any] = {
    "prompt_tokens": 14,
    "completion_tokens": 2,
    "total_tokens": 16,
    "prompt_tokens_details": {"cached_tokens": 0, "audio_tokens": 0},
}

_SSE_HEADERS = {
    "content-type": "text/event-stream; charset=utf-8",
    "cache-control": "no-cache",
    "x-accel-buffering": "no",
}


# --------------------------------------------------------------------------- #
# Framing helpers (the shapes of STUDIO_API §4.3)
# --------------------------------------------------------------------------- #


def frame(payload: dict[str, Any]) -> bytes:
    """Encode one ``data: <json>`` frame with its terminating blank line."""
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return b"data: " + encoded + b"\n\n"


def role_frame(object_id: str = COMPLETION_ID) -> bytes:
    """The first frame of every verified stream: ``delta.role`` only."""
    return frame(
        {
            "id": object_id,
            "object": "chat.completion.chunk",
            "created": CREATED,
            "model": ID_QWEN,
            "choices": [{"index": 0, "delta": {"role": "assistant"}}],
        }
    )


def content_frame(text: str, object_id: str = COMPLETION_ID) -> bytes:
    """One content frame."""
    return frame(
        {
            "id": object_id,
            "object": "chat.completion.chunk",
            "created": CREATED,
            "model": ID_QWEN,
            "choices": [{"index": 0, "delta": {"content": text}}],
        }
    )


def finish_frame(reason: str = "stop", object_id: str = COMPLETION_ID) -> bytes:
    """The terminal chat frame: an empty delta plus ``finish_reason``."""
    return frame(
        {
            "id": object_id,
            "object": "chat.completion.chunk",
            "created": CREATED,
            "model": ID_QWEN,
            "choices": [{"index": 0, "delta": {}, "finish_reason": reason}],
        }
    )


def usage_frame(object_id: str = COMPLETION_ID) -> bytes:
    """The E14 usage chunk: ``choices: []``, ``usage`` and ``timings``."""
    return frame(
        {
            "id": object_id,
            "object": "chat.completion.chunk",
            "created": CREATED,
            "model": ID_QWEN,
            "choices": [],
            "usage": USAGE_CHUNK_USAGE,
            "timings": {
                "prompt_n": 14,
                "prompt_ms": 456.084,
                "prompt_per_second": 30.696,
                "predicted_n": 2,
                "predicted_ms": 20.971,
                "predicted_per_second": 47.685,
            },
        }
    )


def done_frame() -> bytes:
    """The terminal ``data: [DONE]`` payload."""
    return b"data: " + SSE_DONE.encode("utf-8") + b"\n\n"


def sse(
    *chunks: bytes,
    monitor: str | None = MONITOR_ID,
) -> httpx.Response:
    """Build a ``200`` SSE response whose body is delivered as ``chunks``.

    A custom ``stream=`` is used (not ``content=``) so the response starts *open* and
    ``is_closed`` says something real about the cancel path.
    """
    headers = dict(_SSE_HEADERS)
    if monitor is not None:
        headers["x-unsloth-monitor-id"] = monitor
    return httpx.Response(200, stream=BodyStream(*chunks), headers=headers)


def full_stream(*, usage: bool = False) -> tuple[bytes, ...]:
    """The verified frame order: role, content, finish, optional usage, ``[DONE]``."""
    frames: tuple[bytes, ...] = (role_frame(), content_frame("OK"), finish_frame("stop"))
    if usage:
        frames = frames + (usage_frame(),)
    return frames + (done_frame(),)


def body_of(request: httpx.Request) -> dict[str, Any]:
    """Decode the JSON body one recorded request carried."""
    payload = json.loads(request.content)
    assert isinstance(payload, dict)
    return payload


def read_timeout(request: httpx.Request) -> float:
    """Return the read timeout httpx recorded for one request."""
    timeout = request.extensions.get("timeout")
    assert isinstance(timeout, dict)
    return float(timeout["read"])


class GatedStream(httpx.AsyncByteStream):
    """A body that delivers one chunk and then blocks until the test cancels the reader.

    ``aclose`` is recorded, so a cancellation test can prove the connection was closed
    rather than abandoned.
    """

    def __init__(self, first: bytes, gate: asyncio.Event) -> None:
        """Store the chunk to deliver and the gate to block on. Failure modes: none."""
        self._first = first
        self._gate = gate
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:  # type: ignore[override]
        """Yield one chunk, wait on the gate, then end the body."""
        yield self._first
        await self._gate.wait()
        yield done_frame()

    async def aclose(self) -> None:
        """Record that the connection was closed (the documented cancel)."""
        self.closed = True


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


def user_turn(text: str = "Reply with exactly OK") -> ChatRequest:
    """The literal request E11 sent, as the frozen carrier."""
    return ChatRequest(
        messages=(ChatMessage(role="user", content=text),),
        model_id=ID_QWEN,
        max_tokens=8,
        temperature=0.0,
    )


@asynccontextmanager
async def opened_chat(
    *steps: httpx.Response | BaseException,
    settings: StudioSettings | None = None,
    **chat_kwargs: Any,
) -> AsyncIterator[tuple[StudioChat, list[httpx.Request]]]:
    """Yield a :class:`StudioChat` over a scripted transport, closing the client after."""
    resolved = settings if settings is not None else studio_settings()
    client, requests = make_client(*steps, settings=resolved)
    try:
        yield StudioChat(client, resolved, **chat_kwargs), requests
    finally:
        await client.aclose()


# --------------------------------------------------------------------------- #
# Non-streaming
# --------------------------------------------------------------------------- #


async def test_a_completion_is_typed_and_uses_the_verified_route() -> None:
    """E11: one POST, the answer text, finish reason, usage, ids and the monitor id."""
    async with opened_chat(
        json_response(200, COMPLETION, headers={"x-unsloth-monitor-id": MONITOR_ID})
    ) as (chat, requests):
        result = await chat.complete(user_turn(), origin=ORIGIN)

    assert result == ChatResult(
        content="OK",
        finish_reason="stop",
        usage=TokenUsage(prompt=16, completion=2, total=18),
        model_id=ID_QWEN,
        monitor_id=MONITOR_ID,
        created_id=COMPLETION_ID,
    )
    request = requests[0]
    assert request.method == "POST"
    assert request.url.path == CHAT_ROUTE
    assert request.headers["authorization"] == f"Bearer {STUDIO_KEY}"
    assert read_timeout(request) == 600  # chat_first_token_timeout_s (§4.2.4)


async def test_the_phone_chat_payload_is_tool_free() -> None:
    """Q-4.8: ``mcp_enabled:false`` and no ``tools``/``tool_choice``/``enable_tools``."""
    req = ChatRequest(
        messages=(
            ChatMessage(role="system", content="You are terse."),
            ChatMessage(role="user", content="Reply with exactly OK"),
        ),
        model_id=ID_QWEN,
        thread_id="ur7c1f0d2a",
        max_tokens=8,
        temperature=0.0,
        top_p=0.9,
        stop=("\n\n",),
    )
    async with opened_chat(json_response(200, COMPLETION)) as (chat, requests):
        await chat.complete(req, origin=ORIGIN)

    body = body_of(requests[0])
    assert body["mcp_enabled"] is False
    assert body["stream"] is False
    assert body["thread_id"] == "ur7c1f0d2a"
    assert body["max_tokens"] == 8
    assert body["temperature"] == 0.0
    assert body["top_p"] == 0.9
    assert body["stop"] == ["\n\n"]
    assert [message["role"] for message in body["messages"]] == ["system", "user"]
    for forbidden in ("tools", "tool_choice", "enable_tools", "mcp_servers"):
        assert forbidden not in body


async def test_the_first_token_budget_comes_from_the_configuration() -> None:
    """§4.2.4: the read budget is load-scale and configurable, not a constant."""
    settings = studio_settings(chat_first_token_timeout_s=900)
    async with opened_chat(json_response(200, COMPLETION), settings=settings) as (chat, requests):
        await chat.complete(user_turn(), origin=ORIGIN)

    assert chat.first_token_timeout_s == 900
    assert read_timeout(requests[0]) == 900


@pytest.mark.parametrize(
    "req",
    [
        pytest.param(ChatRequest(messages=(), model_id=ID_QWEN), id="no-messages"),
        pytest.param(
            ChatRequest(messages=(ChatMessage(role="user", content="hi"),), model_id="  "),
            id="blank-model-id",
        ),
        pytest.param(
            ChatRequest(messages=(ChatMessage(role="tool", content="{}"),), model_id=ID_QWEN),
            id="tool-role-before-p4-5",
        ),
        pytest.param(
            ChatRequest(
                messages=(ChatMessage(role="user", content="hi"),),
                model_id=ID_QWEN,
                mcp_enabled=True,
            ),
            id="mcp-enabled-is-a-contract-change",
        ),
        pytest.param(
            ChatRequest(
                messages=(ChatMessage(role="user", content="hi"),),
                model_id=ID_QWEN,
                permission_mode="full",
            ),
            id="permission-mode-full-is-refused",
        ),
        pytest.param(
            ChatRequest(
                messages=(ChatMessage(role="user", content="hi", image_base64="iVBORw0KGgo="),),
                model_id=ID_QWEN,
            ),
            id="image-before-p5-4",
        ),
        pytest.param(
            ChatRequest(
                messages=(ChatMessage(role="user", content="hi", artifact_ids=("art_x",)),),
                model_id=ID_QWEN,
            ),
            id="artifact-before-p5-8",
        ),
        pytest.param(
            ChatRequest(
                messages=(ChatMessage(role="user", content="hi"),), model_id=ID_QWEN, max_tokens=0
            ),
            id="max-tokens-zero",
        ),
        pytest.param(
            ChatRequest(
                messages=(ChatMessage(role="user", content="hi"),),
                model_id=ID_QWEN,
                temperature=3.0,
            ),
            id="temperature-out-of-range",
        ),
        pytest.param(
            ChatRequest(
                messages=(ChatMessage(role="user", content="hi"),), model_id=ID_QWEN, top_p=0.0
            ),
            id="top-p-zero",
        ),
    ],
)
async def test_a_request_this_path_may_not_send_is_refused_before_any_io(
    req: ChatRequest,
) -> None:
    """§4.2.1: a programming error is a ``ValueError`` and never reaches the network."""
    async with opened_chat() as (chat, requests):
        with pytest.raises(ValueError):
            await chat.complete(req, origin=ORIGIN)
        with pytest.raises(ValueError):
            chat.stream(req, origin=ORIGIN)

    assert requests == []


async def test_a_401_is_auth_rejected_and_never_retried() -> None:
    """§2.2: a rejected key is terminal, distinct from "Studio is down"."""
    async with opened_chat(
        json_response(401, OPENAI_401),
        json_response(200, COMPLETION),
    ) as (chat, requests):
        with pytest.raises(StudioError) as caught:
            await chat.complete(user_turn(), origin=ORIGIN)

    assert caught.value.code == "studio_auth_rejected"
    assert caught.value.retryable is False
    assert caught.value.route == CHAT_ROUTE
    assert caught.value.attempts == 1
    assert len(requests) == 1


async def test_a_404_model_not_found_becomes_studio_no_model_without_the_body() -> None:
    """§4.1: "not downloaded" is ``studio_no_model``, and the envelope text is dropped."""
    async with opened_chat(json_response(404, MODEL_NOT_FOUND_404)) as (chat, requests):
        with pytest.raises(StudioNoModelError) as caught:
            await chat.complete(user_turn(), origin=ORIGIN)

    error = caught.value
    assert error.code == "studio_no_model"
    assert error.retryable is False
    assert error.model_id == ID_QWEN
    assert error.corr_id == ORIGIN.corr_id
    assert "Available models" not in str(error)
    assert "HauhauCS/Gemma" not in error.user_message
    assert STUDIO_KEY not in str(error)
    assert len(requests) == 1


async def test_a_404_without_model_not_found_stays_route_drift() -> None:
    """A build without the route answers 404 too; that must not read as "no model"."""
    async with opened_chat(json_response(404, {"detail": "API endpoint not found"})) as (
        chat,
        _requests,
    ):
        with pytest.raises(StudioError) as caught:
            await chat.complete(user_turn(), origin=ORIGIN)

    assert caught.value.code == "studio_route_missing"
    assert not isinstance(caught.value, StudioNoModelError)


async def test_a_404_model_not_found_on_a_stream_is_typed_too() -> None:
    """The stream request fails before a handle exists, so ``__aenter__`` raises it."""
    async with opened_chat(json_response(404, MODEL_NOT_FOUND_404)) as (chat, requests):
        with pytest.raises(StudioNoModelError):
            async with chat.stream(user_turn(), origin=ORIGIN):
                pass  # pragma: no cover - the request never opens

    assert len(requests) == 1


@pytest.mark.parametrize(
    "message",
    [
        pytest.param({"role": "assistant", "content": ""}, id="empty-string-content"),
        pytest.param({"role": "assistant", "content": None}, id="null-content"),
    ],
)
async def test_an_empty_answer_is_valid_and_not_an_error(message: dict[str, Any]) -> None:
    """E11 allows ``content: null``; an empty answer is still a completed turn."""
    payload = json.loads(json.dumps(COMPLETION))
    payload["choices"][0]["message"] = message
    async with opened_chat(json_response(200, payload)) as (chat, _requests):
        result = await chat.complete(user_turn(), origin=ORIGIN)

    assert result.content == ""
    assert result.finish_reason == "stop"


async def test_tool_calls_on_the_phone_path_are_reported_as_drift() -> None:
    """Q-4.8: a ``tool_calls`` answer means our assumption broke; do not show it as empty."""
    payload = json.loads(json.dumps(COMPLETION))
    payload["choices"][0]["message"]["tool_calls"] = [{"id": "call_1", "type": "function"}]
    payload["choices"][0]["message"]["content"] = None
    async with opened_chat(json_response(200, payload)) as (chat, _requests):
        with pytest.raises(StudioError) as caught:
            await chat.complete(user_turn(), origin=ORIGIN)

    assert caught.value.code == "internal"
    assert caught.value.reason == "payload_invalid"
    assert "tool_calls" not in caught.value.message


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"choices": []}, id="no-choices"),
        pytest.param({"choices": "one"}, id="choices-not-an-array"),
        pytest.param({"choices": [{"index": 0}]}, id="choice-without-message"),
        pytest.param(
            {"choices": [{"index": 0, "message": {"role": "assistant", "content": 5}}]},
            id="content-not-a-string",
        ),
        pytest.param(
            {"choices": [{"index": 0, "message": {"content": "x"}, "finish_reason": 7}]},
            id="finish-reason-not-a-string",
        ),
        pytest.param(
            {"choices": [{"index": 0, "message": {"content": "x"}}], "usage": [1, 2]},
            id="usage-not-an-object",
        ),
        pytest.param(
            {
                "choices": [{"index": 0, "message": {"content": "x"}}],
                "usage": {"prompt_tokens": "16", "completion_tokens": 2, "total_tokens": 18},
            },
            id="usage-count-is-a-string",
        ),
        pytest.param(
            {"choices": [{"index": 0, "message": {"content": "x"}}], "id": 7},
            id="id-not-a-string",
        ),
        pytest.param(
            {"choices": [{"index": 0, "message": {"content": "x"}}], "created": "yesterday"},
            id="created-not-an-integer",
        ),
        pytest.param([], id="body-not-an-object"),
    ],
)
async def test_a_malformed_completion_is_typed_and_leaks_no_body(payload: Any) -> None:
    """Shape drift is ``internal``/``payload_invalid`` naming only the route and status."""
    async with opened_chat(json_response(200, payload)) as (chat, requests):
        with pytest.raises(StudioError) as caught:
            await chat.complete(user_turn(), origin=ORIGIN)

    error = caught.value
    assert error.code == "internal"
    assert error.reason == "payload_invalid"
    assert error.route == CHAT_ROUTE
    assert error.status == 200
    assert "yesterday" not in str(error)
    assert len(requests) == 1


# --------------------------------------------------------------------------- #
# Streaming
# --------------------------------------------------------------------------- #


async def test_a_stream_yields_deltas_then_the_final_result() -> None:
    """E13: role frame, content, finish frame, ``[DONE]``; the result is assembled."""
    async with opened_chat(sse(*full_stream())) as (chat, requests):
        stream = chat.stream(user_turn(), origin=ORIGIN)
        assert isinstance(stream, ChatStream)
        chunks: list[ChatChunk] = []
        async with stream:
            async for chunk in stream:
                chunks.append(chunk)
            result = stream.result

        assert stream.completed is True

    assert chunks == [
        ChatChunk(delta_text="OK", finish_reason=None, usage=None, monitor_id=MONITOR_ID),
        ChatChunk(delta_text="", finish_reason="stop", usage=None, monitor_id=MONITOR_ID),
    ]
    assert result == ChatResult(
        content="OK",
        finish_reason="stop",
        usage=None,
        model_id=ID_QWEN,
        monitor_id=MONITOR_ID,
        created_id=COMPLETION_ID,
    )
    request = requests[0]
    assert request.method == "POST"
    assert request.url.path == CHAT_ROUTE
    assert request.headers["accept"] == "text/event-stream"
    assert request.headers[EVENTS_HEADER.lower()] == EVENTS_HEADER_VALUE
    body = body_of(request)
    assert body["stream"] is True
    assert body["mcp_enabled"] is False
    assert "tools" not in body
    assert read_timeout(request) == 600


async def test_a_length_finish_reason_is_preserved() -> None:
    """E13 hit ``max_tokens`` and reported ``length``; the value must survive."""
    body = (role_frame(), content_frame("a b c"), finish_frame("length"), done_frame())
    async with opened_chat(sse(*body)) as (chat, _requests):
        async with chat.stream(user_turn(), origin=ORIGIN) as stream:
            chunks = [chunk async for chunk in stream]

    assert [chunk.finish_reason for chunk in chunks] == [None, "length"]
    assert stream.result is not None
    assert stream.result.finish_reason == "length"


async def test_a_usage_chunk_is_parsed_before_done() -> None:
    """E14: ``stream_options.include_usage`` adds a ``choices: []`` chunk before ``[DONE]``."""
    req = ChatRequest(
        messages=(ChatMessage(role="user", content="Reply with exactly OK"),),
        model_id=ID_QWEN,
        max_tokens=8,
        include_usage=True,
    )
    async with opened_chat(sse(*full_stream(usage=True))) as (chat, requests):
        async with chat.stream(req, origin=ORIGIN) as stream:
            chunks = [chunk async for chunk in stream]
        result = stream.result

    assert body_of(requests[0])["stream_options"] == {"include_usage": True}
    usage = TokenUsage(prompt=14, completion=2, total=16)
    assert chunks[-1] == ChatChunk("", None, usage, MONITOR_ID)
    assert result is not None
    assert result.usage == usage
    assert result.content == "OK"
    assert result.finish_reason == "stop"


async def test_a_stream_without_content_frames_is_an_empty_answer() -> None:
    """No content frame is a valid empty answer, not a failure."""
    body = (role_frame(), finish_frame("stop"), done_frame())
    async with opened_chat(sse(*body)) as (chat, _requests):
        async with chat.stream(user_turn(), origin=ORIGIN) as stream:
            chunks = [chunk async for chunk in stream]

    assert [chunk.delta_text for chunk in chunks] == [""]
    assert stream.result is not None
    assert stream.result.content == ""


async def test_a_utf8_character_split_across_chunks_is_decoded() -> None:
    """Bytes never align with frames (§4.5 obligation 2); the decoder is incremental."""
    # A literal two-byte UTF-8 character inside the JSON (``ensure_ascii`` would hide it).
    raw = b'data: {"choices":[{"delta":{"content":"caff\xc3\xa8"}}]}\n\n'
    payload = raw + finish_frame("stop") + done_frame()
    index = payload.index(b"\xc3\xa8") + 1  # split *inside* the character
    async with opened_chat(sse(payload[:index], payload[index:])) as (chat, _requests):
        async with chat.stream(user_turn(), origin=ORIGIN) as stream:
            chunks = [chunk async for chunk in stream]

    assert chunks[0].delta_text == "caffè"
    assert stream.result is not None
    assert stream.result.content == "caffè"


async def test_a_frame_without_choices_is_ignored() -> None:
    """**UNVERIFIED**: an ``X-Unsloth-Events`` control frame carries no chat text.

    No control frame was observed on this path, so any frame without ``choices`` is
    skipped instead of being guessed at (or failing the turn).
    """
    control = frame({"object": "unsloth.event", "type": "heartbeat"})
    body = (role_frame(), control, content_frame("OK"), finish_frame(), done_frame())
    async with opened_chat(sse(*body)) as (chat, _requests):
        async with chat.stream(user_turn(), origin=ORIGIN) as stream:
            chunks = [chunk async for chunk in stream]

    assert [chunk.delta_text for chunk in chunks] == ["OK", ""]
    assert stream.result is not None
    assert stream.result.content == "OK"


async def test_keep_alive_lines_are_ignored() -> None:
    """A ``:`` comment or an empty ``data:`` payload is valid SSE and is not a frame."""
    body = (b": ping\n\n", b"data:\n\n", role_frame(), b": keep-alive\n\n", content_frame("OK"))
    body = body + (finish_frame(), done_frame())
    async with opened_chat(sse(*body)) as (chat, _requests):
        async with chat.stream(user_turn(), origin=ORIGIN) as stream:
            chunks = [chunk async for chunk in stream]

    assert chunks[0].delta_text == "OK"
    assert stream.completed is True


@pytest.mark.parametrize(
    ("raw", "leak"),
    [
        pytest.param(b"data: {not json}\n\n", b"not json", id="not-json"),
        pytest.param(b"data: [1,2]\n\n", b"", id="not-an-object"),
        pytest.param(b'data: {"choices":"x"}\n\n', b"", id="choices-not-an-array"),
        pytest.param(b'data: {"choices":[{"delta":"x"}]}\n\n', b"", id="delta-not-an-object"),
        pytest.param(
            b'data: {"choices":[{"delta":{"content":5}}]}\n\n', b"", id="content-not-a-string"
        ),
        pytest.param(
            b'data: {"choices":[{"delta":{},"finish_reason":5}]}\n\n',
            b"",
            id="finish-reason-not-a-string",
        ),
        pytest.param(
            b'data: {"choices":[],"usage":{"prompt_tokens":"x"}}\n\n',
            b"",
            id="usage-malformed",
        ),
        pytest.param(b'data: {"choices":[{"delta":{"content":"OK"\n\n', b"", id="truncated-json"),
        pytest.param(b"garbage\n\n", b"garbage", id="not-a-field-line"),
    ],
)
async def test_a_malformed_sse_frame_is_a_stream_error(raw: bytes, leak: bytes) -> None:
    """A frame that is not the verified shape is terminal, with no body text in the error."""
    async with opened_chat(sse(role_frame(), raw, done_frame())) as (chat, requests):
        with pytest.raises(StudioError) as caught:
            async with chat.stream(user_turn(), origin=ORIGIN) as stream:
                async for _chunk in stream:  # pragma: no branch - it raises
                    pytest.fail("a malformed frame must not yield a chunk")

    error = caught.value
    assert error.code == "studio_stream_error"
    assert error.reason == "payload_invalid"
    assert error.retryable is False
    assert error.route == CHAT_ROUTE
    if leak:
        assert leak.decode() not in str(error)
    assert len(requests) == 1


async def test_a_stream_that_ends_without_done_is_a_stream_error() -> None:
    """A truncated answer is not a short answer; the deltas arrive, then it fails."""
    body = (role_frame(), content_frame("OK"), finish_frame())
    response = sse(*body)
    async with opened_chat(response) as (chat, _requests):
        async with chat.stream(user_turn(), origin=ORIGIN) as stream:
            with pytest.raises(StudioError) as caught:
                async for _chunk in stream:
                    pass

    assert caught.value.code == "studio_stream_error"
    assert caught.value.reason == "stream_interrupted"
    assert response.is_closed is True
    assert stream.completed is False


async def test_an_abrupt_transport_break_is_a_stream_error() -> None:
    """A dropped connection maps through the client to one terminal typed error."""
    response = httpx.Response(200, stream=BrokenStream(), headers=dict(_SSE_HEADERS))
    async with opened_chat(response) as (chat, requests):
        with pytest.raises(StudioError) as caught:
            async with chat.stream(user_turn(), origin=ORIGIN) as stream:
                async for _chunk in stream:  # pragma: no branch - it raises
                    pytest.fail("a broken stream must not complete")

    assert caught.value.code == "studio_stream_error"
    assert caught.value.reason == "stream_interrupted"
    assert response.is_closed is True
    assert len(requests) == 1


async def test_the_content_cap_is_enforced() -> None:
    """A hostile stream cannot grow the accumulated answer without bound."""
    body = (role_frame(), content_frame("abcdefgh"), finish_frame(), done_frame())
    async with opened_chat(sse(*body), max_content_chars=4) as (chat, _requests):
        with pytest.raises(StudioError) as caught:
            async with chat.stream(user_turn(), origin=ORIGIN) as stream:
                async for _chunk in stream:  # pragma: no branch - it raises
                    pass

    assert caught.value.code == "studio_stream_error"
    assert caught.value.reason == "stream_too_large"


async def test_the_decoder_is_incremental_and_reports_done() -> None:
    """The frame parser alone: one frame per blank line, ``[DONE]`` is not JSON."""
    decoder = SseFrameDecoder()
    assert decoder.feed('data: {"choices":[{"delta":{"content":"a"}}]}') is None
    assert decoder.feed("") == ChatDelta(content="a")
    assert decoder.feed("data: [DONE]") is None
    assert decoder.done is False  # the blank line has not arrived yet
    assert decoder.feed("") is not None
    assert decoder.done is True
    assert decoder.feed('data: {"choices":[{"delta":{"content":"late"}}]}') is None
    assert decoder.feed("") is None


# --------------------------------------------------------------------------- #
# Cancellation / close
# --------------------------------------------------------------------------- #


async def test_closing_the_stream_is_the_cancel_path_and_leaks_nothing() -> None:
    """Closing mid-answer closes the connection; no cancel route, no task, no reader."""
    response = sse(*full_stream())
    baseline = {task for task in asyncio.all_tasks() if not task.done()}
    async with opened_chat(response) as (chat, requests):
        stream = chat.stream(user_turn(), origin=ORIGIN)
        async with stream:
            first = await anext(stream)
            assert first.delta_text == "OK"
            assert response.is_closed is False
        assert stream.closed is True
        assert stream.completed is False
        with pytest.raises(StopAsyncIteration):
            await anext(stream)

    assert response.is_closed is True
    assert {task for task in asyncio.all_tasks() if not task.done()} == baseline
    assert len(requests) == 1  # POST only: no /api/inference/cancel


async def test_a_stream_closed_before_it_starts_sends_no_request() -> None:
    """Cancelling before the first byte is free: nothing was opened."""
    async with opened_chat(sse(*full_stream())) as (chat, requests):
        stream = chat.stream(user_turn(), origin=ORIGIN)
        await stream.aclose()
        with pytest.raises(StopAsyncIteration):
            await anext(stream)

    assert requests == []
    assert stream.closed is True


async def test_cancelling_the_consuming_task_closes_the_connection() -> None:
    """``CancelledError`` propagates untouched and the response is still closed."""
    gate = asyncio.Event()
    body = GatedStream(content_frame("OK"), gate)
    response = httpx.Response(200, stream=body, headers=dict(_SSE_HEADERS))
    async with opened_chat(response) as (chat, requests):
        stream = chat.stream(user_turn(), origin=ORIGIN)
        assert (await anext(stream)).delta_text == "OK"
        pending = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)  # let it block on the gate
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        await stream.aclose()

    assert body.closed is True
    assert response.is_closed is True
    assert stream.completed is False
    assert len(requests) == 1


async def test_cancel_closes_the_streams_of_one_thread_only() -> None:
    """``cancel(thread_id)`` closes the matching handle and never calls a Studio route."""
    first = sse(*full_stream())
    second = sse(*full_stream())
    async with opened_chat(first, second) as (chat, requests):
        kept = ChatRequest(
            messages=(ChatMessage(role="user", content="hi"),),
            model_id=ID_QWEN,
            thread_id="ur7c1f0d2a",
        )
        other = ChatRequest(
            messages=(ChatMessage(role="user", content="hi"),),
            model_id=ID_QWEN,
            thread_id="urffffffff",
        )
        async with chat.stream(kept, origin=ORIGIN) as one:
            async with chat.stream(other, origin=ORIGIN) as two:
                await anext(one)
                await anext(two)
                await chat.cancel("ur7c1f0d2a")
                assert one.closed is True
                assert two.closed is False
                # Nothing to cancel is a normal outcome, not an error.
                await chat.cancel("ur00000000")

    assert first.is_closed is True
    assert second.is_closed is True  # closed by its own ``async with``
    assert [request.url.path for request in requests] == [CHAT_ROUTE, CHAT_ROUTE]


# --------------------------------------------------------------------------- #
# Resident state and logging
# --------------------------------------------------------------------------- #


async def test_loaded_models_delegates_to_the_read_route() -> None:
    """``loaded_models()`` is the frozen cheap probe, not a chat call."""
    row = {
        "id": ID_QWEN,
        "object": "model",
        "created": CREATED,
        "owned_by": "unsloth-studio",
        "loaded": True,
        "quant": "Q4_K_M",
        "context_length": 24192,
    }
    async with opened_chat(json_response(200, {"object": "list", "data": [row]})) as (
        chat,
        requests,
    ):
        rows = await chat.loaded_models(corr_id=ORIGIN.corr_id)

    assert rows == (
        LoadedModel(
            model_id=ID_QWEN,
            loaded=True,
            context_length=24192,
            supports_tools=None,
            is_vision=None,
        ),
    )
    assert requests[0].method == "GET"
    assert requests[0].url.path == "/api/inference/loaded-models"


async def test_no_secret_and_no_message_text_reach_the_logs() -> None:
    """Only counts and ids are logged: never the key, never the prompt, never the answer."""
    prompt = "PROMPT-TEXT-9f2c"
    answer = "ANSWER-TEXT-4b7e"
    completion = json.loads(json.dumps(COMPLETION))
    completion["choices"][0]["message"]["content"] = answer
    stream_body = (role_frame(), content_frame(answer), finish_frame(), done_frame())

    with capture_logs("DEBUG") as stream:
        async with opened_chat(json_response(200, completion), sse(*stream_body)) as (chat, _):
            await chat.complete(user_turn(prompt), origin=ORIGIN)
            async with chat.stream(user_turn(prompt), origin=ORIGIN) as deltas:
                _chunks = [chunk async for chunk in deltas]

    output = stream.getvalue()
    assert STUDIO_KEY not in output
    assert prompt not in output
    assert answer not in output
    assert "studio.chat" in output
    assert ORIGIN.corr_id in output
    assert MONITOR_ID in output
