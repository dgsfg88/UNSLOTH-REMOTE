"""Lifecycle integration: start → ready → publish → stop with the real components.

Acceptance criterion 1 of task P2-6: a temporary data directory, ``Runtime.start()``
to a ready health snapshot, ``Runtime.stop()`` with a WAL checkpoint, a recorded
startup trace, no orphan task and an idempotent stop.

Everything below uses the real config snapshot, logging pipeline, SQLite database, event
journal/bus and health registry — only the clock, the id generator and the directory are
test doubles (``INTERFACES.md`` §4.8.1/§4.8.2/§4.8.9).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from core_support import (
    SHUTDOWN_ORDER,
    STARTUP_ORDER,
    build_settings,
    count_rows,
    event_tasks,
    make_runtime,
    notify_event,
    open_database,
    read_jsonl,
)

import unsloth_remote.lifecycle as lifecycle_module
import unsloth_remote.main as main_module
from unsloth_remote.config import (
    AppSettings,
    ConfigError,
    DatabaseSettings,
    GatewaySettings,
    LoggingSettings,
    SecuritySettings,
    Settings,
    TelegramSettings,
)
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.events import EventFactory
from unsloth_remote.events.types import FORBIDDEN_PAYLOAD_KEYS
from unsloth_remote.lifecycle import LifecycleStep, Runtime, RuntimePhase
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.health import ComponentStatus
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import Event, IdKind
from unsloth_remote.storage import SCHEMA_VERSION
from unsloth_remote.storage.records import EventRecord

pytestmark = pytest.mark.integration


async def test_start_stop_reaches_ready_and_leaves_nothing_running(tmp_path: Path) -> None:
    settings = build_settings(tmp_path)
    clock = ManualClock()
    ids = SequenceIdGenerator()
    runtime = make_runtime(settings, clock=clock, ids=ids, cwd=tmp_path)
    baseline = {task.get_name() for task in asyncio.all_tasks()}

    assert runtime.phase is RuntimePhase.CREATED
    assert (await runtime.health()).ready is False

    await runtime.start()

    assert runtime.phase is RuntimePhase.RUNNING
    assert runtime.is_running is True
    # The trace is the executable form of ARCHITECTURE.md §1.4, in order.
    assert runtime.steps == STARTUP_ORDER
    assert runtime.db is not None
    assert runtime.bus is not None and runtime.bus.running is True
    assert runtime.journal is not None and runtime.journal.enabled is True
    assert runtime.reconcile_report is not None
    assert runtime.db.schema_version == SCHEMA_VERSION == 1
    assert runtime.db.path == tmp_path / "data" / "unsloth_remote.db"
    assert runtime.db.path.exists()

    snapshot = await runtime.health()
    assert snapshot.ready is True
    assert snapshot.live is True
    assert snapshot.status is ComponentStatus.ok
    assert [component.name for component in snapshot.components] == [
        "audit",
        "config",
        "events",
        "logging",
        "storage",
    ]
    assert all(component.status is ComponentStatus.ok for component in snapshot.components)

    # The runtime's own summary carries names, counts and versions — no path, no secret.
    summary = runtime.health_summary()
    assert set(summary) == {
        "at",
        "checkpoint",
        "live",
        "phase",
        "ready",
        "schema_version",
        "steps",
    }
    assert str(tmp_path) not in str(summary)

    during = {task.get_name() for task in asyncio.all_tasks()}
    assert "events-journal" in during
    assert during - baseline

    await runtime.stop()

    assert runtime.phase is RuntimePhase.STOPPED
    assert runtime.db is None
    assert runtime.bus is None
    assert runtime.journal is None
    assert runtime.log_setup is None
    assert runtime.steps[-len(SHUTDOWN_ORDER) :] == SHUTDOWN_ORDER
    assert runtime.steps.index(LifecycleStep.READY) < runtime.steps.index(LifecycleStep.STOP)

    # WAL checkpoint: SQLite reports (busy, log_frames, checkpointed_frames) and the
    # -wal sidecar is empty or gone.
    checkpoint = runtime.checkpoint_result
    assert checkpoint is not None
    assert len(checkpoint) == 3
    assert all(isinstance(value, int) for value in checkpoint)
    wal = runtime.settings.database.path.with_name(f"{runtime.settings.database.path.name}-wal")
    assert not wal.exists() or wal.stat().st_size == 0

    after = await runtime.health()
    assert after.ready is False
    assert after.live is False
    storage = after.component("storage")
    assert storage is not None
    assert storage.status is ComponentStatus.down
    assert storage.error_code == "storage_unavailable"

    # Idempotent stop: nothing runs twice and no counter changes.
    steps_after_stop = runtime.steps
    await runtime.stop()
    assert runtime.steps == steps_after_stop
    assert runtime.phase is RuntimePhase.STOPPED

    # No orphan task: the bus, the journal and the probe workers are all gone.
    await asyncio.sleep(0)
    assert event_tasks() == set()
    assert {task.get_name() for task in asyncio.all_tasks()} - baseline == set()


async def test_start_after_stop_is_refused_not_half_applied(tmp_path: Path) -> None:
    runtime = make_runtime(
        build_settings(tmp_path),
        clock=ManualClock(),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
    )
    await runtime.start()
    await runtime.stop()

    with pytest.raises(UnslothRemoteError) as info:
        await runtime.start()

    assert info.value.code == "internal"
    assert runtime.phase is RuntimePhase.STOPPED
    assert runtime.db is None
    assert event_tasks() == set()


async def test_events_published_in_process_survive_restart_in_the_journal(
    tmp_path: Path,
) -> None:
    settings = build_settings(tmp_path, event_queue_size=64)
    clock = ManualClock()
    ids = SequenceIdGenerator()
    runtime = make_runtime(settings, clock=clock, ids=ids, cwd=tmp_path)
    await runtime.start()

    bus = runtime.bus
    journal = runtime.journal
    assert bus is not None and journal is not None
    factory = EventFactory(clock=runtime.clock, ids=runtime.ids)

    delivered: list[str] = []

    async def handler(event: Event) -> None:
        delivered.append(event.name)

    bus.subscribe("gateway.notify.requested", handler)
    for number in range(1, 6):
        bus.publish(notify_event(factory, number=number))

    await bus.drain(2.0)
    await journal.drain(2.0)

    assert delivered == ["gateway.notify.requested"] * 5
    assert journal.written == 5
    assert await journal.count() == 5

    rows = await journal.tail(limit=10)
    assert len(rows) == 5
    # The journal holds ids, counts and digests; a body key can never appear.
    forbidden = set(FORBIDDEN_PAYLOAD_KEYS)
    for row in rows:
        assert not (forbidden & set(json.loads(row.payload_json)))
        assert "body_sha256" in json.loads(row.payload_json)

    await runtime.stop()

    # Reopen the same file: the diagnostic rows are durable, not process memory.
    reopened = await open_database(settings, ManualClock(), SequenceIdGenerator(), cwd=tmp_path)
    try:
        assert await count_rows(reopened, "events") == 5
        tail = await reopened.events_journal.tail(limit=10)
        assert {row.name for row in tail} == {"gateway.notify.requested"}
        assert {row.origin_module for row in tail} == {"mcp"}
    finally:
        await reopened.aclose()


async def test_two_runtimes_on_separate_directories_share_no_state(
    tmp_path: Path,
) -> None:
    first = make_runtime(
        build_settings(tmp_path / "one"),
        clock=ManualClock(),
        ids=SequenceIdGenerator(),
        cwd=tmp_path / "one",
    )
    second_settings = build_settings(tmp_path / "two")
    second = Runtime(
        second_settings,
        clock=ManualClock(),
        ids=SequenceIdGenerator(),
        cwd=tmp_path / "two",
    )

    await first.start()
    await second.start()
    try:
        assert first.db is not second.db
        assert first.bus is not second.bus
        assert first.journal is not second.journal
        assert first.db is not None and second.db is not None
        assert first.db.path != second.db.path
        assert first.reconcile_report is not None
        assert second.reconcile_report is not None
    finally:
        await second.stop()
        await first.stop()
    assert event_tasks() == set()


async def test_revocation_at_startup_expires_pending_records_before_events(
    tmp_path: Path,
) -> None:
    """`rotation_grace_s = 0` must revoke before any listener could answer (H-3)."""
    settings = build_settings(tmp_path, rotation_grace_s=0)
    clock = ManualClock()
    ids = SequenceIdGenerator()
    seed = await open_database(settings, clock, ids, cwd=tmp_path)
    admission = await seed.approvals.create(
        action_fingerprint="fp-" + "6" * 60,
        action="rotate the gateway token",
        summary="Revoke the previous gateway token",
        details=None,
        risk="high",
        owner_chat_id=555,
        card_sha256="7" * 64,
        card_chars=90,
        now=clock.epoch(),
        ttl_s=900,
        replay_window_s=300,
        max_joiners=8,
    )
    assert admission.record is not None
    approval_id = admission.record.approval_id
    await seed.aclose()

    runtime = make_runtime(settings, clock=clock, ids=ids, cwd=tmp_path)
    await runtime.start()
    try:
        report = runtime.reconcile_report
        assert report is not None
        assert report.approvals_revoked == 1
        assert runtime.steps.index(LifecycleStep.RECONCILE) < runtime.steps.index(
            LifecycleStep.EVENTS
        )
        database = runtime.db
        assert database is not None
        record = await database.approvals.get_row(approval_id)
        assert record is not None
        assert record.state == "expired"
        assert record.expired_reason == "token_rotated"
        assert await database.approvals.count_pending() == 0
    finally:
        await runtime.stop()


async def test_startup_prunes_journal_rows_past_their_ttl(tmp_path: Path) -> None:
    settings = build_settings(tmp_path, journal_ttl_s=60)
    clock = ManualClock()
    ids = SequenceIdGenerator()
    seed = await open_database(settings, clock, ids, cwd=tmp_path)
    await seed.events_journal.append(
        EventRecord(
            event_id=ids.new(IdKind.EVENT),
            name="gateway.notify.requested",
            seq=1,
            occurred_at=clock.epoch() - 3600,
            corr_id="corr_0123456789abcdef",
            causation_id=None,
            origin_module="mcp",
            payload_json='{"notification_id":"ntf_0000000000000001"}',
            created_at=clock.epoch() - 3600,
        )
    )
    await seed.aclose()

    runtime = make_runtime(settings, clock=clock, ids=ids, cwd=tmp_path)
    await runtime.start()
    try:
        report = runtime.reconcile_report
        assert report is not None
        assert report.events_pruned == 1
        database = runtime.db
        assert database is not None
        assert await database.events_journal.count() == 0
    finally:
        await runtime.stop()


async def test_main_entry_point_runs_the_real_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = build_settings(tmp_path)

    async def _no_wait() -> None:
        return None

    monkeypatch.setattr(main_module, "_wait_for_shutdown", _no_wait)
    code = await main_module.main(settings)

    assert code == main_module.EXIT_OK == 0
    assert (tmp_path / "data" / "unsloth_remote.db").exists()
    records = read_jsonl(settings.logging.file)
    assert any(record.get("event") == "app.running" for record in records)
    assert any(record.get("event") == "app.storage_closed" for record in records)
    assert event_tasks() == set()


async def test_main_maps_a_failing_configuration_loader_to_exit_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The real loader may be called with env=/secret_provider=; the fake accepts and
    # ignores them so the fail-closed path stays the same.
    def _refuse(*_args: object, **_kwargs: object) -> Settings:
        raise ConfigError(
            "config_secret_missing",
            field="UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN",
            message="required secret is not set",
        )

    monkeypatch.setattr(lifecycle_module, "load_settings", _refuse)
    code = await main_module.main(None)

    assert code == main_module.EXIT_CONFIG_INVALID == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("unsloth-remote: ")
    assert "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN" in captured.err
    assert not (tmp_path / "data").exists()


async def test_main_maps_a_real_startup_failure_to_exit_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # E-1: never let the default relative `secrets/secrets.env` resolve against the
    # repository root (a developer's local file must not change the outcome). An
    # isolated cwd and an absolute, absent secret file keep the test portable.
    monkeypatch.chdir(tmp_path)
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    settings = Settings(
        app=AppSettings(
            data_dir=blocked,
            log_dir=tmp_path / "logs",
            secrets_dir=tmp_path / "secrets",
        ),
        database=DatabaseSettings(path=blocked / "unsloth_remote.db", backup_on_start=False),
        gateway=GatewaySettings(enabled=False),
        logging=LoggingSettings(console=False, file=tmp_path / "logs" / "app.jsonl"),
        security=SecuritySettings(secret_file=tmp_path / "secrets" / "secrets.env"),
        telegram=TelegramSettings(enabled=False),
    )

    async def _no_wait() -> None:  # pragma: no cover - startup fails before it is called
        return None

    monkeypatch.setattr(main_module, "_wait_for_shutdown", _no_wait)
    code = await main_module.main(settings)

    assert code == main_module.EXIT_STARTUP_FAILED == 1
    captured = capsys.readouterr()
    assert "startup failed (storage_unavailable)" in captured.err
    # Only the fixed §4.4.2 sentence reaches stderr; stdout stays empty and no path or
    # secret value is printed.
    assert captured.out == ""
    assert captured.err == "unsloth-remote: startup failed (storage_unavailable).\n"
    assert str(tmp_path) not in captured.err
    records = read_jsonl(settings.logging.file)
    failures = [record for record in records if record.get("event") == "app.startup_failed"]
    assert failures
    assert failures[-1]["error_code"] == "storage_unavailable"
    assert event_tasks() == set()


async def test_the_shutdown_signal_returns_control_and_restores_handlers() -> None:
    import signal

    task = asyncio.create_task(main_module._wait_for_shutdown())
    await asyncio.sleep(0)
    handler = signal.getsignal(signal.SIGINT)
    if handler is signal.default_int_handler:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        pytest.skip("this platform did not install a signal handler")

    signal.raise_signal(signal.SIGINT)
    await asyncio.wait_for(task, 5.0)

    # The previous handler is restored, so the test process is not hijacked.
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
