"""Behaviour of the read-only Studio model surface (task P4-2).

Every test is offline: responses come from an ``httpx.MockTransport`` script, the clock
is a :class:`~unsloth_remote.monitoring.clock.ManualClock` that teleports instead of
sleeping, and the credential is the documented-shape placeholder of ``studio_support``.
The payloads are copied from the verified evidence in ``docs/STUDIO_API.md`` §3.2/§5
(E7/E8/E12) including the keys this module deliberately ignores (``quant``,
``display_name``, ``native_context_length``), so a parser that starts reading them by
accident still has to pass through the same tests.

The brief's cases are all present: two-model catalog, empty catalog, resident state,
status flags, capabilities, 401, cold timeout, malformed payload, unknown-model
selection — plus the two read-only guarantees: no request other than ``GET`` and no
route outside the four verified read paths.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from studio_support import STUDIO_KEY, json_response, make_client, studio_settings

from unsloth_remote.config import StudioSettings
from unsloth_remote.ports import LoadedModel
from unsloth_remote.studio import StudioError
from unsloth_remote.studio.models import (
    ModelInfo,
    ModelSelection,
    StudioCapabilities,
    StudioModels,
    StudioStatus,
    UnknownModelError,
    select_model,
)

pytestmark = pytest.mark.unit

#: ``owned_by`` observed on the installed build (E8).
OWNED_BY = "unsloth-studio"
#: ``created`` observed on the installed build (E8).
CREATED = 1797068302

#: The two downloaded chat models of E8, with the extra verified keys left in place.
ID_GEMMA = "HauhauCS/Gemma-4-E4B-Uncensored-HauhauCS-Aggressive"
ID_QWEN = "HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive"

CATALOG: dict[str, Any] = {
    "object": "list",
    "data": [
        {
            "id": ID_GEMMA,
            "object": "model",
            "created": CREATED,
            "owned_by": OWNED_BY,
            "loaded": False,
            "quant": "Q6_K_P",
            "display_name": "Gemma-4-E4B-Uncensored-HauhauCS-Aggressive",
            "status": {"value": "unloaded"},
        },
        {
            "id": ID_QWEN,
            "object": "model",
            "created": CREATED,
            "owned_by": OWNED_BY,
            "loaded": True,
            "quant": "Q4_K_M",
            "display_name": "Qwen3.5-4B-Uncensored-HauhauCS-Aggressive",
            "status": {"value": "loaded"},
        },
    ],
}

#: The resident-state row of E12: ``loaded-models`` returns the loaded entry only.
LOADED_ROW: dict[str, Any] = {
    "id": ID_QWEN,
    "object": "model",
    "created": CREATED,
    "owned_by": OWNED_BY,
    "loaded": True,
    "quant": "Q4_K_M",
    "context_length": 24192,
    "native_context_length": 262144,
}

STATUS_IDLE: dict[str, Any] = {
    "active_model": None,
    "loaded": [],
    "loading": [],
    "serving": [],
    "load_in_flight": False,
    "multi_model_mode": "off",
    "is_vision": False,
    "is_audio": False,
    "is_diffusion": False,
}

STATUS_LOADED: dict[str, Any] = {
    "active_model": ID_QWEN,
    "model_identifier": "ref:def19b0cf8e4675949643d560c3e31a7",
    "loaded": [LOADED_ROW],
    "loading": [],
    "serving": [LOADED_ROW],
    "load_in_flight": False,
    "is_vision": True,
    "is_audio": True,
    "context_length": 24192,
    "supports_tools": True,
}

CAPABILITIES: dict[str, Any] = {
    "object": "unsloth.instance.capabilities",
    "protocol_version": 1,
    "studio_version": "v0.1.933-beta",
    "capabilities": {"tools": True},
}

OPENAI_401 = {
    "error": {
        "message": "Not authenticated",
        "type": "authentication_error",
        "param": None,
        "code": None,
    }
}


@asynccontextmanager
async def opened_models(
    *steps: httpx.Response | BaseException,
    settings: StudioSettings | None = None,
) -> AsyncIterator[tuple[StudioModels, list[httpx.Request]]]:
    """Yield a :class:`StudioModels` over a scripted transport, closing the client after."""
    resolved = settings if settings is not None else studio_settings()
    client, requests = make_client(*steps, settings=resolved)
    try:
        yield StudioModels(client, resolved), requests
    finally:
        await client.aclose()


def _read_timeout(request: httpx.Request) -> float:
    """Return the read timeout httpx recorded for one request."""
    timeout = request.extensions.get("timeout")
    assert isinstance(timeout, dict)
    return float(timeout["read"])


# --------------------------------------------------------------------------- #
# Catalog
# --------------------------------------------------------------------------- #


async def test_the_catalog_is_typed_and_uses_the_long_background_timeout() -> None:
    """Two verified rows become ``ModelInfo``; the call carries the 600 s catalog budget."""
    async with opened_models(json_response(200, CATALOG)) as (models, requests):
        rows = await models.list_models()

    assert [row.model_id for row in rows] == [ID_GEMMA, ID_QWEN]
    assert rows[0] == ModelInfo(model_id=ID_GEMMA, owned_by=OWNED_BY, created=CREATED, loaded=False)
    assert rows[1].loaded is True
    assert rows[0].owned_by == OWNED_BY

    request = requests[0]
    assert request.method == "GET"
    assert request.url.path == "/v1/models"
    assert _read_timeout(request) == 600
    assert request.headers["authorization"] == f"Bearer {STUDIO_KEY}"


async def test_the_catalog_budget_comes_from_the_configuration() -> None:
    """``studio.catalog_read_timeout_s`` is honoured, not duplicated as a constant."""
    settings = studio_settings(catalog_read_timeout_s=900)
    async with opened_models(json_response(200, CATALOG), settings=settings) as (models, requests):
        await models.list_models()

    assert models.catalog_read_timeout_s == 900
    assert _read_timeout(requests[0]) == 900


async def test_an_empty_catalog_is_a_normal_answer() -> None:
    """No downloaded chat model is an empty tuple, not an error (§5.4 step 6)."""
    async with opened_models(json_response(200, {"object": "list", "data": []})) as (
        models,
        _requests,
    ):
        rows = await models.list_models()

    assert rows == ()


async def test_absent_optional_catalog_fields_are_none_not_guessed() -> None:
    """``owned_by``/``created`` are optional in the verified shape; absence is not drift."""
    payload = {"object": "list", "data": [{"id": ID_QWEN, "loaded": True}]}
    async with opened_models(json_response(200, payload)) as (models, _requests):
        rows = await models.list_models()

    assert rows == (ModelInfo(model_id=ID_QWEN, owned_by=None, created=None, loaded=True),)


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"object": "list"}, id="no-data-array"),
        pytest.param({"object": "list", "data": "nope"}, id="data-not-an-array"),
        pytest.param([], id="body-not-an-object"),
        pytest.param({"data": [{"object": "model"}]}, id="entry-without-id"),
        pytest.param({"data": [{"id": "   ", "loaded": False}]}, id="blank-id"),
        pytest.param({"data": [{"id": ID_QWEN}]}, id="entry-without-loaded"),
        pytest.param({"data": [{"id": ID_QWEN, "loaded": "yes"}]}, id="loaded-not-boolean"),
        pytest.param(
            {"data": [{"id": ID_QWEN, "loaded": True, "created": "yesterday"}]},
            id="created-not-integer",
        ),
        pytest.param(
            {"data": [{"id": ID_QWEN, "loaded": True, "owned_by": 7}]},
            id="owned-by-not-string",
        ),
        pytest.param({"data": ["not-an-object"]}, id="entry-not-an-object"),
    ],
)
async def test_a_malformed_catalog_is_typed_and_leaks_no_body(payload: Any) -> None:
    """Shape drift is ``internal``/``payload_invalid`` naming only route and status."""
    async with opened_models(json_response(200, payload)) as (models, requests):
        with pytest.raises(StudioError) as caught:
            await models.list_models()

    error = caught.value
    assert error.code == "internal"
    assert error.reason == "payload_invalid"
    assert error.route == "/v1/models"
    assert error.status == 200
    assert error.attempts == 1
    assert "nope" not in str(error)
    assert "yesterday" not in str(error)
    assert len(requests) == 1


async def test_a_401_on_the_catalog_is_studio_auth_rejected_and_never_retried() -> None:
    """§2.2: a rejected key is terminal and distinct from "Studio is down"."""
    async with opened_models(
        json_response(401, OPENAI_401),
        json_response(200, CATALOG),
    ) as (models, requests):
        with pytest.raises(StudioError) as caught:
            await models.list_models()

    assert caught.value.code == "studio_auth_rejected"
    assert caught.value.retryable is False
    assert caught.value.route == "/v1/models"
    assert len(requests) == 1


async def test_a_cold_catalog_timeout_is_studio_timeout_on_the_long_budget() -> None:
    """§5.3: the first ``/v1/models`` can outlive any client deadline; it is not retried."""
    async with opened_models(httpx.ReadTimeout("cold catalog scan")) as (models, requests):
        with pytest.raises(StudioError) as caught:
            await models.list_models()

    error = caught.value
    assert error.code == "studio_timeout"
    assert error.reason == "timeout_read"
    assert error.retryable is True
    assert len(requests) == 1
    assert _read_timeout(requests[0]) == 600


async def test_a_404_on_a_read_route_is_route_drift() -> None:
    """§2.2: a 404 on ``/api/*`` is ``{"detail": ...}`` and means "this build lacks it"."""
    async with opened_models(json_response(404, {"detail": "API endpoint not found"})) as (
        models,
        _requests,
    ):
        with pytest.raises(StudioError) as caught:
            await models.loaded_models()

    assert caught.value.code == "studio_route_missing"
    assert caught.value.route == "/api/inference/loaded-models"
    assert caught.value.retryable is False


# --------------------------------------------------------------------------- #
# Resident state
# --------------------------------------------------------------------------- #


async def test_loaded_models_parses_the_resident_row_and_guesses_no_flag() -> None:
    """The cheap probe returns the typed row; capability flags it cannot know stay ``None``."""
    async with opened_models(json_response(200, {"object": "list", "data": [LOADED_ROW]})) as (
        models,
        requests,
    ):
        rows = await models.loaded_models()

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
    # §5.4 step 2: the resident probe is the fast one, so it must not inherit the long budget.
    assert _read_timeout(requests[0]) == 30


async def test_an_idle_studio_lists_no_model_and_that_is_not_an_error() -> None:
    """``data: []`` is "Studio up, no model loaded" (§6.2), never an exception."""
    async with opened_models(json_response(200, {"object": "list", "data": []})) as (
        models,
        _requests,
    ):
        rows = await models.loaded_models()

    assert rows == ()


async def test_a_loaded_row_without_the_flag_is_still_resident() -> None:
    """Presence in ``loaded-models`` is the evidence; a missing ``loaded`` defaults to true."""
    payload = {"object": "list", "data": [{"id": ID_QWEN, "context_length": 8192}]}
    async with opened_models(json_response(200, payload)) as (models, _requests):
        rows = await models.loaded_models()

    assert rows == (
        LoadedModel(
            model_id=ID_QWEN,
            loaded=True,
            context_length=8192,
            supports_tools=None,
            is_vision=None,
        ),
    )


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"object": "list"}, id="no-data-array"),
        pytest.param({"object": "list", "data": {}}, id="data-not-an-array"),
        pytest.param({"object": "list", "data": ["row"]}, id="entry-not-an-object"),
        pytest.param({"object": "list", "data": [{"loaded": True}]}, id="entry-without-id"),
        pytest.param(
            {"object": "list", "data": [{"id": ID_QWEN, "loaded": 1}]},
            id="loaded-not-boolean",
        ),
    ],
)
async def test_a_malformed_loaded_state_is_typed(payload: Any) -> None:
    """A partial list would read as "fewer models", so the whole read fails instead."""
    async with opened_models(json_response(200, payload)) as (models, _requests):
        with pytest.raises(StudioError) as caught:
            await models.loaded_models()

    assert caught.value.code == "internal"
    assert caught.value.reason == "payload_invalid"
    assert caught.value.route == "/api/inference/loaded-models"


# --------------------------------------------------------------------------- #
# Inference status
# --------------------------------------------------------------------------- #


async def test_status_idle_reports_the_verified_idle_shape() -> None:
    """Before the first chat: no active model, no resident entries, flags false."""
    async with opened_models(json_response(200, STATUS_IDLE)) as (models, requests):
        status = await models.status()

    assert status == StudioStatus(
        active_model=None,
        loaded=0,
        load_in_flight=False,
        is_vision=False,
        is_audio=False,
    )
    assert requests[0].url.path == "/v1/status"
    assert _read_timeout(requests[0]) == 30


async def test_status_reports_the_language_flags_raw() -> None:
    """§5.5: ``is_vision``/``is_audio`` are passed through, not "corrected" here."""
    async with opened_models(json_response(200, STATUS_LOADED)) as (models, _requests):
        status = await models.status()

    assert status.active_model == ID_QWEN
    assert status.loaded == 1
    assert status.load_in_flight is False
    # The same instant gave ``is_vision: false`` from /api/models/check-vision (E17).
    # Deciding which signal wins is P5-4's job, so both stay exactly as Studio sent them.
    assert status.is_vision is True
    assert status.is_audio is True


async def test_status_does_not_guess_absent_flags_as_false() -> None:
    """Absent optional flags become ``None`` — a guessed ``False`` would be a capability claim."""
    payload = {"active_model": None, "loaded": []}
    async with opened_models(json_response(200, payload)) as (models, _requests):
        status = await models.status()

    assert status == StudioStatus(
        active_model=None,
        loaded=0,
        load_in_flight=None,
        is_vision=None,
        is_audio=None,
    )


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param([], id="body-not-an-object"),
        pytest.param({"active_model": None}, id="no-loaded-array"),
        pytest.param({"active_model": 7, "loaded": []}, id="active-model-not-string"),
        pytest.param({"active_model": None, "loaded": [], "is_vision": "true"}, id="flag-string"),
    ],
)
async def test_a_malformed_status_is_typed(payload: Any) -> None:
    """§3.2: ``active_model``/``loaded`` are always present, so their absence is drift."""
    async with opened_models(json_response(200, payload)) as (models, _requests):
        with pytest.raises(StudioError) as caught:
            await models.status()

    assert caught.value.code == "internal"
    assert caught.value.reason == "payload_invalid"
    assert caught.value.route == "/v1/status"


# --------------------------------------------------------------------------- #
# Capability banner
# --------------------------------------------------------------------------- #


async def test_capabilities_reports_protocol_version_and_tools() -> None:
    """§3.5/E5: the banner is parsed into the three fields a gate needs."""
    async with opened_models(json_response(200, CAPABILITIES)) as (models, requests):
        banner = await models.capabilities()

    assert banner == StudioCapabilities(
        protocol_version=1,
        studio_version="v0.1.933-beta",
        tools=True,
    )
    assert requests[0].url.path == "/v1/unsloth/capabilities"


async def test_capabilities_without_a_tools_flag_is_none_not_false() -> None:
    """ "Not reported" must never be presented as "tools are off"."""
    payload = {"object": "unsloth.instance.capabilities", "protocol_version": 1, "capabilities": {}}
    async with opened_models(json_response(200, payload)) as (models, _requests):
        banner = await models.capabilities()

    assert banner.tools is None
    assert banner.studio_version is None


async def test_capabilities_without_the_capability_object_is_none_not_false() -> None:
    """An older banner without ``capabilities`` is not a ``tools: false`` claim."""
    payload = {"object": "unsloth.instance.capabilities", "protocol_version": 1}
    async with opened_models(json_response(200, payload)) as (models, _requests):
        banner = await models.capabilities()

    assert banner == StudioCapabilities(protocol_version=1, studio_version=None, tools=None)


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"capabilities": {"tools": True}}, id="no-protocol-version"),
        pytest.param({"protocol_version": True}, id="protocol-version-bool"),
        pytest.param({"protocol_version": "1"}, id="protocol-version-string"),
        pytest.param({"protocol_version": 1, "capabilities": []}, id="capabilities-not-object"),
        pytest.param({"protocol_version": 1, "capabilities": {"tools": "yes"}}, id="tools-string"),
    ],
)
async def test_a_malformed_capability_banner_is_typed(payload: Any) -> None:
    """A compatibility gate cannot run on a guessed protocol version."""
    async with opened_models(json_response(200, payload)) as (models, _requests):
        with pytest.raises(StudioError) as caught:
            await models.capabilities()

    assert caught.value.code == "internal"
    assert caught.value.reason == "payload_invalid"
    assert caught.value.route == "/v1/unsloth/capabilities"


# --------------------------------------------------------------------------- #
# Selection
# --------------------------------------------------------------------------- #


def _catalog_rows() -> tuple[ModelInfo, ...]:
    """The two verified rows as plain ``ModelInfo`` values (no transport involved)."""
    return (
        ModelInfo(model_id=ID_GEMMA, owned_by=OWNED_BY, created=CREATED, loaded=False),
        ModelInfo(model_id=ID_QWEN, owned_by=OWNED_BY, created=CREATED, loaded=True),
    )


def test_select_model_matches_exactly_and_copies_the_row() -> None:
    """Selection is a pure lookup; whitespace is stripped, case is not folded."""
    selection = select_model(_catalog_rows(), f"  {ID_QWEN}  ")

    assert selection == ModelSelection(
        model_id=ID_QWEN,
        loaded=True,
        owned_by=OWNED_BY,
        created=CREATED,
    )


def test_select_model_rejects_an_unknown_id_with_studio_no_model() -> None:
    """§4.4.2 ``studio_no_model`` is terminal and names the id in its fixed sentence."""
    with pytest.raises(UnknownModelError) as caught:
        select_model(_catalog_rows(), "unsloth/Not-Downloaded")

    error = caught.value
    assert error.code == "studio_no_model"
    assert error.retryable is False
    assert error.is_terminal is True
    assert "unsloth/Not-Downloaded" in error.user_message
    assert error.context["known"] == "2"


def test_select_model_refuses_a_case_variant() -> None:
    """Studio ids are case-sensitive repository names: a near-match is a miss."""
    with pytest.raises(UnknownModelError):
        select_model(_catalog_rows(), ID_QWEN.upper())


@pytest.mark.parametrize("candidate", ["", "   ", None, 7])
def test_select_model_refuses_an_empty_or_non_string_id(candidate: Any) -> None:
    """An empty selection is a programming error and never reaches Studio."""
    with pytest.raises(ValueError):
        select_model(_catalog_rows(), candidate)


async def test_resolve_model_validates_against_a_fresh_catalog_without_loading() -> None:
    """A resolution is one GET; it never posts a load and never assumes residency."""
    async with opened_models(json_response(200, CATALOG)) as (models, requests):
        selection = await models.resolve_model(ID_QWEN)

    assert selection.model_id == ID_QWEN
    assert selection.loaded is True
    assert [request.method for request in requests] == ["GET"]
    assert [request.url.path for request in requests] == ["/v1/models"]


async def test_resolve_model_unknown_id_raises_without_a_second_call() -> None:
    """A miss is local: no load, no unload, no retry, no second catalog scan."""
    async with opened_models(json_response(200, CATALOG)) as (models, requests):
        with pytest.raises(UnknownModelError) as caught:
            await models.resolve_model("unsloth/Not-Downloaded")

    assert caught.value.code == "studio_no_model"
    assert len(requests) == 1
    assert requests[0].method == "GET"


async def test_resolve_model_with_an_empty_id_makes_no_request() -> None:
    """The empty-id guard runs before any I/O, so a 600 s scan cannot start."""
    async with opened_models() as (models, requests):
        with pytest.raises(ValueError):
            await models.resolve_model(" ")

    assert requests == []


# --------------------------------------------------------------------------- #
# Read-only guarantees
# --------------------------------------------------------------------------- #


async def test_the_whole_surface_issues_only_get_requests_on_verified_read_routes() -> None:
    """P4-2 acceptance: four read paths, no load/unload/delete anywhere."""
    async with opened_models(
        json_response(200, CATALOG),
        json_response(200, {"object": "list", "data": [LOADED_ROW]}),
        json_response(200, STATUS_LOADED),
        json_response(200, CAPABILITIES),
    ) as (models, requests):
        await models.list_models()
        await models.loaded_models()
        await models.status()
        await models.capabilities()

    assert [request.method for request in requests] == ["GET"] * 4
    assert {request.url.path for request in requests} == {
        "/v1/models",
        "/api/inference/loaded-models",
        "/v1/status",
        "/v1/unsloth/capabilities",
    }
    assert all("unload" not in request.url.path for request in requests)
    assert all(not request.url.path.endswith("/load") for request in requests)


async def test_the_service_repr_names_the_budget_and_never_the_key() -> None:
    """A ``repr`` that reached a log line must not carry the credential."""
    async with opened_models() as (models, _requests):
        rendered = repr(models)

    assert "catalog_read_timeout_s=600" in rendered
    assert STUDIO_KEY not in rendered


async def test_the_same_client_can_be_reused_after_a_typed_failure() -> None:
    """A 404 does not poison the service: the next read still works."""
    async with opened_models(
        json_response(404, {"detail": "API endpoint not found"}),
        json_response(200, STATUS_IDLE),
    ) as (models, requests):
        with pytest.raises(StudioError):
            await models.loaded_models()
        status = await models.status()

    assert status.active_model is None
    assert [request.url.path for request in requests] == [
        "/api/inference/loaded-models",
        "/v1/status",
    ]
