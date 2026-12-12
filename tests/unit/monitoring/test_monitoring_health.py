"""Health primitives: states, readiness, liveness, staleness, isolation, concurrency."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from pathlib import Path

import pytest
from monitoring_support import BOT_TOKEN, GATEWAY_TOKEN, FixedClock, build_settings

from unsloth_remote.errors import error_for
from unsloth_remote.monitoring.health import (
    INTERNAL_ERROR_CODE,
    CheckOutcome,
    ComponentStatus,
    HealthRegistry,
    HealthSnapshot,
)

pytestmark = pytest.mark.unit


def _ok() -> CheckOutcome:
    """A healthy probe."""
    return CheckOutcome.ok()


# --------------------------------------------------------------------------- #
# Verdicts and aggregation
# --------------------------------------------------------------------------- #


def test_a_fresh_registry_is_unknown_and_ready() -> None:
    """Nothing observed yet means ``unknown``, with no required component blocking."""
    registry = HealthRegistry(now=FixedClock())
    snapshot = registry.snapshot()
    assert snapshot.status is ComponentStatus.unknown
    assert snapshot.ready is True
    assert snapshot.live is True
    assert snapshot.components == ()


def test_never_probed_component_reports_unknown() -> None:
    """A registered component without an observation is ``unknown`` and blocks readiness."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("storage", _ok)
    snapshot = registry.snapshot()
    component = snapshot.component("storage")
    assert component is not None
    assert component.status is ComponentStatus.unknown
    assert component.observed_at is None
    assert snapshot.status is ComponentStatus.unknown
    assert snapshot.ready is False


async def test_a_passing_check_makes_the_process_ready() -> None:
    """One healthy required component yields ``ok`` and a ready process."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("storage", _ok)
    snapshot = await registry.run()
    assert snapshot.status is ComponentStatus.ok
    assert snapshot.ready is True
    assert snapshot.component("storage").status is ComponentStatus.ok  # type: ignore[union-attr]


async def test_a_required_down_component_fails_readiness() -> None:
    """``down`` on a required component is ``down`` overall and not ready (§3.7.6)."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("storage", lambda: CheckOutcome.down("storage_unavailable"))
    snapshot = await registry.run()
    assert snapshot.status is ComponentStatus.down
    assert snapshot.ready is False
    component = snapshot.component("storage")
    assert component.error_code == "storage_unavailable"  # type: ignore[union-attr]
    assert component.consecutive_failures == 1  # type: ignore[union-attr]


async def test_degraded_is_still_ready() -> None:
    """``degraded`` means "impaired but serving", so readiness stays true."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("studio", lambda: CheckOutcome.degraded("studio_busy"))
    snapshot = await registry.run()
    assert snapshot.status is ComponentStatus.degraded
    assert snapshot.ready is True


async def test_an_optional_down_component_degrades_but_does_not_block() -> None:
    """An optional component that is down degrades the report without failing readiness."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("storage", _ok)
    registry.register("telegram", lambda: CheckOutcome.down("telegram_unavailable"), required=False)
    snapshot = await registry.run()
    assert snapshot.status is ComponentStatus.degraded
    assert snapshot.ready is True
    assert snapshot.component("telegram").required is False  # type: ignore[union-attr]


async def test_an_optional_unknown_component_is_ignored() -> None:
    """An optional component with no observation does not turn ``ok`` into ``unknown``."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("storage", _ok)
    registry.register("media", None, required=False)
    snapshot = await registry.run()
    assert snapshot.status is ComponentStatus.ok
    assert snapshot.ready is True


async def test_mixed_statuses_report_the_worst_required_verdict() -> None:
    """A required ``down`` outranks a required ``degraded``."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("storage", _ok)
    registry.register("studio", lambda: CheckOutcome.degraded())
    registry.register("telegram", lambda: CheckOutcome.down())
    snapshot = await registry.run()
    assert snapshot.status is ComponentStatus.down
    assert snapshot.ready is False


# --------------------------------------------------------------------------- #
# Isolation, timeouts, async checks
# --------------------------------------------------------------------------- #


