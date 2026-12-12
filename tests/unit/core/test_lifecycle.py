"""Composition-root and lifecycle tests (task P2-5, ``ARCHITECTURE.md`` §1.4).

Everything runs offline against a temporary data directory: no network, no
Telegram, no Studio and no real Clock — the runtime receives a
:class:`~unsloth_remote.monitoring.clock.ManualClock` and a
:class:`~unsloth_remote.monitoring.ids.SequenceIdGenerator`, exactly what
``INTERFACES.md`` §4.8.9 asks for.
"""

from __future__ import annotations

import ast
import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import unsloth_remote.lifecycle as lifecycle_module
import unsloth_remote.main as main_module
from unsloth_remote.config import (
    AppSettings,
    ConfigError,
    DatabaseSettings,
    GatewaySettings,
    LoggingSettings,
    Settings,
    TelegramSettings,
)
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.events import EventBus
from unsloth_remote.lifecycle import LifecycleStep, Runtime, RuntimePhase
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.health import ComponentStatus
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.storage import Database, ReconcileOptions, faults

#: Fixed instant every lifecycle test starts from (2026-12-12 12:00:00 UTC).
START = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

#: The frozen startup trace of ``ARCHITECTURE.md`` §1.4 (steps 1-6 plus readiness).
STARTUP_ORDER = (
    LifecycleStep.CONFIG,
    LifecycleStep.LOGGING,
    LifecycleStep.SECRETS,
    LifecycleStep.STORAGE,
    LifecycleStep.RECONCILE,
    LifecycleStep.EVENTS,
    LifecycleStep.HEALTH,
    LifecycleStep.READY,
)


def build_settings(
    tmp_path: Path,
    *,
    rotation_grace_s: int = 600,
    console: bool = False,
    log_file: Path | None = None,
    gateway_host: str = "127.0.0.1",
) -> Settings:
    """Build one valid, immutable settings snapshot rooted at ``tmp_path``.

    The gateway is disabled: P2-5 does not bind a listener, and a disabled gateway
    needs no token, so no secret is ever created by a test.
    """
    data_dir = tmp_path / "data"
    return Settings(
        app=AppSettings(
            data_dir=data_dir,
            log_dir=tmp_path / "logs",
            secrets_dir=tmp_path / "secrets",
        ),
        database=DatabaseSettings(
            path=data_dir / "unsloth_remote.db",
            backup_on_start=False,
            integrity_check="quick",
        ),
        gateway=GatewaySettings(
            enabled=False,
            host=gateway_host,
            rotation_grace_s=rotation_grace_s,
        ),
        logging=LoggingSettings(
            level="INFO",
            console=console,
            file=log_file or (tmp_path / "logs" / "app.jsonl"),
        ),
        telegram=TelegramSettings(enabled=False),
    )


def make_runtime(tmp_path: Path, *, settings: Settings | None = None, **kwargs: Any) -> Runtime:
    """Build a Runtime with deterministic clock/ids and a temp base directory."""
    return Runtime(
        settings if settings is not None else build_settings(tmp_path, **kwargs),
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
    )


# --------------------------------------------------------------------------- #
# Startup order, wiring and health
# --------------------------------------------------------------------------- #


