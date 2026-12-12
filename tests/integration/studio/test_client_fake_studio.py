"""The Studio bridge wired to the real logging pipeline and a fake Studio (task P4-1).

This is an integration test in the §4.8.9 sense: two or more real modules cooperate
(``studio.api_client`` + ``monitoring.logging`` + ``monitoring.redaction``) against a
fake Studio served by ``httpx.MockTransport``. It proves the seam P4-2/P4-3/P4-6 will
build on: one client, one credential, one correlation id per request, the verified
error shapes of ``docs/STUDIO_API.md`` §2.2, the SSE framing of §4.3 and a clean close.

No network, no real Studio, no credential.
"""

from __future__ import annotations

import json
import re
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
from unsloth_remote.studio import StudioClient, StudioError

pytestmark = pytest.mark.integration

STUDIO_KEY = "sk-unsloth-" + "Q7w8E9r0" * 5
BASE_URL = "http://127.0.0.1:8888"
MONITOR_ID = "apireq_d6d8e065fc1342e0ac31f95a9b39fce9"
_CORR = re.compile(r"^corr_[0-9a-f]{16}$")

_SSE = (
    b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk",'
    b'"choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n'
    b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk",'
    b'"choices":[{"index":0,"delta":{"content":"OK"}}]}\n\n'
    b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk",'
    b'"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)


class _Body(httpx.AsyncByteStream):
    """A real, unread stream so ``is_closed`` behaves as it does on a socket."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    async def __aiter__(self) -> Any:  # type: ignore[override]
        yield self._body


class FakeStudio:
    """A tiny stand-in for the routes P4-1 is allowed to know about.

    Only routes verified in ``docs/STUDIO_API.md`` §3 are served. ``down`` flips the
    transport into a connection refusal, which is how the "Studio is not running" case
    is exercised without a socket.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.down = False
        self.model_loaded = False

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        route = request.url.path
        self.calls.append((request.method, route))
        if (request.method, route) == ("GET", "/api/health"):
            return httpx.Response(
                200,
                json={
                    "status": "healthy",
                    "service": "Unsloth UI Backend",
                    "version": "2026.12.7",
                    "studio_version": "v0.1.933-beta",
                    "chat_only": False,
                    "secure": False,
                },
            )
        if (request.method, route) == ("GET", "/api/inference/loaded-models"):
            data = (
                [{"id": "unsloth/Qwen3.6-27B", "loaded": True, "quant": "Q4_K_M"}]
                if self.model_loaded
                else []
            )
            return httpx.Response(200, json={"object": "list", "data": data})
        if (request.method, route) == ("GET", "/v1/models"):
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [
                        {
                            "id": "unsloth/Qwen3.6-27B",
                            "object": "model",
                            "created": 1797068302,
                            "owned_by": "unsloth-studio",
                            "loaded": self.model_loaded,
                            "quant": "Q4_K_M",
                            "status": {"value": "loaded" if self.model_loaded else "unloaded"},
                        }
                    ],
                },
                headers={"x-unsloth-monitor-id": MONITOR_ID},
            )
        if (request.method, route) == ("POST", "/v1/chat/completions"):
            body = json.loads(request.content)
            if body.get("stream"):
                return httpx.Response(
                    200,
                    stream=_Body(_SSE),
                    headers={
                        "content-type": "text/event-stream; charset=utf-8",
                        "x-unsloth-monitor-id": MONITOR_ID,
                    },
                )
            self.model_loaded = True
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl-e2acbfb8db9e",
                    "object": "chat.completion",
                    "created": 1797068356,
                    "model": body.get("model"),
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
                    },
                },
                headers={"x-unsloth-monitor-id": MONITOR_ID},
            )
        if (request.method, route) == ("GET", "/api/train/status"):
            return httpx.Response(
                200,
                json={
                    "job_id": "",
                    "phase": "idle",
                    "is_training_running": False,
                    "message": "Ready to train",
                    "error": None,
                },
            )
        if (request.method, route) == ("GET", "/v1/broken"):
            return httpx.Response(401, json={"error": {"message": "Not authenticated"}})
        return httpx.Response(404, json={"detail": "API endpoint not found"})


def _settings(*, level: str = "DEBUG") -> Settings:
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
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def _client(studio: FakeStudio) -> StudioClient:
    return StudioClient(
        _settings().studio,
        clock=ManualClock(),
        ids=SequenceIdGenerator(),
        transport=studio.transport(),
        rand=lambda: 1.0,
    )


