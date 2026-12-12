"""The read-only model surface wired to the real logging pipeline and a fake Studio (P4-2).

This is an integration test in the §4.8.9 sense: ``studio.models`` + ``studio.api_client``
+ ``monitoring.logging``/``monitoring.redaction`` cooperate against a fake Studio served by
``httpx.MockTransport``. It proves the seam the Telegram status line and P4-6 health will
build on:

* "Studio is up, nothing resident" is a normal answer, not an error;
* the resident-state change is *observed* through the two cheap routes (nothing is loaded
  by this code — the fake flips its own state, as a Studio chat would);
* the language flags cross the boundary raw, so nobody downstream can mistake
  ``is_vision`` for a verified capability (``STUDIO_API`` §5.5);
* down / rejected key / route drift / malformed body are four different typed failures;
* only ``GET`` reaches the fake, only on the four verified read routes, and the credential
  never appears in a log line or an error.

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
from unsloth_remote.studio.models import StudioModels, UnknownModelError

pytestmark = pytest.mark.integration

STUDIO_KEY = "sk-unsloth-" + "Q7w8E9r0" * 5
BASE_URL = "http://127.0.0.1:8888"
MONITOR_ID = "apireq_d6d8e065fc1342e0ac31f95a9b39fce9"
_CORR = re.compile(r"^corr_[0-9a-f]{16}$")

OWNED_BY = "unsloth-studio"
CREATED = 1797068302
ID_GEMMA = "HauhauCS/Gemma-4-E4B-Uncensored-HauhauCS-Aggressive"
ID_QWEN = "HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive"


def _catalog_entry(model_id: str, *, loaded: bool) -> dict[str, Any]:
    """One ``/v1/models`` row exactly as E8 recorded it."""
    return {
        "id": model_id,
        "object": "model",
        "created": CREATED,
        "owned_by": OWNED_BY,
        "loaded": loaded,
        "quant": "Q4_K_M",
        "display_name": model_id.rsplit("/", 1)[-1],
        "status": {"value": "loaded" if loaded else "unloaded"},
    }


def _loaded_entry(model_id: str) -> dict[str, Any]:
    """One ``/api/inference/loaded-models`` row exactly as E12 recorded it."""
    return {
        "id": model_id,
        "object": "model",
        "created": CREATED,
        "owned_by": OWNED_BY,
        "loaded": True,
        "quant": "Q4_K_M",
        "context_length": 24192,
        "native_context_length": 262144,
    }


class FakeStudio:
    """A stand-in for the four verified read routes P4-2 is allowed to know about.

    ``resident`` is the fake's own model state — this test flips it directly to simulate
    what a Studio chat load would do. ``down`` turns the transport into a connection
    refusal, ``reject_key`` answers 401, ``hide_loaded_route`` drifts the app route to a
    404 and ``malformed`` breaks the catalog shape. Every other path is a 404, and the
    mutation routes are recorded so a test can assert they were never called.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.credentials: list[str] = []
        self.down = False
        self.reject_key = False
        self.hide_loaded_route = False
        self.malformed = False
        self.resident = False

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
            return httpx.Response(
                401,
                json={
                    "error": {
                        "message": "Not authenticated",
                        "type": "authentication_error",
                        "param": None,
                        "code": None,
                    }
                },
                headers={"www-authenticate": "Bearer"},
            )
        if (request.method, route) == ("GET", "/v1/models"):
            if self.malformed:
                return httpx.Response(200, json={"object": "list", "data": "nested-not-a-list"})
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [
                        _catalog_entry(ID_GEMMA, loaded=False),
                        _catalog_entry(ID_QWEN, loaded=self.resident),
                    ],
                },
                headers={"x-unsloth-monitor-id": MONITOR_ID},
            )
        if (request.method, route) == ("GET", "/api/inference/loaded-models"):
            if self.hide_loaded_route:
                return httpx.Response(404, json={"detail": "API endpoint not found"})
            data = [_loaded_entry(ID_QWEN)] if self.resident else []
            return httpx.Response(200, json={"object": "list", "data": data})
        if (request.method, route) == ("GET", "/v1/status"):
            loaded = [_loaded_entry(ID_QWEN)] if self.resident else []
            return httpx.Response(
                200,
                json={
                    "active_model": ID_QWEN if self.resident else None,
                    "loaded": loaded,
                    "loading": [],
                    "serving": loaded,
                    "load_in_flight": False,
                    "multi_model_mode": "off",
                    "is_vision": True,
                    "is_audio": True,
                    "context_length": 24192 if self.resident else None,
                    "supports_tools": True,
                },
            )
        if (request.method, route) == ("GET", "/v1/unsloth/capabilities"):
            return httpx.Response(
                200,
                json={
                    "object": "unsloth.instance.capabilities",
                    "protocol_version": 1,
                    "studio_version": "v0.1.933-beta",
                    "capabilities": {"tools": True},
                },
            )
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