async def test_health_before_start_is_not_ready(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    assert runtime.phase is RuntimePhase.CREATED
    assert runtime.steps == ()
    assert runtime.db is None
    assert runtime.bus is None

    snapshot = await runtime.health()
    assert snapshot.ready is False
    assert snapshot.live is False
    assert snapshot.components == ()

    summary = runtime.health_summary()
    assert summary["phase"] == "created"
    assert summary["ready"] is False
    assert summary["steps"] == []


async def test_start_follows_the_frozen_order_and_reports_ready(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    await runtime.start()
    try:
        assert runtime.phase is RuntimePhase.RUNNING
        assert runtime.is_running is True
        assert runtime.steps == STARTUP_ORDER
        assert runtime.db is not None
        assert runtime.bus is not None
        assert runtime.bus.running is True
        assert runtime.journal is not None
        assert runtime.journal.enabled is True
        assert runtime.log_setup is not None
        assert runtime.reconcile_report is not None
        assert runtime.db.path.exists()

        snapshot = await runtime.health()
        assert snapshot.ready is True
        assert snapshot.live is True
        assert snapshot.status is ComponentStatus.ok
        assert [component.name for component in snapshot.components] == [
            "config",
            "events",
            "logging",
            "storage",
        ]
        assert all(component.status is ComponentStatus.ok for component in snapshot.components)
        assert snapshot.started_at == START
        assert runtime.snapshot().ready is True
    finally:
        await runtime.stop()


@pytest.mark.parametrize(("grace_s", "expected"), [(0, True), (600, False)])
async def test_reconcile_options_follow_the_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grace_s: int, expected: bool
) -> None:
    """``rotation_grace_s = 0`` must expire pending records before anything can serve."""
    seen: list[ReconcileOptions] = []
    real_reconcile = lifecycle_module.reconcile

    async def _spy(database: Database, options: ReconcileOptions) -> Any:
        seen.append(options)
        return await real_reconcile(database, options)

    monkeypatch.setattr(lifecycle_module, "reconcile", _spy)
    settings = build_settings(tmp_path, rotation_grace_s=grace_s)
    runtime = make_runtime(tmp_path, settings=settings)
    await runtime.start()
    try:
        assert len(seen) == 1
        options = seen[0]
        assert options.revoke_pending is expected
        assert options.now == int(START.timestamp())
        assert options.events_ttl_s == settings.events.journal_ttl_s
        assert options.events_max_rows == settings.events.journal_max_rows
        assert options.close_retention_s == settings.gateway.retention_s

        steps = runtime.steps
        assert steps.index(LifecycleStep.RECONCILE) < steps.index(LifecycleStep.EVENTS)
        assert steps.index(LifecycleStep.EVENTS) < steps.index(LifecycleStep.READY)
    finally:
        await runtime.stop()


async def test_start_refuses_a_non_loopback_gateway_host(tmp_path: Path) -> None:
    settings = build_settings(tmp_path, gateway_host="0.0.0.0")
    runtime = make_runtime(tmp_path, settings=settings)
    with pytest.raises(ConfigError) as info:
        await runtime.start()
    assert info.value.code == "config_loopback_refused"
    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.steps == (LifecycleStep.ROLLBACK,)
    assert runtime.log_setup is None
    assert runtime.db is None


async def test_logging_degrades_instead_of_failing_startup(tmp_path: Path) -> None:
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    settings = build_settings(tmp_path, console=True, log_file=blocked / "app.jsonl")
    runtime = make_runtime(tmp_path, settings=settings)
    await runtime.start()
    try:
        snapshot = await runtime.health()
        component = snapshot.component("logging")
        assert component is not None
        assert component.status is ComponentStatus.degraded
        assert snapshot.ready is True
        assert snapshot.status is ComponentStatus.degraded
        assert runtime.log_setup is not None
        assert runtime.log_setup.file_path is None
    finally:
        await runtime.stop()


# --------------------------------------------------------------------------- #
# Partial-startup rollback
# --------------------------------------------------------------------------- #


async def test_migration_failure_rolls_back_everything_before_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FailingDatabase:
        @staticmethod
        async def open(*_args: Any, **_kwargs: Any) -> Database:
            raise faults.migration_failed("forced migration failure", version=1)

    monkeypatch.setattr(lifecycle_module, "Database", _FailingDatabase)
    runtime = make_runtime(tmp_path)
    with pytest.raises(UnslothRemoteError) as info:
        await runtime.start()

    assert info.value.code == "storage_migration_failed"
    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.steps == (
        LifecycleStep.CONFIG,
        LifecycleStep.LOGGING,
        LifecycleStep.SECRETS,
        LifecycleStep.ROLLBACK,
    )
    assert runtime.db is None
    assert runtime.bus is None
    assert runtime.log_setup is None
    assert (await runtime.health()).ready is False

    await runtime.stop()  # a failed runtime is not started again; stop is a no-op
    assert runtime.phase is RuntimePhase.FAILED


async def test_event_bus_failure_closes_the_database_and_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[Database] = []

    class _RecordingDatabase(Database):
        @classmethod
        async def open(cls, *args: Any, **kwargs: Any) -> Database:
            instance = await super().open(*args, **kwargs)
            opened.append(instance)
            return instance

    class _FailingBus(EventBus):
        async def start(self) -> None:
            raise RuntimeError("forced bus failure")

    monkeypatch.setattr(lifecycle_module, "Database", _RecordingDatabase)
    monkeypatch.setattr(lifecycle_module, "EventBus", _FailingBus)
    runtime = make_runtime(tmp_path)
    with pytest.raises(RuntimeError, match="forced bus failure"):
        await runtime.start()

    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.steps == (
        LifecycleStep.CONFIG,
        LifecycleStep.LOGGING,
        LifecycleStep.SECRETS,
        LifecycleStep.STORAGE,
        LifecycleStep.RECONCILE,
        LifecycleStep.ROLLBACK,
    )
    assert runtime.bus is None
    assert runtime.journal is None
    assert runtime.log_setup is None
    assert len(opened) == 1

    # The database the failed start opened must be closed, not merely de-referenced.
    with pytest.raises(UnslothRemoteError) as closed:
        await opened[0].read(lambda connection: 1)
    assert closed.value.code == "storage_unavailable"

    await asyncio.sleep(0)
    assert "events-journal" not in {task.get_name() for task in asyncio.all_tasks()}


# --------------------------------------------------------------------------- #
# Idempotency, shutdown and checkpointing
# --------------------------------------------------------------------------- #


async def test_start_and_stop_are_idempotent(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    await runtime.start()
    first_db, first_bus = runtime.db, runtime.bus
    steps_after_start = runtime.steps

    await runtime.start()
    assert runtime.db is first_db
    assert runtime.bus is first_bus
    assert runtime.steps == steps_after_start

    await runtime.stop()
    assert runtime.phase is RuntimePhase.STOPPED
    steps_after_stop = runtime.steps
    assert steps_after_stop[-1] is LifecycleStep.STOPPED
    assert runtime.db is None
    assert runtime.bus is None
    assert runtime.log_setup is None

    await runtime.stop()
    assert runtime.steps == steps_after_stop
    assert runtime.phase is RuntimePhase.STOPPED


async def test_stop_before_start_is_a_no_op(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    await runtime.stop()
    assert runtime.phase is RuntimePhase.STOPPED
    assert runtime.steps == (LifecycleStep.STOPPED,)
    assert runtime.db is None


async def test_start_after_stop_is_refused(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    await runtime.start()
    await runtime.stop()
    with pytest.raises(UnslothRemoteError) as info:
        await runtime.start()
    assert info.value.code == "internal"


async def test_shutdown_checkpoints_the_wal_and_fails_readiness(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    await runtime.start()
    database = runtime.db
    assert database is not None
    path = database.path
    assert path.exists()

    snapshot_during = await runtime.health()
    assert snapshot_during.ready is True

    await runtime.stop()

    assert runtime.db is None
    result = runtime.checkpoint_result
    assert result is not None
    assert len(result) == 3
    assert all(isinstance(value, int) for value in result)
    wal = path.with_name(f"{path.name}-wal")
    assert not wal.exists() or wal.stat().st_size == 0

    snapshot_after = await runtime.health()
    assert snapshot_after.ready is False
    assert snapshot_after.live is False
    storage = snapshot_after.component("storage")
    assert storage is not None
    assert storage.status is ComponentStatus.down
    assert runtime.steps[-5:] == (
        LifecycleStep.STOP,
        LifecycleStep.DRAIN,
        LifecycleStep.STORAGE_CLOSED,
        LifecycleStep.LOGS_FLUSHED,
        LifecycleStep.STOPPED,
    )


async def test_no_task_outlives_the_runtime(tmp_path: Path) -> None:
    before = {task.get_name() for task in asyncio.all_tasks()}
    runtime = make_runtime(tmp_path)
    await runtime.start()
    during = {task.get_name() for task in asyncio.all_tasks()}
    assert "events-journal" in during

    await runtime.stop()
    await asyncio.sleep(0)
    after = {task.get_name() for task in asyncio.all_tasks()}
    assert after - before == set()


async def test_two_runtimes_share_no_state(tmp_path: Path) -> None:
    first = make_runtime(tmp_path / "one")
    second = make_runtime(tmp_path / "two")
    await first.start()
    await second.start()
    try:
        assert first.db is not second.db
        assert first.bus is not second.bus
        assert first.settings is not second.settings
        assert first.db is not None and second.db is not None
        assert first.db.path != second.db.path
    finally:
        await second.stop()
        await first.stop()


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


class _FakeRuntime:
    """A stand-in for ``Runtime`` that records the entry point's calls."""

    instances: list[_FakeRuntime] = []

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings
        self.started = 0
        self.stopped = 0
        self.phase = RuntimePhase.CREATED
        self.db: Database | None = None
        self.journal: Any = None
        self.steps: tuple[LifecycleStep, ...] = ()
        _FakeRuntime.instances.append(self)

    async def start(self) -> None:
        self.started += 1
        self.phase = RuntimePhase.RUNNING

    async def stop(self) -> None:
        self.stopped += 1
        self.phase = RuntimePhase.STOPPED


async def test_main_starts_and_stops_the_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeRuntime.instances = []
    monkeypatch.setattr(main_module, "Runtime", _FakeRuntime)

    async def _stop_now() -> None:
        return None

    monkeypatch.setattr(main_module, "_wait_for_shutdown", _stop_now)
    code = await main_module.main(build_settings(tmp_path))
    assert code == main_module.EXIT_OK
    assert len(_FakeRuntime.instances) == 1
    assert _FakeRuntime.instances[0].started == 1
    assert _FakeRuntime.instances[0].stopped == 1


async def test_main_maps_a_startup_failure_to_an_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Failing(_FakeRuntime):
        async def start(self) -> None:
            raise UnslothRemoteError("storage_unavailable")

    _FakeRuntime.instances = []
    monkeypatch.setattr(main_module, "Runtime", _Failing)
    code = await main_module.main(build_settings(tmp_path))
    assert code == main_module.EXIT_STARTUP_FAILED
    assert _FakeRuntime.instances[0].stopped == 1


async def test_main_maps_a_config_failure_to_an_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class _Boom:
        def __init__(self, settings: Settings | None = None) -> None:
            raise ConfigError("config_invalid", field="gateway.host", message="forced failure")

    monkeypatch.setattr(main_module, "Runtime", _Boom)
    code = await main_module.main(build_settings(tmp_path))
    assert code == main_module.EXIT_CONFIG_INVALID
    captured = capsys.readouterr()
    assert "unsloth-remote:" in captured.err


def _imported_modules(path: Path) -> set[str]:
    """Return every module name imported by one source file (static AST read)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


@pytest.mark.parametrize(
    "module_path",
    [Path(lifecycle_module.__file__), Path(main_module.__file__)],
    ids=["lifecycle", "main"],
)
def test_core_root_wires_no_feature_module(module_path: Path) -> None:
    """P2-5 must not create Telegram, Studio, MCP, media or security components."""
    forbidden = (
        "unsloth_remote.telegram",
        "unsloth_remote.studio",
        "unsloth_remote.mcp",
        "unsloth_remote.media",
        "unsloth_remote.security",
        "unsloth_remote.agents",
        "telegram",
        "httpx",
        "uvicorn",
    )
    imported = _imported_modules(module_path)
    assert [name for name in sorted(imported) if name.startswith(forbidden)] == []