async def test_a_whole_session_shares_one_credential_and_one_corr_id_per_request(
    capture: Any,
) -> None:
    """health → loaded-models → models → chat → stream, with distinct correlation ids."""
    stream = capture()
    studio = FakeStudio()
    client = _client(studio)
    try:
        health = await client.get("/api/health")
        loaded = await client.get("/api/inference/loaded-models")
        models = await client.get("/v1/models")
        chat = await client.post(
            "/v1/chat/completions",
            json={
                "model": "unsloth/Qwen3.6-27B",
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 8,
            },
        )
        handle = await client.stream(
            "POST",
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}], "stream": True},
            headers={"Accept": "text/event-stream"},
            read_timeout_s=600,
        )
        lines = [line async for line in handle.aiter_lines()]
    finally:
        await client.aclose()

    # §6.1 / §5: the verified field names, not invented ones.
    assert health.data["status"] == "healthy"
    assert health.data["studio_version"] == "v0.1.933-beta"
    # An empty ``data`` array is "Studio up, no model loaded": a normal state (§5.4).
    assert loaded.data == {"object": "list", "data": []}
    assert models.data["data"][0]["loaded"] is False
    assert models.data["data"][0]["id"] == "unsloth/Qwen3.6-27B"
    assert chat.data["choices"][0]["message"]["content"] == "OK"
    assert chat.data["usage"]["total_tokens"] == 18
    assert chat.monitor_id == MONITOR_ID

    # §4.3 framing: one ``data:`` line per frame, blank-line separated, ``[DONE]`` last.
    data_lines = [line for line in lines if line.startswith("data: ")]
    assert len(data_lines) == 4
    assert data_lines[-1] == "data: [DONE]"
    assert lines.count("") == 4
    assert handle.monitor_id == MONITOR_ID
    assert handle.closed is True

    corr_ids = {
        health.corr_id,
        loaded.corr_id,
        models.corr_id,
        chat.corr_id,
        handle.corr_id,
    }
    assert len(corr_ids) == 5
    assert all(_CORR.fullmatch(value) for value in corr_ids)

    # One record per attempt, all attributed to the studio component.
    attempts = [item for item in _records(stream) if item.get("event") == "studio.request"]
    assert len(attempts) == 5
    assert {item["component"] for item in attempts} == {"studio"}
    assert {item["corr_id"] for item in attempts} == corr_ids
    assert all(item["outcome"] == "ok" for item in attempts)
    streamed = [item for item in attempts if item["route"] == "/v1/chat/completions"]
    assert [item["studio_monitor_id"] for item in streamed] == [MONITOR_ID, MONITOR_ID]
    assert STUDIO_KEY not in stream.getvalue()


async def test_the_fake_studio_sees_the_bearer_on_every_route(capture: Any) -> None:
    """The credential is on every call and the model state is observed, not assumed."""
    capture()
    studio = FakeStudio()
    seen: list[str] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization", ""))
        return studio._handle(request)

    client = StudioClient(
        _settings().studio,
        clock=ManualClock(),
        ids=SequenceIdGenerator(),
        transport=httpx.MockTransport(recording),
    )
    try:
        await client.get("/api/health")
        await client.get("/api/inference/loaded-models")
        assert studio.model_loaded is False
        await client.post("/v1/chat/completions", json={"messages": [], "stream": False})
        after = await client.get("/api/inference/loaded-models")
    finally:
        await client.aclose()

    assert seen == [f"Bearer {STUDIO_KEY}"] * 4
    assert after.data["data"][0]["loaded"] is True


async def test_route_drift_and_an_auth_failure_are_distinguishable(capture: Any) -> None:
    """404 → studio_route_missing, 401 → studio_auth_rejected: two different repairs."""
    capture()
    studio = FakeStudio()
    client = _client(studio)
    try:
        with pytest.raises(StudioError) as missing:
            await client.get("/api/not-in-this-build")
        with pytest.raises(StudioError) as rejected:
            await client.get("/v1/broken")
    finally:
        await client.aclose()

    assert missing.value.code == "studio_route_missing"
    assert missing.value.retryable is False
    assert rejected.value.code == "studio_auth_rejected"
    assert rejected.value.retryable is False


async def test_studio_down_and_no_model_loaded_are_different_states(capture: Any) -> None:
    """P4-6's seam: "down" is an error, "no model loaded" is a normal 200."""
    capture()
    studio = FakeStudio()
    client = _client(studio)
    try:
        idle = await client.get("/api/inference/loaded-models")
        assert idle.data["data"] == []
        studio.down = True
        with pytest.raises(StudioError) as down:
            await client.get("/api/health")
        studio.down = False
        recovered = await client.get("/api/inference/loaded-models")
    finally:
        await client.aclose()

    assert down.value.code == "studio_unavailable"
    assert down.value.retryable is True
    assert recovered.data["data"] == []


async def test_a_client_reused_across_errors_keeps_working(capture: Any) -> None:
    """A failure does not poison the connection pool or the correlation sequence."""
    capture()
    studio = FakeStudio()
    client = _client(studio)
    try:
        with pytest.raises(StudioError):
            await client.get("/api/not-here")
        healthy = await client.get("/api/health")
        train = await client.get("/api/train/status")
    finally:
        await client.aclose()

    assert healthy.status == 200
    assert train.data["phase"] == "idle"
    assert healthy.corr_id != train.corr_id


async def test_the_redactor_masks_the_key_even_if_studio_echoes_it(capture: Any) -> None:
    """A hostile body cannot leak the credential through a record or an error."""
    stream = capture()

    def echoing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            json={"detail": f"internal failure with key {STUDIO_KEY}"},
        )

    client = StudioClient(
        _settings().studio,
        clock=ManualClock(),
        ids=SequenceIdGenerator(),
        transport=httpx.MockTransport(echoing),
    )
    try:
        with pytest.raises(StudioError) as caught:
            await client.get("/v1/models")
    finally:
        await client.aclose()

    assert STUDIO_KEY not in stream.getvalue()
    assert STUDIO_KEY not in str(caught.value)
    assert STUDIO_KEY not in json.dumps(caught.value.context)
    assert caught.value.code == "studio_unavailable"
