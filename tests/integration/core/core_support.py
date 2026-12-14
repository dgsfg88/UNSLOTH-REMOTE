"""Shared fakes, factories and assertions for the P2-6 core integration tests.

These tests wire the *real* modules together (config, storage, events, monitoring and
the lifecycle) against a temporary data directory. Nothing here talks to the network,
Telegram, Studio or a real clock, and no real secret is ever created: ``SECURITY.md``
§9 and ``INTERFACES.md`` §4.8.9.

The support module is not collected by pytest (its name does not start with ``test_``);
it is imported by the area ``conftest.py`` and by the tests.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from unsloth_remote.config import (
    AppSettings,
    DatabaseSettings,
    EventSettings,
    GatewaySettings,
    LoggingSettings,
    MonitoringSettings,
    SecuritySettings,
    Settings,
    StudioSettings,
    TelegramSettings,
)
from unsloth_remote.events import EventFactory
from unsloth_remote.events.types import GatewayNotifyRequested
from unsloth_remote.lifecycle import LifecycleStep, Runtime
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import AuditRecord, DeliveryStatus, Event, NotifyLevel, Outcome
from unsloth_remote.storage import Database

#: Fixed instant every integration test starts from (2026-12-12 12:00:00 UTC).
START = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

#: The frozen startup trace of ``ARCHITECTURE.md`` §1.4 (steps 1-8 plus readiness).
STARTUP_ORDER: tuple[LifecycleStep, ...] = (
    LifecycleStep.CONFIG,
    LifecycleStep.LOGGING,
    LifecycleStep.SECRETS,
    LifecycleStep.STORAGE,
    LifecycleStep.RECONCILE,
    LifecycleStep.EVENTS,
    LifecycleStep.HEALTH,
    LifecycleStep.READY,
)

#: The frozen shutdown trace (reverse order, ``ARCHITECTURE.md`` §1.3/§1.4).
SHUTDOWN_ORDER: tuple[LifecycleStep, ...] = (
    LifecycleStep.STOP,
    LifecycleStep.DRAIN,
    LifecycleStep.STORAGE_CLOSED,
    LifecycleStep.LOGS_FLUSHED,
    LifecycleStep.STOPPED,
)

#: Every table the frozen schema declares (``INTERFACES.md`` §4.6.2).
TABLE_NAMES: tuple[str, ...] = (
    "audit_logs",
    "events",
    "gateway_approvals",
    "gateway_questions",
    "gateway_tokens",
    "media_files",
    "media_sends",
    "messages",
    "notifications",
    "personas",
    "schema_migrations",
    "sessions",
    "settings",
    "users",
)


# --------------------------------------------------------------------------- #
# Settings and runtime factories
# --------------------------------------------------------------------------- #


def build_settings(
    tmp_path: Path,
    *,
    log_level: str = "INFO",
    console: bool = False,
    log_file: Path | None = None,
    rotation_grace_s: int = 600,
    gateway_enabled: bool = False,
    event_queue_size: int = 256,
    journal_enabled: bool = True,
    secrets: Mapping[str, str] | None = None,
    log_message_bodies: bool = False,
    shutdown_grace_s: int = 10,
    journal_ttl_s: int = 86400,
    busy_timeout_ms: int = 5000,
) -> Settings:
    """Build one valid, immutable settings snapshot rooted at ``tmp_path``.

    Args:
        tmp_path: pytest's per-test temporary directory.
        log_level: ``logging.level`` (``INFO`` by default so a test sees the startup
            records without DEBUG noise).
        console: attach the console sink (off: the file sink is what is asserted).
        log_file: override ``logging.file``; defaults to ``tmp_path/logs/app.jsonl``.
        rotation_grace_s: ``gateway.rotation_grace_s``; ``0`` makes startup revoke.
        gateway_enabled: ``gateway.enabled``; off by default so a token is optional.
        event_queue_size: ``events.queue_size`` (schema minimum is 16).
        journal_enabled: ``events.journal_enabled``.
        secrets: optional fake secret values keyed by ``telegram``, ``studio`` and
            ``gateway``; they exist only to prove redaction, never a real credential.
        log_message_bodies: ``gateway.log_message_bodies``.
        shutdown_grace_s: ``app.shutdown_grace_s`` (the drain budget).
        journal_ttl_s: ``events.journal_ttl_s`` (the startup prune bound).
        busy_timeout_ms: ``database.busy_timeout_ms`` (schema floor is 500 ms).

    Returns:
        A frozen ``Settings`` tree whose directories all live under ``tmp_path``.
    """
    values = dict(secrets or {})
    data_dir = tmp_path / "data"
    telegram_token = values.get("telegram")
    studio_key = values.get("studio")
    gateway_token = values.get("gateway")
    return Settings(
        app=AppSettings(
            data_dir=data_dir,
            log_dir=tmp_path / "logs",
            secrets_dir=tmp_path / "secrets",
            shutdown_grace_s=shutdown_grace_s,
        ),
        database=DatabaseSettings(
            path=data_dir / "unsloth_remote.db",
            backup_on_start=False,
            integrity_check="quick",
            busy_timeout_ms=busy_timeout_ms,
        ),
        telegram=TelegramSettings(
            enabled=False,
            bot_token=None if telegram_token is None else _secret(telegram_token),
        ),
        studio=StudioSettings(api_key=None if studio_key is None else _secret(studio_key)),
        gateway=GatewaySettings(
            enabled=gateway_enabled,
            rotation_grace_s=rotation_grace_s,
            token=None if gateway_token is None else _secret(gateway_token),
            log_message_bodies=log_message_bodies,
        ),
        logging=LoggingSettings(
            level=log_level,  # type: ignore[arg-type]
            console=console,
            file=log_file or (tmp_path / "logs" / "app.jsonl"),
        ),
        events=EventSettings(
            queue_size=event_queue_size,
            journal_enabled=journal_enabled,
            journal_ttl_s=journal_ttl_s,
        ),
        monitoring=MonitoringSettings(),
        security=SecuritySettings(secret_file=tmp_path / "secrets" / "secrets.env"),
    )


def _secret(value: str) -> Any:
    """Wrap a fake secret in ``pydantic.SecretStr`` without importing it at module scope."""
    from pydantic import SecretStr

    return SecretStr(value)


def make_runtime(
    settings: Settings,
    *,
    clock: ManualClock,
    ids: SequenceIdGenerator,
    cwd: Path,
) -> Runtime:
    """Build a :class:`Runtime` over the injected clock/ids and a temp base directory."""
    return Runtime(settings, clock=clock, ids=ids, cwd=cwd)


async def open_database(
    settings: Settings,
    clock: ManualClock,
    ids: SequenceIdGenerator,
    *,
    cwd: Path | None = None,
) -> Database:
    """Open (and migrate) a real database under the snapshot's ``data`` directory."""
    return await Database.open(settings, clock=clock, ids=ids, cwd=cwd)


