"""Behaviour of the Studio health monitor and catalog cache (task P4-6).

Every test is offline and uses fake collaborators only: a fake Studio HTTP client for
``/api/health``, fake :class:`StudioModels` methods for the Bearer probes and the
catalog, a :class:`~unsloth_remote.monitoring.clock.ManualClock` (or a blocking test
clock for the background loop) and the documented-shape placeholder key from
``studio_support``. No live Studio, network or credential is touched.

The brief's cases are covered: healthy, model-not-loaded, unreachable, auth rejected,
timeout, recovery/backoff, event on change only, cancellation/no orphan tasks, and
catalog cold/stale/last-good. The health path never calls ``/v1/models`` (the fake
models raises if it is called), auth rejection is terminal, and no secret or body
enters a snapshot, event or ``repr``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from studio_support import START, STUDIO_KEY, studio_settings

from unsloth_remote.config import MonitoringSettings, Settings
from unsloth_remote.events import EventFactory, StudioHealthChanged
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import LoadedModel
from unsloth_remote.studio.errors import (
    REASON_CONNECT,
    REASON_TIMEOUT_READ,
    StudioError,
)
from unsloth_remote.studio.health import (
    CATALOG_REASON_COLD,
    MAX_BACKOFF_S,
    REASON_AUTH_REJECTED,
    REASON_TIMEOUT,
    REASON_UNREACHABLE,
    StudioCatalogCache,
    StudioHealthMonitor,
)
from unsloth_remote.studio.models import ModelInfo, StudioCapabilities, StudioStatus

pytestmark = pytest.mark.unit

ID_QWEN = "HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive"
ID_GEMMA = "HauhauCS/Gemma-4-E4B-Uncensored-HauhauCS-Aggressive"

HEALTH_BANNER = {
    "status": "healthy",
    "service": "Unsloth UI Backend",
    "version": "2026.12.7",
    "studio_version": "v0.1.933-beta",
}
CAPABILITIES = StudioCapabilities(
    protocol_version=1,
    studio_version="v0.1.933-beta",
    tools=True,
)
LOADED_ROW = LoadedModel(
    model_id=ID_QWEN,
    loaded=True,
    context_length=24192,
    supports_tools=None,
    is_vision=None,
)
STATUS_LOADED = StudioStatus(
    active_model=ID_QWEN,
    loaded=1,
    load_in_flight=False,
    is_vision=True,
    is_audio=True,
    supports_tools=True,
    context_length=24192,
)
STATUS_IDLE = StudioStatus(
    active_model=None,
    loaded=0,
    load_in_flight=False,
    is_vision=False,
    is_audio=False,
    supports_tools=False,
    context_length=None,
)


def _settings(
    *,
    health_interval_s: int = 15,
    health_ttl_s: int = 30,
    catalog_refresh_interval_s: int = 300,
) -> Settings:
    """Build a complete settings tree with safe test values."""
    return Settings(
        studio=studio_settings(catalog_refresh_interval_s=catalog_refresh_interval_s),
        monitoring=MonitoringSettings(
            health_interval_s=health_interval_s,
            health_ttl_s=health_ttl_s,
        ),
    )


class FakeResponse:
    """Minimal ``StudioResponse`` stand-in carrying only ``data``."""

    def __init__(self, data: Any) -> None:
        self.data = data


class FakeClient:
    """Fake Studio client for the health banner route only."""

    base_url = "http://127.0.0.1:8888"

    def __init__(self, banner: Any = HEALTH_BANNER) -> None:
        self.banner = banner
        self.calls: list[tuple[str, float | None]] = []

    async def get(
        self, path: str, *, read_timeout_s: float | None = None, **_kw: Any
    ) -> FakeResponse:
        self.calls.append((path, read_timeout_s))
        if isinstance(self.banner, BaseException):
            raise self.banner
        return FakeResponse(self.banner)


class FakeModels:
    """Fake StudioModels with scripted capabilities/loaded-models/status results."""

    def __init__(
        self,
        *,
        capabilities: Any = CAPABILITIES,
        loaded: Any = (LOADED_ROW,),
        status: Any = STATUS_LOADED,
    ) -> None:
        self.capabilities_result = capabilities
        self.loaded_result = loaded
        self.status_result = status
        self.calls: list[tuple[str, float | None]] = []
        self.list_models_called = False

    @staticmethod
    def _unwrap(value: Any) -> Any:
        if isinstance(value, BaseException):
            raise value
        return value

    async def capabilities(
        self, *, read_timeout_s: float | None = None, **_kw: Any
    ) -> StudioCapabilities:
        self.calls.append(("capabilities", read_timeout_s))
        return self._unwrap(self.capabilities_result)

    async def loaded_models(
        self, *, read_timeout_s: float | None = None, **_kw: Any
    ) -> tuple[LoadedModel, ...]:
        self.calls.append(("loaded_models", read_timeout_s))
        return self._unwrap(self.loaded_result)

    async def status(self, *, read_timeout_s: float | None = None, **_kw: Any) -> StudioStatus:
        self.calls.append(("status", read_timeout_s))
        return self._unwrap(self.status_result)

    async def list_models(self, **_kw: Any) -> tuple[ModelInfo, ...]:
        self.list_models_called = True
        raise AssertionError("the health path must never call /v1/models")


class FakeCatalogModels:
    """Fake StudioModels for the catalog cache (scripted list_models results)."""

    def __init__(self, *steps: Any) -> None:
        self.steps = list(steps)
        self.calls = 0

    async def list_models(self, **_kw: Any) -> tuple[ModelInfo, ...]:
        self.calls += 1
        if not self.steps:
            raise AssertionError("unexpected catalog call")
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


class BlockingClock(ManualClock):
    """A ManualClock whose ``sleep_until`` blocks until released or cancelled."""

    def __init__(self) -> None:
        super().__init__(START, monotonic=1000.0)
        self.sleep_started = asyncio.Event()
        self.release = asyncio.Event()
        self.deadlines: list[float] = []
        self.sleep_cancelled = False

    async def sleep_until(self, deadline: float) -> None:
        self.deadlines.append(deadline)
        self.sleep_started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.sleep_cancelled = True
            raise
        self._mono = max(self._mono, float(deadline))


def _error(code: str, *, status: int | None = None, reason: str | None = None) -> StudioError:
    return StudioError(
        code,
        method="GET",
        route="/v1/status",
        status=status,
        reason=reason,
    )


def _sink(clock: ManualClock) -> tuple[list[Any], EventFactory, Any]:
    captured: list[Any] = []
    factory = EventFactory(clock=clock, ids=SequenceIdGenerator())
    return captured, factory, captured.append


def _monitor(
    *,
    client: FakeClient | None = None,
    models: FakeModels | None = None,
    clock: ManualClock | None = None,
    **kwargs: Any,
) -> tuple[StudioHealthMonitor, FakeClient, FakeModels, ManualClock]:
    fake_client = client if client is not None else FakeClient()
    fake_models = models if models is not None else FakeModels()
    resolved_clock = clock if clock is not None else ManualClock(START, monotonic=1000.0)
    monitor = StudioHealthMonitor(
        fake_client,  # type: ignore[arg-type]
        _settings(),
        models=fake_models,  # type: ignore[arg-type]
        clock=resolved_clock,
        ids=SequenceIdGenerator(),
        **kwargs,
    )
    return monitor, fake_client, fake_models, resolved_clock


# --------------------------------------------------------------------------- #
# Health monitor
# --------------------------------------------------------------------------- #


async def test_healthy_loaded_snapshot_and_event() -> None:
    """All four cheap probes run, no /v1/models, versions/raw flags populate the snapshot."""
    clock = ManualClock(START, monotonic=1000.0)
    events, factory, publish = _sink(clock)
    monitor, client, models, _clock = _monitor(clock=clock, events=factory, publish=publish)

    snap = await monitor.probe_once()

    assert snap.reachable is True
    assert snap.auth_ok is True
    assert snap.model_loaded is True
    assert snap.load_in_flight is False
    assert snap.active_model == ID_QWEN
    assert snap.loaded_models == (LOADED_ROW,)
    assert snap.context_length == 24192
    assert snap.supports_tools is True
    assert snap.is_vision is True
    assert snap.studio_version == "v0.1.933-beta"
    assert snap.unsloth_version == "2026.12.7"
    assert snap.load_progress_fraction is None
    assert snap.observed_at == START
    assert snap.degraded_reason is None
    assert monitor.snapshot() == snap

    assert client.calls == [("/api/health", 2.0)]
    assert [name for name, _ in models.calls] == ["capabilities", "loaded_models", "status"]
    assert all(timeout == 2.0 for _, timeout in models.calls)
    assert models.list_models_called is False

    assert len(events) == 1
    event = events[0]
    assert event.name == "studio.health.changed"
    assert event.origin_module == "studio"
    assert isinstance(event.payload, StudioHealthChanged)
    assert event.payload.reachable is True
    assert event.payload.auth_ok is True
    assert event.payload.model_loaded is True
    assert event.payload.load_in_flight is False
    assert event.payload.studio_version == "v0.1.933-beta"
    assert event.payload.degraded_reason is None


async def test_model_not_loaded_is_a_normal_state() -> None:
    """``data: []`` is reachable/auth_ok with no model; not degraded and not an error."""
    monitor, _client, models, _clock = _monitor(models=FakeModels(loaded=(), status=STATUS_IDLE))

    snap = await monitor.probe_once()

    assert snap.reachable is True
    assert snap.auth_ok is True
    assert snap.model_loaded is False
    assert snap.load_in_flight is False
    assert snap.active_model is None
    assert snap.loaded_models == ()
    assert snap.context_length is None
    assert snap.degraded_reason is None
    assert snap.observed_at == START
    assert models.calls  # probes ran
    assert models.list_models_called is False


async def test_unreachable_transport_marks_unreachable_and_does_not_call_bearer_routes() -> None:
    """A connect failure on /api/health sets reachable=False and stops after route one."""
    error = _error("studio_unavailable", status=None, reason=REASON_CONNECT)
    monitor, client, models, _clock = _monitor(client=FakeClient(banner=error))

    snap = await monitor.probe_once()

    assert snap.reachable is False
    assert snap.auth_ok is False
    assert snap.model_loaded is False
    assert snap.degraded_reason == REASON_UNREACHABLE
    assert snap.observed_at == START
    assert client.calls == [("/api/health", 2.0)]
    assert models.calls == []
    assert monitor.failure_count == 1


async def test_timeout_marks_unreachable_with_timeout_reason() -> None:
    """A read timeout on the liveness route is unreachable with the timeout code."""
    error = _error("studio_timeout", status=None, reason=REASON_TIMEOUT_READ)
    monitor, _client, models, _clock = _monitor(client=FakeClient(banner=error))

    snap = await monitor.probe_once()

    assert snap.reachable is False
    assert snap.auth_ok is False
    assert snap.degraded_reason == REASON_TIMEOUT
    assert models.calls == []


async def test_auth_rejection_is_terminal_and_stops_the_loop() -> None:
    """401 on the first Bearer route sets auth_rejected, skips later routes and stops looping."""
    auth_error = _error("studio_auth_rejected", status=401)
    monitor, _client, models, _clock = _monitor(models=FakeModels(capabilities=auth_error))

    snap = await monitor.probe_once()

    assert snap.reachable is True
    assert snap.auth_ok is False
    assert snap.model_loaded is False
    assert snap.degraded_reason == REASON_AUTH_REJECTED
    assert monitor.auth_rejected is True
    assert [name for name, _ in models.calls] == ["capabilities"]

    clock = BlockingClock()
    looping, _client2, models2, _ = _monitor(
        models=FakeModels(capabilities=auth_error), clock=clock
    )
    await looping.start()
    for _ in range(20):
        if not looping.running:
            break
        await asyncio.sleep(0)
    assert looping.running is False
    assert clock.sleep_started.is_set() is False  # loop returned before sleeping
    assert models2.list_models_called is False
    await looping.stop()


async def test_backoff_grows_on_failures_and_resets_on_recovery() -> None:
    """Consecutive unreachable probes double the delay up to the cap; recovery resets it."""
    clock = ManualClock(START, monotonic=1000.0)
    failure = _error("studio_unavailable", status=None, reason=REASON_CONNECT)
    client = FakeClient(banner=failure)
    models = FakeModels()
    monitor, _client, _models, _clock = _monitor(client=client, models=models, clock=clock)

    assert monitor.current_delay_s == 15.0
    await monitor.probe_once()
    assert monitor.failure_count == 1
    assert monitor.current_delay_s == 15.0
    await monitor.probe_once()
    assert monitor.failure_count == 2
    assert monitor.current_delay_s == 30.0
    await monitor.probe_once()
    assert monitor.failure_count == 3
    assert monitor.current_delay_s == 60.0

    # Many failures reach the cap; never beyond MAX_BACKOFF_S.
    for _ in range(10):
        await monitor.probe_once()
    assert monitor.current_delay_s == MAX_BACKOFF_S
    assert monitor.failure_count > 4

    # Recovery: Studio answers again; the counter and delay reset.
    client.banner = HEALTH_BANNER
    snap = await monitor.probe_once()
    assert snap.reachable is True
    assert monitor.failure_count == 0
    assert monitor.current_delay_s == 15.0


async def test_event_is_emitted_only_on_material_change() -> None:
    """Identical successive probes emit one event; a material field change emits a new one."""
    clock = ManualClock(START, monotonic=1000.0)
    events, factory, publish = _sink(clock)
    models = FakeModels()
    monitor, client, _models, _clock = _monitor(
        clock=clock, models=models, events=factory, publish=publish
    )

    await monitor.probe_once()
    await monitor.probe_once()
    assert len(events) == 1

    # Material change: model unloaded.
    models.loaded_result = ()
    models.status_result = STATUS_IDLE
    await monitor.probe_once()
    assert len(events) == 2
    assert events[1].payload.model_loaded is False

    await monitor.probe_once()
    assert len(events) == 2

    # Non-material change (observed_at only) does not emit.
    clock.advance(5)
    await monitor.probe_once()
    assert len(events) == 2

    # Unreachable -> degraded_reason changes -> emit.
    client.banner = _error("studio_unavailable", status=None, reason=REASON_CONNECT)
    await monitor.probe_once()
    assert len(events) == 3
    assert events[2].payload.reachable is False
    assert events[2].payload.degraded_reason == REASON_UNREACHABLE


async def test_on_change_fallback_callback_receives_snapshot() -> None:
    """Without an EventFactory/publisher pair the plain callback seam is used."""
    seen: list[Any] = []
    clock = ManualClock(START, monotonic=1000.0)
    monitor, _client, _models, _clock = _monitor(clock=clock, on_change=seen.append)
    await monitor.probe_once()
    await monitor.probe_once()
    assert len(seen) == 1
    assert seen[0].reachable is True


async def test_a_failing_publisher_does_not_break_the_probe() -> None:
    """A publisher exception is swallowed; the snapshot still updates."""
    clock = ManualClock(START, monotonic=1000.0)
    _events, factory, _publish = _sink(clock)

    def exploding_publish(_event: Any) -> None:
        raise RuntimeError("bus failure with secret " + "sk-unsloth-" + "should-not-leak")

    monitor, _client, _models, _clock = _monitor(
        clock=clock, events=factory, publish=exploding_publish
    )
    snap = await monitor.probe_once()
    assert snap.reachable is True
    assert monitor.snapshot() == snap


async def test_probe_without_force_respects_the_ttl_cache() -> None:
    """``probe(force=False)`` returns the cached snapshot inside health_ttl_s; force probes."""
    clock = ManualClock(START, monotonic=1000.0)
    monitor, client, models, _clock = _monitor(clock=clock)

    first = await monitor.probe(force=False)
    assert client.calls == [("/api/health", 2.0)]
    calls_after_first = len(models.calls)

    cached = await monitor.probe(force=False)
    assert cached == first
    assert len(client.calls) == 1
    assert len(models.calls) == calls_after_first

    clock.advance(31)
    await monitor.probe(force=False)
    assert len(client.calls) == 2

    await monitor.probe(force=True)
    assert len(client.calls) == 3


async def test_start_stop_loop_cancels_cleanly_without_orphan_task() -> None:
    """The background loop probes, sleeps, and ``stop`` cancels/awaits it with no leftover."""
    clock = BlockingClock()
    monitor, _client, models, _clock = _monitor(clock=clock, models=FakeModels())

    await monitor.start()
    await asyncio.wait_for(clock.sleep_started.wait(), timeout=1.0)
    assert monitor.running is True
    assert monitor.snapshot().reachable is True
    assert [name for name, _ in models.calls] == ["capabilities", "loaded_models", "status"]

    await monitor.stop()
    assert monitor.running is False
    assert clock.sleep_cancelled is True
    assert [
        task for task in asyncio.all_tasks() if task.get_name() == "studio-health-monitor"
    ] == []
    assert models.list_models_called is False
    await monitor.stop()  # idempotent


async def test_cancelling_during_a_probe_leaves_no_orphan_task() -> None:
    """Cancelling the loop while a request is in flight propagates and clears the task."""
    clock = BlockingClock()
    started = asyncio.Event()
    never = asyncio.Event()

    class BlockingModels(FakeModels):
        async def status(self, *, read_timeout_s: float | None = None, **_kw: Any) -> StudioStatus:
            started.set()
            await never.wait()
            return STATUS_LOADED

    monitor, _client, _models, _clock = _monitor(clock=clock, models=BlockingModels())
    await monitor.start()
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await monitor.stop()
    assert monitor.running is False
    assert [
        task for task in asyncio.all_tasks() if task.get_name() == "studio-health-monitor"
    ] == []


async def test_repr_never_contains_the_credential() -> None:
    """A repr that reaches a log line carries only safe configuration and state."""
    monitor, _client, _models, _clock = _monitor()
    rendered = repr(monitor)
    assert STUDIO_KEY not in rendered
    assert "interval_s=15" in rendered


# --------------------------------------------------------------------------- #
# Catalog cache
# --------------------------------------------------------------------------- #


def _catalog_rows() -> tuple[ModelInfo, ...]:
    return (
        ModelInfo(model_id=ID_GEMMA, owned_by="unsloth-studio", created=1, loaded=False),
        ModelInfo(model_id=ID_QWEN, owned_by="unsloth-studio", created=1, loaded=True),
    )


def _cache(
    models: FakeCatalogModels,
    *,
    clock: ManualClock | None = None,
    **kwargs: Any,
) -> tuple[StudioCatalogCache, FakeCatalogModels, ManualClock]:
    resolved_clock = clock if clock is not None else ManualClock(START, monotonic=1000.0)
    cache = StudioCatalogCache(
        FakeClient(),  # type: ignore[arg-type]
        _settings(),
        models=models,  # type: ignore[arg-type]
        clock=resolved_clock,
        **kwargs,
    )
    return cache, models, resolved_clock


def test_cold_catalog_snapshot_is_io_free() -> None:
    """Before any refresh the catalog is empty, stale, cold and observed_at is None."""
    models = FakeCatalogModels()
    cache, models, _clock = _cache(models)
    snap = cache.snapshot()
    assert snap.model_ids == ()
    assert snap.models == ()
    assert snap.stale is True
    assert snap.reason == CATALOG_REASON_COLD
    assert snap.observed_at is None
    assert models.calls == 0


async def test_catalog_success_then_stale_keeps_last_good() -> None:
    """A successful refresh is fresh; a later failure keeps last-good rows and marks stale."""
    clock = ManualClock(START, monotonic=1000.0)
    timeout = _error("studio_timeout", status=None, reason=REASON_TIMEOUT_READ)
    models = FakeCatalogModels(_catalog_rows(), timeout)
    cache, _models, _clock = _cache(models, clock=clock)

    fresh = await cache.refresh()
    assert fresh.model_ids == (ID_GEMMA, ID_QWEN)
    assert [item.model_id for item in fresh.models] == [ID_GEMMA, ID_QWEN]
    assert fresh.models[0].loaded is False
    assert fresh.models[1].loaded is True
    assert all(item.context_length is None for item in fresh.models)
    assert fresh.stale is False
    assert fresh.reason is None
    assert fresh.observed_at == START
    assert models.calls == 1
    assert cache.snapshot() == fresh

    # Inside the interval and without force: no I/O.
    same = await cache.refresh()
    assert same == fresh
    assert models.calls == 1

    # After the interval: refresh runs and fails; last-good rows and observed_at survive.
    clock.advance(301)
    stale = await cache.refresh()
    assert stale.model_ids == fresh.model_ids
    assert stale.models == fresh.models
    assert stale.stale is True
    assert stale.reason == REASON_TIMEOUT
    assert stale.observed_at == START
    assert models.calls == 2
    assert cache.snapshot() == stale

    # Force bypasses the interval.
    clock2 = ManualClock(START, monotonic=1000.0)
    models2 = FakeCatalogModels(_catalog_rows(), _catalog_rows())
    cache2, _m2, _c2 = _cache(models2, clock=clock2)
    await cache2.refresh()
    await cache2.refresh(force=True)
    assert models2.calls == 2


async def test_a_cold_catalog_failure_stays_empty_and_stale() -> None:
    """A failed first refresh does not invent rows or an observation time."""
    auth_error = _error("studio_auth_rejected", status=401)
    models = FakeCatalogModels(auth_error)
    cache, _models, _clock = _cache(models)
    snap = await cache.refresh()
    assert snap.model_ids == ()
    assert snap.models == ()
    assert snap.stale is True
    assert snap.reason == REASON_AUTH_REJECTED
    assert snap.observed_at is None


async def test_catalog_never_marks_studio_down_in_health() -> None:
    """The health monitor has no catalog dependency; cold catalog does not change health."""
    clock = ManualClock(START, monotonic=1000.0)
    monitor, _client, models, _clock = _monitor(clock=clock)
    snap = await monitor.probe_once()
    assert snap.reachable is True
    assert models.list_models_called is False


async def test_catalog_loop_refreshes_and_stops_without_orphan() -> None:
    """The catalog background loop refreshes, sleeps and stops cleanly."""
    clock = BlockingClock()
    models = FakeCatalogModels(_catalog_rows())
    cache, _models, _clock = _cache(models, clock=clock)

    await cache.start()
    await asyncio.wait_for(clock.sleep_started.wait(), timeout=1.0)
    assert cache.running is True
    assert models.calls == 1
    assert cache.snapshot().model_ids == (ID_GEMMA, ID_QWEN)

    await cache.stop()
    assert cache.running is False
    assert clock.sleep_cancelled is True
    assert [task for task in asyncio.all_tasks() if task.get_name() == "studio-catalog-cache"] == []
    await cache.stop()


async def test_catalog_repr_never_contains_the_credential() -> None:
    cache, _models, _clock = _cache(FakeCatalogModels())
    rendered = repr(cache)
    assert STUDIO_KEY not in rendered
    assert "interval_s=300" in rendered


def test_starting_time_is_aware_utc() -> None:
    """Guard against a naive-clock regression in the fake used by these tests."""
    assert START.tzinfo is UTC
    assert isinstance(START, datetime)
