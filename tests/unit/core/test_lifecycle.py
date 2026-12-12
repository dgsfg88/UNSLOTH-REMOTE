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
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import unsloth_remote.lifecycle as lifecycle_module
import unsloth_remote.main as main_module
import unsloth_remote.security.secrets as secrets_module
from unsloth_remote.config import (
    CONFIG_INVALID,
    CONFIG_SECRET_COLLISION,
    CONFIG_SECRET_FILE_PERMISSIONS,
    CONFIG_SECRET_MISSING,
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
from unsloth_remote.events import EventBus
from unsloth_remote.lifecycle import (
    LifecycleStep,
    Runtime,
    RuntimePhase,
    build_secret_provider,
)
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.health import ComponentStatus
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.storage import Database, ReconcileOptions, faults

#: Fixed instant every lifecycle test starts from (2026-12-12 12:00:00 UTC).
START = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

#: Synthetic secret values (P2-1b shapes, repeated characters: a leak would be obvious
#: and harmless). Never a credential.
STUDIO_KEY = "sk-unsloth-" + "a" * 32
GATEWAY_TOKEN = "urg_" + "b" * 43
TELEGRAM_TOKEN = "123456789:" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
ROTATED_GATEWAY_TOKEN = "urg_" + "d" * 43

STUDIO_ENV = "UNSLOTH_REMOTE_STUDIO_API_KEY"
GATEWAY_ENV = "UNSLOTH_REMOTE_GATEWAY_TOKEN"
TELEGRAM_ENV = "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN"

#: Windows principals used by the ACL fakes (same values as the security suite).
_SID_SYSTEM = "S-1-5-18"
_SID_ADMINISTRATORS = "S-1-5-32-544"
_SID_USERS = "S-1-5-32-545"
_SID_OWNER = "S-1-5-21-1111111111-2222222222-3333333333-1001"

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
    needs no token, so no secret is ever created by a test. ``security.secret_file``
    is an absolute path under ``tmp_path`` that does not exist, so the unloaded-file
    guard stays quiet unless a test creates it on purpose.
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
        security=SecuritySettings(secret_file=tmp_path / "secrets" / "secrets.env"),
        telegram=TelegramSettings(enabled=False),
    )


def secret_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    """Build a valid environment for ``load_settings`` with every path under ``tmp_path``.

    No secret is included: a test adds either the environment secrets or a secret file,
    which is exactly the choice under test.
    """
    env = {
        "UNSLOTH_REMOTE_CONFIG": str(tmp_path / "config.yaml"),
        "UNSLOTH_REMOTE_APP__DATA_DIR": str(tmp_path / "data"),
        "UNSLOTH_REMOTE_APP__LOG_DIR": str(tmp_path / "logs"),
        "UNSLOTH_REMOTE_APP__SECRETS_DIR": str(tmp_path / "secrets"),
        "UNSLOTH_REMOTE_DATABASE__PATH": str(tmp_path / "data" / "unsloth_remote.db"),
        "UNSLOTH_REMOTE_MEDIA__ROOT": str(tmp_path / "data" / "media"),
        "UNSLOTH_REMOTE_MEDIA__TMP_ROOT": str(tmp_path / "data" / "tmp"),
        "UNSLOTH_REMOTE_LOGGING__FILE": str(tmp_path / "logs" / "app.jsonl"),
        "UNSLOTH_REMOTE_LOGGING__CONSOLE": "false",
        "UNSLOTH_REMOTE_SECURITY__SECRET_FILE": str(tmp_path / "secrets" / "secrets.env"),
        "UNSLOTH_REMOTE_SECURITY__AUDIT_DIR": str(tmp_path / "logs"),
        "UNSLOTH_REMOTE_TELEGRAM__OWNER_USER_ID": "111",
        "UNSLOTH_REMOTE_TELEGRAM__OWNER_CHAT_ID": "222",
    }
    env.update(overrides)
    return env


def write_secret_file(tmp_path: Path, text: str) -> Path:
    """Write ``text`` into ``<tmp_path>/secrets/secrets.env`` and return the path."""
    path = tmp_path / "secrets" / "secrets.env"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def write_config_yaml(tmp_path: Path, body: str) -> Path:
    """Write ``body`` to ``<tmp_path>/config.yaml`` (the path ``UNSLOTH_REMOTE_CONFIG`` names)."""
    path = tmp_path / "config.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def secrets_record(tmp_path: Path) -> dict[str, Any]:
    """Return the ``app.secrets_verified`` JSON log record of a started runtime.

    Args:
        tmp_path: the test root; the log lives at ``<tmp_path>/logs/app.jsonl``.

    Returns:
        The parsed record. It contains counts and booleans only.

    Failure modes: :class:`AssertionError` when the event was not logged.
    """
    for line in (tmp_path / "logs" / "app.jsonl").read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        if record.get("msg") == "app.secrets_verified":
            return record
    raise AssertionError("app.secrets_verified was not logged")


