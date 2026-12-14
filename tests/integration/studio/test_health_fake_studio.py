"""Health monitor + catalog cache wired to the real client/models/logging pipeline (P4-6).

This integration test uses the real :class:`StudioClient`, :class:`StudioModels`,
:class:`StudioHealthMonitor`, :class:`StudioCatalogCache`, :class:`EventFactory` and
logging pipeline against a fake Studio served by :class:`httpx.MockTransport`. It proves
the seam lifecycle wiring (P4-6b) will use: only the cheap verified health routes are
called (never ``/v1/models``), events are minted with frozen payloads, a down Studio
recovers, and a cold/slow catalog stays stale without marking Studio down or leaking a
secret/body.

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

from unsloth_remote.config import (
    LoggingSettings,
    MonitoringSettings,
    SecuritySettings,
    Settings,
    StudioSettings,
)
from unsloth_remote.events import EventFactory, StudioHealthChanged
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.monitoring.logging import LoggingSetup, configure_logging
from unsloth_remote.studio import StudioClient
from unsloth_remote.studio.health import (
    REASON_AUTH_REJECTED,
    REASON_TIMEOUT,
    REASON_UNREACHABLE,
    StudioCatalogCache,
    StudioHealthMonitor,
)

pytestmark = pytest.mark.integration

STUDIO_KEY = "sk-unsloth-" + "Q7w8E9r0" * 5
BASE_URL = "http://127.0.0.1:8888"
CORR_RE = re.compile(r"^corr_[0-9a-f]{16}$")
ID_QWEN = "HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive"
ID_GEMMA = "HauhauCS/Gemma-4-E4B-Uncensored-HauhauCS-Aggressive"


def _settings(*, health_interval_s: int = 15, health_ttl_s: int = 30) -> Settings:
    return Settings(
        studio=StudioSettings(
            base_url=BASE_URL,
            api_key=SecretStr(STUDIO_KEY),
            catalog_refresh_interval_s=300,
            max_retries=0,
        ),
        monitoring=MonitoringSettings(
            health_interval_s=health_interval_s,
            health_ttl_s=health_ttl_s,
        ),
        security=SecuritySettings(),
        logging=LoggingSettings(level="DEBUG", console=True, file=Path("logs/app.jsonl")),
    )


class FakeStudio:
    """Fake Studio serving the verified health/catalog routes of STUDIO_API §3/§5."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.down = False
        self.reject_key = False
        self.model_loaded = True
        self.load_in_flight = False
        self.catalog_timeout = False

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        route = request.url.path
        self.calls.append((request.method, route))
        if self.reject_key and route != "/api/health":
            return httpx.Response(
                401,
                json={
                    "detail": f"Not authenticated {STUDIO_KEY}",
                },
            )
        if route == "/api/health":
            return httpx.Response(
                200,
                json={
                    "status": "healthy",
                    "service": "Unsloth UI Backend",
                    "version": "2026.12.7",
                    "studio_version": "v0.1.933-beta",
                    "chat_only": False,
                },
            )
        if route == "/v1/unsloth/capabilities":
            return httpx.Response(
                200,
                json={
                    "object": "unsloth.instance.capabilities",
                    "protocol_version": 1,
                    "studio_version": "v0.1.933-beta",
                    "capabilities": {"tools": True},
                },
            )
        if route == "/api/inference/loaded-models":
            data = (
                [
                    {
                        "id": ID_QWEN,
                        "object": "model",
                        "created": 1797068302,
                        "owned_by": "unsloth-studio",
                        "loaded": True,
                        "quant": "Q4_K_M",
                        "context_length": 24192,
                    }
                ]
                if self.model_loaded
                else []
            )
            return httpx.Response(200, json={"object": "list", "data": data})
        if route == "/v1/status":
            return httpx.Response(
                200,
                json={
                    "active_model": ID_QWEN if self.model_loaded else None,
                    "loaded": [{"id": ID_QWEN}] if self.model_loaded else [],
                    "loading": [],
                    "serving": [],
                    "load_in_flight": self.load_in_flight,
                    "is_vision": True if self.model_loaded else False,
                    "is_audio": False,
                    "supports_tools": True if self.model_loaded else False,
                    "context_length": 24192 if self.model_loaded else None,
                },
            )
        if route == "/v1/models":
            if self.catalog_timeout:
                raise httpx.ReadTimeout("cold catalog scan", request=request)
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [
                        {
                            "id": ID_GEMMA,
                            "object": "model",
                            "created": 1797068302,
                            "owned_by": "unsloth-studio",
                            "loaded": False,
                            "quant": "Q6_K_P",
                            "display_name": "Gemma",
                            "status": {"value": "unloaded"},
                        },
                        {
                            "id": ID_QWEN,
                            "object": "model",
                            "created": 1797068302,
                            "owned_by": "unsloth-studio",
                            "loaded": self.model_loaded,
                            "quant": "Q4_K_M",
                            "display_name": "Qwen",
                            "status": {"value": "loaded" if self.model_loaded else "unloaded"},
                        },
                    ],
                },
            )
        return httpx.Response(404, json={"detail": "API endpoint not found"})