async def test_a_raising_check_is_isolated_with_its_code() -> None:
    """An exception becomes a ``down`` verdict carrying the §4.4.2 code, not a raise."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("storage", _ok)

    def broken() -> CheckOutcome:
        raise error_for("storage_busy")

    registry.register("studio", broken)
    snapshot = await registry.run()
    assert snapshot.component("studio").status is ComponentStatus.down  # type: ignore[union-attr]
    assert snapshot.component("studio").error_code == "storage_busy"  # type: ignore[union-attr]
    assert snapshot.component("storage").status is ComponentStatus.ok  # type: ignore[union-attr]


async def test_an_uncoded_exception_maps_to_internal() -> None:
    """A plain exception yields ``internal`` and no message text is stored."""
    registry = HealthRegistry(now=FixedClock())

    def broken() -> CheckOutcome:
        raise RuntimeError(f"failed for {GATEWAY_TOKEN}")

    registry.register("studio", broken)
    snapshot = await registry.run()
    component = snapshot.component("studio")
    assert component.error_code == INTERNAL_ERROR_CODE  # type: ignore[union-attr]
    assert GATEWAY_TOKEN not in json.dumps(snapshot.as_dict())


async def test_an_async_check_is_awaited() -> None:
    """An awaitable probe works without a thread hop."""
    registry = HealthRegistry(now=FixedClock())

    async def probe() -> CheckOutcome:
        await asyncio.sleep(0)
        return CheckOutcome.ok()

    registry.register("studio", probe)
    snapshot = await registry.run()
    assert snapshot.component("studio").status is ComponentStatus.ok  # type: ignore[union-attr]


async def test_a_slow_async_check_times_out_as_down() -> None:
    """The per-check budget is enforced for async probes."""
    registry = HealthRegistry(now=FixedClock())

    async def slow() -> CheckOutcome:
        await asyncio.sleep(5)
        return CheckOutcome.ok()

    registry.register("studio", slow, timeout_s=0.01)
    snapshot = await registry.run()
    component = snapshot.component("studio")
    assert component.status is ComponentStatus.down  # type: ignore[union-attr]
    assert component.error_code == INTERNAL_ERROR_CODE  # type: ignore[union-attr]


async def test_a_check_returning_the_wrong_type_is_down() -> None:
    """A broken probe cannot inject arbitrary data into the snapshot."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("studio", lambda: "ok")  # type: ignore[arg-type,return-value]
    snapshot = await registry.run()
    assert snapshot.component("studio").status is ComponentStatus.down  # type: ignore[union-attr]


async def test_consecutive_failures_accumulate_and_reset() -> None:
    """The failure counter tracks a streak and returns to zero on success."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("studio", lambda: CheckOutcome.down())
    await registry.run()
    await registry.run()
    assert registry.snapshot().component("studio").consecutive_failures == 2  # type: ignore[union-attr]
    registry.unregister("studio")
    registry.register("studio", _ok)
    await registry.run()
    assert registry.snapshot().component("studio").consecutive_failures == 0  # type: ignore[union-attr]


# --------------------------------------------------------------------------- #
# Staleness (§4.7: snapshot <= monitoring.health_ttl_s)
# --------------------------------------------------------------------------- #


async def test_a_stale_verdict_is_downgraded_to_unknown() -> None:
    """A verdict older than ``ttl_s`` becomes ``unknown``/``stale`` and blocks readiness."""
    clock = FixedClock()
    registry = HealthRegistry(now=clock, ttl_s=10)
    registry.register("storage", _ok)
    await registry.run()
    assert registry.snapshot().ready is True
    clock.advance(11)
    snapshot = registry.snapshot()
    component = snapshot.component("storage")
    assert component.status is ComponentStatus.unknown  # type: ignore[union-attr]
    assert component.stale is True  # type: ignore[union-attr]
    assert snapshot.ready is False


async def test_without_a_ttl_a_verdict_never_goes_stale() -> None:
    """``ttl_s=None`` disables the downgrade (a push-only component keeps its verdict)."""
    clock = FixedClock()
    registry = HealthRegistry(now=clock, ttl_s=None)
    registry.register("storage", _ok)
    await registry.run()
    clock.advance(86400)
    assert registry.snapshot().component("storage").status is ComponentStatus.ok  # type: ignore[union-attr]


def test_from_settings_uses_the_configured_ttl() -> None:
    """``HealthRegistry.from_settings`` reads ``monitoring.health_ttl_s``."""
    settings = build_settings(health_ttl_s=7)
    registry = HealthRegistry.from_settings(settings, now=FixedClock())
    registry.register("storage", _ok)
    assert registry.snapshot().component("storage").status is ComponentStatus.unknown  # type: ignore[union-attr]


# --------------------------------------------------------------------------- #
# Registration and the push path
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", ["Storage", "1storage", "", "sto rage", "a" * 40])
def test_an_invalid_component_name_is_refused(name: str) -> None:
    """A name outside ``^[a-z][a-z0-9_]{0,31}$`` is a programming error."""
    registry = HealthRegistry(now=FixedClock())
    with pytest.raises(ValueError):
        registry.register(name, _ok)


def test_a_duplicate_registration_is_refused() -> None:
    """Two modules cannot silently overwrite each other's verdict."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("storage", _ok)
    with pytest.raises(ValueError):
        registry.register("storage", _ok)


