"""Cached Studio health snapshot, reconnect backoff and catalog cache (task P4-6).

This module implements the two frozen Studio read ports of ``docs/INTERFACES.md``
§4.2.4 and ``ports.py``:

* :class:`StudioHealthMonitor` — the :class:`~unsloth_remote.ports.StudioHealth`
  implementation. It probes only the cheap, verified routes of
  ``docs/STUDIO_API.md`` §3/§5:

  * ``GET /api/health`` (public route, HTTP status + version banner);
  * ``GET /v1/unsloth/capabilities`` (Bearer protocol banner);
  * ``GET /api/inference/loaded-models`` (Bearer, resident-state probe);
  * ``GET /v1/status`` (Bearer, ``load_in_flight``, raw flags, context length).

  ``GET /v1/models`` is **never** called on the health path: the cold catalog scan was
  observed at 7 s and 156 s (§5.3). That route belongs exclusively to
  :class:`StudioCatalogCache`, in a background refresh with the 600 s catalog budget.

* :class:`StudioCatalogCache` — the :class:`~unsloth_remote.ports.StudioCatalog`
  implementation. ``snapshot()`` returns the last good catalog with a ``stale`` flag
  and never performs I/O; ``refresh()`` is the background-only fetch. A cold or slow
  catalog leaves ``stale=True`` and never marks Studio down (the health monitor uses
  no catalog route at all).

Failure policy
--------------

``snapshot()`` is I/O-free and never raises. ``probe_once()`` performs exactly one
probe and never raises either, except that :class:`asyncio.CancelledError` propagates
untouched. A transport error or timeout on the liveness probe yields
``reachable=False`` with a short ``degraded_reason`` (``unreachable`` or ``timeout``);
the background loop backs off exponentially up to :data:`MAX_BACKOFF_S` and resets on
recovery. ``studio_auth_rejected`` (``401``/``403``) is terminal: the snapshot records
``auth_ok=False``/``degraded_reason='auth_rejected'`` and the background loop stops
instead of looping aggressively. "Studio up, no model loaded" is a normal state:
``reachable=True``, ``auth_ok=True``, ``model_loaded=False`` and no degraded reason
(``STUDIO_API`` §6.2).

The monitor emits the frozen ``studio.health.changed`` event **only when the material
fields change** (``reachable``, ``auth_ok``, ``model_loaded``, ``load_in_flight``,
``studio_version``, ``degraded_reason``). The event is built through an injected
:class:`~unsloth_remote.events.EventFactory` and handed to an injected ``publish``
callback; a plain ``on_change`` callback is accepted as the fallback seam. No body,
header, token or raw exception is ever placed in the snapshot, an event, a log line
or a ``repr``.

Known contract note (reported, not changed here): the frozen ``StudioSnapshot``
carrier has no ``is_audio`` field. The raw ``is_audio`` value parsed in
:class:`~unsloth_remote.studio.models.StudioStatus` is therefore not carried in the
snapshot; changing ``ports.py`` is an ``INTERFACES.md`` §4.2.4 change owned by the
architecture role. ``load_progress_fraction`` is likewise left ``None`` because the
P4-6 probe list does not include ``GET /v1/load-progress``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from unsloth_remote.config import Settings
from unsloth_remote.events import EventFactory, StudioHealthChanged
from unsloth_remote.monitoring.clock import SystemClock
from unsloth_remote.monitoring.ids import SystemIdGenerator
from unsloth_remote.monitoring.logging import ComponentLogger, get_logger
from unsloth_remote.ports import (
    CatalogSnapshot,
    Clock,
    Event,
    IdGenerator,
    IdKind,
    LoadedModel,
    StudioSnapshot,
)

from .api_client import StudioClient
from .errors import (
    AUTH_REJECTED,
    BUSY,
    CONFLICT,
    INTERNAL,
    ROUTE_MISSING,
    TIMEOUT,
    UNAVAILABLE,
    VALIDATION,
    StudioError,
)
from .errors import (
    REASON_PAYLOAD_INVALID as ERROR_REASON_PAYLOAD_INVALID,
)
from .errors import (
    REASON_PAYLOAD_OVERSIZE as ERROR_REASON_PAYLOAD_OVERSIZE,
)
from .models import ModelInfo, StudioModels

if TYPE_CHECKING:  # pragma: no cover - typing only
    from unsloth_remote.ports import StudioCatalog, StudioHealth

__all__ = [
    "BACKOFF_BASE_MULTIPLIER",
    "CATALOG_REASON_COLD",
    "MAX_BACKOFF_S",
    "PROBE_TIMEOUT_S",
    "REASON_AUTH_REJECTED",
    "REASON_BUSY",
    "REASON_CONFLICT",
    "REASON_INTERNAL",
    "REASON_PAYLOAD_INVALID",
    "REASON_ROUTE_MISSING",
    "REASON_TIMEOUT",
    "REASON_UNAVAILABLE",
    "REASON_UNREACHABLE",
    "REASON_VALIDATION",
    "ROUTE_HEALTH",
    "StudioCatalogCache",
    "StudioHealthMonitor",
]

#: §3.1: public liveness + version banner (authenticated variant carries versions).
ROUTE_HEALTH: Final[str] = "/api/health"

#: §4.2.4/STUDIO_API §5.4: each health probe uses a 2 s budget, not the 30 s default.
PROBE_TIMEOUT_S: Final[float] = 2.0

#: Cap on the exponential reconnect backoff for transport failures/timeouts.
MAX_BACKOFF_S: Final[float] = 300.0

#: First failure waits the normal interval; each further consecutive failure doubles it.
BACKOFF_BASE_MULTIPLIER: Final[int] = 1

#: Short ``degraded_reason`` codes (never an upstream body or free text).
REASON_UNREACHABLE: Final[str] = "unreachable"
REASON_TIMEOUT: Final[str] = "timeout"
REASON_AUTH_REJECTED: Final[str] = "auth_rejected"
REASON_ROUTE_MISSING: Final[str] = "route_missing"
REASON_PAYLOAD_INVALID: Final[str] = "payload_invalid"
REASON_UNAVAILABLE: Final[str] = "unavailable"
REASON_BUSY: Final[str] = "busy"
REASON_VALIDATION: Final[str] = "validation"
REASON_CONFLICT: Final[str] = "conflict"
REASON_INTERNAL: Final[str] = "internal"

#: Catalog snapshot reason before the first successful refresh (or a failed cold one).
CATALOG_REASON_COLD: Final[str] = "cold"

_EVENT_PROBE: Final[str] = "studio.health.probe"
_EVENT_CATALOG: Final[str] = "studio.catalog.refresh"
_ORIGIN_MODULE: Final[str] = "studio"


def _degraded_reason(error: StudioError) -> str:
    """Map one typed Studio failure to a short ``degraded_reason`` code.

    Args:
        error: the typed :class:`~unsloth_remote.studio.errors.StudioError`.

    Returns:
        A short code from the module's ``REASON_*`` set. It never contains the upstream
        body, a header, a route, a hostname or a secret.

    Failure modes: none.
    """
    if error.code == AUTH_REJECTED:
        return REASON_AUTH_REJECTED
    if error.code == TIMEOUT:
        return REASON_TIMEOUT
    if error.code == UNAVAILABLE:
        return REASON_UNREACHABLE if error.status is None else REASON_UNAVAILABLE
    if error.code == ROUTE_MISSING:
        return REASON_ROUTE_MISSING
    if error.code == BUSY:
        return REASON_BUSY
    if error.code == VALIDATION:
        return REASON_VALIDATION
    if error.code == CONFLICT:
        return REASON_CONFLICT
    if error.code == INTERNAL:
        if error.reason in {ERROR_REASON_PAYLOAD_INVALID, ERROR_REASON_PAYLOAD_OVERSIZE}:
            return REASON_PAYLOAD_INVALID
        return REASON_INTERNAL
    return REASON_INTERNAL


def _optional_str(source: dict[str, Any], key: str) -> str | None:
    """Read an optional string field from the health banner, ignoring wrong types."""
    value = source.get(key)
    return value if isinstance(value, str) and value.strip() else None


def _material_key(snapshot: StudioSnapshot) -> tuple[Any, ...]:
    """The material fields of the frozen ``studio.health.changed`` payload (§4.3.2)."""
    return (
        snapshot.reachable,
        snapshot.auth_ok,
        snapshot.model_loaded,
        snapshot.load_in_flight,
        snapshot.studio_version,
        snapshot.degraded_reason,
    )


def _empty_snapshot() -> StudioSnapshot:
    """The I/O-free initial snapshot (nothing observed yet)."""
    return StudioSnapshot(
        reachable=False,
        auth_ok=False,
        model_loaded=False,
        load_in_flight=False,
        active_model=None,
        loaded_models=(),
        context_length=None,
        supports_tools=None,
        is_vision=None,
        studio_version=None,
        unsloth_version=None,
        load_progress_fraction=None,
        observed_at=None,
        degraded_reason=None,
    )


class StudioHealthMonitor:
    """Cached Studio health/capability snapshot with a background reconnect loop.

    Args:
        client: the shared :class:`~unsloth_remote.studio.api_client.StudioClient`
            (auth, timeouts, capped bodies, typed §4.4.2 errors).
        settings: the immutable :class:`~unsloth_remote.config.Settings` snapshot. It is
            read for ``monitoring.health_interval_s`` (loop cadence),
            ``monitoring.health_ttl_s`` (the ``probe(force=False)`` cache bound) and
            ``studio.*`` (to build :class:`~unsloth_remote.studio.models.StudioModels`
            when it is not injected).
        models: an optional pre-built :class:`StudioModels` over the same client.
        clock: the injected :class:`~unsloth_remote.ports.Clock`; defaults to
            :class:`~unsloth_remote.monitoring.clock.SystemClock`.
        ids: the injected :class:`~unsloth_remote.ports.IdGenerator`, used to mint the
            ``corr_`` id for a background event; defaults to ``SystemIdGenerator``.
        logger: the component logger; defaults to ``get_logger("studio")``.
        events: optional :class:`~unsloth_remote.events.EventFactory`; when both this
            and ``publish`` are given, a ``studio.health.changed`` event is minted and
            published on every material change.
        publish: optional synchronous callback receiving that event (normally the event
            bus ``publish``). Never blocks; an exception is caught and logged.
        on_change: fallback callback receiving the new :class:`StudioSnapshot` when no
            event factory/publisher pair is injected.

    Outputs:
        An object implementing :class:`~unsloth_remote.ports.StudioHealth`
        (``snapshot``/``probe``) plus ``probe_once()`` and the background loop
        ``start()``/``stop()``. It owns at most one background task, created only by
        :meth:`start` and always awaited by :meth:`stop`.

    Failure modes:
        :meth:`snapshot` never raises and performs no I/O. :meth:`probe_once` and
        :meth:`probe` never raise for a Studio failure (the snapshot carries
        ``reachable``/``auth_ok``/``degraded_reason`` instead) and propagate
        :class:`asyncio.CancelledError` untouched. :meth:`stop` is idempotent and
        leaves no orphan task.
    """

    def __init__(
        self,
        client: StudioClient,
        settings: Settings,
        *,
        models: StudioModels | None = None,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
        logger: ComponentLogger | None = None,
        events: EventFactory | None = None,
        publish: Callable[[Event], None] | None = None,
        on_change: Callable[[StudioSnapshot], None] | None = None,
    ) -> None:
        self._client = client
        self._models = models if models is not None else StudioModels(client, settings.studio)
        self._clock = clock if clock is not None else SystemClock()
        self._ids = ids if ids is not None else SystemIdGenerator()
        self._log = logger if logger is not None else get_logger("studio")
        self._events = events
        self._publish = publish
        self._on_change = on_change
        self._interval_s = float(settings.monitoring.health_interval_s)
        self._ttl_s = float(settings.monitoring.health_ttl_s)
        if self._interval_s <= 0:
            raise ValueError("monitoring.health_interval_s must be positive")
        self._snapshot = _empty_snapshot()
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._failure_count = 0
        self._has_probed = False
        self._last_probe_mono: float | None = None
        self._auth_rejected = False

    # -- introspection ------------------------------------------------------ #

    @property
    def interval_s(self) -> float:
        """The background probe cadence (``monitoring.health_interval_s``)."""
        return self._interval_s

    @property
    def failure_count(self) -> int:
        """Consecutive unreachable probes since the last reachable observation."""
        return self._failure_count

    @property
    def current_delay_s(self) -> float:
        """The delay the loop would wait after the current failure count."""
        return self._backoff_delay_s(self._failure_count)

    @property
    def auth_rejected(self) -> bool:
        """``True`` when the last probe was rejected with ``401``/``403`` (terminal)."""
        return self._auth_rejected

    @property
    def running(self) -> bool:
        """``True`` while the background loop task exists and has not finished."""
        task = self._task
        return task is not None and not task.done()

    def __repr__(self) -> str:
        """Render a safe ``repr``: cadence and state, never the credential."""
        return (
            f"<StudioHealthMonitor base_url={self._client.base_url!r} "
            f"interval_s={self._interval_s:g} running={self.running} "
            f"auth_rejected={self._auth_rejected}>"
        )

    # -- frozen StudioHealth protocol -------------------------------------- #

    def snapshot(self) -> StudioSnapshot:
        """Return the last cached snapshot without I/O.

        Returns:
            The last :class:`~unsloth_remote.ports.StudioSnapshot`; the initial empty
            snapshot (``observed_at=None``) before the first probe.

        Failure modes: never raises; performs no I/O.
        """
        return self._snapshot

    async def probe(self, *, force: bool = False) -> StudioSnapshot:
        """Probe Studio and refresh the cache (frozen ``StudioHealth`` method).

        Args:
            force: when ``True``, bypass the ``monitoring.health_ttl_s`` cache bound and
                probe now. When ``False`` and the last probe is fresher than the TTL, the
                cached snapshot is returned without I/O.

        Returns:
            The snapshot after the probe (or the cached one).

        Failure modes: never raises for a Studio failure; propagates
        :class:`asyncio.CancelledError` untouched.
        """
        if not force and self._has_probed and self._last_probe_mono is not None:
            if self._clock.monotonic() - self._last_probe_mono < self._ttl_s:
                return self._snapshot
        return await self.probe_once()

    # -- one probe ---------------------------------------------------------- #

    async def probe_once(self) -> StudioSnapshot:
        """Perform exactly one probe of the cheap verified health routes and update state.

        Probes in order: ``GET /api/health``, ``GET /v1/unsloth/capabilities``,
        ``GET /api/inference/loaded-models``, ``GET /v1/status``. ``GET /v1/models`` is
        never called. An unreachable liveness probe or a transport timeout stops after
        the first route; an auth rejection stops immediately (terminal).

        Returns:
            The new :class:`~unsloth_remote.ports.StudioSnapshot`.

        Failure modes: never raises for a Studio failure; propagates
        :class:`asyncio.CancelledError` untouched. No body, header or credential is
        stored in the snapshot, an event or a log line.
        """
        async with self._lock:
            now = self._clock.now()
            unsloth_version: str | None = None
            studio_version: str | None = None
            degraded: str | None = None

            # 1. Liveness + version banner (/api/health, verified §3.1/E5).
            try:
                response = await self._client.get(ROUTE_HEALTH, read_timeout_s=PROBE_TIMEOUT_S)
                banner = response.data
                if isinstance(banner, dict):
                    unsloth_version = _optional_str(banner, "version")
                    studio_version = _optional_str(banner, "studio_version")
                else:
                    degraded = REASON_PAYLOAD_INVALID
            except StudioError as exc:
                reason = _degraded_reason(exc)
                if exc.code == AUTH_REJECTED:
                    return self._commit(
                        self._auth_rejected_snapshot(studio_version, unsloth_version, now),
                        auth_terminal=True,
                    )
                if exc.code == TIMEOUT or exc.status is None:
                    return self._commit(
                        self._unreachable_snapshot(reason, unsloth_version, studio_version, now),
                        auth_terminal=False,
                    )
                # HTTP answered with a non-2xx status: Studio is reachable but degraded.
                degraded = reason

            # 2. Capability banner (Bearer; proves the key is accepted).
            auth_ok = False
            try:
                capabilities = await self._models.capabilities(read_timeout_s=PROBE_TIMEOUT_S)
                auth_ok = True
                if studio_version is None:
                    studio_version = capabilities.studio_version
            except StudioError as exc:
                if exc.code == AUTH_REJECTED:
                    return self._commit(
                        self._auth_rejected_snapshot(studio_version, unsloth_version, now),
                        auth_terminal=True,
                    )
                degraded = degraded or _degraded_reason(exc)

            # 3. Resident state (cheap Bearer probe).
            loaded_models: tuple[LoadedModel, ...] = ()
            try:
                loaded_models = await self._models.loaded_models(read_timeout_s=PROBE_TIMEOUT_S)
                auth_ok = True
            except StudioError as exc:
                if exc.code == AUTH_REJECTED:
                    return self._commit(
                        self._auth_rejected_snapshot(studio_version, unsloth_version, now),
                        auth_terminal=True,
                    )
                degraded = degraded or _degraded_reason(exc)

            # 4. Inference status (load_in_flight, raw flags, context length).
            status = None
            try:
                status = await self._models.status(read_timeout_s=PROBE_TIMEOUT_S)
                auth_ok = True
            except StudioError as exc:
                if exc.code == AUTH_REJECTED:
                    return self._commit(
                        self._auth_rejected_snapshot(studio_version, unsloth_version, now),
                        auth_terminal=True,
                    )
                degraded = degraded or _degraded_reason(exc)

            model_loaded = bool(loaded_models)
            if status is not None and (status.loaded > 0 or status.active_model is not None):
                model_loaded = True
            active_model = status.active_model if status is not None else None
            if active_model is None and loaded_models:
                active_model = loaded_models[0].model_id
            context_length: int | None = None
            if status is not None and status.context_length is not None:
                context_length = status.context_length
            elif loaded_models:
                context_length = loaded_models[0].context_length
            supports_tools = status.supports_tools if status is not None else None
            is_vision = status.is_vision if status is not None else None
            load_in_flight = bool(status.load_in_flight) if status is not None else False

            snapshot = StudioSnapshot(
                reachable=True,
                auth_ok=auth_ok,
                model_loaded=model_loaded,
                load_in_flight=load_in_flight,
                active_model=active_model,
                loaded_models=loaded_models,
                context_length=context_length,
                supports_tools=supports_tools,
                is_vision=is_vision,
                studio_version=studio_version,
                unsloth_version=unsloth_version,
                load_progress_fraction=None,
                observed_at=now,
                degraded_reason=degraded,
            )
            return self._commit(snapshot, auth_terminal=False)

    # -- background loop ---------------------------------------------------- #

    async def start(self) -> None:
        """Start the background probe loop (idempotent; no I/O here).

        The loop probes immediately, then waits ``monitoring.health_interval_s``
        (doubling on consecutive unreachable probes up to :data:`MAX_BACKOFF_S` and
        resetting on recovery). It stops itself after a terminal auth rejection and
        otherwise runs until :meth:`stop`.

        Failure modes: none; a second call while running is a no-op. A monitor already
        in the terminal auth-rejected state does not start a loop.
        """
        if self.running or self._auth_rejected:
            return
        self._task = asyncio.create_task(self._run(), name="studio-health-monitor")

    async def stop(self) -> None:
        """Cancel and await the background loop, leaving no orphan task (idempotent).

        Failure modes: none; a cancellation of the loop is the normal stop path. An
        unexpected loop exception is logged without a body or secret and swallowed.
        """
        task = self._task
        self._task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 - shutdown must not raise for a loop crash
            self._log.warning(_EVENT_PROBE, outcome="loop_failed")

    async def _run(self) -> None:
        """The background loop: probe, then wait the current backoff delay."""
        while True:
            await self.probe_once()
            if self._auth_rejected:
                return
            delay = self._backoff_delay_s(self._failure_count)
            await self._clock.sleep_until(self._clock.monotonic() + delay)

    def _backoff_delay_s(self, failures: int) -> float:
        """Compute the loop delay for ``failures`` consecutive unreachable probes.

        Zero failures waits the configured interval; each consecutive failure doubles
        the interval (first failure keeps the base interval) up to :data:`MAX_BACKOFF_S`.
        """
        if failures <= 0:
            return self._interval_s
        exponent = max(0, failures - BACKOFF_BASE_MULTIPLIER)
        # Bound the exponent so a very long outage cannot overflow a huge float.
        exponent = min(exponent, 16)
        return min(MAX_BACKOFF_S, self._interval_s * float(2**exponent))

    # -- state + event ------------------------------------------------------ #

    def _commit(self, snapshot: StudioSnapshot, *, auth_terminal: bool) -> StudioSnapshot:
        """Apply one probe result: cache, backoff counter, auth flag and change event."""
        previous = self._snapshot
        self._snapshot = snapshot
        self._has_probed = True
        self._last_probe_mono = self._clock.monotonic()
        if snapshot.reachable:
            self._failure_count = 0
        elif snapshot.degraded_reason in {REASON_UNREACHABLE, REASON_TIMEOUT}:
            self._failure_count += 1
        if auth_terminal:
            self._auth_rejected = True
        elif snapshot.reachable and snapshot.auth_ok:
            # A later manual probe with a rotated key is the only way out of terminal auth.
            self._auth_rejected = False
        changed = _material_key(previous) != _material_key(snapshot)
        if changed:
            self._emit_change(snapshot)
        self._log.debug(
            _EVENT_PROBE,
            outcome="changed" if changed else "unchanged",
            reachable=snapshot.reachable,
            auth_ok=snapshot.auth_ok,
            model_loaded=snapshot.model_loaded,
            load_in_flight=snapshot.load_in_flight,
            degraded_reason=snapshot.degraded_reason,
            failure_count=self._failure_count,
        )
        return snapshot

    def _emit_change(self, snapshot: StudioSnapshot) -> None:
        """Publish ``studio.health.changed`` (or the fallback callback) on change only.

        Never raises: a publisher error is caught and logged with no body or secret. The
        payload carries only the six frozen fields of ``INTERFACES.md`` §4.3.2.
        """
        factory = self._events
        publish = self._publish
        if factory is not None and publish is not None:
            try:
                payload = StudioHealthChanged(
                    reachable=snapshot.reachable,
                    auth_ok=snapshot.auth_ok,
                    model_loaded=snapshot.model_loaded,
                    load_in_flight=snapshot.load_in_flight,
                    studio_version=snapshot.studio_version,
                    degraded_reason=snapshot.degraded_reason,
                )
                event = factory.new(
                    "studio.health.changed",
                    payload,
                    corr_id=self._ids.new(IdKind.CORRELATION),
                    origin_module=_ORIGIN_MODULE,
                )
                publish(event)
            except Exception:  # noqa: BLE001 - event emission must not kill the loop
                self._log.warning(_EVENT_PROBE, outcome="event_failed")
            return
        callback = self._on_change
        if callback is not None:
            try:
                callback(snapshot)
            except Exception:  # noqa: BLE001 - a callback bug must not kill the loop
                self._log.warning(_EVENT_PROBE, outcome="callback_failed")

    # -- snapshot builders -------------------------------------------------- #

    @staticmethod
    def _unreachable_snapshot(
        reason: str,
        unsloth_version: str | None,
        studio_version: str | None,
        now: datetime,
    ) -> StudioSnapshot:
        """Build the snapshot for a transport failure/timeout on ``/api/health``."""
        return StudioSnapshot(
            reachable=False,
            auth_ok=False,
            model_loaded=False,
            load_in_flight=False,
            active_model=None,
            loaded_models=(),
            context_length=None,
            supports_tools=None,
            is_vision=None,
            studio_version=studio_version,
            unsloth_version=unsloth_version,
            load_progress_fraction=None,
            observed_at=now,
            degraded_reason=reason,
        )

    @staticmethod
    def _auth_rejected_snapshot(
        studio_version: str | None,
        unsloth_version: str | None,
        now: datetime,
    ) -> StudioSnapshot:
        """Build the snapshot for a ``401``/``403`` auth rejection (Studio is reachable)."""
        return StudioSnapshot(
            reachable=True,
            auth_ok=False,
            model_loaded=False,
            load_in_flight=False,
            active_model=None,
            loaded_models=(),
            context_length=None,
            supports_tools=None,
            is_vision=None,
            studio_version=studio_version,
            unsloth_version=unsloth_version,
            load_progress_fraction=None,
            observed_at=now,
            degraded_reason=REASON_AUTH_REJECTED,
        )


class StudioCatalogCache:
    """Last-good ``/v1/models`` catalog with background-only refresh (P4-6).

    Args:
        client: the shared :class:`StudioClient`.
        settings: the immutable :class:`~unsloth_remote.config.Settings` snapshot. Read
            for ``studio.catalog_refresh_interval_s`` (background cadence) and
            ``studio.*`` (to build :class:`StudioModels` when not injected; its
            ``catalog_read_timeout_s`` is the 600 s budget used for ``/v1/models``).
        models: an optional pre-built :class:`StudioModels`.
        clock: the injected clock; defaults to ``SystemClock``.
        logger: the component logger; defaults to ``get_logger("studio")``.

    Outputs:
        An object implementing :class:`~unsloth_remote.ports.StudioCatalog`
        (``snapshot``/``refresh``) plus ``start()``/``stop()`` for the background loop.

    Failure modes:
        :meth:`snapshot` never raises and performs no I/O. :meth:`refresh` never raises
        for a Studio failure: it keeps the previous rows, sets ``stale=True`` and a short
        ``reason``, and returns the snapshot; :class:`asyncio.CancelledError` propagates
        untouched. A cold catalog is ``stale=True, reason='cold', observed_at=None`` and
        never marks Studio down (the health monitor has no catalog dependency).
    """

    def __init__(
        self,
        client: StudioClient,
        settings: Settings,
        *,
        models: StudioModels | None = None,
        clock: Clock | None = None,
        logger: ComponentLogger | None = None,
    ) -> None:
        self._client = client
        self._models = models if models is not None else StudioModels(client, settings.studio)
        self._clock = clock if clock is not None else SystemClock()
        self._log = logger if logger is not None else get_logger("studio")
        self._interval_s = float(settings.studio.catalog_refresh_interval_s)
        if self._interval_s <= 0:
            raise ValueError("studio.catalog_refresh_interval_s must be positive")
        self._snapshot = CatalogSnapshot(
            model_ids=(),
            models=(),
            stale=True,
            reason=CATALOG_REASON_COLD,
            observed_at=None,
        )
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._last_attempt_mono: float | None = None

    # -- introspection ------------------------------------------------------ #

    @property
    def interval_s(self) -> float:
        """The background refresh cadence (``studio.catalog_refresh_interval_s``)."""
        return self._interval_s

    @property
    def running(self) -> bool:
        """``True`` while the background loop task exists and has not finished."""
        task = self._task
        return task is not None and not task.done()

    def __repr__(self) -> str:
        """Render a safe ``repr``: cadence and state, never the credential."""
        return (
            f"<StudioCatalogCache base_url={self._client.base_url!r} "
            f"interval_s={self._interval_s:g} running={self.running}>"
        )

    # -- frozen StudioCatalog protocol ------------------------------------- #

    def snapshot(self) -> CatalogSnapshot:
        """Return the last good catalog snapshot without I/O (may be stale).

        Failure modes: never raises; performs no I/O.
        """
        return self._snapshot

    async def refresh(self, *, force: bool = False) -> CatalogSnapshot:
        """Refresh the catalog from ``GET /v1/models`` in the background only.

        Uses :meth:`StudioModels.list_models`, which carries the 600 s
        ``studio.catalog_read_timeout_s`` budget. Never call this from a request path.

        Args:
            force: when ``True``, refresh even if ``studio.catalog_refresh_interval_s``
                has not elapsed since the previous attempt; ``False`` returns the current
                snapshot without I/O inside that interval.

        Returns:
            The :class:`~unsloth_remote.ports.CatalogSnapshot` in force after the attempt.
            On success ``stale=False`` and ``reason=None``; on failure the previous
            rows/``observed_at`` are kept with ``stale=True`` and a short ``reason``.

        Failure modes: never raises for a Studio failure; propagates
        :class:`asyncio.CancelledError` untouched. No body, header or credential is
        stored in the snapshot or a log line.
        """
        async with self._lock:
            if not force and self._last_attempt_mono is not None:
                elapsed = self._clock.monotonic() - self._last_attempt_mono
                if elapsed < self._interval_s:
                    return self._snapshot
            try:
                rows = await self._models.list_models()
            except StudioError as exc:
                reason = _degraded_reason(exc)
                previous = self._snapshot
                snapshot = CatalogSnapshot(
                    model_ids=previous.model_ids,
                    models=previous.models,
                    stale=True,
                    reason=reason,
                    observed_at=previous.observed_at,
                )
                self._snapshot = snapshot
                self._last_attempt_mono = self._clock.monotonic()
                self._log.debug(
                    _EVENT_CATALOG,
                    outcome="stale",
                    model_count=len(snapshot.model_ids),
                    reason=reason,
                )
                return snapshot
            models = tuple(_loaded_from_info(row) for row in rows)
            snapshot = CatalogSnapshot(
                model_ids=tuple(item.model_id for item in models),
                models=models,
                stale=False,
                reason=None,
                observed_at=self._clock.now(),
            )
            self._snapshot = snapshot
            self._last_attempt_mono = self._clock.monotonic()
            self._log.debug(
                _EVENT_CATALOG,
                outcome="ok",
                model_count=len(snapshot.model_ids),
                reason=None,
            )
            return snapshot

    # -- background loop ---------------------------------------------------- #

    async def start(self) -> None:
        """Start the background refresh loop (idempotent; no I/O here).

        Failure modes: none; a second call while running is a no-op.
        """
        if self.running:
            return
        self._task = asyncio.create_task(self._run(), name="studio-catalog-cache")

    async def stop(self) -> None:
        """Cancel and await the background refresh loop, leaving no orphan task."""
        task = self._task
        self._task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 - shutdown must not raise for a loop crash
            self._log.warning(_EVENT_CATALOG, outcome="loop_failed")

    async def _run(self) -> None:
        """The background loop: refresh with the long budget, then wait the interval."""
        while True:
            await self.refresh(force=True)
            await self._clock.sleep_until(self._clock.monotonic() + self._interval_s)


def _loaded_from_info(info: ModelInfo) -> LoadedModel:
    """Convert one ``/v1/models`` row to the frozen :class:`LoadedModel` carrier.

    The catalog route reports ``id``/``loaded`` only for capabilities; the capability
    flags and context length stay ``None`` (never guessed) until the model is resident.
    """
    return LoadedModel(
        model_id=info.model_id,
        loaded=info.loaded,
        context_length=None,
        supports_tools=None,
        is_vision=None,
    )


if TYPE_CHECKING:  # pragma: no cover - typing only, never executed

    def _frozen_protocol_conformance(
        health: StudioHealthMonitor,
        catalog: StudioCatalogCache,
    ) -> tuple[StudioHealth, StudioCatalog]:
        """Assert at type-check time that both classes implement the frozen §4.2.4 ports."""
        return health, catalog