def _client(studio: FakeStudio, settings: StudioSettings) -> StudioClient:
    return StudioClient(
        settings,
        clock=ManualClock(),
        ids=SequenceIdGenerator(),
        transport=studio.transport(),
        rand=lambda: 1.0,
    )


def _read_timeout(request: httpx.Request) -> float:
    timeout = request.extensions.get("timeout")
    assert isinstance(timeout, dict)
    return float(timeout["read"])


async def test_idle_then_resident_is_observed_without_ever_mutating_studio(capture: Any) -> None:
    """The read surface follows a state change the fake makes itself; nothing is loaded."""
    stream = capture()
    studio = FakeStudio()
    settings = _settings().studio
    client = _client(studio, settings)
    models = StudioModels(client, settings)
    try:
        idle_rows = await models.loaded_models()
        idle_status = await models.status()
        idle_catalog = await models.list_models()
        idle_selection = await models.resolve_model(ID_QWEN)
        idle_banner = await models.capabilities()

        # The fake flips its own resident state, exactly as a Studio chat load would.
        studio.resident = True

        resident_rows = await models.loaded_models()
        resident_status = await models.status()
        resident_catalog = await models.list_models()
        resident_selection = await models.resolve_model(ID_QWEN)
    finally:
        await client.aclose()

    # Idle: "no model" is an empty answer, never an error (§5.4 step 2, §6.2).
    assert idle_rows == ()
    assert idle_status.active_model is None
    assert idle_status.loaded == 0
    assert idle_status.load_in_flight is False
    assert [row.loaded for row in idle_catalog] == [False, False]
    assert idle_selection.loaded is False
    assert idle_banner.protocol_version == 1
    assert idle_banner.studio_version == "v0.1.933-beta"
    assert idle_banner.tools is True

    # Resident: the cheap probe and the detailed status agree, and the catalog follows.
    assert [row.model_id for row in resident_rows] == [ID_QWEN]
    assert resident_rows[0].context_length == 24192
    # /v1/status does not report context/supports_tools through this read model, so the
    # probe's None values stay None instead of being invented (§4.2.9 LoadedModel doc).
    assert resident_rows[0].supports_tools is None
    assert resident_rows[0].is_vision is None
    assert resident_status.active_model == ID_QWEN
    assert resident_status.loaded == 1
    # §5.5: the flag crosses the boundary raw; P5-4 owns the decision.
    assert resident_status.is_vision is True
    assert resident_status.is_audio is True
    assert [row.loaded for row in resident_catalog] == [False, True]
    assert resident_selection.loaded is True

    # Read-only: four GET routes, no load/unload, credential on every call, monitor id seen.
    assert {method for method, _route in studio.calls} == {"GET"}
    assert {route for _method, route in studio.calls} == {
        "/v1/models",
        "/api/inference/loaded-models",
        "/v1/status",
        "/v1/unsloth/capabilities",
    }
    assert all("unload" not in route for _method, route in studio.calls)
    assert studio.credentials == [f"Bearer {STUDIO_KEY}"] * len(studio.calls)

    attempts = [item for item in _records(stream) if item.get("event") == "studio.request"]
    assert len(attempts) == len(studio.calls)
    assert {item["component"] for item in attempts} == {"studio"}
    assert all(item["outcome"] == "ok" for item in attempts)
    assert len({item["corr_id"] for item in attempts}) == len(attempts)
    assert all(_CORR.fullmatch(item["corr_id"]) for item in attempts)
    assert any(item.get("studio_monitor_id") == MONITOR_ID for item in attempts)
    assert STUDIO_KEY not in stream.getvalue()