# --------------------------------------------------------------------------- #
# Event helpers
# --------------------------------------------------------------------------- #


def notify_event(factory: EventFactory, *, number: int = 1) -> Event:
    """Build one valid ``gateway.notify.requested`` envelope with a body-free payload.

    Args:
        factory: the injected envelope factory.
        number: used only to make the notification id unique per event.

    Returns:
        A frozen :class:`~unsloth_remote.ports.Event` whose payload carries a digest
        and a length, never the notification text.
    """
    return factory.new(
        "gateway.notify.requested",
        GatewayNotifyRequested(
            notification_id=f"ntf_{number:016x}",
            level=NotifyLevel.info,
            task_id=None,
            body_sha256="a" * 64,
            body_chars=18,
            dedupe_hit=False,
            delivery=DeliveryStatus.first,
        ),
        corr_id="corr_0123456789abcdef",
        origin_module="mcp",
    )


class RecordingHandler:
    """An ``EventHandler`` that records every delivered envelope.

    Attributes:
        received: every event, in delivery order.
        gate: when set, each call awaits it first — how a test makes a subscriber slow.
    """

    def __init__(self, gate: asyncio.Event | None = None) -> None:
        self.received: list[Event] = []
        self.gate = gate

    async def __call__(self, event: Event) -> None:
        """Record one event, after the optional gate."""
        if self.gate is not None:
            await self.gate.wait()
        self.received.append(event)

    @property
    def names(self) -> list[str]:
        """The delivered event names, in order."""
        return [event.name for event in self.received]


async def until(predicate: Callable[[], bool], *, attempts: int = 500) -> None:
    """Yield to the loop until ``predicate()`` is true.

    Raises:
        AssertionError: the condition was not reached within ``attempts`` turns.
    """
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0.002)
    raise AssertionError("condition was not reached")


def event_tasks() -> set[str]:
    """Return the names of the live bus/journal tasks (``events-sub-*``/journal)."""
    return {
        task.get_name()
        for task in asyncio.all_tasks()
        if task.get_name().startswith(("events-sub-", "events-journal"))
    }


# --------------------------------------------------------------------------- #
# Inspection helpers
# --------------------------------------------------------------------------- #