def test_a_non_positive_timeout_is_refused() -> None:
    """A zero budget would make every async probe fail; it is rejected at registration."""
    registry = HealthRegistry(now=FixedClock())
    with pytest.raises(ValueError):
        registry.register("storage", _ok, timeout_s=0)


def test_report_updates_a_push_only_component() -> None:
    """``report`` is the push path used by a component that knows its own verdict."""
    clock = FixedClock()
    registry = HealthRegistry(now=clock)
    registry.register("gateway", None)
    health = registry.report("gateway", CheckOutcome.degraded("gateway_shutting_down"))
    assert health.status is ComponentStatus.degraded
    assert health.observed_at == clock.moment
    assert health.changed_at == clock.moment
    assert registry.snapshot().status is ComponentStatus.degraded
    clock.advance(5)
    again = registry.report("gateway", CheckOutcome.ok())
    assert again.changed_at == clock.moment
    assert again.consecutive_failures == 0


def test_report_for_an_unknown_component_is_refused() -> None:
    """A typo in the component name must be loud, not silently recorded."""
    registry = HealthRegistry(now=FixedClock())
    with pytest.raises(ValueError):
        registry.report("storge", CheckOutcome.ok())


def test_report_rejects_a_non_outcome() -> None:
    """Only a :class:`CheckOutcome` may enter the state (no free-form dicts)."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("gateway", None)
    with pytest.raises(ValueError):
        registry.report("gateway", {"status": "ok"})  # type: ignore[arg-type]


def test_unregister_removes_state_and_is_idempotent() -> None:
    """Unregistering twice is safe and the component disappears from the snapshot."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("media", _ok)
    assert registry.unregister("media") is True
    assert registry.unregister("media") is False
    assert registry.snapshot().components == ()


def test_an_outcome_with_a_bad_code_is_refused() -> None:
    """An ``error_code`` outside the §4.4.1 slug shape is a programming error."""
    with pytest.raises(ValueError):
        CheckOutcome(ComponentStatus.down, "Storage Unavailable")


# --------------------------------------------------------------------------- #
# Immutability, liveness, concurrency
# --------------------------------------------------------------------------- #


async def test_the_snapshot_is_immutable_and_point_in_time() -> None:
    """A snapshot never changes, even after the registry is updated."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("storage", _ok)
    first: HealthSnapshot = await registry.run()
    registry.report("storage", CheckOutcome.down())
    assert first.component("storage").status is ComponentStatus.ok  # type: ignore[union-attr]
    assert registry.snapshot().component("storage").status is ComponentStatus.down  # type: ignore[union-attr]
    with pytest.raises(FrozenInstanceError):
        first.ready = False  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        first.components[0].status = ComponentStatus.down  # type: ignore[misc]


async def test_shutdown_flips_liveness_and_readiness() -> None:
    """``mark_shutting_down``/``mark_stopped`` make ``/healthz`` report not live."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("storage", _ok)
    await registry.run()
    assert registry.check_liveness() is True
    assert registry.check_readiness() is True
    registry.mark_shutting_down()
    assert registry.check_liveness() is False
    assert registry.check_readiness() is False
    registry.mark_started()
    assert registry.check_liveness() is True
    registry.mark_stopped()
    assert registry.snapshot().live is False