async def test_the_catalog_gets_the_long_budget_and_the_probe_does_not(capture: Any) -> None:
    """§5.3/§5.4: only the folder-scanning catalog route may block for minutes."""
    capture()
    studio = FakeStudio()
    settings = _settings().studio
    seen: list[tuple[str, float]] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, _read_timeout(request)))
        return studio._handle(request)

    client = StudioClient(
        settings,
        clock=ManualClock(),
        ids=SequenceIdGenerator(),
        transport=httpx.MockTransport(recording),
        rand=lambda: 1.0,
    )
    models = StudioModels(client, settings)
    try:
        await models.list_models()
        await models.loaded_models()
        await models.status()
        await models.capabilities()
    finally:
        await client.aclose()

    assert seen == [
        ("/v1/models", 600.0),
        ("/api/inference/loaded-models", 30.0),
        ("/v1/status", 30.0),
        ("/v1/unsloth/capabilities", 30.0),
    ]


async def test_down_rejected_key_drift_and_a_broken_body_are_four_different_failures(
    capture: Any,
) -> None:
    """Each failure has its own repair, and none of them leaks a body or the key."""
    stream = capture()
    studio = FakeStudio()
    settings = _settings().studio
    client = _client(studio, settings)
    models = StudioModels(client, settings)
    try:
        studio.down = True
        with pytest.raises(StudioError) as unreachable:
            await models.loaded_models()
        studio.down = False

        studio.reject_key = True
        with pytest.raises(StudioError) as rejected:
            await models.list_models()
        studio.reject_key = False

        studio.hide_loaded_route = True
        with pytest.raises(StudioError) as drifted:
            await models.loaded_models()
        studio.hide_loaded_route = False

        studio.malformed = True
        with pytest.raises(StudioError) as broken:
            await models.list_models()
        studio.malformed = False

        recovered = await models.status()
    finally:
        await client.aclose()

    assert unreachable.value.code == "studio_unavailable"
    assert unreachable.value.retryable is True
    assert unreachable.value.status is None

    assert rejected.value.code == "studio_auth_rejected"
    assert rejected.value.retryable is False
    assert rejected.value.status == 401

    assert drifted.value.code == "studio_route_missing"
    assert drifted.value.route == "/api/inference/loaded-models"
    assert drifted.value.retryable is False

    assert broken.value.code == "internal"
    assert broken.value.reason == "payload_invalid"
    assert broken.value.route == "/v1/models"
    assert "nested-not-a-list" not in str(broken.value)
    assert "nested-not-a-list" not in broken.value.user_message

    # Studio is still up and the client is still usable after a shape failure.
    assert recovered.active_model is None

    assert STUDIO_KEY not in stream.getvalue()
    for error in (unreachable.value, rejected.value, drifted.value, broken.value):
        assert STUDIO_KEY not in str(error)
        assert STUDIO_KEY not in json.dumps(error.context)


async def test_an_unknown_selection_is_terminal_and_does_not_retry(capture: Any) -> None:
    """A catalog miss is local: one GET, one terminal ``studio_no_model``, no load."""
    stream = capture()
    studio = FakeStudio()
    settings = _settings().studio
    client = _client(studio, settings)
    models = StudioModels(client, settings)
    try:
        with pytest.raises(UnknownModelError) as caught:
            await models.resolve_model("unsloth/DeepSeek-V4.1-Flash-1017-GGUF")
    finally:
        await client.aclose()

    assert caught.value.code == "studio_no_model"
    assert caught.value.retryable is False
    assert caught.value.is_terminal is True
    assert studio.calls == [("GET", "/v1/models")]
    # The id the owner typed is the one the sentence names, and the catalog size is kept.
    assert caught.value.context["id"] == "unsloth/DeepSeek-V4.1-Flash-1017-GGUF"
    assert caught.value.context["known"] == "2"
    assert STUDIO_KEY not in stream.getvalue()