async def count_rows(database: Database, table: str) -> int:
    """Return ``SELECT count(*)`` for one frozen table name.

    Args:
        database: the open database.
        table: a name from :data:`TABLE_NAMES` (never caller-supplied SQL).

    Returns:
        The row count.
    """
    if table not in TABLE_NAMES:  # pragma: no cover - a test typo, not a runtime path
        raise AssertionError(f"unexpected table name {table!r}")

    def _op(connection: Any) -> int:
        from sqlalchemy import text

        return int(connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one())

    return int(await database.read(_op))


async def table_columns(database: Database, table: str) -> tuple[tuple[str, str], ...]:
    """Return ``(name, declared_type)`` for every column of one table, in order."""
    if table not in TABLE_NAMES:  # pragma: no cover
        raise AssertionError(f"unexpected table name {table!r}")

    def _op(connection: Any) -> tuple[tuple[str, str], ...]:
        rows = connection.exec_driver_sql(f"PRAGMA table_info({table})").all()
        return tuple((str(row[1]), str(row[2])) for row in rows)

    return tuple(await database.read(_op))


async def schema_objects(database: Database, kind: str) -> tuple[str, ...]:
    """Return the names of ``kind`` (``table``/``index``/``trigger``) in the database."""

    def _op(connection: Any) -> tuple[str, ...]:
        from sqlalchemy import text

        rows = connection.execute(
            text("SELECT name FROM sqlite_master WHERE type = :kind ORDER BY name"),
            {"kind": kind},
        ).all()
        return tuple(str(row[0]) for row in rows)

    return tuple(await database.read(_op))


async def all_audit_rows(database: Database) -> tuple[AuditRecord, ...]:
    """Return every tier-1 audit row, exported or still pending (no export filter)."""

    def _op(connection: Any) -> tuple[AuditRecord, ...]:
        rows = connection.exec_driver_sql(
            "SELECT audit_id, ts_ms, event, severity, origin_module, corr_id, tool, "
            "token_id, mcp_session_id, task_id, approval_id, question_id, "
            "notification_id, artifact_id, send_id, decision, decided_by, outcome, "
            "error_code, latency_ms, args_digest, sha256, size_bytes, schema_version "
            "FROM audit_logs ORDER BY ts_ms, audit_id"
        ).mappings()
        return tuple(
            AuditRecord(
                audit_id=str(row["audit_id"]),
                ts_ms=int(row["ts_ms"]),
                event=str(row["event"]),
                severity=str(row["severity"]),
                origin_module=str(row["origin_module"]),
                corr_id=None if row["corr_id"] is None else str(row["corr_id"]),
                tool=None if row["tool"] is None else str(row["tool"]),
                token_id=None if row["token_id"] is None else str(row["token_id"]),
                mcp_session_id=(
                    None if row["mcp_session_id"] is None else str(row["mcp_session_id"])
                ),
                task_id=None if row["task_id"] is None else str(row["task_id"]),
                approval_id=None if row["approval_id"] is None else str(row["approval_id"]),
                question_id=None if row["question_id"] is None else str(row["question_id"]),
                notification_id=(
                    None if row["notification_id"] is None else str(row["notification_id"])
                ),
                artifact_id=None if row["artifact_id"] is None else str(row["artifact_id"]),
                send_id=None if row["send_id"] is None else str(row["send_id"]),
                decision=None if row["decision"] is None else str(row["decision"]),
                decided_by=None if row["decided_by"] is None else int(row["decided_by"]),
                outcome=Outcome(str(row["outcome"])),
                error_code=None if row["error_code"] is None else str(row["error_code"]),
                latency_ms=None if row["latency_ms"] is None else int(row["latency_ms"]),
                args_digest=None if row["args_digest"] is None else str(row["args_digest"]),
                sha256=None if row["sha256"] is None else str(row["sha256"]),
                size_bytes=None if row["size_bytes"] is None else int(row["size_bytes"]),
                schema_version=int(row["schema_version"]),
            )
            for row in rows
        )

    return await database.read(_op)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read a JSONL log file into decoded records (an absent file yields ``[]``)."""
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        records.append(json.loads(line))
    return records


def log_text(path: Path) -> str:
    """Return the raw text of a log file (``""`` when it was never created)."""
    return path.read_text(encoding="utf-8") if path.exists() else ""


def ids_of(records: Iterable[Mapping[str, Any]], key: str = "event") -> list[str]:
    """Return one field from each record, dropping records that do not carry it."""
    return [str(record[key]) for record in records if key in record]


__all__ = [
    "SHUTDOWN_ORDER",
    "START",
    "STARTUP_ORDER",
    "TABLE_NAMES",
    "RecordingHandler",
    "all_audit_rows",
    "build_settings",
    "count_rows",
    "event_tasks",
    "ids_of",
    "log_text",
    "make_runtime",
    "notify_event",
    "open_database",
    "read_jsonl",
    "schema_objects",
    "table_columns",
    "until",
]
