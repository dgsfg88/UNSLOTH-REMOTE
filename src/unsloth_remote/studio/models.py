"""Read-only model catalog, resident state, inference status and capability banner (P4-2).

Everything here is a **read**: no route in this module loads, unloads, deletes or
downloads a model. ``POST /v1/load`` / ``POST /v1/unload`` (and the app-side
``/api/inference/{load,unload}``) stay untested and unused until the controlled P4-2b
probe (``docs/STUDIO_API.md`` §7.2, ``docs/CAPABILITIES.md`` 2.9/2.10).

Verified contract facts used (``docs/STUDIO_API.md`` §2/§3/§5, ``STUDIO_API`` evidence
ids in brackets)

* §3.2 (E8) — ``GET /v1/models`` answers
  ``{"object":"list","data":[{id, object, created, owned_by, loaded, quant,
  display_name, status:{value}}]}``. It lists the **downloaded chat-capable** models,
  not the whole disk, and it scans model folders before answering: the first call after
  Studio start was 7 s on one day and 156 s on another (§5.3). It is therefore called
  with ``studio.catalog_read_timeout_s`` (600 s, §4.5.3) and **never** used as a
  liveness probe (§5.4).
* §3.2 (E7/E12) — ``GET /api/inference/loaded-models`` answers
  ``{"object":"list","data":[]}`` when nothing is resident (a normal state, not an
  error) and one entry per resident model otherwise; observed in 37–84 ms, so it is the
  cheap resident-state probe (§5.4 step 2).
* §3.2 (E7/E12) — ``GET /v1/status`` carries ``active_model``, ``loaded[]``,
  ``loading[]``, ``serving[]``, ``load_in_flight``, ``is_vision``, ``is_audio`` and 140
  more keys. Only the five fields P4-2 needs are read; the ``loaded[]`` element schema
  is not recorded in ``STUDIO_API``, so the array is **counted**, not parsed.
* §3.5 (E5) — ``GET /v1/unsloth/capabilities`` answers
  ``{"object":"unsloth.instance.capabilities","protocol_version":1,
  "studio_version":"v0.1.933-beta","capabilities":{"tools":true}}``.

The vision contradiction is **not resolved here** (§5.5): with a text GGUF resident,
``/v1/status.is_vision`` said ``true`` while ``/api/models/check-vision/{id}`` said
``false`` at the same instant. :class:`StudioStatus` therefore reports ``is_vision`` and
``is_audio`` exactly as Studio sent them, ``None`` when absent, and never a guessed
``False``. Any image/audio gate must fail closed until P5-4/P5-5 runs its own probe
(``docs/CAPABILITIES.md`` 2.16/2.17, §3.7/§3.8).

Deliberately not used: ``GET /api/models/local`` (disk inventory), ``GET
/api/models/list`` (a download catalogue whose 22 entries are mostly not installed) and
``GET /api/models/cached-models`` (empty despite 13 local entries; semantics
``UNVERIFIED``) — §5.1, ``CAPABILITIES`` 2.3–2.5.

Failure behaviour: every HTTP failure is the :class:`~unsloth_remote.studio.api_client.StudioClient`
typed error (§4.4.2); a 2xx body whose shape does not match the verified one becomes
``internal``/``payload_invalid`` naming its own route and status, and never carries the
body, a header or the credential. The frozen ``internal`` row is marked retryable, but a
parse failure is terminal in practice: a catalog retry would re-run the scan, so a
caller keeps its previous snapshot instead (P4-6).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Final

from unsloth_remote.config import StudioSettings
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.ports import LoadedModel

from .api_client import StudioClient, StudioResponse
from .errors import INTERNAL, REASON_PAYLOAD_INVALID, StudioError

__all__ = [
    "ROUTE_CAPABILITIES",
    "ROUTE_LOADED_MODELS",
    "ROUTE_MODELS",
    "ROUTE_STATUS",
    "ModelInfo",
    "ModelSelection",
    "StudioCapabilities",
    "StudioModels",
    "StudioStatus",
    "UnknownModelError",
    "select_model",
]

#: §3.2: downloaded chat-capable models, OpenAI list shape. Long read timeout, background
#: only (a cold scan was observed at 7 s and at 156 s; §5.3).
ROUTE_MODELS: Final[str] = "/v1/models"

#: §3.2: resident models only; 27 B idle, 248 B loaded, 37–84 ms (§5.1).
ROUTE_LOADED_MODELS: Final[str] = "/api/inference/loaded-models"

#: §3.2: full inference state (149 keys on the installed build).
ROUTE_STATUS: Final[str] = "/v1/status"

#: §3.5: protocol banner (``protocol_version``, ``studio_version``, tools flag).
ROUTE_CAPABILITIES: Final[str] = "/v1/unsloth/capabilities"


# --------------------------------------------------------------------------- #
# Typed read models
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ModelInfo:
    """One row of ``GET /v1/models`` (STUDIO_API §3.2, E8).

    Attributes:
        model_id: Studio's ``id`` — the exact string a selection is validated against.
        owned_by: ``owned_by`` when Studio sent a string (``unsloth-studio`` on the
            installed build), otherwise ``None``.
        created: ``created`` when Studio sent an integer, otherwise ``None``.
        loaded: Studio's ``loaded`` flag. Required: the installed build always sends a
            boolean, and a guessed value here would misreport resident state.

    Failure modes: none; the type is a frozen value over primitives.
    """

    model_id: str
    owned_by: str | None
    created: int | None
    loaded: bool


@dataclass(frozen=True, slots=True)
class ModelSelection:
    """A model id validated against the catalog (no mutation, no implied load).

    Attributes:
        model_id: the catalog id that matched, exactly as Studio spells it.
        loaded: the catalog's ``loaded`` flag for that id.
        owned_by: as :attr:`ModelInfo.owned_by`.
        created: as :attr:`ModelInfo.created`.

    Failure modes: none. A selection is data, not a request: it does not load, unload or
    otherwise change Studio (and Studio picks the resident model itself, §4.1).
    """

    model_id: str
    loaded: bool
    owned_by: str | None = None
    created: int | None = None


@dataclass(frozen=True, slots=True)
class StudioStatus:
    """The inference-state fields read from ``GET /v1/status`` (§3.2).

    Attributes:
        active_model: Studio's ``active_model``, or ``None`` when nothing is resident.
        loaded: how many entries Studio returned in ``loaded[]``. The element schema is
            not recorded in ``STUDIO_API``, so the array is counted rather than parsed;
            ``loaded_models()`` is the authoritative per-model view (§5.4).
        load_in_flight: Studio's flag, or ``None`` when it did not send one.
        is_vision: Studio's ``is_vision`` **raw** — not a capability decision (§5.5).
        is_audio: Studio's ``is_audio`` **raw** — likewise unverified (2.17, §4.6).
        supports_tools: Studio's ``supports_tools`` **raw**, or ``None`` when absent.
        context_length: Studio's ``context_length``, or ``None`` when absent.

    Failure modes: none; the type never interprets a language flag.
    """

    active_model: str | None
    loaded: int
    load_in_flight: bool | None
    is_vision: bool | None
    is_audio: bool | None
    supports_tools: bool | None = None
    context_length: int | None = None


@dataclass(frozen=True, slots=True)
class StudioCapabilities:
    """The protocol banner of ``GET /v1/unsloth/capabilities`` (§3.5, E5).

    Attributes:
        protocol_version: Studio's ``protocol_version`` (``1`` on the installed build).
        studio_version: ``studio_version`` (``v0.1.933-beta``), or ``None``.
        tools: ``capabilities.tools`` when it is a boolean, otherwise ``None``. A
            reported flag, not proof that a tool round-trip works (``CAPABILITIES`` 2.14).

    Failure modes: none.
    """

    protocol_version: int
    studio_version: str | None
    tools: bool | None


class UnknownModelError(UnslothRemoteError):
    """A model id that the current catalog does not contain (§4.4.2 ``studio_no_model``).

    Inputs:
        model_id: the normalised id the caller asked for.
        known_models: how many ids the catalog held at that moment, so the message can
            distinguish "not downloaded" from "catalog still cold" (§5.4 step 6).

    Outputs: a terminal ``studio_no_model`` error whose fixed §4.4.2 sentence names the
    id. It is raised from a local comparison, not from an HTTP answer, so it carries no
    status, route or upstream envelope.

    Failure modes: none. The sentence is sanitised by the base class (control characters,
    §3.16 secret shapes, 300 chars).
    """

    code = "studio_no_model"
    retryable = False

    def __init__(self, model_id: str, *, known_models: int) -> None:
        super().__init__(
            "studio_no_model",
            message=f"model id is absent from the catalog ({known_models} known)",
            context={"id": model_id, "known": str(int(known_models))},
        )


# --------------------------------------------------------------------------- #
# Pure selection
# --------------------------------------------------------------------------- #


def select_model(models: Iterable[ModelInfo], model_id: str) -> ModelSelection:
    """Validate ``model_id`` against an already-fetched catalog.

    The comparison is exact after stripping surrounding whitespace: Studio ids are
    case-sensitive repository names, so a case-insensitive match would select the wrong
    model. Nothing is loaded, unloaded or sent (ADR-002: Studio owns the model loader).

    Args:
        models: the catalog rows (typically :meth:`StudioModels.list_models`).
        model_id: the id to validate; surrounding whitespace is ignored.

    Returns:
        The matching :class:`ModelSelection`.

    Raises:
        UnknownModelError: no row has that id.
        ValueError: the id is empty, whitespace-only or not a string (a programming
            error, §4.2.1 — an empty selection never reaches Studio).

    Failure modes: none beyond the two documented raises; no I/O is performed.
    """
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError("model_id must be a non-empty string")
    candidate = model_id.strip()
    catalog = tuple(models)
    for entry in catalog:
        if entry.model_id == candidate:
            return ModelSelection(
                model_id=entry.model_id,
                loaded=entry.loaded,
                owned_by=entry.owned_by,
                created=entry.created,
            )
    raise UnknownModelError(candidate, known_models=len(catalog))


# --------------------------------------------------------------------------- #
# The read service
# --------------------------------------------------------------------------- #


class StudioModels:
    """Read-only model and capability queries over one :class:`StudioClient`.

    Args:
        client: the shared Studio transport (P4-1): auth, timeouts, capped bodies,
            bounded idempotent-only retries and the typed §4.4.2 errors.
        settings: the same frozen ``studio.*`` section the client was built from. It is
            read for one value only, ``catalog_read_timeout_s`` (§4.5.3), because the
            client keeps its settings private and a hard-coded 600 s second copy of a
            configuration default would drift.

    Outputs:
        An object with four read methods and one selection helper. It owns no connection
        and no cache: closing the client is the owner's job, and a caller that needs a
        background snapshot keeps it itself (the frozen ``StudioCatalog`` protocol, P4-6).

    Failure modes:
        Every method raises only :class:`~unsloth_remote.studio.errors.StudioError` (a
        transport, auth, route-drift, timeout or payload-shape failure),
        :class:`UnknownModelError` (a selection miss) or :class:`ValueError` (an empty
        model id). :class:`asyncio.CancelledError` propagates untouched. No method ever
        mutates Studio.
    """

    def __init__(self, client: StudioClient, settings: StudioSettings) -> None:
        self._client = client
        self._catalog_read_timeout_s = float(settings.catalog_read_timeout_s)

    @property
    def catalog_read_timeout_s(self) -> float:
        """The read budget used for ``GET /v1/models`` (§4.5.3, default 600 s)."""
        return self._catalog_read_timeout_s

    def __repr__(self) -> str:
        """Render a safe ``repr``: base URL and catalog budget, never the key."""
        return (
            f"<StudioModels base_url={self._client.base_url!r} "
            f"catalog_read_timeout_s={self._catalog_read_timeout_s:g}>"
        )

    # -- catalog ------------------------------------------------------------ #

    async def list_models(self, *, corr_id: str | None = None) -> tuple[ModelInfo, ...]:
        """List the downloaded chat-capable models (``GET /v1/models``).

        This is a **catalog** call: it scans model folders and can take minutes on a
        cold start (§5.3), so it uses ``studio.catalog_read_timeout_s`` and must run in a
        background task, never on a Telegram reply path. It is not a liveness probe; use
        ``GET /api/health`` for that (§5.4 step 1).

        Args:
            corr_id: an optional upstream correlation id (§4.4.3); the client mints one
                when ``None``.

        Returns:
            The typed rows in Studio's order; an empty tuple when Studio knows no
            downloaded chat model.

        Raises:
            StudioError: any non-2xx answer (``studio_auth_rejected`` for 401/403,
                ``studio_route_missing`` for 404, ``studio_timeout`` on the cold budget)
                or an ``internal``/``payload_invalid`` for a body that does not match the
                verified shape.

        Failure modes: a 2xx body without ``data[]``, an entry without a string ``id`` or
        a boolean ``loaded`` is refused rather than half-parsed; no body text or header
        is copied into the error.
        """
        response = await self._client.get(
            ROUTE_MODELS,
            read_timeout_s=self._catalog_read_timeout_s,
            corr_id=corr_id,
        )
        return _parse_catalog(response)

    # -- resident state ----------------------------------------------------- #

    async def loaded_models(
        self,
        *,
        corr_id: str | None = None,
        read_timeout_s: float | None = None,
    ) -> tuple[LoadedModel, ...]:
        """List the models Studio currently reports as resident.

        ``GET /api/inference/loaded-models`` is the cheap probe (37–84 ms, §5.1): an
        empty ``data`` array means "Studio is up and no model is loaded", which is a
        normal state and not an error (§5.4 step 2, §6.2).

        Args:
            corr_id: an optional upstream correlation id.
            read_timeout_s: optional per-request read budget (P4-6 health probes use the
                short 2 s probe budget; ``None`` keeps ``studio.read_timeout_s``).

        Returns:
            One :class:`~unsloth_remote.ports.LoadedModel` per resident model. Only
            ``model_id``, ``loaded`` and ``context_length`` come from this route;
            ``supports_tools`` and ``is_vision`` stay ``None`` because this route does not
            report them (a ``False`` there would be a guess).

        Raises:
            StudioError: any non-2xx answer, or ``internal``/``payload_invalid`` for a
                body without a ``data[]`` array.

        Failure modes: an entry without a usable ``id`` fails the whole read instead of
        returning a partial list that would look like "fewer models".
        """
        response = await self._client.get(
            ROUTE_LOADED_MODELS,
            corr_id=corr_id,
            read_timeout_s=read_timeout_s,
        )
        return _parse_loaded_models(response)

    async def status(
        self,
        *,
        corr_id: str | None = None,
        read_timeout_s: float | None = None,
    ) -> StudioStatus:
        """Read the inference state (``GET /v1/status``).

        The language flags are returned **raw** (``True``/``False``/``None``) on purpose:
        ``is_vision`` contradicted the dedicated vision check on the installed build
        (§5.5), so no caller may treat this value as a capability gate.

        Args:
            corr_id: an optional upstream correlation id.
            read_timeout_s: optional per-request read budget (P4-6 health probes use the
                short 2 s probe budget; ``None`` keeps ``studio.read_timeout_s``).

        Returns:
            A :class:`StudioStatus` with ``active_model``, the ``loaded[]`` count,
            ``load_in_flight``, the raw language flags and the raw ``supports_tools``
            and ``context_length`` values.

        Raises:
            StudioError: any non-2xx answer, or ``internal``/``payload_invalid`` when the
                body is not an object or ``loaded`` is not an array.

        Failure modes: an absent optional flag becomes ``None`` — never a guessed
        ``False`` — while an absent ``loaded`` array is treated as shape drift.
        """
        response = await self._client.get(
            ROUTE_STATUS,
            corr_id=corr_id,
            read_timeout_s=read_timeout_s,
        )
        return _parse_status(response)

    # -- capability banner -------------------------------------------------- #

    async def capabilities(
        self,
        *,
        corr_id: str | None = None,
        read_timeout_s: float | None = None,
    ) -> StudioCapabilities:
        """Read the protocol banner (``GET /v1/unsloth/capabilities``).

        Args:
            corr_id: an optional upstream correlation id.
            read_timeout_s: optional per-request read budget (P4-6 health probes use the
                short 2 s probe budget; ``None`` keeps ``studio.read_timeout_s``).

        Returns:
            :class:`StudioCapabilities` with ``protocol_version``, ``studio_version`` and
            the ``capabilities.tools`` flag (``None`` when Studio did not report it).

        Raises:
            StudioError: any non-2xx answer, or ``internal``/``payload_invalid`` when
                ``protocol_version`` is not an integer or ``capabilities`` is not an
                object.

        Failure modes: a missing ``capabilities`` object yields ``tools=None``; that is
        "not reported", never "tools are off".
        """
        response = await self._client.get(
            ROUTE_CAPABILITIES,
            corr_id=corr_id,
            read_timeout_s=read_timeout_s,
        )
        return _parse_capabilities(response)

    # -- selection ---------------------------------------------------------- #

    async def resolve_model(self, model_id: str, *, corr_id: str | None = None) -> ModelSelection:
        """Validate ``model_id`` against a freshly read catalog.

        This is a read plus a local comparison: it does **not** load the model, does not
        ask Studio to switch, and does not imply that the id is resident (Studio's
        ``model`` request field is informational, §4.1). Budget the catalog timeout, so
        call it from a background task, not from a reply path.

        Args:
            model_id: the id to validate; surrounding whitespace is ignored.
            corr_id: an optional upstream correlation id for the catalog call.

        Returns:
            The matching :class:`ModelSelection`.

        Raises:
            UnknownModelError: the current catalog has no such id (§5.4 step 6: this can
                mean "not downloaded", and the message says so).
            ValueError: the id is empty or not a string (raised before any I/O).
            StudioError: the catalog read failed (see :meth:`list_models`).

        Failure modes: none beyond the documented raises; an empty id never triggers a
        600 s catalog scan.
        """
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError("model_id must be a non-empty string")
        catalog = await self.list_models(corr_id=corr_id)
        return select_model(catalog, model_id)


# --------------------------------------------------------------------------- #
# Parsing (pure; a fixed message per shape violation, never body text)
# --------------------------------------------------------------------------- #


class _PayloadInvalid(Exception):
    """Internal marker: a 2xx body did not have the verified shape.

    The message is a fixed description written by this module; it is never derived from
    the body, so it cannot smuggle upstream text into an error or a log line.
    """


def _invalid(response: StudioResponse, detail: str) -> StudioError:
    """Build the ``internal``/``payload_invalid`` error for one malformed 2xx body."""
    return StudioError(
        INTERNAL,
        method=response.method,
        route=response.route,
        status=response.status,
        corr_id=response.corr_id,
        attempts=response.attempts,
        reason=REASON_PAYLOAD_INVALID,
        message=detail,
    )


def _require_object(payload: Any) -> dict[str, Any]:
    """Return the body as a mapping, or mark the payload invalid."""
    if not isinstance(payload, dict):
        raise _PayloadInvalid("the answer is not a JSON object")
    return payload


def _data_entries(payload: Any) -> list[Any]:
    """Return the ``data`` array of a list envelope, or mark the payload invalid."""
    body = _require_object(payload)
    data = body.get("data")
    if not isinstance(data, list):
        raise _PayloadInvalid("the answer has no 'data' array")
    return data


def _optional_str(source: dict[str, Any], key: str) -> str | None:
    """Read an optional string field; a wrong type is shape drift, not a value."""
    value = source.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _PayloadInvalid(f"'{key}' is not a string")
    return value


def _optional_int(source: dict[str, Any], key: str) -> int | None:
    """Read an optional integer field; ``bool`` is rejected even though it is an ``int``."""
    value = source.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _PayloadInvalid(f"'{key}' is not an integer")
    return value


def _optional_bool(source: dict[str, Any], key: str) -> bool | None:
    """Read an optional boolean field; a wrong type is shape drift."""
    value = source.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise _PayloadInvalid(f"'{key}' is not a boolean")
    return value


def _model_info(entry: Any) -> ModelInfo:
    """Build one :class:`ModelInfo` from a ``/v1/models`` row.

    Raises:
        _PayloadInvalid: the row is not an object, or ``id``/``loaded`` is missing or of
            the wrong type. The installed build always sends both (E8), so a missing one
            means drift and must not be papered over with a guessed value.
    """
    if not isinstance(entry, dict):
        raise _PayloadInvalid("a catalog entry is not an object")
    raw_id = entry.get("id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise _PayloadInvalid("a catalog entry has no string 'id'")
    loaded = entry.get("loaded")
    if not isinstance(loaded, bool):
        raise _PayloadInvalid("a catalog entry has no boolean 'loaded'")
    return ModelInfo(
        model_id=raw_id.strip(),
        owned_by=_optional_str(entry, "owned_by"),
        created=_optional_int(entry, "created"),
        loaded=loaded,
    )


def _loaded_model(entry: Any) -> LoadedModel:
    """Build one :class:`LoadedModel` from a ``/api/inference/loaded-models`` row.

    ``loaded`` defaults to ``True`` only when the key is absent: being listed by this
    route is the evidence that the model is resident. ``supports_tools``/``is_vision``
    stay ``None`` because the route does not report them (STUDIO_API §3.2).

    Raises:
        _PayloadInvalid: the row is not an object or has no string ``id``.
    """
    if not isinstance(entry, dict):
        raise _PayloadInvalid("a loaded-model entry is not an object")
    raw_id = entry.get("id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise _PayloadInvalid("a loaded-model entry has no string 'id'")
    raw_loaded = entry.get("loaded")
    if raw_loaded is None:
        loaded = True
    elif isinstance(raw_loaded, bool):
        loaded = raw_loaded
    else:
        raise _PayloadInvalid("a loaded-model entry has a non-boolean 'loaded'")
    return LoadedModel(
        model_id=raw_id.strip(),
        loaded=loaded,
        context_length=_optional_int(entry, "context_length"),
        supports_tools=None,
        is_vision=None,
    )


def _parse_catalog(response: StudioResponse) -> tuple[ModelInfo, ...]:
    """Parse ``GET /v1/models`` (``{"object":"list","data":[…]}}``).

    Raises:
        StudioError: ``internal``/``payload_invalid`` when the body does not match §3.2.
    """
    try:
        return tuple(_model_info(entry) for entry in _data_entries(response.data))
    except _PayloadInvalid as exc:
        raise _invalid(response, str(exc)) from None


def _parse_loaded_models(response: StudioResponse) -> tuple[LoadedModel, ...]:
    """Parse ``GET /api/inference/loaded-models``; ``data: []`` is a normal answer.

    Raises:
        StudioError: ``internal``/``payload_invalid`` when the body is not the list
            envelope of §3.2.
    """
    try:
        return tuple(_loaded_model(entry) for entry in _data_entries(response.data))
    except _PayloadInvalid as exc:
        raise _invalid(response, str(exc)) from None


def _parse_status(response: StudioResponse) -> StudioStatus:
    """Parse ``GET /v1/status``, keeping the language flags raw (§5.5).

    Raises:
        StudioError: ``internal``/``payload_invalid`` when the body is not an object,
            ``loaded`` is not an array, or a flag has the wrong type.
    """
    try:
        body = _require_object(response.data)
        active_model = _optional_str(body, "active_model")
        loaded_raw = body.get("loaded")
        if not isinstance(loaded_raw, list):
            raise _PayloadInvalid("'loaded' is not an array")
        return StudioStatus(
            active_model=active_model,
            loaded=len(loaded_raw),
            load_in_flight=_optional_bool(body, "load_in_flight"),
            is_vision=_optional_bool(body, "is_vision"),
            is_audio=_optional_bool(body, "is_audio"),
            supports_tools=_optional_bool(body, "supports_tools"),
            context_length=_optional_int(body, "context_length"),
        )
    except _PayloadInvalid as exc:
        raise _invalid(response, str(exc)) from None


def _parse_capabilities(response: StudioResponse) -> StudioCapabilities:
    """Parse ``GET /v1/unsloth/capabilities`` (§3.5).

    Raises:
        StudioError: ``internal``/``payload_invalid`` when ``protocol_version`` is not an
            integer or ``capabilities`` is neither absent nor an object.
    """
    try:
        body = _require_object(response.data)
        protocol_version = body.get("protocol_version")
        if isinstance(protocol_version, bool) or not isinstance(protocol_version, int):
            raise _PayloadInvalid("'protocol_version' is not an integer")
        tools: bool | None = None
        capabilities = body.get("capabilities")
        if capabilities is not None:
            if not isinstance(capabilities, dict):
                raise _PayloadInvalid("'capabilities' is not an object")
            tools = _optional_bool(capabilities, "tools")
        return StudioCapabilities(
            protocol_version=protocol_version,
            studio_version=_optional_str(body, "studio_version"),
            tools=tools,
        )
    except _PayloadInvalid as exc:
        raise _invalid(response, str(exc)) from None