def _capture(stream: StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


async def test_health_probe_uses_only_cheap_routes_and_emits_frozen_event() -> None:
    """Real client/models: four routes, 2 s budgets, no /v1/models, one typed event."""
    settings = _settings()
    clock = ManualClock()
    ids = SequenceIdGenerator()
    fake = FakeStudio()
    client = StudioClient(
        settings.studio,
        clock=clock,
        ids=ids,
        transport=fake.transport(),
    )
    events: list[Any] = []
    factory = EventFactory(clock=clock, ids=SequenceIdGenerator())
    monitor = StudioHealthMonitor(
        client,
        settings,
        clock=clock,
        ids=ids,
        events=factory,
        publish=events.append,
    )
    try:
        snap = await monitor.probe_once()
    finally:
        await client.aclose()

    assert snap.reachable is True
    assert snap.auth_ok is True
    assert snap.model_loaded is True
    assert snap.active_model == ID_QWEN
    assert snap.context_length == 24192
    assert snap.supports_tools is True
    assert snap.is_vision is True
    assert snap.studio_version == "v0.1.933-beta"
    assert snap.unsloth_version == "2026.12.7"
    assert snap.degraded_reason is None
    assert snap.observed_at == clock.now()

    assert [route for _, route in fake.calls] == [
        "/api/health",
        "/v1/unsloth/capabilities",
        "/api/inference/loaded-models",
        "/v1/status",
    ]
    assert ("GET", "/v1/models") not in fake.calls
    assert len(events) == 1
    event = events[0]
    assert event.name == "studio.health.changed"
    assert event.origin_module == "studio"
    assert CORR_RE.fullmatch(event.corr_id) is not None
    assert isinstance(event.payload, StudioHealthChanged)
    assert event.payload == StudioHealthChanged(
        reachable=True,
        auth_ok=True,
        model_loaded=True,
        load_in_flight=False,
        studio_version="v0.1.933-beta",
        degraded_reason=None,
    )
    assert STUDIO_KEY not in repr(snap)
    assert STUDIO_KEY not in repr(monitor)


async def test_unreachable_then_recovery_emits_two_changes_and_logs_no_secret() -> None:
    """Connect failure -> unreachable; Studio returns -> recovered; logs stay secret-free."""
    settings = _settings()
    clock = ManualClock()
    ids = SequenceIdGenerator()
    fake = FakeStudio()
    fake.down = True
    client = StudioClient(settings.studio, clock=clock, ids=ids, transport=fake.transport())
    events: list[Any] = []
    factory = EventFactory(clock=clock, ids=SequenceIdGenerator())
    monitor = StudioHealthMonitor(
        client, settings, clock=clock, ids=ids, events=factory, publish=events.append
    )

    stream = StringIO()
    setup: LoggingSetup = configure_logging(settings, console_stream=stream, file_output=False)
    try:
        down = await monitor.probe_once()
        assert down.reachable is False
        assert down.auth_ok is False
        assert down.degraded_reason == REASON_UNREACHABLE

        fake.down = False
        recovered = await monitor.probe_once()
        assert recovered.reachable is True
        assert recovered.auth_ok is True
        assert recovered.model_loaded is True
        assert recovered.degraded_reason is None
    finally:
        setup.close()
        await client.aclose()

    assert len(events) == 2
    assert events[0].payload.reachable is False
    assert events[1].payload.reachable is True

    records = _capture(stream)
    assert records
    assert STUDIO_KEY not in stream.getvalue()


async def test_auth_rejection_sets_reason_and_leaks_no_upstream_body() -> None:
    """A 401 with a secret in its error body becomes only ``auth_rejected``."""
    settings = _settings()
    clock = ManualClock()
    ids = SequenceIdGenerator()
    fake = FakeStudio()
    fake.reject_key = True
    client = StudioClient(settings.studio, clock=clock, ids=ids, transport=fake.transport())
    events: list[Any] = []
    factory = EventFactory(clock=clock, ids=SequenceIdGenerator())
    monitor = StudioHealthMonitor(
        client, settings, clock=clock, ids=ids, events=factory, publish=events.append
    )
    try:
        snap = await monitor.probe_once()
        assert monitor.auth_rejected is True
    finally:
        await client.aclose()

    assert snap.reachable is True
    assert snap.auth_ok is False
    assert snap.degraded_reason == REASON_AUTH_REJECTED
    assert STUDIO_KEY not in repr(snap)
    assert len(events) == 1
    assert events[0].payload.degraded_reason == REASON_AUTH_REJECTED
    assert "Not authenticated" not in repr(events[0].payload)


async def test_catalog_cold_timeout_is_stale_without_affecting_health() -> None:
    """A cold catalog timeout keeps stale/cold state; health still reports Studio up."""
    settings = _settings()
    clock = ManualClock()
    ids = SequenceIdGenerator()
    fake = FakeStudio()
    fake.catalog_timeout = True
    client = StudioClient(
        settings.studio,
        clock=clock,
        ids=ids,
        transport=fake.transport(),
    )
    events: list[Any] = []
    factory = EventFactory(clock=clock, ids=SequenceIdGenerator())
    monitor = StudioHealthMonitor(
        client, settings, clock=clock, ids=ids, events=factory, publish=events.append
    )
    cache = StudioCatalogCache(client, settings, clock=clock)
    try:
        cold = cache.snapshot()
        assert cold.stale is True
        assert cold.observed_at is None

        stale = await cache.refresh()
        assert stale.stale is True
        assert stale.reason == REASON_TIMEOUT
        assert stale.model_ids == ()
        assert stale.observed_at is None

        health = await monitor.probe_once()
        assert health.reachable is True
        assert health.auth_ok is True
        assert health.model_loaded is True
        assert health.degraded_reason is None

        fake.catalog_timeout = False
        fresh = await cache.refresh(force=True)
        assert fresh.stale is False
        assert fresh.reason is None
        assert fresh.model_ids == (ID_GEMMA, ID_QWEN)
        assert fresh.observed_at == clock.now()
        assert [item.loaded for item in fresh.models] == [False, True]

        # Catalog calls are separate from health probes: health never called /v1/models.
        catalog_routes = [route for _, route in fake.calls if route == "/v1/models"]
        assert len(catalog_routes) == 2
    finally:
        await client.aclose()