async def test_concurrent_runs_are_safe() -> None:
    """Many tasks may run the probes at once; no exception, one consistent state."""
    registry = HealthRegistry(now=FixedClock())

    async def probe() -> CheckOutcome:
        await asyncio.sleep(0)
        return CheckOutcome.ok()

    registry.register("storage", probe)
    registry.register("studio", probe, required=False)
    snapshots = await asyncio.gather(*(registry.run() for _ in range(20)))
    assert all(snapshot.ready for snapshot in snapshots)
    final = registry.snapshot()
    assert final.status is ComponentStatus.ok
    assert {component.name for component in final.components} == {"storage", "studio"}


async def test_reports_from_threads_are_serialised() -> None:
    """The state lock makes a cross-thread ``report`` safe."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("gateway", None)

    def worker(index: int) -> None:
        registry.report("gateway", CheckOutcome.ok() if index % 2 else CheckOutcome.down())

    threads = [__import__("threading").Thread(target=worker, args=(index,)) for index in range(32)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    component = registry.snapshot().component("gateway")
    assert component is not None
    assert component.status in {ComponentStatus.ok, ComponentStatus.down}
    assert component.consecutive_failures >= 0


async def test_a_cancelled_run_leaves_earlier_observations() -> None:
    """Cancelling a probe propagates and does not invent a verdict."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("storage", _ok)
    await registry.run()
    started = asyncio.Event()

    async def hang() -> CheckOutcome:
        started.set()
        await asyncio.sleep(30)
        return CheckOutcome.ok()

    registry.register("studio", hang, required=False)
    task = asyncio.create_task(registry.run())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert registry.snapshot().component("storage").status is ComponentStatus.ok  # type: ignore[union-attr]


# --------------------------------------------------------------------------- #
# The /healthz body (§3.2.3, SECURITY §1.3)
# --------------------------------------------------------------------------- #


async def test_as_dict_is_json_safe_and_secret_free() -> None:
    """``as_dict`` carries statuses and counters only: no path, URL, chat id or secret."""
    clock = FixedClock(datetime(2026, 12, 12, 9, 30, tzinfo=UTC))
    registry = HealthRegistry(now=clock, ttl_s=30, started_at=clock.moment)
    registry.register("storage", _ok)
    registry.register("telegram", lambda: CheckOutcome.down("telegram_unavailable"), required=False)
    await registry.run()
    body = registry.snapshot().as_dict()

    rendered = json.dumps(body)
    assert body["status"] == "degraded"
    assert body["ready"] is True
    assert body["live"] is True
    assert body["ts"] == "2026-12-12T09:30:00Z"
    assert body["components"]["telegram"]["error_code"] == "telegram_unavailable"
    assert body["components"]["storage"]["age_s"] == 0
    assert body["uptime_s"] == 0
    for forbidden in ("path", "url", "chat_id", "token", "secret", "traceback"):
        assert forbidden not in rendered
    assert str(Path.cwd()) not in rendered
    assert GATEWAY_TOKEN not in rendered
    assert BOT_TOKEN not in rendered
    assert "\\\\" not in rendered


async def test_as_dict_survives_a_failing_clock_free_snapshot() -> None:
    """A snapshot with a naive timestamp is still rendered with ``Z``."""
    registry = HealthRegistry(now=lambda: datetime(2026, 12, 12, 9, 30))
    body = registry.snapshot().as_dict()
    assert body["ts"].endswith("Z")


def test_a_snapshot_of_only_optional_components_is_ok() -> None:
    """No required component means nothing can block readiness."""
    clock = FixedClock()
    registry = HealthRegistry(now=clock)
    registry.register("media", None, required=False)
    registry.report("media", CheckOutcome.ok())
    snapshot = registry.snapshot()
    assert snapshot.status is ComponentStatus.ok
    assert snapshot.ready is True


async def test_probe_duration_is_not_a_scheduling_hazard() -> None:
    """A sync check runs inline, so a fast one must return promptly."""
    registry = HealthRegistry(now=FixedClock())
    registry.register("storage", _ok)
    started = time.perf_counter()
    await registry.run()
    assert time.perf_counter() - started < 1.0