def secret_body(
    *,
    studio: str = STUDIO_KEY,
    gateway: str = GATEWAY_TOKEN,
    telegram: str = TELEGRAM_TOKEN,
) -> str:
    """Return a well-formed three-secret file body (synthetic values only)."""
    return (
        "# synthetic fixtures only; never a credential\n"
        f"{STUDIO_ENV}={studio}\n"
        f"{GATEWAY_ENV}={gateway}\n"
        f"{TELEGRAM_ENV}={telegram}\n"
    )


def owner_only_acl(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Force the owner-only ACL check to pass on every platform.

    A plain file in pytest's temporary tree inherits ``BUILTIN\\Users`` on Windows, so
    the real check fails by design; this replaces only the platform layer, exactly as
    the P2-1b suite does. POSIX uses ``chmod``.
    """
    if os.name == "nt":
        monkeypatch.setattr(
            secrets_module,
            "_windows_acl_snapshot",
            lambda _path: (_SID_OWNER, (_SID_SYSTEM, _SID_ADMINISTRATORS, _SID_OWNER)),
        )
    else:
        path.chmod(0o600)


def permissive_acl(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Make the owner-only ACL check fail on every platform."""
    if os.name == "nt":
        monkeypatch.setattr(
            secrets_module,
            "_windows_acl_snapshot",
            lambda _path: (
                _SID_OWNER,
                (_SID_SYSTEM, _SID_ADMINISTRATORS, _SID_OWNER, _SID_USERS),
            ),
        )
    else:
        path.chmod(0o644)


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
# Secrets (P2-1b wired into the composition root)
# --------------------------------------------------------------------------- #


def make_env_runtime(tmp_path: Path, env: dict[str, str]) -> Runtime:
    """Build a Runtime that loads its configuration and secrets from ``env``."""
    return Runtime(
        None,
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        env=env,
    )


async def test_environment_only_secrets_are_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Change into the test root so the provider's relative ``secrets/`` default is
    # inside tmp_path and the test cannot see a developer's real secrets directory.
    monkeypatch.chdir(tmp_path)
    env = secret_env(
        tmp_path,
        **{STUDIO_ENV: STUDIO_KEY, GATEWAY_ENV: GATEWAY_TOKEN, TELEGRAM_ENV: TELEGRAM_TOKEN},
    )
    env.pop("UNSLOTH_REMOTE_SECURITY__SECRET_FILE")
    runtime = make_env_runtime(tmp_path, env)
    try:
        provider = runtime.secret_provider
        assert provider is not None
        assert provider.names == ()  # the file defines nothing
        assert provider.path is None  # no file was loaded at all
        assert provider.defined == 3  # the environment values are effective
        assert runtime.settings.studio.api_key is not None
        assert runtime.settings.studio.api_key.get_secret_value() == STUDIO_KEY
        assert runtime.settings.gateway.token is not None
        assert runtime.settings.gateway.token.get_secret_value() == GATEWAY_TOKEN
        assert runtime.settings.telegram.bot_token is not None
        assert runtime.settings.telegram.bot_token.get_secret_value() == TELEGRAM_TOKEN

        await runtime.start()
        assert runtime.steps == STARTUP_ORDER
        assert (await runtime.health()).ready is True
        record = secrets_record(tmp_path)
        assert record["file_matched"] is False
        assert record["defined"] == 3
        assert record["file_keys"] == 0
    finally:
        await runtime.stop()


async def test_secret_file_is_loaded_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_secret_file(tmp_path, secret_body())
    owner_only_acl(monkeypatch, path)
    runtime = make_env_runtime(tmp_path, secret_env(tmp_path))
    try:
        provider = runtime.secret_provider
        assert provider is not None
        assert provider.acl_required is True
        assert provider.names == (STUDIO_ENV, GATEWAY_ENV, TELEGRAM_ENV)
        assert provider.path == path.resolve()
        assert runtime.settings.gateway.token is not None
        assert runtime.settings.gateway.token.get_secret_value() == GATEWAY_TOKEN
        assert runtime.settings.telegram.bot_token is not None
        assert runtime.settings.telegram.bot_token.get_secret_value() == TELEGRAM_TOKEN

        await runtime.start()
        snapshot = await runtime.health()
        assert snapshot.ready is True
        assert LifecycleStep.SECRETS in runtime.steps
        assert secrets_record(tmp_path)["file_matched"] is True
    finally:
        await runtime.stop()


def test_acl_failure_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_secret_file(tmp_path, secret_body())
    permissive_acl(monkeypatch, path)

    with pytest.raises(ConfigError) as info:
        make_env_runtime(tmp_path, secret_env(tmp_path))

    assert info.value.code == CONFIG_SECRET_FILE_PERMISSIONS
    assert info.value.field == "security.secret_file"
    assert STUDIO_KEY not in str(info.value)
    assert GATEWAY_TOKEN not in str(info.value)


def test_colliding_secrets_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_secret_file(tmp_path, secret_body(studio=GATEWAY_TOKEN))
    owner_only_acl(monkeypatch, path)

    with pytest.raises(ConfigError) as info:
        make_env_runtime(tmp_path, secret_env(tmp_path))

    assert info.value.code == CONFIG_SECRET_COLLISION
    assert GATEWAY_TOKEN not in str(info.value)


def test_missing_required_secret_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_secret_file(tmp_path, f"{STUDIO_ENV}={STUDIO_KEY}\n")
    owner_only_acl(monkeypatch, path)

    with pytest.raises(ConfigError) as info:
        make_env_runtime(tmp_path, secret_env(tmp_path))

    assert info.value.code == CONFIG_SECRET_MISSING
    assert info.value.field == TELEGRAM_ENV
    assert STUDIO_KEY not in str(info.value)


def test_malformed_secret_file_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_secret_file(tmp_path, f"{GATEWAY_ENV}\n")
    owner_only_acl(monkeypatch, path)

    with pytest.raises(ConfigError) as info:
        make_env_runtime(tmp_path, secret_env(tmp_path))

    assert info.value.code == CONFIG_INVALID
    assert GATEWAY_ENV not in str(info.value)
    assert GATEWAY_TOKEN not in str(info.value)


async def test_injected_settings_with_an_unread_secret_file_fail_closed(
    tmp_path: Path,
) -> None:
    settings = build_settings(tmp_path)
    write_secret_file(tmp_path, secret_body())
    runtime = make_runtime(tmp_path, settings=settings)
    assert runtime.secret_provider is None

    with pytest.raises(ConfigError) as info:
        await runtime.start()

    assert info.value.code == CONFIG_INVALID
    assert info.value.field == "security.secret_file"
    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.steps == (
        LifecycleStep.CONFIG,
        LifecycleStep.LOGGING,
        LifecycleStep.ROLLBACK,
    )
    assert runtime.db is None


async def test_a_yaml_secret_path_matching_the_loaded_file_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The provider reads the default ``secrets/secrets.env``; YAML names the same file."""
    monkeypatch.chdir(tmp_path)
    path = write_secret_file(tmp_path, secret_body())
    owner_only_acl(monkeypatch, path)
    write_config_yaml(tmp_path, 'security:\n  secret_file: "secrets/secrets.env"\n')
    env = secret_env(tmp_path)
    env.pop("UNSLOTH_REMOTE_SECURITY__SECRET_FILE")

    runtime = make_env_runtime(tmp_path, env)
    await runtime.start()
    try:
        provider = runtime.secret_provider
        assert provider is not None
        assert provider.path == path.resolve()
        assert runtime.settings.security.secret_file == Path("secrets/secrets.env")
        record = secrets_record(tmp_path)
        assert record["file_matched"] is True
        assert record["file_keys"] == 3
        assert (await runtime.health()).ready is True
    finally:
        await runtime.stop()


async def test_a_mismatched_yaml_secret_path_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """YAML naming a different file than the provider loaded must fail before storage."""
    monkeypatch.chdir(tmp_path)
    path = write_secret_file(tmp_path, secret_body())
    owner_only_acl(monkeypatch, path)
    write_config_yaml(tmp_path, 'security:\n  secret_file: "secrets/other.env"\n')
    env = secret_env(tmp_path)
    env.pop("UNSLOTH_REMOTE_SECURITY__SECRET_FILE")

    runtime = make_env_runtime(tmp_path, env)
    with pytest.raises(ConfigError) as info:
        await runtime.start()

    assert info.value.code == CONFIG_INVALID
    assert info.value.field == "security.secret_file"
    assert "is not the file the secret provider loaded" in str(info.value)
    assert str(tmp_path) not in str(info.value)
    assert "other.env" not in str(info.value)
    for value in (STUDIO_KEY, GATEWAY_TOKEN, TELEGRAM_TOKEN):
        assert value not in str(info.value)
    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.steps == (
        LifecycleStep.CONFIG,
        LifecycleStep.LOGGING,
        LifecycleStep.ROLLBACK,
    )
    assert not (tmp_path / "data").exists()  # nothing was created: no storage step


async def test_a_loaded_no_file_but_an_existing_configured_one_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The provider found no file, yet the settings name an existing one: refuse it."""
    monkeypatch.chdir(tmp_path)
    other = tmp_path / "secrets" / "other.env"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text(secret_body(), encoding="utf-8")
    write_config_yaml(tmp_path, 'security:\n  secret_file: "secrets/other.env"\n')
    env = secret_env(
        tmp_path,
        **{STUDIO_ENV: STUDIO_KEY, GATEWAY_ENV: GATEWAY_TOKEN, TELEGRAM_ENV: TELEGRAM_TOKEN},
    )
    env.pop("UNSLOTH_REMOTE_SECURITY__SECRET_FILE")

    runtime = make_env_runtime(tmp_path, env)
    provider = runtime.secret_provider
    assert provider is not None
    assert provider.path is None  # the default location does not exist

    with pytest.raises(ConfigError) as info:
        await runtime.start()

    assert info.value.code == CONFIG_INVALID
    assert info.value.field == "security.secret_file"
    assert "exists but was not loaded" in str(info.value)
    assert str(tmp_path) not in str(info.value)
    for value in (STUDIO_KEY, GATEWAY_TOKEN, TELEGRAM_TOKEN):
        assert value not in str(info.value)
    assert runtime.phase is RuntimePhase.FAILED
    assert not (tmp_path / "data").exists()


async def test_no_secret_or_path_reaches_the_json_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_secret_file(tmp_path, secret_body())
    owner_only_acl(monkeypatch, path)
    runtime = make_env_runtime(tmp_path, secret_env(tmp_path))
    await runtime.start()
    await runtime.stop()

    log_file = tmp_path / "logs" / "app.jsonl"
    text = log_file.read_text(encoding="utf-8")
    assert "app.secrets_verified" in text
    for value in (STUDIO_KEY, GATEWAY_TOKEN, TELEGRAM_TOKEN):
        assert value not in text
    assert "secrets.env" not in text
    assert str(tmp_path) not in text

    record = secrets_record(tmp_path)
    assert record["file_matched"] is True
    assert record["acl_enforced"] is True
    assert record["source"] == "secret_provider"
    assert not any(isinstance(value, str) and os.sep in value for value in record.values())


def test_a_rotated_secret_needs_a_new_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_secret_file(tmp_path, secret_body())
    owner_only_acl(monkeypatch, path)
    env = secret_env(tmp_path)

    first = make_env_runtime(tmp_path, env)
    assert first.settings.gateway.token is not None
    assert first.settings.gateway.token.get_secret_value() == GATEWAY_TOKEN

    write_secret_file(tmp_path, secret_body(gateway=ROTATED_GATEWAY_TOKEN))

    second = make_env_runtime(tmp_path, env)
    assert second.settings.gateway.token is not None
    assert second.settings.gateway.token.get_secret_value() == ROTATED_GATEWAY_TOKEN
    # Secrets never hot-reload: the first snapshot is unchanged and holds its own provider.
    assert first.settings.gateway.token.get_secret_value() == GATEWAY_TOKEN
    assert first.secret_provider is not None
    assert second.secret_provider is not None
    assert first.secret_provider is not second.secret_provider


def test_build_secret_provider_reads_the_file_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_secret_file(tmp_path, secret_body())
    owner_only_acl(monkeypatch, path)
    env = secret_env(tmp_path)

    first = build_secret_provider(env)
    write_secret_file(tmp_path, secret_body(gateway=ROTATED_GATEWAY_TOKEN))
    second = build_secret_provider(env)

    assert first.defined == second.defined == 3
    first_token = first.get(GATEWAY_ENV)
    second_token = second.get(GATEWAY_ENV)
    assert first_token is not None and second_token is not None
    assert first_token.get_secret_value() == GATEWAY_TOKEN
    assert second_token.get_secret_value() == ROTATED_GATEWAY_TOKEN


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
def test_core_root_wires_no_feature_transport(module_path: Path) -> None:
    """P2-5 must not create Telegram, Studio, MCP, media or agent components.

    ``unsloth_remote.security`` is deliberately **allowed** since P2-1b: loading the
    secret file is step 3 of the frozen startup order (``ARCHITECTURE.md`` §1.4), and
    the security package is a trust-boundary *source*, not a transport. Everything that
    can send, receive, listen or execute stays out of the composition root until its
    own phase wires it.
    """
    forbidden = (
        "unsloth_remote.telegram",
        "unsloth_remote.studio",
        "unsloth_remote.mcp",
        "unsloth_remote.media",
        "unsloth_remote.agents",
        "telegram",
        "httpx",
        "uvicorn",
    )
    imported = _imported_modules(module_path)
    assert [name for name in sorted(imported) if name.startswith(forbidden)] == []
