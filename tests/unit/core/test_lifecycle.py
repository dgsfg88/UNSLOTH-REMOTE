"""Composition-root and lifecycle tests (P2-5, P3-1b, P3-4b, ``ARCHITECTURE.md`` §1.4).

Everything runs offline against a temporary data directory: no network, no
Telegram, no Studio and no real Clock — the runtime receives a
:class:`~unsloth_remote.monitoring.clock.ManualClock` and a
:class:`~unsloth_remote.monitoring.ids.SequenceIdGenerator`, exactly what
``INTERFACES.md`` §4.8.9 asks for.

The Telegram transport is replaced through the injected ``telegram_factory`` (the seam
P3-1b adds): no bot token is validated, no Bot API call is made and no
``python-telegram-bot`` application is created except in the one test that drives the
real :class:`~unsloth_remote.telegram.TelegramBot` over a fake application. Since P3-4b
the same holds for the Studio chat ports: ``studio_client_factory`` and
``studio_chat_factory`` return fakes, so no ``httpx`` pool, no Studio route and no API
key are needed for the wiring tests; one test drives the real ``StudioClient`` to prove
construction performs no request.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

import unsloth_remote.lifecycle as lifecycle_module
import unsloth_remote.main as main_module
import unsloth_remote.security.secrets as secrets_module
from unsloth_remote.config import (
    CONFIG_INVALID,
    CONFIG_SECRET_COLLISION,
    CONFIG_SECRET_FILE_PERMISSIONS,
    CONFIG_SECRET_MISSING,
    SECRET_STUDIO_API_KEY,
    AppSettings,
    ConfigError,
    DatabaseSettings,
    GatewaySettings,
    LoggingSettings,
    MediaSettings,
    SecuritySettings,
    Settings,
    StudioSettings,
    TelegramSettings,
)
from unsloth_remote.errors import AuditAppendError, GatewayBindError, UnslothRemoteError
from unsloth_remote.events import EventBus
from unsloth_remote.lifecycle import (
    AUDIT_COMPONENT,
    GATEWAY_COMPONENT,
    GATEWAY_DISABLED,
    GATEWAY_UNKNOWN,
    POLL_BACKOFF,
    POLL_RUNNING,
    POLL_STOPPED,
    TELEGRAM_COMPONENT,
    TELEGRAM_DISABLED,
    LifecycleStep,
    Runtime,
    RuntimePhase,
    SessionStoreAdapter,
    build_secret_provider,
    build_telegram_transport,
)
from unsloth_remote.mcp import TOOL_NAMES, GatewayServices, GatewayStatusProvider, token_id
from unsloth_remote.media import FileMediaStore, MediaArtifactEgress, WorkspaceFileIngress
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.health import ComponentStatus, HealthSnapshot
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import (
    ApprovalRequest,
    AuditRecord,
    CatalogSnapshot,
    ChatRequest,
    ChatResult,
    EgressHandle,
    IdKind,
    LoadedModel,
    MediaIngestRequest,
    MediaKind,
    MessageRecord,
    NotifyLevel,
    NotifyRequest,
    Origin,
    Outcome,
    RiskLevel,
    SendReceipt,
    SessionKey,
    SessionRecord,
    StudioSnapshot,
    TelegramHealth,
    UploadReceipt,
)
from unsloth_remote.security import (
    APPROVAL_EXPIRED,
    QUESTION_EXPIRED,
    ApprovalService,
    AuditTrail,
    QuestionService,
)
from unsloth_remote.security.audit import (
    AUDIT_REASON_DIR_UNWRITABLE,
    AuditExporter,
    audit_file_name,
)
from unsloth_remote.storage import Database, ReconcileOptions, faults
from unsloth_remote.studio import StudioClient
from unsloth_remote.studio.chat import StudioChat
from unsloth_remote.telegram import (
    BotState,
    ChatLimits,
    RateLimiter,
    TelegramBot,
    TelegramCardSender,
    TelegramNotificationPort,
)
from unsloth_remote.telegram.files import TelegramFileUploader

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

#: The frozen startup trace of ``ARCHITECTURE.md`` §1.4 (steps 1-6 plus readiness) for a
#: process whose Telegram transport is **disabled**: §1.4 step 9 is skipped, so no
#: ``telegram`` step is recorded.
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

#: The same trace with the optional Telegram step, which must land after ``health`` and
#: before ``ready`` (P3-1b).
STARTUP_ORDER_WITH_TELEGRAM = STARTUP_ORDER[:7] + (
    LifecycleStep.TELEGRAM,
    LifecycleStep.READY,
)

#: The same trace with Telegram and the upstream gateway enabled (P7-4a): ``gateway``
#: starts after ``telegram`` and before ``ready``.
STARTUP_ORDER_WITH_TELEGRAM_AND_GATEWAY = STARTUP_ORDER[:7] + (
    LifecycleStep.TELEGRAM,
    LifecycleStep.GATEWAY,
    LifecycleStep.READY,
)

#: Fake Telegram owner identity and bot token for the transport tests (never a
#: credential; the token never leaves this process because the factory is faked).
TELEGRAM_OWNER_ID = 111
TELEGRAM_OWNER_CHAT_ID = 222


def build_settings(
    tmp_path: Path,
    *,
    rotation_grace_s: int = 600,
    console: bool = False,
    log_file: Path | None = None,
    gateway_host: str = "127.0.0.1",
    gateway_enabled: bool = False,
    gateway_token: str | None = GATEWAY_TOKEN,
    telegram_enabled: bool = False,
    telegram_token: str | None = TELEGRAM_TOKEN,
    telegram_owner: bool = True,
    studio_api_key: str | None = STUDIO_KEY,
    audit_dir: Path | None = None,
    redaction_extra_patterns: list[str] | None = None,
    workspace_roots: list[Path] | None = None,
) -> Settings:
    """Build one valid, immutable settings snapshot rooted at ``tmp_path``.

    The gateway is disabled by default: tests that do not exercise P7-4a need no
    listener or token. ``gateway_enabled=True`` adds the synthetic token; the unit
    tests inject a fake ``GatewayServer`` so nothing binds a real port.

    ``security.secret_file`` is an absolute path under ``tmp_path`` that does not
    exist, so the unloaded-file guard stays quiet unless a test creates it on purpose.

    ``telegram`` is disabled by default (the P2-5 contract). A test that exercises
    P3-1b passes ``telegram_enabled=True`` and gets a synthetic token plus the owner
    identity; ``telegram_owner=False`` builds settings the transport must refuse.

    ``studio`` carries a synthetic API key by default because P3-4b/P7-4a build the
    real ``StudioClient`` whenever the transport or gateway is enabled (it refuses to
    exist without a credential). ``studio_api_key=None`` is the "no Studio credential"
    case a test asserts fails closed.

    ``workspace_roots`` overrides ``media.workspace_roots`` when given (P7-9); an
    explicit empty list disables workspace ingress without failing startup.
    """
    data_dir = tmp_path / "data"
    media = (
        MediaSettings(workspace_roots=list(workspace_roots))
        if workspace_roots is not None
        else MediaSettings()
    )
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
            enabled=gateway_enabled,
            host=gateway_host,
            rotation_grace_s=rotation_grace_s,
            token=SecretStr(gateway_token) if gateway_token is not None else None,
        ),
        logging=LoggingSettings(
            level="INFO",
            console=console,
            file=log_file or (tmp_path / "logs" / "app.jsonl"),
        ),
        media=media,
        security=SecuritySettings(
            secret_file=tmp_path / "secrets" / "secrets.env",
            audit_dir=Path("logs") if audit_dir is None else audit_dir,
            redaction_extra_patterns=list(redaction_extra_patterns or []),
        ),
        studio=StudioSettings(
            api_key=None if studio_api_key is None else SecretStr(studio_api_key)
        ),
        telegram=TelegramSettings(
            enabled=telegram_enabled,
            bot_token=SecretStr(telegram_token) if telegram_token is not None else None,
            owner_user_id=TELEGRAM_OWNER_ID if telegram_owner else None,
            owner_chat_id=TELEGRAM_OWNER_CHAT_ID if telegram_owner else None,
            allowed_user_ids=[TELEGRAM_OWNER_ID] if telegram_owner else [],
        ),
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
        "UNSLOTH_REMOTE_GATEWAY__ENABLED": "false",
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


async def wait_for_audit_rows(database: Database, count: int) -> tuple[AuditRecord, ...]:
    """Yield to the loop until at least ``count`` audit rows exist, then return them."""
    rows: tuple[AuditRecord, ...] = ()
    for _ in range(250):
        rows = await all_audit_rows(database)
        if len(rows) >= count:
            return rows
        await asyncio.sleep(0.004)
    return rows


def make_runtime(tmp_path: Path, *, settings: Settings | None = None, **kwargs: Any) -> Runtime:
    """Build a Runtime with deterministic clock/ids and a temp base directory."""
    return Runtime(
        settings if settings is not None else build_settings(tmp_path, **kwargs),
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
    )


# --------------------------------------------------------------------------- #
# Telegram fakes (P3-1b): no token, no socket, no python-telegram-bot application
# --------------------------------------------------------------------------- #


class FakeTransport:
    """A ``TelegramTransport`` stand-in that records the lifecycle instead of polling.

    Args:
        fail_start: exception raised by :meth:`start` (a failed-start rollback test).
        fail_stop: exception raised by :meth:`stop` (a shutdown-resilience test).
        runtime: the runtime whose state is sampled inside :meth:`stop`, so a test can
            prove the transport is stopped **before** the Studio client, the bus and the
            database close.

    Inputs: ``start``/``stop`` calls. Outputs: ``started``/``stopped`` counters,
    ``poller`` and the ``observed_at_stop`` sample.
    Failure modes: only the injected failures.
    """

    def __init__(
        self,
        *,
        fail_start: BaseException | None = None,
        fail_stop: BaseException | None = None,
        runtime: Runtime | None = None,
        sender: object | None = None,
        limiter: Any = None,
    ) -> None:
        """Create the fake transport. Failure modes: none."""
        self.poller = POLL_STOPPED
        self.started = 0
        self.stopped = 0
        self.fail_start = fail_start
        self.fail_stop = fail_stop
        self.runtime = runtime
        # P5-8c: optional Bot API surface and limiter, discovered by the runtime's
        # lazy bot proxy and uploader wiring exactly like the real TelegramBot.
        self.sender = sender
        self.limiter = limiter
        self.observed_at_stop: dict[str, Any] | None = None

    async def start(self) -> None:
        """Record one start and move to ``running``, or raise the injected failure."""
        self.started += 1
        if self.fail_start is not None:
            raise self.fail_start
        self.poller = POLL_RUNNING

    async def stop(self) -> None:
        """Record one stop, sampling the runtime's state, or raise the injected failure."""
        self.stopped += 1
        if self.runtime is not None:
            self.observed_at_stop = {
                "bus": self.runtime.bus,
                "db": self.runtime.db,
                "telegram": self.runtime.telegram,
                # P3-4b: the Studio client must still be open here, because the
                # transport is stopped before it is closed.
                "studio_client": self.runtime.studio_client,
                "studio_client_closed": getattr(self.runtime.studio_client, "closed", None),
                "studio_chat": self.runtime.studio_chat,
                "sessions": self.runtime.sessions,
            }
        self.poller = POLL_STOPPED
        if self.fail_stop is not None:
            raise self.fail_stop


class RecordingFactory:
    """A ``TelegramFactory`` that records its arguments and returns one transport.

    Args:
        transport: the instance to hand back (built by the test, so it can be
            inspected afterwards).
        fail: exception raised instead of returning (a construction-failure test).

    Inputs: the factory call. Outputs: ``calls``, ``settings``, ``health``, ``ids``,
    ``clock`` and (P3-4b) ``chat``, ``sessions``, ``persona_slug``, ``chat_limits``.
    Failure modes: only the injected failure.
    """

    def __init__(
        self, transport: FakeTransport | Any, *, fail: BaseException | None = None
    ) -> None:
        """Create the factory. Failure modes: none."""
        self.transport = transport
        self.fail = fail
        self.calls = 0
        self.settings: TelegramSettings | None = None
        self.health: Any = None
        self.ids: Any = None
        self.clock: Any = None
        self.chat: Any = None
        self.sessions: Any = None
        self.persona_slug: str | None = None
        self.chat_limits: ChatLimits | None = None
        self.approvals: Any = None
        self.questions: Any = None
        self.card_lookup: Any = None
        self.audit: Any = None

    def __call__(
        self,
        settings: TelegramSettings,
        *,
        health: Any,
        ids: Any,
        clock: Any,
        chat: Any = None,
        sessions: Any = None,
        persona_slug: str = "assistant",
        chat_limits: ChatLimits | None = None,
        approvals: Any = None,
        questions: Any = None,
        card_lookup: Any = None,
        audit: Any = None,
    ) -> Any:
        """Record the wiring and return the transport (or raise the injected error)."""
        self.calls += 1
        self.settings = settings
        self.health = health
        self.ids = ids
        self.clock = clock
        self.chat = chat
        self.sessions = sessions
        self.persona_slug = persona_slug
        self.chat_limits = chat_limits
        self.approvals = approvals
        self.questions = questions
        self.card_lookup = card_lookup
        self.audit = audit
        if self.fail is not None:
            raise self.fail
        return self.transport


class FakeUpdater:
    """A minimal ``PollingUpdater`` for the real-bot test (records, never polls)."""

    def __init__(self) -> None:
        """Create the fake updater. Failure modes: none."""
        self.running = False
        self.start_calls = 0
        self.stop_calls = 0

    async def start_polling(self, **kwargs: Any) -> object:
        """Record the long-poll parameters and mark the updater running."""
        self.start_calls += 1
        self.running = True
        return object()

    async def stop(self) -> None:
        """Record one stop and mark the updater stopped."""
        self.stop_calls += 1
        self.running = False


class FakeApplication:
    """A minimal ``ApplicationLike`` for the real-bot test (no Bot API, no token).

    Args:
        fail_initialize: exception raised by :meth:`initialize`, which is how a real
            ``TelegramBot.start`` failure is produced without a network call.

    Failure modes: only the injected failure.
    """

    def __init__(
        self, *, fail_initialize: BaseException | None = None, bot: object | None = None
    ) -> None:
        """Create the fake application. Failure modes: none."""
        self.updater = FakeUpdater()
        self.bot = object() if bot is None else bot
        self.calls: list[str] = []
        self.handlers: list[tuple[Any, int]] = []
        self.error_handlers: list[Any] = []
        self.running = False
        self._fail_initialize = fail_initialize

    async def initialize(self) -> None:
        """Record ``initialize``, raising the injected failure if any."""
        self.calls.append("initialize")
        if self._fail_initialize is not None:
            raise self._fail_initialize

    async def start(self) -> None:
        """Record ``start`` and mark the application running."""
        self.calls.append("start")
        self.running = True

    async def stop(self) -> None:
        """Record ``stop`` and mark the application stopped."""
        self.calls.append("stop")
        self.running = False

    async def shutdown(self) -> None:
        """Record ``shutdown``."""
        self.calls.append("shutdown")

    def add_handler(self, handler: Any, group: int = 0) -> None:
        """Record one handler registration."""
        self.handlers.append((handler, group))

    def add_error_handler(self, callback: Any, block: bool = True) -> None:
        """Record the application-level error handler."""
        self.error_handlers.append(callback)


def real_bot_factory(
    captured: list[TelegramBot],
    *,
    fail_initialize: BaseException | None = None,
    bot: object | None = None,
) -> Any:
    """Build a factory returning a **real** ``TelegramBot`` over a fake application.

    The real transport is exercised (build, start, rollback, stop) while every Bot API
    call is recorded by :class:`FakeApplication`, so the token never leaves the
    process and no socket is opened.

    Args:
        captured: collects the built bot so the test can inspect its ``application``
            and ``state`` after a failure.
        fail_initialize: exception the fake application raises from ``initialize``.

    Returns:
        A callable with the :class:`~unsloth_remote.lifecycle.TelegramFactory` shape.
    """

    def _factory(
        settings: TelegramSettings,
        *,
        health: Any,
        ids: Any,
        clock: Any,
        chat: Any = None,
        sessions: Any = None,
        persona_slug: str = "assistant",
        chat_limits: ChatLimits | None = None,
        approvals: Any = None,
        questions: Any = None,
        card_lookup: Any = None,
        audit: Any = None,
    ) -> TelegramBot:
        def _application_factory(_settings: TelegramSettings) -> FakeApplication:
            return FakeApplication(fail_initialize=fail_initialize, bot=bot)

        instance = TelegramBot(
            settings,
            health=health,
            application_factory=_application_factory,
            ids=ids,
            clock=clock,
            chat=chat,
            sessions=sessions,
            persona_slug=persona_slug,
            chat_limits=chat_limits,
            approvals=approvals,
            questions=questions,
            card_lookup=card_lookup,
            audit=audit,
        )
        captured.append(instance)
        return instance

    return _factory


def log_records(tmp_path: Path) -> list[dict[str, Any]]:
    """Return every JSON record of the runtime's log file (``[]`` when it never opened)."""
    path = tmp_path / "logs" / "app.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# --------------------------------------------------------------------------- #
# Studio chat fakes (P3-4b): no httpx pool, no Studio route, no API key
# --------------------------------------------------------------------------- #


class FakeStudioClient:
    """A ``StudioClientPort`` stand-in that records the close instead of opening a pool.

    Args:
        fail_aclose: exception raised by :meth:`aclose` (a shutdown-resilience test).
        runtime: the runtime whose state is sampled inside :meth:`aclose`, so a test can
            prove the client is closed **after** the transport stopped and **before**
            the bus and the database close.

    Inputs: ``aclose`` calls. Outputs: ``closed``, ``close_calls`` and the
    ``observed_at_close`` sample. Failure modes: only the injected failure.
    """

    def __init__(
        self,
        *,
        fail_aclose: BaseException | None = None,
        runtime: Runtime | None = None,
    ) -> None:
        """Create the fake client. Failure modes: none."""
        self.closed = False
        self.close_calls = 0
        self.fail_aclose = fail_aclose
        self.runtime = runtime
        self.observed_at_close: dict[str, Any] | None = None

    async def aclose(self) -> None:
        """Record one close, sampling the runtime's state, or raise the injected failure."""
        self.close_calls += 1
        if self.runtime is not None:
            self.observed_at_close = {
                "telegram": self.runtime.telegram,
                "bus": self.runtime.bus,
                "db": self.runtime.db,
                "studio_client": self.runtime.studio_client,
                "studio_chat": self.runtime.studio_chat,
                "sessions": self.runtime.sessions,
            }
        self.closed = True
        if self.fail_aclose is not None:
            raise self.fail_aclose


class FakeChat:
    """A ``StudioChatClient`` stand-in: answers one canned completion (P3-4b).

    Inputs: ``complete``/``stream``/``cancel``/``loaded_models`` calls.
    Outputs: ``requests`` and ``origins`` recorded by :meth:`complete`; a canned
    :class:`~unsloth_remote.ports.ChatResult`.
    Failure modes: :meth:`stream` raises, because streaming is P3-5 and must not be
    silently faked here.
    """

    def __init__(self) -> None:
        """Create the fake chat. Failure modes: none."""
        self.requests: list[ChatRequest] = []
        self.origins: list[Any] = []

    async def complete(self, req: ChatRequest, *, origin: Any) -> ChatResult:
        """Record the request and return a canned answer."""
        self.requests.append(req)
        self.origins.append(origin)
        return ChatResult(
            content="canned answer",
            finish_reason="stop",
            usage=None,
            model_id=req.model_id,
            monitor_id=None,
            created_id=None,
        )

    def stream(self, req: ChatRequest, *, origin: Any) -> Any:
        """Refuse: streaming is P3-5, so this wiring must not pretend to support it."""
        raise AssertionError("streaming is P3-5, not P3-4b")

    async def cancel(self, thread_id: str) -> None:
        """Accept a cancel request for a thread; nothing is in flight here."""
        return None

    async def loaded_models(self) -> tuple[LoadedModel, ...]:
        """Report no resident model (the fake never touches Studio)."""
        return ()


class RecordingStudioClientFactory:
    """A ``StudioClientFactory`` that records its argument and returns one fake client.

    Args:
        client: the instance to hand back; a fresh :class:`FakeStudioClient` when
            omitted.
        fail: exception raised instead of returning (a construction-failure test).

    Inputs: the factory call. Outputs: ``calls``, ``settings`` and ``client``.
    Failure modes: only the injected failure.
    """

    def __init__(
        self, client: FakeStudioClient | None = None, *, fail: BaseException | None = None
    ) -> None:
        """Create the factory. Failure modes: none."""
        self.client = client if client is not None else FakeStudioClient()
        self.fail = fail
        self.calls = 0
        self.settings: StudioSettings | None = None

    def __call__(self, settings: StudioSettings) -> FakeStudioClient:
        """Record the settings and return the client (or raise the injected error)."""
        self.calls += 1
        self.settings = settings
        if self.fail is not None:
            raise self.fail
        return self.client


class RecordingStudioChatFactory:
    """A ``StudioChatFactory`` that records its arguments and returns one fake chat.

    Args:
        chat: the instance to hand back; a fresh :class:`FakeChat` when omitted.
        fail: exception raised instead of returning (a construction-failure test).

    Inputs: the factory call. Outputs: ``calls``, ``client``, ``settings`` and ``chat``.
    Failure modes: only the injected failure.
    """

    def __init__(self, chat: FakeChat | None = None, *, fail: BaseException | None = None) -> None:
        """Create the factory. Failure modes: none."""
        self.chat = chat if chat is not None else FakeChat()
        self.fail = fail
        self.calls = 0
        self.client: Any = None
        self.settings: StudioSettings | None = None

    def __call__(self, client: Any, settings: StudioSettings) -> FakeChat:
        """Record the client and settings, then return the chat (or raise)."""
        self.calls += 1
        self.client = client
        self.settings = settings
        if self.fail is not None:
            raise self.fail
        return self.chat


class FakeSessionRepository:
    """A ``SessionRepositoryPort`` stand-in: records every delegated call.

    The two ``bool``-returning methods answer ``False`` on purpose: that is the
    repository's real shape, so a test can prove :class:`SessionStoreAdapter` drops the
    value instead of forwarding it to a caller that expects ``None``.
    """

    def __init__(self) -> None:
        """Create the fake repository with one session and one message row."""
        self.calls: list[str] = []
        self.record = SessionRecord(
            session_id="ses_test",
            chat_id=TELEGRAM_OWNER_CHAT_ID,
            thread_id=0,
            persona_id=None,
            studio_thread_id=None,
            state="active",
            message_count=0,
            created_at=START,
            last_used_at=START,
        )
        self.message = MessageRecord(
            message_id="msg_test",
            session_id="ses_test",
            role="user",
            content="hello",
            content_chars=5,
            artifact_ids=(),
            model_id=None,
            studio_monitor_id=None,
            tokens_in=None,
            tokens_out=None,
            telegram_message_id=None,
            created_at=START,
        )

    async def get_or_create(self, key: SessionKey) -> SessionRecord:
        """Record the call and return the canned session."""
        self.calls.append("get_or_create")
        return self.record

    async def bind_persona(self, session_id: str, persona_slug: str) -> bool:
        """Record the call and answer ``False`` (the repository's ``bool`` shape)."""
        self.calls.append("bind_persona")
        return False

    async def append_message(self, msg: MessageRecord) -> None:
        """Record the call."""
        self.calls.append("append_message")

    async def history(self, session_id: str, limit: int) -> tuple[MessageRecord, ...]:
        """Record the call and return the canned message."""
        self.calls.append("history")
        return (self.message,)

    async def reset(self, session_id: str) -> bool:
        """Record the call and answer ``False`` (the repository's ``bool`` shape)."""
        self.calls.append("reset")
        return False


@dataclass
class ChatWiring:
    """The collaborators a P3-4b wiring test needs to inspect afterwards."""

    runtime: Runtime
    client_factory: RecordingStudioClientFactory
    chat_factory: RecordingStudioChatFactory
    telegram_factory: RecordingFactory
    transport: FakeTransport


def make_chat_runtime(
    tmp_path: Path,
    *,
    settings: Settings | None = None,
    client_factory: RecordingStudioClientFactory | None = None,
    chat_factory: RecordingStudioChatFactory | None = None,
    transport: FakeTransport | None = None,
) -> ChatWiring:
    """Build an enabled-Telegram runtime whose Studio and Telegram factories are fakes.

    Returns:
        The :class:`ChatWiring` bundle. The fake client and transport sample the runtime
        inside their own ``aclose``/``stop``, so the shutdown order is proven without
        patching.

    Failure modes: none — nothing here opens a socket, reads a credential or makes a
    request; the factories are the only seams.
    """
    snapshot = settings if settings is not None else build_settings(tmp_path, telegram_enabled=True)
    fake_client = client_factory.client if client_factory is not None else FakeStudioClient()
    if client_factory is None:
        client_factory = RecordingStudioClientFactory(fake_client)
    if chat_factory is None:
        chat_factory = RecordingStudioChatFactory()
    fake_transport = transport if transport is not None else FakeTransport()
    telegram_factory = RecordingFactory(fake_transport)
    runtime = Runtime(
        snapshot,
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        telegram_factory=telegram_factory,
        studio_client_factory=client_factory,
        studio_chat_factory=chat_factory,
    )
    fake_client.runtime = runtime
    fake_transport.runtime = runtime
    return ChatWiring(
        runtime=runtime,
        client_factory=client_factory,
        chat_factory=chat_factory,
        telegram_factory=telegram_factory,
        transport=fake_transport,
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
            "audit",
            "config",
            "events",
            "logging",
            "storage",
        ]
        assert all(component.status is ComponentStatus.ok for component in snapshot.components)
        assert snapshot.started_at == START
        assert runtime.snapshot().ready is True
        # P3-1b: a disabled transport registers no component, records no step and is
        # never reported `down` (§4.7: an unregistered component has no verdict).
        assert snapshot.component(TELEGRAM_COMPONENT) is None
        assert runtime.telegram is None
        assert runtime.telegram_state == TELEGRAM_DISABLED
        assert runtime.telegram_health() is None
        assert runtime.health_summary()["steps"] == [step.value for step in STARTUP_ORDER]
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


async def _seed_pending_approval_and_question(
    tmp_path: Path, settings: Settings
) -> tuple[str, str]:
    """Seed one pending approval and one pending question; return their ids."""
    clock = ManualClock(START)
    ids = SequenceIdGenerator()
    database = await Database.open(settings, clock=clock, ids=ids, cwd=tmp_path)
    try:
        approval = await database.approvals.create(
            action_fingerprint="f" * 64,
            action="Rotate the gateway token",
            summary="Emergency revocation must cancel this pending approval.",
            details=None,
            risk="high",
            owner_chat_id=TELEGRAM_OWNER_CHAT_ID,
            card_sha256="c" * 64,
            card_chars=60,
            now=clock.epoch(),
            ttl_s=900,
            replay_window_s=300,
            max_joiners=8,
            card_state="sent",
        )
        assert approval.record is not None
        # These rows represent cards already delivered to Telegram before the restart;
        # attach a message id (TM-87) so rehydration keeps them pending.
        assert await database.approvals.attach_card(
            approval.record.approval_id, telegram_message_id=7001
        )
        question = await database.questions.create(
            question="Continue the old run?",
            options=None,
            allow_free_text=True,
            owner_chat_id=TELEGRAM_OWNER_CHAT_ID,
            card_sha256="d" * 64,
            card_chars=40,
            now=clock.epoch(),
            ttl_s=900,
            card_state="sent",
        )
        assert await database.questions.attach_card(question.question_id, telegram_message_id=7002)
        return approval.record.approval_id, question.question_id
    finally:
        await database.aclose(checkpoint=False)


async def test_startup_revocation_audits_each_expired_record_and_token_once(
    tmp_path: Path,
) -> None:
    """``rotation_grace_s = 0`` audits every expired record once plus token_revoked."""
    settings = build_settings(tmp_path, rotation_grace_s=0, telegram_enabled=True)
    approval_id, question_id = await _seed_pending_approval_and_question(tmp_path, settings)
    wiring = make_chat_runtime(tmp_path, settings=settings)
    runtime = wiring.runtime

    await runtime.start()
    try:
        database = runtime.db
        assert database is not None
        rows = await all_audit_rows(database)
        approval_rows = [
            row for row in rows if row.event == APPROVAL_EXPIRED and row.approval_id == approval_id
        ]
        question_rows = [
            row for row in rows if row.event == QUESTION_EXPIRED and row.question_id == question_id
        ]
        token_rows = [row for row in rows if row.event == "gateway.token_revoked"]
        assert len(approval_rows) == 1
        assert len(question_rows) == 1
        assert len(token_rows) == 1
        assert len(rows) == 3
        approval_row = approval_rows[0]
        assert approval_row.decision == "expired"
        assert approval_row.outcome is Outcome.ok
        assert approval_row.approval_id == approval_id
        assert approval_row.question_id is None
        question_row = question_rows[0]
        assert question_row.decision == "expired"
        assert question_row.outcome is Outcome.ok
        assert question_row.question_id == question_id
        assert question_row.approval_id is None
        token_row = token_rows[0]
        assert token_row.outcome is Outcome.ok
        assert token_row.token_id == token_id(GATEWAY_TOKEN)
        # Ids only: no token value and no record body reaches the audit.
        audit_repr = repr(rows)
        assert GATEWAY_TOKEN not in audit_repr
        assert TELEGRAM_TOKEN not in audit_repr
        assert STUDIO_KEY not in audit_repr
        assert "Rotate the gateway token" not in audit_repr
        assert "Continue the old run?" not in audit_repr

        journal = runtime.journal
        assert journal is not None
        await journal.drain(2.0)
        journal_rows = await journal.tail(limit=20)
        token_events = [row for row in journal_rows if row.name == "gateway.token.revoked"]
        assert len(token_events) == 1
        payload = json.loads(token_events[0].payload_json)
        assert payload["old_token_id"] == token_id(GATEWAY_TOKEN)
        assert payload["expired_records"] == 2
        assert GATEWAY_TOKEN not in token_events[0].payload_json

        # The later service revoke/rehydrate sees no pending rows: no double audit.
        approvals = runtime.approval_service
        questions = runtime.question_service
        assert approvals is not None
        assert questions is not None
        assert await approvals.revoke() == 0
        assert await questions.revoke() == 0
        after = await all_audit_rows(database)
        assert len(after) == 3

        logs = (tmp_path / "logs" / "app.jsonl").read_text(encoding="utf-8")
        for secret in (GATEWAY_TOKEN, TELEGRAM_TOKEN, STUDIO_KEY):
            assert secret not in logs
    finally:
        await runtime.stop()


async def test_startup_revocation_audit_precedes_the_telegram_listener(
    tmp_path: Path,
) -> None:
    """Records are expired and audited before the transport can answer anything."""
    settings = build_settings(tmp_path, rotation_grace_s=0, telegram_enabled=True)
    approval_id, question_id = await _seed_pending_approval_and_question(tmp_path, settings)
    observed: list[tuple[int, int, int]] = []

    class AuditProbeTransport(FakeTransport):
        async def start(self) -> None:
            runtime = self.runtime
            assert runtime is not None and runtime.db is not None
            rows = await all_audit_rows(runtime.db)
            pending_approvals = await runtime.db.approvals.count_pending()
            pending_questions = await runtime.db.questions.count_pending()
            observed.append((len(rows), pending_approvals, pending_questions))
            await super().start()

    wiring = make_chat_runtime(tmp_path, settings=settings, transport=AuditProbeTransport())
    runtime = wiring.runtime
    await runtime.start()
    try:
        assert observed == [(3, 0, 0)]
        assert runtime.steps.index(LifecycleStep.RECONCILE) < runtime.steps.index(
            LifecycleStep.EVENTS
        )
        assert runtime.steps.index(LifecycleStep.EVENTS) < runtime.steps.index(
            LifecycleStep.TELEGRAM
        )
        database = runtime.db
        assert database is not None
        approval_row = await database.approvals.get_row(approval_id)
        question_row = await database.questions.get_row(question_id)
        assert approval_row is not None and approval_row.state == "expired"
        assert question_row is not None and question_row.state == "expired"
    finally:
        await runtime.stop()


async def test_startup_revocation_audit_rolls_back_when_the_audit_append_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unaudited revocation fails startup closed and rolls every subsystem back."""
    settings = build_settings(tmp_path, rotation_grace_s=0, telegram_enabled=True)
    await _seed_pending_approval_and_question(tmp_path, settings)

    async def failing_write(self: AuditTrail, **_kwargs: Any) -> None:
        raise AuditAppendError("forced audit failure")

    monkeypatch.setattr(AuditTrail, "write", failing_write)
    wiring = make_chat_runtime(tmp_path, settings=settings)
    runtime = wiring.runtime
    with pytest.raises(AuditAppendError):
        await runtime.start()

    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.steps[-1] is LifecycleStep.ROLLBACK
    assert LifecycleStep.TELEGRAM not in runtime.steps
    assert runtime.db is None
    assert runtime.bus is None
    assert runtime.log_setup is None
    assert wiring.transport.started == 0
    await asyncio.sleep(0)
    assert "events-journal" not in {task.get_name() for task in asyncio.all_tasks()}


async def test_a_grace_window_does_not_write_startup_revocation_audit(tmp_path: Path) -> None:
    """With the default grace the pending records remain and no revocation is audited."""
    settings = build_settings(tmp_path, rotation_grace_s=600, telegram_enabled=True)
    approval_id, question_id = await _seed_pending_approval_and_question(tmp_path, settings)
    wiring = make_chat_runtime(tmp_path, settings=settings)
    runtime = wiring.runtime
    await runtime.start()
    try:
        database = runtime.db
        assert database is not None
        rows = await all_audit_rows(database)
        assert [row for row in rows if row.event == APPROVAL_EXPIRED] == []
        assert [row for row in rows if row.event == QUESTION_EXPIRED] == []
        assert [row for row in rows if row.event == "gateway.token_revoked"] == []
        approval_row = await database.approvals.get_row(approval_id)
        question_row = await database.questions.get_row(question_id)
        assert approval_row is not None and approval_row.state == "pending"
        assert question_row is not None and question_row.state == "pending"
        journal = runtime.journal
        assert journal is not None
        await journal.drain(2.0)
        assert [
            row for row in await journal.tail(limit=20) if row.name == "gateway.token.revoked"
        ] == []
    finally:
        await runtime.stop()


# --------------------------------------------------------------------------- #
# Audit exporter and gateway audit sink wiring (P8-2-B1b/B2b)
# --------------------------------------------------------------------------- #


async def test_audit_exporter_starts_health_reports_and_stops_cleanly(tmp_path: Path) -> None:
    """The exporter starts after events, exposes health and leaves no orphan task."""
    settings = build_settings(tmp_path, audit_dir=tmp_path / "audit")
    runtime = make_runtime(tmp_path, settings=settings)
    await runtime.start()
    try:
        exporter = runtime.audit_exporter
        assert isinstance(exporter, AuditExporter)
        health = runtime.audit_health()
        assert health is not None
        assert health.degraded is False
        assert health.reason_code is None
        assert health.rows_written == 0
        assert health.export_backlog == 0
        assert exporter.writable is True

        snapshot = await runtime.health()
        assert snapshot.ready is True
        assert snapshot.status is ComponentStatus.ok
        component = snapshot.component(AUDIT_COMPONENT)
        assert component is not None
        assert component.required is False
        assert component.status is ComponentStatus.ok
        assert component.error_code is None

        names = {task.get_name() for task in asyncio.all_tasks()}
        assert "unsloth-audit-exporter" in names
        assert "gateway-audit-sink" in names
        audit_path = tmp_path / "audit" / audit_file_name(START.date())
        assert audit_path.exists()
    finally:
        await runtime.stop()

    assert runtime.audit_exporter is None
    assert runtime.audit_health() is None
    await asyncio.sleep(0)
    names = {task.get_name() for task in asyncio.all_tasks()}
    assert "unsloth-audit-exporter" not in names
    assert "gateway-audit-sink" not in names
    await runtime.stop()  # idempotent


async def test_an_unwritable_audit_dir_degrades_and_never_blocks_readiness(tmp_path: Path) -> None:
    """A blocked audit directory degrades the optional audit component, not startup."""
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    settings = build_settings(tmp_path, audit_dir=blocked / "audit")
    runtime = make_runtime(tmp_path, settings=settings)
    await runtime.start()
    try:
        health = runtime.audit_health()
        assert health is not None
        assert health.degraded is True
        assert health.reason_code == AUDIT_REASON_DIR_UNWRITABLE

        snapshot = await runtime.health()
        assert snapshot.ready is True
        component = snapshot.component(AUDIT_COMPONENT)
        assert component is not None
        assert component.required is False
        assert component.status is ComponentStatus.degraded
        assert component.error_code == AUDIT_REASON_DIR_UNWRITABLE
        # Optional: the process serves and its required aggregate stays ok.
        assert snapshot.status is ComponentStatus.ok
    finally:
        await runtime.stop()
    await asyncio.sleep(0)
    names = {task.get_name() for task in asyncio.all_tasks()}
    assert "unsloth-audit-exporter" not in names
    assert "gateway-audit-sink" not in names


async def test_gateway_audit_hook_persists_auth_call_rotation_and_revocation_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gateway hook maps ids/enums/digests to tier-1 rows and the JSONL export."""
    wiring = make_gateway_runtime(tmp_path, monkeypatch)
    runtime = wiring.runtime
    await runtime.start()
    old_id = token_id(GATEWAY_TOKEN)
    new_id = token_id(ROTATED_GATEWAY_TOKEN)
    wrong_id = token_id("urg_" + "z" * 43)
    notification_id = "ntf_" + "1" * 16
    approval_id = "apr_" + "2" * 16
    try:
        gateway = wiring.gateways[0]
        hook = gateway.audit
        assert callable(hook)

        hook(
            "gateway.auth_failed",
            {"token_id": wrong_id, "peer": "127.0.0.1", "reason": "mismatch"},
        )
        hook(
            "gateway.call.audited",
            {
                "tool": "notify_user",
                "token_id": old_id,
                "outcome": "ok",
                "error_code": None,
                "args_digest": "9" * 64,
                "latency_ms": 12,
                "notification_id": notification_id,
                "join_count": 0,
            },
        )
        hook(
            "gateway.call.audited",
            {
                "tool": "request_approval",
                "token_id": old_id,
                "outcome": "rejected",
                "error_code": "invalid_argument",
                "args_digest": "8" * 64,
                "latency_ms": 3,
                "approval_id": approval_id,
            },
        )
        hook(
            "gateway.token_rotated",
            {"old_token_id": old_id, "new_token_id": new_id, "rotation_grace_s": 600},
        )
        hook("gateway.token_revoked", {"old_token_id": old_id, "new_token_id": new_id})
        hook("gateway.auth_ok", {"token_id": old_id, "peer": "127.0.0.1", "reason": "ok"})

        database = runtime.db
        assert database is not None
        rows = await wait_for_audit_rows(database, 5)
        assert len(rows) == 5
        by_event: dict[str, list[AuditRecord]] = {}
        for row in rows:
            by_event.setdefault(row.event, []).append(row)
        assert set(by_event) == {
            "gateway.auth_failed",
            "gateway.call.audited",
            "gateway.token_rotated",
            "gateway.token_revoked",
        }

        failed = by_event["gateway.auth_failed"][0]
        assert failed.token_id == wrong_id
        assert failed.outcome is Outcome.rejected
        assert failed.error_code == "unauthorized"
        assert failed.severity == "warning"
        assert failed.origin_module == "mcp"

        calls = by_event["gateway.call.audited"]
        accepted = [row for row in calls if row.tool == "notify_user"][0]
        assert accepted.token_id == old_id
        assert accepted.outcome is Outcome.ok
        assert accepted.error_code is None
        assert accepted.args_digest == "9" * 64
        assert accepted.latency_ms == 12
        assert accepted.notification_id == notification_id
        assert accepted.severity == "info"
        assert accepted.origin_module == "mcp"
        rejected = [row for row in calls if row.tool == "request_approval"][0]
        assert rejected.outcome is Outcome.rejected
        assert rejected.error_code == "invalid_argument"
        assert rejected.approval_id == approval_id
        assert rejected.severity == "warning"

        rotated = by_event["gateway.token_rotated"][0]
        assert rotated.token_id == old_id
        assert rotated.outcome is Outcome.ok
        revoked = by_event["gateway.token_revoked"][0]
        assert revoked.token_id == old_id
        assert revoked.outcome is Outcome.ok

        blob = repr(rows)
        for secret in (GATEWAY_TOKEN, ROTATED_GATEWAY_TOKEN, TELEGRAM_TOKEN, STUDIO_KEY):
            assert secret not in blob
        assert str(tmp_path) not in blob
        assert "127.0.0.1" not in blob
        assert "mismatch" not in blob
    finally:
        await runtime.stop()

    exported = tmp_path / "logs" / audit_file_name(START.date())
    lines = [json.loads(line) for line in exported.read_text(encoding="utf-8").splitlines() if line]
    assert len(lines) == 5
    assert {line["event"] for line in lines} == {
        "gateway.auth_failed",
        "gateway.call.audited",
        "gateway.token_rotated",
        "gateway.token_revoked",
    }
    text = exported.read_text(encoding="utf-8")
    for secret in (GATEWAY_TOKEN, ROTATED_GATEWAY_TOKEN, TELEGRAM_TOKEN, STUDIO_KEY):
        assert secret not in text
    assert "notify_user body" not in text
    for line in lines:
        assert set(line) == {
            "audit_id",
            "ts_ms",
            "event",
            "severity",
            "origin_module",
            "corr_id",
            "tool",
            "token_id",
            "mcp_session_id",
            "task_id",
            "approval_id",
            "question_id",
            "notification_id",
            "artifact_id",
            "send_id",
            "decision",
            "decided_by",
            "outcome",
            "error_code",
            "latency_ms",
            "args_digest",
            "sha256",
            "size_bytes",
            "schema_version",
        }


async def test_gateway_audit_hook_persists_artifact_ids_digest_and_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``send_workspace_file`` rows carry artifact/send/notification ids, sha256, size."""
    wiring = make_gateway_runtime(tmp_path, monkeypatch)
    runtime = wiring.runtime
    await runtime.start()
    artifact_id = "art_" + "a" * 22
    send_id = "snd_" + "3" * 16
    notification_id = "ntf_" + "4" * 16
    digest = "f" * 64
    try:
        hook = wiring.gateways[0].audit
        hook(
            "gateway.call.audited",
            {
                "tool": "send_workspace_file",
                "token_id": token_id(GATEWAY_TOKEN),
                "outcome": "ok",
                "error_code": None,
                "args_digest": "c" * 64,
                "latency_ms": 7,
                "artifact_id": artifact_id,
                "send_id": send_id,
                "notification_id": notification_id,
                "sha256": digest,
                "size_bytes": 2048,
            },
        )
        hook(
            "gateway.call.audited",
            {
                "tool": "send_file",
                "token_id": token_id(GATEWAY_TOKEN),
                "outcome": "rejected",
                "error_code": "artifact_missing",
                "args_digest": "d" * 64,
                "latency_ms": 2,
                "artifact_id": "/etc/passwd",
                "send_id": "../secret",
                "notification_id": GATEWAY_TOKEN,
                "sha256": "not-a-digest",
                "size_bytes": -1,
            },
        )
        database = runtime.db
        assert database is not None
        rows = await wait_for_audit_rows(database, 2)
        assert len(rows) == 2
        valid = [row for row in rows if row.tool == "send_workspace_file"][0]
        assert valid.artifact_id == artifact_id
        assert valid.send_id == send_id
        assert valid.notification_id == notification_id
        assert valid.sha256 == digest
        assert valid.size_bytes == 2048
        assert valid.args_digest == "c" * 64
        assert valid.latency_ms == 7
        assert valid.outcome is Outcome.ok

        rejected = [row for row in rows if row.tool == "send_file"][0]
        assert rejected.outcome is Outcome.rejected
        assert rejected.error_code == "artifact_missing"
        assert rejected.artifact_id is None
        assert rejected.send_id is None
        assert rejected.notification_id is None
        assert rejected.sha256 is None
        assert rejected.size_bytes is None

        blob = repr(rows)
        for forbidden in (GATEWAY_TOKEN, TELEGRAM_TOKEN, STUDIO_KEY, "/etc/passwd", "../secret"):
            assert forbidden not in blob
    finally:
        await runtime.stop()

    exported = tmp_path / "logs" / audit_file_name(START.date())
    text = exported.read_text(encoding="utf-8")
    for forbidden in (GATEWAY_TOKEN, TELEGRAM_TOKEN, STUDIO_KEY, "/etc/passwd", "../secret"):
        assert forbidden not in text
    lines = [json.loads(line) for line in text.splitlines() if line]
    valid_line = [line for line in lines if line["tool"] == "send_workspace_file"][0]
    assert valid_line["artifact_id"] == artifact_id
    assert valid_line["send_id"] == send_id
    assert valid_line["notification_id"] == notification_id
    assert valid_line["sha256"] == digest
    assert valid_line["size_bytes"] == 2048
    assert "filename" not in valid_line
    assert "path" not in valid_line
    rejected_line = [line for line in lines if line["tool"] == "send_file"][0]
    assert rejected_line["artifact_id"] is None
    assert rejected_line["send_id"] is None
    assert rejected_line["notification_id"] is None
    assert rejected_line["sha256"] is None
    assert rejected_line["size_bytes"] is None


async def test_gateway_audit_append_failure_never_breaks_the_hook_and_is_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing tier-1 append is logged as a class only and never escapes the hook."""

    async def failing_append(self: AuditExporter, _record: AuditRecord) -> None:
        raise RuntimeError(f"boom {GATEWAY_TOKEN} under {tmp_path}")

    monkeypatch.setattr(AuditExporter, "append", failing_append)
    wiring = make_gateway_runtime(tmp_path, monkeypatch)
    runtime = wiring.runtime
    await runtime.start()
    try:
        hook = wiring.gateways[0].audit
        hook(
            "gateway.call.audited",
            {
                "tool": "get_status",
                "token_id": token_id(GATEWAY_TOKEN),
                "outcome": "ok",
                "error_code": None,
                "args_digest": "a" * 64,
                "latency_ms": 1,
            },
        )
        failures: list[dict[str, Any]] = []
        gateway_failures: list[dict[str, Any]] = []
        for _ in range(250):
            failures = [
                record
                for record in log_records(tmp_path)
                if record.get("event") == "audit.gateway_append_failed"
            ]
            # The startup media.swept row also went through the failing append; the
            # gateway call's failure must be among the logged failures.
            gateway_failures = [
                record for record in failures if record.get("audit_event") == "gateway.call.audited"
            ]
            if gateway_failures:
                break
            await asyncio.sleep(0.004)
        assert failures
        assert gateway_failures
        assert gateway_failures[0].get("error_class") == "RuntimeError"
        text = (tmp_path / "logs" / "app.jsonl").read_text(encoding="utf-8")
        assert GATEWAY_TOKEN not in text
        assert str(tmp_path) not in text
        assert "boom" not in text
        assert runtime.audit_health() is not None
        assert runtime.audit_health().rows_written == 0
    finally:
        await runtime.stop()


async def test_audit_tier2_export_uses_the_configured_redactor(tmp_path: Path) -> None:
    """The exporter masks configured secret values and extra patterns, not the default."""
    plain_secret = "plainstudiokey0123456789"
    extra_secret = "CUSTOMSECRET-4242"
    settings = build_settings(
        tmp_path,
        audit_dir=tmp_path / "audit",
        studio_api_key=plain_secret,
        redaction_extra_patterns=[r"CUSTOMSECRET-[0-9]+"],
    )
    runtime = make_runtime(tmp_path, settings=settings)
    await runtime.start()
    try:
        exporter = runtime.audit_exporter
        database = runtime.db
        assert exporter is not None
        assert database is not None
        record = AuditRecord(
            audit_id=runtime.ids.new(IdKind.AUDIT),
            ts_ms=int(runtime.clock.now().timestamp() * 1000),
            event="gateway.call.audited",
            severity="info",
            origin_module="mcp",
            corr_id=None,
            tool=plain_secret,
            token_id=None,
            mcp_session_id=None,
            task_id=None,
            approval_id=None,
            question_id=None,
            notification_id=extra_secret,
            artifact_id=None,
            send_id=None,
            decision=None,
            decided_by=None,
            outcome=Outcome.ok,
            error_code=None,
            latency_ms=1,
            args_digest="a" * 64,
            sha256=None,
            size_bytes=None,
            schema_version=database.schema_version,
        )
        await exporter.append(record)
    finally:
        await runtime.stop()

    exported = tmp_path / "audit" / audit_file_name(START.date())
    text = exported.read_text(encoding="utf-8")
    assert plain_secret not in text
    assert extra_secret not in text
    lines = [json.loads(line) for line in text.splitlines() if line]
    row = [line for line in lines if line["audit_id"] == record.audit_id][0]
    assert row["tool"] == "***"
    assert row["notification_id"] == "***"
    logs = (tmp_path / "logs" / "app.jsonl").read_text(encoding="utf-8")
    assert plain_secret not in logs
    assert extra_secret not in logs


async def test_audit_stops_after_bus_drain_and_before_storage_close_with_final_flush(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shutdown order: bus drain -> sink drain -> exporter flush/fsync -> storage close."""
    wiring = make_gateway_runtime(tmp_path, monkeypatch)
    runtime = wiring.runtime
    await runtime.start()
    order: list[str] = []

    original_bus_drain = EventBus.drain
    original_sink_stop = lifecycle_module._GatewayAuditSink.stop
    original_exporter_stop = AuditExporter.stop
    original_aclose = Database.aclose

    async def spy_bus_drain(self: EventBus, timeout_s: float) -> None:
        order.append("bus_drain")
        await original_bus_drain(self, timeout_s)

    async def spy_sink_stop(self: Any) -> None:
        order.append("audit_sink_stop")
        await original_sink_stop(self)

    async def spy_exporter_stop(self: AuditExporter) -> None:
        order.append("audit_exporter_stop")
        await original_exporter_stop(self)

    async def spy_aclose(self: Database, *args: Any, **kwargs: Any) -> Any:
        order.append("storage_close")
        return await original_aclose(self, *args, **kwargs)

    monkeypatch.setattr(EventBus, "drain", spy_bus_drain)
    monkeypatch.setattr(lifecycle_module._GatewayAuditSink, "stop", spy_sink_stop)
    monkeypatch.setattr(AuditExporter, "stop", spy_exporter_stop)
    monkeypatch.setattr(Database, "aclose", spy_aclose)

    hook = wiring.gateways[0].audit
    hook(
        "gateway.call.audited",
        {
            "tool": "get_status",
            "token_id": token_id(GATEWAY_TOKEN),
            "outcome": "ok",
            "error_code": None,
            "args_digest": "b" * 64,
            "latency_ms": 1,
        },
    )
    await runtime.stop()

    assert order.index("bus_drain") < order.index("audit_sink_stop")
    assert order.index("audit_sink_stop") < order.index("audit_exporter_stop")
    assert order.index("audit_exporter_stop") < order.index("storage_close")
    assert runtime.audit_exporter is None
    assert runtime.audit_health() is None

    reopened = await Database.open(
        runtime.settings,
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
    )
    try:
        rows = await all_audit_rows(reopened)
        assert any(row.event == "gateway.call.audited" and row.tool == "get_status" for row in rows)
    finally:
        await reopened.aclose()

    exported = tmp_path / "logs" / audit_file_name(START.date())
    lines = [json.loads(line) for line in exported.read_text(encoding="utf-8").splitlines() if line]
    assert any(
        line["event"] == "gateway.call.audited" and line["tool"] == "get_status" for line in lines
    )


async def test_audit_exporter_and_sink_stop_on_startup_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rolled-back start stops both audit tasks, drops health and closes the file."""
    wiring = make_gateway_runtime(tmp_path, monkeypatch, fail_start=GatewayBindError(8790))
    runtime = wiring.runtime
    with pytest.raises(GatewayBindError):
        await runtime.start()

    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.audit_exporter is None
    assert runtime.audit_health() is None
    assert runtime.db is None
    await asyncio.sleep(0)
    names = {task.get_name() for task in asyncio.all_tasks()}
    assert "unsloth-audit-exporter" not in names
    assert "gateway-audit-sink" not in names
    steps = runtime.steps
    await runtime.stop()
    assert runtime.steps == steps
    audit_path = tmp_path / "logs" / audit_file_name(START.date())
    if audit_path.exists():
        audit_path.rename(audit_path.with_suffix(".closed"))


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
# Telegram transport wiring (P3-1b)
# --------------------------------------------------------------------------- #


def make_telegram_runtime(
    tmp_path: Path,
    *,
    settings: Settings | None = None,
    transport: FakeTransport | None = None,
) -> tuple[Runtime, FakeTransport, RecordingFactory]:
    """Build an enabled-Telegram runtime over a fake transport and its factory.

    Returns:
        ``(runtime, transport, factory)`` — the transport samples the runtime inside
        its own ``stop``, so a test can prove the shutdown order without patching.
    """
    snapshot = settings if settings is not None else build_settings(tmp_path, telegram_enabled=True)
    fake = transport if transport is not None else FakeTransport()
    factory = RecordingFactory(fake)
    runtime = Runtime(
        snapshot,
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        telegram_factory=factory,
    )
    fake.runtime = runtime
    return runtime, fake, factory


async def test_telegram_is_started_between_health_and_ready(tmp_path: Path) -> None:
    """The transport step lands after ``health`` and before ``ready`` (P3-1b)."""
    runtime, transport, factory = make_telegram_runtime(tmp_path)
    await runtime.start()
    try:
        assert runtime.phase is RuntimePhase.RUNNING
        assert runtime.steps == STARTUP_ORDER_WITH_TELEGRAM
        assert runtime.steps.index(LifecycleStep.HEALTH) < runtime.steps.index(
            LifecycleStep.TELEGRAM
        )
        assert runtime.steps.index(LifecycleStep.TELEGRAM) < runtime.steps.index(
            LifecycleStep.READY
        )
        assert factory.calls == 1
        assert transport.started == 1
        assert runtime.telegram is transport
        assert runtime.telegram_state == POLL_RUNNING
    finally:
        await runtime.stop()


async def test_telegram_factory_receives_the_injected_collaborators(tmp_path: Path) -> None:
    """The composition root wires settings, health, ids, clock and the chat ports."""
    runtime, _transport, factory = make_telegram_runtime(tmp_path)
    await runtime.start()
    try:
        assert factory.settings is runtime.settings.telegram
        assert factory.ids is runtime.ids
        assert factory.clock() == runtime.clock.monotonic()
        assert isinstance(factory.health(), HealthSnapshot)
        assert factory.health().ready is True
        # P3-4b: `/chat` exists only when both ports arrive, so the default factory
        # must receive them from the composition root.
        assert factory.chat is not None
        assert factory.chat is runtime.studio_chat
        assert factory.sessions is not None
        assert factory.sessions is runtime.sessions
        assert isinstance(factory.sessions, SessionStoreAdapter)
        assert factory.persona_slug == runtime.settings.agents.default_persona
        assert factory.chat_limits == ChatLimits(
            history_messages=runtime.settings.agents.context_max_messages,
            history_chars=runtime.settings.agents.context_max_chars,
            prompt_chars=runtime.settings.agents.context_max_chars,
        )
        # P8-2-B1c-W: the bot receives the started tier-1 audit hook.
        assert factory.audit is runtime._gateway_audit_sink
        assert factory.audit is not None
    finally:
        await runtime.stop()


async def test_telegram_health_follows_the_poller(tmp_path: Path) -> None:
    """``running`` is ok, ``backoff`` degraded, ``stopped`` down — never gating readiness."""
    runtime, transport, _factory = make_telegram_runtime(tmp_path)
    await runtime.start()
    try:
        snapshot = await runtime.health()
        component = snapshot.component(TELEGRAM_COMPONENT)
        assert component is not None
        assert component.status is ComponentStatus.ok
        assert component.required is False
        assert snapshot.ready is True
        assert snapshot.status is ComponentStatus.ok
        assert runtime.telegram_health() == TelegramHealth(
            reachable=True, last_ok_at=None, outbox=0, poller=POLL_RUNNING
        )

        transport.poller = POLL_BACKOFF
        snapshot = await runtime.health()
        component = snapshot.component(TELEGRAM_COMPONENT)
        assert component is not None
        assert component.status is ComponentStatus.degraded
        assert component.error_code == "telegram_unavailable"
        assert component.consecutive_failures == 1
        assert snapshot.ready is True  # optional component: readiness is unaffected
        assert runtime.telegram_state == POLL_BACKOFF
        assert runtime.telegram_health() is not None
        assert runtime.telegram_health().reachable is False  # type: ignore[union-attr]

        transport.poller = POLL_STOPPED
        snapshot = await runtime.health()
        component = snapshot.component(TELEGRAM_COMPONENT)
        assert component is not None
        assert component.status is ComponentStatus.down
        assert component.error_code == "telegram_unavailable"
        assert snapshot.ready is True
        assert snapshot.status is ComponentStatus.degraded
    finally:
        await runtime.stop()


async def test_an_unknown_poller_token_is_reported_as_stopped(tmp_path: Path) -> None:
    """A transport answering outside the frozen set never leaks that value (§4.2.9)."""
    runtime, transport, _factory = make_telegram_runtime(tmp_path)
    await runtime.start()
    try:
        transport.poller = "reconnecting!!"
        assert runtime.telegram_state == POLL_STOPPED
        snapshot = await runtime.health()
        component = snapshot.component(TELEGRAM_COMPONENT)
        assert component is not None
        assert component.status is ComponentStatus.down
        health = runtime.telegram_health()
        assert health is not None and health.poller == POLL_STOPPED
    finally:
        await runtime.stop()


async def test_disabled_telegram_is_skipped_cleanly(tmp_path: Path) -> None:
    """A disabled transport is never built, never registered and never ``down``."""
    factory = RecordingFactory(FakeTransport())
    runtime = Runtime(
        build_settings(tmp_path, telegram_enabled=False),
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        telegram_factory=factory,
    )
    await runtime.start()
    try:
        assert factory.calls == 0
        assert runtime.steps == STARTUP_ORDER
        assert LifecycleStep.TELEGRAM not in runtime.steps
        assert runtime.telegram is None
        assert runtime.telegram_state == TELEGRAM_DISABLED
        snapshot = await runtime.health()
        assert snapshot.component(TELEGRAM_COMPONENT) is None
        assert snapshot.ready is True
        assert snapshot.status is ComponentStatus.ok
    finally:
        await runtime.stop()


async def test_stop_runs_before_the_bus_and_the_database_close(tmp_path: Path) -> None:
    """Order: mark not ready → stop the transport → drain the bus → close the database."""
    runtime, transport, _factory = make_telegram_runtime(tmp_path)
    await runtime.start()
    await runtime.stop()

    assert transport.stopped == 1
    assert transport.observed_at_stop is not None
    # At stop time the bus and the database were still open: the poller went first.
    assert transport.observed_at_stop["bus"] is not None
    assert transport.observed_at_stop["db"] is not None
    # The runtime drops its reference before awaiting the stop, so a re-entrant stop
    # cannot reach the transport a second time.
    assert transport.observed_at_stop["telegram"] is None
    assert runtime.telegram is None
    assert runtime.db is None
    assert runtime.bus is None
    assert runtime.phase is RuntimePhase.STOPPED


async def test_stop_is_idempotent_and_leaves_no_task(tmp_path: Path) -> None:
    """A second stop is a no-op and no task outlives the runtime."""
    before = {task.get_name() for task in asyncio.all_tasks()}
    runtime, transport, _factory = make_telegram_runtime(tmp_path)
    await runtime.start()
    await runtime.stop()
    steps_after_stop = runtime.steps

    await runtime.stop()
    assert runtime.steps == steps_after_stop
    assert transport.started == 1
    assert transport.stopped == 1
    assert runtime.telegram is None
    await asyncio.sleep(0)
    assert {task.get_name() for task in asyncio.all_tasks()} - before == set()


async def test_a_failing_telegram_stop_does_not_block_shutdown(tmp_path: Path) -> None:
    """A stuck poller is logged and the database still closes (§1.3)."""
    transport = FakeTransport(fail_stop=RuntimeError("forced stop failure"))
    runtime, transport, _factory = make_telegram_runtime(tmp_path, transport=transport)
    await runtime.start()
    await runtime.stop()

    assert transport.stopped == 1
    assert runtime.telegram is None
    assert runtime.db is None
    assert runtime.bus is None
    assert runtime.phase is RuntimePhase.STOPPED


async def test_telegram_start_failure_rolls_everything_back(tmp_path: Path) -> None:
    """A failed transport start stops the bus, closes the database and leaves no poller."""
    failure = UnslothRemoteError("telegram_unavailable", message="forced transport failure")
    transport = FakeTransport(fail_start=failure)
    runtime, transport, factory = make_telegram_runtime(tmp_path, transport=transport)

    with pytest.raises(UnslothRemoteError) as info:
        await runtime.start()

    assert info.value.code == "telegram_unavailable"
    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.steps == (
        LifecycleStep.CONFIG,
        LifecycleStep.LOGGING,
        LifecycleStep.SECRETS,
        LifecycleStep.STORAGE,
        LifecycleStep.RECONCILE,
        LifecycleStep.EVENTS,
        LifecycleStep.HEALTH,
        LifecycleStep.ROLLBACK,
    )
    assert LifecycleStep.TELEGRAM not in runtime.steps
    assert LifecycleStep.READY not in runtime.steps
    assert factory.calls == 1
    assert transport.started == 1
    assert transport.stopped == 1  # the rollback closed the transport too
    assert transport.poller == POLL_STOPPED
    assert runtime.telegram is None
    assert runtime.db is None
    assert runtime.bus is None
    assert runtime.log_setup is None
    assert (await runtime.health()).ready is False

    # No listener was left behind and no task outlived the failed start.
    await asyncio.sleep(0)
    assert "events-journal" not in {task.get_name() for task in asyncio.all_tasks()}
    await runtime.stop()  # a failed runtime stays failed; stop is a no-op
    assert runtime.phase is RuntimePhase.FAILED


async def test_a_factory_failure_also_rolls_back(tmp_path: Path) -> None:
    """A construction failure is a startup failure like any other step."""
    failure = UnslothRemoteError("config_secret_missing", field="telegram.bot_token")
    factory = RecordingFactory(FakeTransport(), fail=failure)
    runtime = Runtime(
        build_settings(tmp_path, telegram_enabled=True),
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        telegram_factory=factory,
    )
    with pytest.raises(UnslothRemoteError) as info:
        await runtime.start()

    assert info.value.code == "config_secret_missing"
    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.db is None
    assert runtime.telegram is None
    assert runtime.steps[-1] is LifecycleStep.ROLLBACK


async def test_a_real_telegram_bot_failure_leaves_no_listener(tmp_path: Path) -> None:
    """The real ``TelegramBot`` is driven end to end: a failed start closes its application."""
    captured: list[TelegramBot] = []
    factory = real_bot_factory(captured, fail_initialize=RuntimeError("forced initialize failure"))
    runtime = Runtime(
        build_settings(tmp_path, telegram_enabled=True),
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        telegram_factory=factory,
    )

    with pytest.raises(RuntimeError, match="forced initialize failure"):
        await runtime.start()

    assert len(captured) == 1
    bot = captured[0]
    assert bot.application is None  # the bot rolled its own application back
    assert bot.state is BotState.STOPPED  # and the runtime's rollback stopped it again
    assert bot.poller == POLL_STOPPED
    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.telegram is None
    assert runtime.db is None


async def test_a_real_telegram_bot_runs_and_stops_without_a_bot_api_call(tmp_path: Path) -> None:
    """The default wiring reaches ``running`` over a fake application, then stops once."""
    captured: list[TelegramBot] = []
    runtime = Runtime(
        build_settings(tmp_path, telegram_enabled=True),
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        telegram_factory=real_bot_factory(captured),
    )
    await runtime.start()
    try:
        assert runtime.steps == STARTUP_ORDER_WITH_TELEGRAM
        assert len(captured) == 1
        bot = captured[0]
        assert bot.state is BotState.RUNNING
        assert bot.application is not None
        assert runtime.telegram_state == POLL_RUNNING
        # P3-4b end to end: the runtime's two ports make the real bot expose `/chat`.
        assert [spec.name for spec in bot.commands.available].count("chat") == 1
        snapshot = await runtime.health()
        component = snapshot.component(TELEGRAM_COMPONENT)
        assert component is not None
        assert component.status is ComponentStatus.ok
    finally:
        await runtime.stop()

    assert bot.state is BotState.STOPPED
    assert bot.application is None
    assert runtime.telegram is None


async def test_a_missing_token_is_refused_without_naming_a_value(tmp_path: Path) -> None:
    """The real bot refuses an enabled transport with no token, value-free (P3-1)."""
    captured: list[TelegramBot] = []
    factory = real_bot_factory(captured)
    runtime = Runtime(
        build_settings(tmp_path, telegram_enabled=True, telegram_token=None),
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        telegram_factory=factory,
    )

    with pytest.raises(ConfigError) as info:
        await runtime.start()

    assert info.value.code == CONFIG_SECRET_MISSING
    assert info.value.field == TELEGRAM_ENV
    assert TELEGRAM_TOKEN not in str(info.value)
    assert str(tmp_path) not in str(info.value)
    assert len(captured) == 1
    assert captured[0].application is None  # nothing was built, so nothing can listen
    assert runtime.phase is RuntimePhase.FAILED


def test_build_telegram_transport_builds_the_real_bot(tmp_path: Path) -> None:
    """The default factory is the real transport and performs no I/O (P3-1)."""
    settings = build_settings(tmp_path, telegram_enabled=True).telegram
    transport = build_telegram_transport(
        settings,
        health=lambda: HealthSnapshot(
            components=(),
            status=ComponentStatus.unknown,
            ready=False,
            live=False,
            generated_at=START,
        ),
        ids=SequenceIdGenerator(),
        clock=ManualClock(START).monotonic,
    )
    assert isinstance(transport, TelegramBot)
    assert transport.application is None
    assert transport.poller == POLL_STOPPED


# --------------------------------------------------------------------------- #
# Studio chat ports wired into `/chat` (P3-4b)
# --------------------------------------------------------------------------- #


async def test_chat_ports_are_wired_and_passed_to_the_bot(tmp_path: Path) -> None:
    """The composition root builds the client/chat and hands both ports to the bot.

    This is the P3-4b acceptance test: with ``chat`` **and** ``sessions`` supplied, the
    bot registers ``/chat``; without them the command does not exist (P3-4a). The
    wiring is asserted through the recording factory, i.e. exactly what the real
    ``TelegramBot`` receives.
    """
    wiring = make_chat_runtime(tmp_path)
    runtime = wiring.runtime
    fake_client = wiring.client_factory.client
    fake_chat = wiring.chat_factory.chat

    await runtime.start()
    try:
        assert runtime.phase is RuntimePhase.RUNNING
        assert runtime.steps == STARTUP_ORDER_WITH_TELEGRAM
        assert wiring.client_factory.calls == 1
        assert wiring.client_factory.settings is runtime.settings.studio
        assert wiring.chat_factory.calls == 1
        assert wiring.chat_factory.client is fake_client
        assert wiring.chat_factory.settings is runtime.settings.studio

        assert runtime.studio_client is fake_client
        assert runtime.studio_chat is fake_chat
        assert isinstance(runtime.sessions, SessionStoreAdapter)
        assert wiring.telegram_factory.chat is fake_chat
        assert wiring.telegram_factory.sessions is runtime.sessions
        assert wiring.telegram_factory.persona_slug == runtime.settings.agents.default_persona
        assert wiring.telegram_factory.chat_limits == ChatLimits(
            history_messages=runtime.settings.agents.context_max_messages,
            history_chars=runtime.settings.agents.context_max_chars,
            prompt_chars=runtime.settings.agents.context_max_chars,
        )
    finally:
        await runtime.stop()

    # After shutdown the ports are dropped together with the client.
    assert runtime.studio_client is None
    assert runtime.studio_chat is None
    assert runtime.sessions is None


async def test_chat_ports_are_not_wired_when_telegram_is_disabled(tmp_path: Path) -> None:
    """A disabled transport builds neither the Studio client nor the session adapter."""
    client_factory = RecordingStudioClientFactory()
    chat_factory = RecordingStudioChatFactory()
    runtime = Runtime(
        build_settings(tmp_path, telegram_enabled=False, studio_api_key=None),
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        telegram_factory=RecordingFactory(FakeTransport()),
        studio_client_factory=client_factory,
        studio_chat_factory=chat_factory,
    )
    await runtime.start()
    try:
        assert runtime.steps == STARTUP_ORDER
        assert client_factory.calls == 0
        assert chat_factory.calls == 0
        assert runtime.studio_client is None
        assert runtime.studio_chat is None
        assert runtime.sessions is None
    finally:
        await runtime.stop()


async def test_the_real_studio_client_is_built_without_a_request_and_closed_on_stop(
    tmp_path: Path,
) -> None:
    """The default factories build the real client and chat; no Studio request is sent.

    Construction opens an ``httpx`` pool and nothing else, which is why a Studio that is
    down is a ``/chat`` error (``studio_unavailable``) and not a startup failure (P3-4b
    requirement 2). Only the Telegram factory is faked here, so the production Studio
    seam is the code under test.
    """
    runtime = Runtime(
        build_settings(tmp_path, telegram_enabled=True),
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        telegram_factory=RecordingFactory(FakeTransport()),
    )
    await runtime.start()
    client = runtime.studio_client
    chat = runtime.studio_chat
    try:
        assert runtime.is_running is True
        assert isinstance(client, StudioClient)
        assert client.closed is False  # built, never used: no request was sent
        assert isinstance(chat, StudioChat)
        assert isinstance(runtime.sessions, SessionStoreAdapter)
    finally:
        await runtime.stop()

    assert client.closed is True
    assert runtime.studio_client is None
    assert runtime.studio_chat is None


async def test_shutdown_stops_telegram_then_closes_studio_then_the_bus(tmp_path: Path) -> None:
    """Order: stop the poller → close the Studio client → drain the bus → close the DB."""
    wiring = make_chat_runtime(tmp_path)
    runtime = wiring.runtime
    client = wiring.client_factory.client
    await runtime.start()
    await runtime.stop()

    assert wiring.transport.stopped == 1
    assert client.close_calls == 1
    assert client.closed is True

    # At transport stop time the Studio client was still open: the poller goes first.
    assert wiring.transport.observed_at_stop is not None
    assert wiring.transport.observed_at_stop["studio_client"] is client
    assert wiring.transport.observed_at_stop["studio_client_closed"] is False
    assert wiring.transport.observed_at_stop["studio_chat"] is wiring.chat_factory.chat
    assert wiring.transport.observed_at_stop["sessions"] is not None

    # At client close time the transport was gone and the bus/database were still open.
    assert client.observed_at_close is not None
    assert client.observed_at_close["telegram"] is None
    assert client.observed_at_close["bus"] is not None
    assert client.observed_at_close["db"] is not None
    # The runtime drops the references before awaiting the close, so a re-entrant stop
    # cannot reach them a second time.
    assert client.observed_at_close["studio_client"] is None
    assert client.observed_at_close["studio_chat"] is None
    assert client.observed_at_close["sessions"] is None

    assert runtime.steps == STARTUP_ORDER_WITH_TELEGRAM + (
        LifecycleStep.STOP,
        LifecycleStep.STUDIO_CLOSED,
        LifecycleStep.DRAIN,
        LifecycleStep.STORAGE_CLOSED,
        LifecycleStep.LOGS_FLUSHED,
        LifecycleStep.STOPPED,
    )
    assert runtime.db is None
    assert runtime.bus is None
    assert runtime.phase is RuntimePhase.STOPPED


async def test_a_failing_studio_close_does_not_block_shutdown(tmp_path: Path) -> None:
    """A stuck pool is logged and the bus/database still close."""
    client = FakeStudioClient(fail_aclose=RuntimeError("forced close failure"))
    wiring = make_chat_runtime(tmp_path, client_factory=RecordingStudioClientFactory(client))
    runtime = wiring.runtime
    await runtime.start()
    await runtime.stop()

    assert client.close_calls == 1
    assert runtime.studio_client is None
    assert runtime.db is None
    assert runtime.bus is None
    assert runtime.phase is RuntimePhase.STOPPED
    assert LifecycleStep.STUDIO_CLOSED not in runtime.steps
    assert [record.get("event") for record in log_records(tmp_path)].count(
        "app.studio_close_failed"
    ) == 1


async def test_a_studio_client_construction_failure_rolls_back_before_the_bot_exists(
    tmp_path: Path,
) -> None:
    """A missing Studio credential fails the start closed, with no half-built bot."""
    failure = ConfigError(
        CONFIG_SECRET_MISSING,
        field=SECRET_STUDIO_API_KEY,
        message="required secret is not set; provide it before building the client",
    )
    wiring = make_chat_runtime(
        tmp_path,
        settings=build_settings(tmp_path, telegram_enabled=True, studio_api_key=None),
        client_factory=RecordingStudioClientFactory(fail=failure),
    )
    runtime = wiring.runtime

    with pytest.raises(ConfigError) as info:
        await runtime.start()

    assert info.value.code == CONFIG_SECRET_MISSING
    assert info.value.field == SECRET_STUDIO_API_KEY
    assert STUDIO_KEY not in str(info.value)
    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.steps == (
        LifecycleStep.CONFIG,
        LifecycleStep.LOGGING,
        LifecycleStep.SECRETS,
        LifecycleStep.STORAGE,
        LifecycleStep.RECONCILE,
        LifecycleStep.EVENTS,
        LifecycleStep.HEALTH,
        LifecycleStep.ROLLBACK,
    )
    assert LifecycleStep.TELEGRAM not in runtime.steps
    assert LifecycleStep.READY not in runtime.steps
    assert wiring.telegram_factory.calls == 0  # the bot was never built
    assert wiring.transport.started == 0
    assert runtime.studio_client is None
    assert runtime.db is None
    assert runtime.bus is None
    assert runtime.log_setup is None
    await asyncio.sleep(0)
    assert "events-journal" not in {task.get_name() for task in asyncio.all_tasks()}


async def test_a_chat_factory_failure_closes_the_client_and_rolls_back(tmp_path: Path) -> None:
    """A client that exists without a chat adapter is still closed by the rollback."""
    wiring = make_chat_runtime(
        tmp_path,
        chat_factory=RecordingStudioChatFactory(fail=RuntimeError("forced chat failure")),
    )
    runtime = wiring.runtime
    client = wiring.client_factory.client

    with pytest.raises(RuntimeError, match="forced chat failure"):
        await runtime.start()

    assert client.close_calls == 1
    assert client.closed is True
    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.steps[-1] is LifecycleStep.ROLLBACK
    assert LifecycleStep.TELEGRAM not in runtime.steps
    assert wiring.telegram_factory.calls == 0
    assert runtime.studio_client is None
    assert runtime.db is None
    assert runtime.bus is None


async def test_a_disabled_bot_without_a_studio_key_still_starts(tmp_path: Path) -> None:
    """Without Telegram there is no ``/chat``, so no Studio credential is required."""
    runtime = make_runtime(
        tmp_path,
        settings=build_settings(tmp_path, telegram_enabled=False, studio_api_key=None),
    )
    await runtime.start()
    try:
        assert runtime.steps == STARTUP_ORDER
        assert runtime.studio_client is None
    finally:
        await runtime.stop()


async def test_an_enabled_bot_refuses_a_missing_studio_key(tmp_path: Path) -> None:
    """The default client factory refuses no credential, value-free, before the bot."""
    runtime = Runtime(
        build_settings(tmp_path, telegram_enabled=True, studio_api_key=None),
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        telegram_factory=RecordingFactory(FakeTransport()),
    )
    with pytest.raises(ConfigError) as info:
        await runtime.start()

    assert info.value.code == CONFIG_SECRET_MISSING
    assert info.value.field == SECRET_STUDIO_API_KEY
    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.studio_client is None
    assert runtime.db is None
    assert runtime.bus is None


async def test_session_store_adapter_conforms_to_the_frozen_protocol() -> None:
    """The adapter delegates every operation and returns ``None`` for the two booleans."""
    repository = FakeSessionRepository()
    store = SessionStoreAdapter(repository)
    key = SessionKey(chat_id=TELEGRAM_OWNER_CHAT_ID, thread_id=0, persona_slug="assistant")

    # §4.2.7 says ``None``; the repository answers ``bool``, and the adapter drops it.
    assert await store.bind_persona("ses_test", "assistant") is None
    assert await store.reset("ses_test") is None
    assert await store.get_or_create(key) is repository.record
    assert await store.append_message(repository.message) is None
    assert await store.history("ses_test", 5) == (repository.message,)
    assert repository.calls == [
        "bind_persona",
        "reset",
        "get_or_create",
        "append_message",
        "history",
    ]


async def test_no_studio_key_or_path_reaches_the_json_log(tmp_path: Path) -> None:
    """The Studio API key and the filesystem layout stay out of every log record."""
    runtime = Runtime(
        build_settings(tmp_path, telegram_enabled=True),
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        telegram_factory=RecordingFactory(FakeTransport()),
    )
    await runtime.start()
    await runtime.stop()

    text = (tmp_path / "logs" / "app.jsonl").read_text(encoding="utf-8")
    assert "app.studio_wired" in text
    assert "app.studio_stopped" in text
    assert STUDIO_KEY not in text
    assert TELEGRAM_TOKEN not in text
    assert str(tmp_path) not in text


async def test_no_token_or_path_reaches_the_json_log(tmp_path: Path) -> None:
    """The Telegram token and the filesystem layout stay out of every log record."""
    transport = FakeTransport()
    runtime, transport, _factory = make_telegram_runtime(tmp_path, transport=transport)
    await runtime.start()
    await runtime.stop()

    text = (tmp_path / "logs" / "app.jsonl").read_text(encoding="utf-8")
    assert "app.telegram_started" in text
    assert "app.telegram_stopped" in text
    assert TELEGRAM_TOKEN not in text
    assert str(tmp_path) not in text


async def test_a_failing_transport_error_is_redacted_in_the_log(tmp_path: Path) -> None:
    """Even an exception carrying the token and a path is redacted before it is logged."""
    failure = RuntimeError(f"boom {TELEGRAM_TOKEN} under {tmp_path}")
    transport = FakeTransport(fail_start=failure)
    runtime, _transport, _factory = make_telegram_runtime(tmp_path, transport=transport)

    with pytest.raises(RuntimeError):
        await runtime.start()

    records = log_records(tmp_path)
    failures = [record for record in records if record.get("event") == "app.startup_failed"]
    assert len(failures) == 1
    failure_record = failures[0]
    assert failure_record["error_code"] == "internal"
    assert TELEGRAM_TOKEN not in json.dumps(failure_record)
    assert str(tmp_path) not in json.dumps(failure_record)


def make_env_runtime(tmp_path: Path, env: dict[str, str]) -> Runtime:
    """Build a Runtime that loads its configuration and secrets from ``env``.

    The Telegram transport is replaced with a recording fake: these tests are about the
    config/secret precedence, and a real bot would open a socket and reject the
    synthetic token. ``telegram.enabled`` stays true (the env fixtures set a token), so
    the P3-1b step still runs and is still exercised — only the transport is faked.
    """
    return Runtime(
        None,
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        env=env,
        telegram_factory=RecordingFactory(FakeTransport()),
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
        assert runtime.steps == STARTUP_ORDER_WITH_TELEGRAM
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
# Gateway, cards, services and Studio monitoring wiring (P7-4a)
# --------------------------------------------------------------------------- #


def empty_studio_snapshot() -> StudioSnapshot:
    """Return the I/O-free initial Studio snapshot for monitor/status tests."""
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


class FakeRegistry:
    """Minimal session registry for the fake gateway's ``get_status`` session count."""

    def __init__(self) -> None:
        self._count = 0

    def count(self) -> int:
        return self._count


def install_fake_monitors(
    monkeypatch: pytest.MonkeyPatch, *, order: list[str] | None = None
) -> tuple[list[Any], list[Any]]:
    """Replace the Studio monitor/catalog classes with recording fakes."""
    health_instances: list[Any] = []
    catalog_instances: list[Any] = []

    class FakeHealth:
        def __init__(self, client: Any, settings: Any, **kwargs: Any) -> None:
            self.client = client
            self.settings = settings
            self.kwargs = kwargs
            self.started = 0
            self.stopped = 0
            self.running = False
            self.snapshot_value = empty_studio_snapshot()
            health_instances.append(self)

        def snapshot(self) -> StudioSnapshot:
            return self.snapshot_value

        async def start(self) -> None:
            self.started += 1
            self.running = True

        async def stop(self) -> None:
            self.stopped += 1
            self.running = False
            if order is not None:
                order.append("monitor_stop")

    class FakeCatalog:
        def __init__(self, client: Any, settings: Any, **kwargs: Any) -> None:
            self.client = client
            self.settings = settings
            self.kwargs = kwargs
            self.started = 0
            self.stopped = 0
            self.running = False
            self.snapshot_value = CatalogSnapshot(
                model_ids=(), models=(), stale=True, reason="cold", observed_at=None
            )
            catalog_instances.append(self)

        def snapshot(self) -> CatalogSnapshot:
            return self.snapshot_value

        async def start(self) -> None:
            self.started += 1
            self.running = True

        async def stop(self) -> None:
            self.stopped += 1
            self.running = False
            if order is not None:
                order.append("catalog_stop")

    monkeypatch.setattr(lifecycle_module, "StudioHealthMonitor", FakeHealth)
    monkeypatch.setattr(lifecycle_module, "StudioCatalogCache", FakeCatalog)
    return health_instances, catalog_instances


def install_fake_gateway(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail_start: BaseException | None = None,
    fail_stop: BaseException | None = None,
    order: list[str] | None = None,
    runtime_ref: list[Runtime] | None = None,
) -> list[Any]:
    """Replace ``GatewayServer`` with a recording fake (no socket bind)."""
    instances: list[Any] = []

    class FakeGatewayServer:
        def __init__(
            self,
            *,
            settings: GatewaySettings,
            services: GatewayServices,
            clock: Any,
            ids: Any,
            audit: Any = None,
        ) -> None:
            self.settings = settings
            self.services = services
            self.clock = clock
            self.ids = ids
            self.audit = audit
            self.running = False
            self.started = 0
            self.stopped = 0
            self.runtime_obj = SimpleNamespace(
                state=SimpleNamespace(counters=SimpleNamespace(approvals=0, questions=0))
            )
            self.registry = FakeRegistry()
            self.started_mono = clock.monotonic()
            self.bound_port = settings.port
            self.observed_at_stop: dict[str, Any] | None = None
            instances.append(self)

        @property
        def runtime(self) -> Any:
            return self.runtime_obj

        async def start(self) -> int:
            self.started += 1
            if order is not None:
                order.append("gateway_start")
            if fail_start is not None:
                raise fail_start
            self.running = True
            self.started_mono = self.clock.monotonic()
            return self.bound_port

        async def stop(self) -> None:
            self.stopped += 1
            if order is not None:
                order.append("gateway_stop")
            if runtime_ref:
                runtime = runtime_ref[0]
                self.observed_at_stop = {
                    "telegram": runtime.telegram,
                    "studio_client": runtime.studio_client,
                    "bus": runtime.bus,
                    "db": runtime.db,
                    "gateway": runtime.gateway,
                }
            self.running = False
            if fail_stop is not None:
                raise fail_stop

    monkeypatch.setattr(lifecycle_module, "GatewayServer", FakeGatewayServer)
    return instances


@dataclass
class GatewayWiring:
    """Collaborators and fakes of one gateway-enabled runtime test."""

    runtime: Runtime
    gateways: list[Any]
    monitors: list[Any]
    catalogs: list[Any]
    transport: FakeTransport
    client: FakeStudioClient
    client_factory: RecordingStudioClientFactory
    telegram_factory: RecordingFactory


def make_gateway_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    settings: Settings | None = None,
    fail_start: BaseException | None = None,
    fail_stop: BaseException | None = None,
    order: list[str] | None = None,
    runtime_ref: list[Runtime] | None = None,
    transport: FakeTransport | None = None,
    client: FakeStudioClient | None = None,
) -> GatewayWiring:
    """Build a Telegram+gateway-enabled runtime over fakes (no socket, no HTTP)."""
    monitors, catalogs = install_fake_monitors(monkeypatch, order=order)
    gateways = install_fake_gateway(
        monkeypatch,
        fail_start=fail_start,
        fail_stop=fail_stop,
        order=order,
        runtime_ref=runtime_ref,
    )
    snapshot = (
        settings
        if settings is not None
        else build_settings(tmp_path, telegram_enabled=True, gateway_enabled=True)
    )
    fake_client = client if client is not None else FakeStudioClient()
    client_factory = RecordingStudioClientFactory(fake_client)
    chat_factory = RecordingStudioChatFactory()
    fake_transport = transport if transport is not None else FakeTransport()
    telegram_factory = RecordingFactory(fake_transport)
    runtime = Runtime(
        snapshot,
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        telegram_factory=telegram_factory,
        studio_client_factory=client_factory,
        studio_chat_factory=chat_factory,
    )
    fake_client.runtime = runtime
    fake_transport.runtime = runtime
    if runtime_ref is not None:
        runtime_ref.append(runtime)
    return GatewayWiring(
        runtime=runtime,
        gateways=gateways,
        monitors=monitors,
        catalogs=catalogs,
        transport=fake_transport,
        client=fake_client,
        client_factory=client_factory,
        telegram_factory=telegram_factory,
    )


async def test_gateway_starts_after_telegram_and_registers_required_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gateway step lands after Telegram, before ready, and is a required component."""
    wiring = make_gateway_runtime(tmp_path, monkeypatch)
    runtime = wiring.runtime
    assert runtime.gateway_state == GATEWAY_UNKNOWN
    await runtime.start()
    try:
        assert runtime.phase is RuntimePhase.RUNNING
        assert runtime.steps == STARTUP_ORDER_WITH_TELEGRAM_AND_GATEWAY
        assert runtime.steps.index(LifecycleStep.TELEGRAM) < runtime.steps.index(
            LifecycleStep.GATEWAY
        )
        assert runtime.steps.index(LifecycleStep.GATEWAY) < runtime.steps.index(LifecycleStep.READY)

        gateway = wiring.gateways[0]
        assert gateway.started == 1
        assert gateway.running is True
        assert runtime.gateway is gateway
        assert runtime.gateway_state == "running"
        assert runtime.gateway_services is not None
        assert isinstance(runtime.gateway_services, GatewayServices)
        assert isinstance(runtime.gateway_services.artifact, MediaArtifactEgress)
        assert runtime.gateway_services.artifact is runtime.media_egress
        assert isinstance(runtime.media_store, FileMediaStore)
        assert isinstance(runtime.media_egress, MediaArtifactEgress)
        assert isinstance(runtime.media_uploader, TelegramFileUploader)
        assert runtime.gateway_status is not None
        assert isinstance(runtime.gateway_status, GatewayStatusProvider)
        assert runtime.gateway_services.owner_chat_id == TELEGRAM_OWNER_CHAT_ID
        assert runtime.gateway_services.status is runtime.gateway_status
        assert runtime.gateway_services.notification is runtime.notification_port
        assert runtime.gateway_services.approval is runtime.approval_service
        assert runtime.gateway_services.question is runtime.question_service
        assert isinstance(runtime.approval_service, ApprovalService)
        assert isinstance(runtime.question_service, QuestionService)
        assert isinstance(runtime.card_sender, TelegramCardSender)
        assert isinstance(runtime.notification_port, TelegramNotificationPort)
        assert runtime.approval_service is not None
        assert runtime.question_service is not None
        assert wiring.telegram_factory.approvals is runtime.approval_service
        assert wiring.telegram_factory.questions is runtime.question_service
        assert wiring.telegram_factory.card_lookup is runtime.card_sender

        assert len(wiring.monitors) == 1
        assert len(wiring.catalogs) == 1
        assert runtime.studio_health is wiring.monitors[0]
        assert runtime.studio_catalog is wiring.catalogs[0]
        assert wiring.monitors[0].started == 1
        assert wiring.catalogs[0].started == 1
        assert wiring.monitors[0].client is wiring.client
        assert wiring.monitors[0].kwargs.get("events") is not None
        assert wiring.monitors[0].kwargs.get("publish") is not None

        snapshot = await runtime.health()
        component = snapshot.component(GATEWAY_COMPONENT)
        assert component is not None
        assert component.status is ComponentStatus.ok
        assert component.required is True
        assert snapshot.ready is True
        assert snapshot.status is ComponentStatus.ok
        assert [c.name for c in snapshot.components] == [
            "audit",
            "config",
            "events",
            "gateway",
            "logging",
            "storage",
            "telegram",
        ]
        journal = runtime.journal
        assert journal is not None
        await journal.drain(2.0)
        rows = await journal.tail(limit=10)
        assert any(row.name == "app.started" for row in rows)
    finally:
        await runtime.stop()

    assert runtime.gateway is None
    assert runtime.gateway_state == GATEWAY_UNKNOWN
    assert runtime.gateway_services is None
    assert runtime.gateway_status is None
    assert runtime.approval_service is None
    assert runtime.question_service is None
    assert runtime.card_sender is None
    assert runtime.notification_port is None
    assert runtime.studio_health is None
    assert runtime.studio_catalog is None
    assert runtime.media_store is None
    assert runtime.media_uploader is None
    assert runtime.media_egress is None


def make_workspace_gateway_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    workspace_roots: list[Path],
    fail_start: BaseException | None = None,
) -> GatewayWiring:
    """Build an enabled-Telegram/gateway runtime with controlled ``media.workspace_roots``."""
    settings = build_settings(
        tmp_path,
        telegram_enabled=True,
        gateway_enabled=True,
        workspace_roots=workspace_roots,
    )
    return make_gateway_runtime(tmp_path, monkeypatch, settings=settings, fail_start=fail_start)


async def test_gateway_passes_real_workspace_ingress_and_clears_it_on_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P7-9: ``GatewayServices.workspace`` is the real resolver; stop clears it.

    The seventh tool is part of the frozen ``TOOL_NAMES`` set, the gateway startup log
    still reports seven tools, and neither the configured root nor the store layout
    reaches any log record.
    """
    root = tmp_path / "workspace-private-root-marker"
    root.mkdir()
    wiring = make_workspace_gateway_runtime(tmp_path, monkeypatch, workspace_roots=[root])
    runtime = wiring.runtime
    assert runtime.workspace_ingress is None

    await runtime.start()
    try:
        assert len(TOOL_NAMES) == 7
        assert "send_workspace_file" in TOOL_NAMES
        services = runtime.gateway_services
        assert services is not None
        ingress = runtime.workspace_ingress
        assert isinstance(ingress, WorkspaceFileIngress)
        assert services.workspace is ingress
        assert wiring.gateways[0].services.workspace is ingress

        # The real resolver is wired: a missing file inside the configured root yields
        # workspace_path_not_found, not the unwired/unconfigured fail-closed code.
        with pytest.raises(UnslothRemoteError) as excinfo:
            await services.workspace.ingest(str(root / "missing.txt"))
        assert excinfo.value.code == "workspace_path_not_found"

        records = log_records(tmp_path)
        started = [record for record in records if record.get("event") == "app.gateway_started"]
        assert len(started) == 1
        assert started[0]["tools"] == 7
        wired = [
            record for record in records if record.get("event") == "app.workspace_ingress_wired"
        ]
        assert len(wired) == 1
        assert wired[0]["roots_configured"] == 1
        text = (tmp_path / "logs" / "app.jsonl").read_text(encoding="utf-8")
        assert "workspace-private-root-marker" not in text
        assert str(tmp_path) not in text
        for secret in (GATEWAY_TOKEN, TELEGRAM_TOKEN, STUDIO_KEY):
            assert secret not in text
    finally:
        await runtime.stop()

    assert runtime.workspace_ingress is None
    assert runtime.gateway_services is None
    assert runtime.gateway is None
    assert runtime.media_store is None
    assert runtime.phase is RuntimePhase.STOPPED


@pytest.mark.parametrize("root_mode", ["empty", "missing"])
async def test_gateway_workspace_ingress_fails_closed_without_aborting_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_mode: str
) -> None:
    """Empty or unusable roots still start the gateway; the tool fails closed."""
    roots: list[Path]
    if root_mode == "empty":
        roots = []
    else:
        roots = [tmp_path / "absent-workspace-root-marker"]
    wiring = make_workspace_gateway_runtime(tmp_path, monkeypatch, workspace_roots=roots)
    runtime = wiring.runtime

    await runtime.start()
    try:
        assert runtime.phase is RuntimePhase.RUNNING
        assert runtime.gateway_state == "running"
        snapshot = await runtime.health()
        assert snapshot.ready is True
        assert snapshot.component(GATEWAY_COMPONENT) is not None
        services = runtime.gateway_services
        assert services is not None
        assert isinstance(services.workspace, WorkspaceFileIngress)
        assert runtime.workspace_ingress is services.workspace

        with pytest.raises(UnslothRemoteError) as excinfo:
            await services.workspace.ingest(str(tmp_path / "anything.txt"))
        assert excinfo.value.code == "workspace_root_not_configured"

        records = log_records(tmp_path)
        wired = [
            record for record in records if record.get("event") == "app.workspace_ingress_wired"
        ]
        assert len(wired) == 1
        assert wired[0]["roots_configured"] == len(roots)
        text = (tmp_path / "logs" / "app.jsonl").read_text(encoding="utf-8")
        assert "absent-workspace-root-marker" not in text
        assert str(tmp_path) not in text
    finally:
        await runtime.stop()

    assert runtime.workspace_ingress is None
    assert runtime.gateway_services is None
    assert runtime.media_store is None


async def test_workspace_ingress_is_cleared_on_startup_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed gateway start drops the workspace ingress with every other service."""
    root = tmp_path / "workspace-rollback-marker"
    root.mkdir()
    wiring = make_workspace_gateway_runtime(
        tmp_path,
        monkeypatch,
        workspace_roots=[root],
        fail_start=GatewayBindError(8790),
    )
    runtime = wiring.runtime

    with pytest.raises(GatewayBindError):
        await runtime.start()

    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.steps[-1] is LifecycleStep.ROLLBACK
    assert runtime.workspace_ingress is None
    assert runtime.gateway_services is None
    assert runtime.gateway is None
    assert runtime.media_store is None
    text = (tmp_path / "logs" / "app.jsonl").read_text(encoding="utf-8")
    assert "workspace-rollback-marker" not in text
    assert str(tmp_path) not in text


async def test_disabled_gateway_is_skipped_and_exposes_no_gateway_objects(
    tmp_path: Path,
) -> None:
    """A disabled gateway adds no step, no component and no services."""
    runtime = make_chat_runtime(
        tmp_path,
        settings=build_settings(tmp_path, telegram_enabled=True, gateway_enabled=False),
    ).runtime
    assert runtime.gateway_state == GATEWAY_DISABLED
    assert runtime.workspace_ingress is None
    await runtime.start()
    try:
        assert runtime.steps == STARTUP_ORDER_WITH_TELEGRAM
        assert runtime.gateway is None
        assert runtime.gateway_services is None
        assert runtime.gateway_status is None
        assert runtime.studio_health is None
        assert runtime.studio_catalog is None
        assert runtime.workspace_ingress is None
        assert runtime.approval_service is not None
        assert runtime.question_service is not None
        snapshot = await runtime.health()
        assert snapshot.component(GATEWAY_COMPONENT) is None
        assert snapshot.ready is True
    finally:
        await runtime.stop()


@pytest.mark.parametrize("grace_s", [0, 600])
async def test_rehydrate_then_optional_revoke_run_after_reconcile_before_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grace_s: int
) -> None:
    """Rehydrate/revoke are wired in the right order relative to reconcile and gateway."""
    order: list[str] = []
    real_reconcile = lifecycle_module.reconcile

    async def spy_reconcile(database: Database, options: ReconcileOptions) -> Any:
        order.append("reconcile")
        return await real_reconcile(database, options)

    original_approval_rehydrate = ApprovalService.rehydrate
    original_question_rehydrate = QuestionService.rehydrate
    original_approval_revoke = ApprovalService.revoke
    original_question_revoke = QuestionService.revoke

    async def spy_approval_rehydrate(self: ApprovalService) -> Any:
        order.append("approval_rehydrate")
        return await original_approval_rehydrate(self)

    async def spy_question_rehydrate(self: QuestionService) -> Any:
        order.append("question_rehydrate")
        return await original_question_rehydrate(self)

    async def spy_approval_revoke(self: ApprovalService, *, reason: str = "token_rotated") -> int:
        order.append("approval_revoke")
        return await original_approval_revoke(self, reason=reason)

    async def spy_question_revoke(self: QuestionService, *, reason: str = "token_rotated") -> int:
        order.append("question_revoke")
        return await original_question_revoke(self, reason=reason)

    monkeypatch.setattr(lifecycle_module, "reconcile", spy_reconcile)
    monkeypatch.setattr(ApprovalService, "rehydrate", spy_approval_rehydrate)
    monkeypatch.setattr(QuestionService, "rehydrate", spy_question_rehydrate)
    monkeypatch.setattr(ApprovalService, "revoke", spy_approval_revoke)
    monkeypatch.setattr(QuestionService, "revoke", spy_question_revoke)

    wiring = make_gateway_runtime(
        tmp_path,
        monkeypatch,
        settings=build_settings(
            tmp_path,
            telegram_enabled=True,
            gateway_enabled=True,
            rotation_grace_s=grace_s,
        ),
        order=order,
    )
    await wiring.runtime.start()
    try:
        assert order.index("reconcile") < order.index("approval_rehydrate")
        assert order.index("approval_rehydrate") < order.index("question_rehydrate")
        assert order.index("question_rehydrate") < order.index("gateway_start")
        if grace_s == 0:
            assert "approval_revoke" in order
            assert "question_revoke" in order
            assert order.index("question_rehydrate") < order.index("approval_revoke")
            assert order.index("approval_revoke") < order.index("gateway_start")
        else:
            assert "approval_revoke" not in order
            assert "question_revoke" not in order
    finally:
        await wiring.runtime.stop()


async def test_gateway_bind_failure_rolls_back_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gateway bind failure aborts startup and rolls back every subsystem."""
    failure = GatewayBindError(8790)
    wiring = make_gateway_runtime(tmp_path, monkeypatch, fail_start=failure)
    runtime = wiring.runtime
    with pytest.raises(GatewayBindError) as info:
        await runtime.start()
    assert info.value.code == "gateway_bind_failed"
    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.steps[-1] is LifecycleStep.ROLLBACK
    assert LifecycleStep.GATEWAY not in runtime.steps
    assert LifecycleStep.READY not in runtime.steps

    gateway = wiring.gateways[0]
    assert gateway.started == 1
    assert gateway.stopped == 1
    assert gateway.running is False
    assert wiring.transport.started == 1
    assert wiring.transport.stopped == 1
    assert wiring.client.closed is True
    assert wiring.client.close_calls == 1
    assert wiring.monitors[0].stopped == 1
    assert wiring.catalogs[0].stopped == 1
    assert runtime.gateway is None
    assert runtime.gateway_services is None
    assert runtime.gateway_status is None
    assert runtime.approval_service is None
    assert runtime.question_service is None
    assert runtime.notification_port is None
    assert runtime.studio_health is None
    assert runtime.studio_catalog is None
    assert runtime.db is None
    assert runtime.bus is None
    assert runtime.log_setup is None
    assert (await runtime.health()).ready is False

    await asyncio.sleep(0)
    assert "events-journal" not in {task.get_name() for task in asyncio.all_tasks()}
    assert "gateway-serve" not in {task.get_name() for task in asyncio.all_tasks()}
    await runtime.stop()
    assert runtime.phase is RuntimePhase.FAILED


async def test_gateway_failure_does_not_leak_token_or_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even an exception carrying a token and a path is redacted before it is logged."""
    failure = RuntimeError(f"boom {GATEWAY_TOKEN} under {tmp_path}")
    wiring = make_gateway_runtime(tmp_path, monkeypatch, fail_start=failure)
    with pytest.raises(RuntimeError):
        await wiring.runtime.start()

    records = log_records(tmp_path)
    failures = [record for record in records if record.get("event") == "app.startup_failed"]
    assert len(failures) == 1
    payload = json.dumps(failures[0])
    assert GATEWAY_TOKEN not in payload
    assert TELEGRAM_TOKEN not in payload
    assert STUDIO_KEY not in payload
    assert str(tmp_path) not in payload
    text = (tmp_path / "logs" / "app.jsonl").read_text(encoding="utf-8")
    for token in (GATEWAY_TOKEN, TELEGRAM_TOKEN, STUDIO_KEY):
        assert token not in text
    assert str(tmp_path) not in text


async def test_shutdown_stops_gateway_telegram_client_monitors_then_bus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shutdown order: not ready → gateway → telegram → studio client → monitors → bus."""
    order: list[str] = []
    runtime_ref: list[Runtime] = []

    class OrderedTransport(FakeTransport):
        gateway_at_stop: Any = "unset"

        async def stop(self) -> None:
            order.append("telegram_stop")
            if self.runtime is not None:
                self.gateway_at_stop = self.runtime.gateway
            await super().stop()

    class OrderedClient(FakeStudioClient):
        async def aclose(self) -> None:
            order.append("studio_close")
            await super().aclose()

    wiring = make_gateway_runtime(
        tmp_path,
        monkeypatch,
        order=order,
        runtime_ref=runtime_ref,
        transport=OrderedTransport(),
        client=OrderedClient(),
    )
    runtime = wiring.runtime
    await runtime.start()

    await runtime.stop()

    assert order.index("gateway_stop") < order.index("telegram_stop")
    assert order.index("telegram_stop") < order.index("studio_close")
    assert order.index("studio_close") < order.index("monitor_stop")
    assert order.index("monitor_stop") < order.index("catalog_stop")

    gateway = wiring.gateways[0]
    assert gateway.observed_at_stop is not None
    # The gateway stops first: Telegram, Studio client, bus and DB are all still open.
    assert gateway.observed_at_stop["telegram"] is wiring.transport
    assert gateway.observed_at_stop["studio_client"] is wiring.client
    assert gateway.observed_at_stop["bus"] is not None
    assert gateway.observed_at_stop["db"] is not None
    assert gateway.observed_at_stop["gateway"] is None  # dropped before awaiting stop

    # Telegram stops after the gateway and before the Studio client.
    assert wiring.transport.gateway_at_stop is None
    assert wiring.transport.observed_at_stop is not None
    assert wiring.transport.observed_at_stop["studio_client"] is wiring.client
    assert wiring.transport.observed_at_stop["bus"] is not None
    assert wiring.transport.observed_at_stop["db"] is not None

    # The Studio client closes after Telegram and before the bus/database.
    assert wiring.client.observed_at_close is not None
    assert wiring.client.observed_at_close["telegram"] is None
    assert wiring.client.observed_at_close["bus"] is not None
    assert wiring.client.observed_at_close["db"] is not None
    assert wiring.client.closed is True

    assert runtime.steps[-6:] == (
        LifecycleStep.STOP,
        LifecycleStep.STUDIO_CLOSED,
        LifecycleStep.DRAIN,
        LifecycleStep.STORAGE_CLOSED,
        LifecycleStep.LOGS_FLUSHED,
        LifecycleStep.STOPPED,
    )
    assert runtime.gateway is None
    assert runtime.gateway_services is None
    assert runtime.approval_service is None
    assert runtime.notification_port is None
    assert runtime.studio_health is None
    assert runtime.studio_catalog is None
    assert runtime.db is None
    assert runtime.bus is None
    assert runtime.phase is RuntimePhase.STOPPED
    assert gateway.stopped == 1
    assert wiring.transport.stopped == 1
    assert wiring.client.close_calls == 1
    assert wiring.monitors[0].stopped == 1
    assert wiring.catalogs[0].stopped == 1

    # Idempotent stop: no closer runs again and no task outlives the runtime.
    steps_after = runtime.steps
    await runtime.stop()
    assert runtime.steps == steps_after
    assert gateway.stopped == 1
    assert wiring.transport.stopped == 1
    assert wiring.client.close_calls == 1
    assert wiring.monitors[0].stopped == 1
    assert wiring.catalogs[0].stopped == 1
    await asyncio.sleep(0)
    assert "events-journal" not in {task.get_name() for task in asyncio.all_tasks()}


async def test_gateway_status_snapshot_reports_counters_sessions_telegram_and_studio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``GatewayStatusProvider`` reads cached counters, sessions, Telegram and Studio."""
    from unsloth_remote import __version__ as package_version

    wiring = make_gateway_runtime(tmp_path, monkeypatch)
    runtime = wiring.runtime
    await runtime.start()
    try:
        gateway = wiring.gateways[0]
        gateway.runtime.state.counters.approvals = 2
        gateway.runtime.state.counters.questions = 1
        gateway.registry._count = 3
        observed_at = START
        wiring.monitors[0].snapshot_value = StudioSnapshot(
            reachable=True,
            auth_ok=True,
            model_loaded=True,
            load_in_flight=False,
            active_model="model-a",
            loaded_models=(),
            context_length=4096,
            supports_tools=True,
            is_vision=False,
            studio_version="v0.1.933-beta",
            unsloth_version="2026.12.7",
            load_progress_fraction=None,
            observed_at=observed_at,
            degraded_reason=None,
        )
        status = runtime.gateway_status
        assert status is not None
        snapshot = status.snapshot()
        assert snapshot.gateway.version == package_version
        assert snapshot.gateway.pending_approvals == 2
        assert snapshot.gateway.pending_questions == 1
        assert snapshot.gateway.sessions == 3
        assert snapshot.telegram.reachable is True
        assert snapshot.telegram.outbox == 0
        assert snapshot.studio.reachable is True
        assert snapshot.studio.model_loaded is True
        assert snapshot.studio.load_in_flight is False
        assert snapshot.studio.observed_at == observed_at
    finally:
        await runtime.stop()


async def test_missing_artifact_fails_closed_with_artifact_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real egress port still fails closed for an unknown artifact id (P5-8c)."""
    wiring = make_gateway_runtime(tmp_path, monkeypatch)
    runtime = wiring.runtime
    await runtime.start()
    try:
        services = runtime.gateway_services
        assert services is not None
        assert isinstance(services.artifact, MediaArtifactEgress)
        receipt = await services.artifact.send(
            "art_" + "a" * 22, TELEGRAM_OWNER_CHAT_ID, "caption", 1.0
        )
        assert receipt.ok is False
        assert receipt.status == "failed"
        assert receipt.error_code == "artifact_missing"
        assert receipt.telegram_message_id is None
        assert receipt.send_id.startswith("snd_")
        assert receipt.size_bytes is None
        assert receipt.sha256 is None
        assert receipt.kind is None
    finally:
        await runtime.stop()


class FakeBotSurface:
    """A recording Bot API surface satisfying the card, message and upload seams."""

    def __init__(self) -> None:
        self.messages: list[tuple[int, str, Any]] = []
        self.edits: list[tuple[int, int, str, Any]] = []
        self.markup_edits: list[tuple[int, int, Any]] = []
        self.documents: list[dict[str, Any]] = []

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        disable_web_page_preview: bool = True,
        reply_markup: Any = None,
    ) -> Any:
        self.messages.append((chat_id, text, reply_markup))
        return SimpleNamespace(message_id=100 + len(self.messages))

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        reply_markup: Any = None,
    ) -> Any:
        self.edits.append((chat_id, message_id, text, reply_markup))
        return SimpleNamespace(message_id=message_id)

    async def edit_message_reply_markup(
        self,
        chat_id: int,
        message_id: int,
        *,
        reply_markup: Any = None,
    ) -> Any:
        self.markup_edits.append((chat_id, message_id, reply_markup))
        return SimpleNamespace(message_id=message_id)

    async def send_document(
        self,
        chat_id: int,
        document: Any,
        *,
        caption: str | None = None,
        filename: str | None = None,
        parse_mode: str | None = None,
        read_timeout: float | None = None,
        write_timeout: float | None = None,
        connect_timeout: float | None = None,
    ) -> Any:
        """Record one ``sendDocument`` upload and return a sent message."""
        self.documents.append(
            {
                "chat_id": chat_id,
                "bytes": document.read(),
                "caption": caption,
                "filename": filename,
                "parse_mode": parse_mode,
                "read_timeout": read_timeout,
                "write_timeout": write_timeout,
                "connect_timeout": connect_timeout,
            }
        )
        return SimpleNamespace(message_id=9000 + len(self.documents))


async def test_lazy_bot_proxy_binds_after_real_bot_start_for_cards_and_notifications(
    tmp_path: Path,
) -> None:
    """The card sender and notification port work through the lazily bound bot proxy."""
    captured: list[TelegramBot] = []
    fake_bot = FakeBotSurface()
    runtime = Runtime(
        build_settings(tmp_path, telegram_enabled=True, gateway_enabled=False),
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        telegram_factory=real_bot_factory(captured, bot=fake_bot),
        studio_client_factory=RecordingStudioClientFactory(),
        studio_chat_factory=RecordingStudioChatFactory(),
    )
    await runtime.start()
    try:
        assert len(captured) == 1
        assert runtime.card_sender is not None
        assert runtime.notification_port is not None
        assert runtime.telegram is captured[0]
        assert runtime.notification_port._limiter is captured[0].limiter

        card_text = "Approval card\nAction: restart job"
        approval_id = "apr_" + "a" * 16
        origin = Origin(
            module="mcp",
            corr_id="corr_" + "0" * 16,
            received_at=START,
        )
        receipt = await runtime.card_sender.present(
            ApprovalRequest(
                approval_id=approval_id,
                owner_chat_id=TELEGRAM_OWNER_CHAT_ID,
                card_text=card_text,
                card_sha256=hashlib.sha256(card_text.encode("utf-8")).hexdigest(),
                action_fingerprint="f" * 64,
                risk=RiskLevel.low,
                expires_at=START + timedelta(seconds=60),
                origin=origin,
            )
        )
        assert receipt.ok is True
        assert receipt.telegram_message_id == 101
        assert fake_bot.messages[0][0] == TELEGRAM_OWNER_CHAT_ID
        assert fake_bot.messages[0][1] == card_text
        assert fake_bot.messages[0][2] is not None

        notification = await runtime.notification_port.submit(
            NotifyRequest(
                notification_id="ntf_" + "0" * 16,
                owner_chat_id=TELEGRAM_OWNER_CHAT_ID,
                level=NotifyLevel.info,
                task_id=None,
                text="hello owner",
                dedupe_key=None,
                origin=origin,
            ),
            deadline_s=2.0,
        )
        assert notification.ok is True
        assert notification.status == "delivered"
        assert notification.telegram_message_id == 102
        assert fake_bot.messages[1][1] == "hello owner"
    finally:
        await runtime.stop()


# --------------------------------------------------------------------------- #
# Media store, artifact egress and cleanup sweeper (P5-8c)
# --------------------------------------------------------------------------- #


async def test_media_store_and_sweeper_are_wired_when_gateway_is_disabled(
    tmp_path: Path,
) -> None:
    """The store/uploader/egress exist and the sweeper runs even with no gateway."""
    runtime = make_runtime(tmp_path, settings=build_settings(tmp_path))
    assert runtime.media_store is None
    assert runtime.media_uploader is None
    assert runtime.media_egress is None

    await runtime.start()
    try:
        assert runtime.steps == STARTUP_ORDER  # no new lifecycle step
        assert isinstance(runtime.media_store, FileMediaStore)
        assert isinstance(runtime.media_uploader, TelegramFileUploader)
        assert isinstance(runtime.media_egress, MediaArtifactEgress)
        assert runtime.gateway_services is None
        assert "media-cleanup" in {task.get_name() for task in asyncio.all_tasks()}
        records = log_records(tmp_path)
        swept = [record for record in records if record.get("event") == "app.media_swept"]
        assert len(swept) == 1
        assert swept[0]["deleted"] == 0
        assert swept[0]["failures"] == 0
        assert swept[0]["freed_bytes"] == 0
        assert swept[0]["ts"] == "2026-12-12T12:00:00.000Z"  # injected clock only
        # The store layout lives under the injected cwd (tmp_path/data), never logged.
        assert (tmp_path / "data" / "media" / "incoming").is_dir()
        assert (tmp_path / "data" / "tmp").is_dir()
        assert "app.media_store_ready" in {record.get("event") for record in records}
        assert "app.media_egress_wired" in {record.get("event") for record in records}
    finally:
        await runtime.stop()

    assert runtime.media_store is None
    assert runtime.media_uploader is None
    assert runtime.media_egress is None
    await asyncio.sleep(0)
    assert "media-cleanup" not in {task.get_name() for task in asyncio.all_tasks()}
    text = (tmp_path / "logs" / "app.jsonl").read_text(encoding="utf-8")
    assert str(tmp_path) not in text


async def test_sweeper_failure_is_best_effort_and_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing sweep cannot fail startup and never logs a path or token."""

    async def _failing_sweep(_self: FileMediaStore, _now: Any) -> Any:
        raise RuntimeError(f"boom {TELEGRAM_TOKEN} under {tmp_path}")

    monkeypatch.setattr(FileMediaStore, "sweep", _failing_sweep)
    runtime = make_runtime(tmp_path, settings=build_settings(tmp_path))
    await runtime.start()
    try:
        assert runtime.phase is RuntimePhase.RUNNING
        assert (await runtime.health()).ready is True
        failures = [
            record
            for record in log_records(tmp_path)
            if record.get("event") == "app.media_sweep_failed"
        ]
        assert len(failures) == 1
        assert failures[0]["error_code"] == "internal"
        assert failures[0]["error_class"] == "RuntimeError"
        payload = json.dumps(failures[0])
        assert TELEGRAM_TOKEN not in payload
        assert str(tmp_path) not in payload
        text = (tmp_path / "logs" / "app.jsonl").read_text(encoding="utf-8")
        assert TELEGRAM_TOKEN not in text
        assert str(tmp_path) not in text
    finally:
        await runtime.stop()
    await asyncio.sleep(0)
    assert "media-cleanup" not in {task.get_name() for task in asyncio.all_tasks()}


@pytest.mark.parametrize("failing_step", ["telegram", "gateway"])
async def test_media_sweeper_is_cancelled_on_startup_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing_step: str,
) -> None:
    """A rollback after the sweeper started leaves no media-cleanup task or store."""
    if failing_step == "telegram":
        failure = UnslothRemoteError("telegram_unavailable", message="forced")
        transport = FakeTransport(fail_start=failure)
        runtime, _transport, _factory = make_telegram_runtime(tmp_path, transport=transport)
    else:
        wiring = make_gateway_runtime(tmp_path, monkeypatch, fail_start=GatewayBindError(8790))
        runtime = wiring.runtime

    with pytest.raises(UnslothRemoteError):
        await runtime.start()

    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.steps[-1] is LifecycleStep.ROLLBACK
    assert runtime.media_store is None
    assert runtime.media_uploader is None
    assert runtime.media_egress is None
    assert runtime.db is None
    # The startup sweep happened before the failure; the task did not survive it.
    assert any(record.get("event") == "app.media_swept" for record in log_records(tmp_path))
    await asyncio.sleep(0)
    names = {task.get_name() for task in asyncio.all_tasks()}
    assert "media-cleanup" not in names
    assert "events-journal" not in names


class ProbingTransport(FakeTransport):
    """A transport that attempts a ``send_file`` during ``start`` (before bot bind)."""

    def __init__(self, *, sender: object, limiter: Any) -> None:
        super().__init__(sender=sender, limiter=limiter)
        self.probe_receipt: SendReceipt | None = None
        self.probe_artifact_id: str | None = None

    async def start(self) -> None:
        """Probe the egress port while the lazy bot proxy is still unbound."""
        runtime = self.runtime
        assert runtime is not None
        assert runtime.media_store is not None
        assert runtime.media_egress is not None
        record = await runtime.media_store.save_artifact(
            b"probe artifact",
            owner_chat_id=TELEGRAM_OWNER_CHAT_ID,
            direction="egress",
            declared_name="probe.txt",
        )
        self.probe_artifact_id = record.artifact_id
        self.probe_receipt = await runtime.media_egress.send(
            record.artifact_id, TELEGRAM_OWNER_CHAT_ID, None, 30.0
        )
        await super().start()


async def test_artifact_egress_delivers_through_lazy_bot_and_shares_limiter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Provider is ``None`` before binding (fail closed) and the bot after start."""
    fake_bot = FakeBotSurface()
    limiter = RateLimiter(per_minute=30, burst=10)
    transport = ProbingTransport(sender=fake_bot, limiter=limiter)
    wiring = make_gateway_runtime(tmp_path, monkeypatch, transport=transport)
    runtime = wiring.runtime

    await runtime.start()
    try:
        # During transport.start() the proxy was created but not yet bound: the
        # uploader provider returned None -> uploader telegram_unavailable receipt.
        assert transport.probe_receipt is not None
        assert transport.probe_artifact_id is not None
        assert transport.probe_receipt.ok is False
        assert transport.probe_receipt.status == "failed"
        assert transport.probe_receipt.error_code == "telegram_unavailable"
        assert transport.probe_receipt.send_id.startswith("snd_")
        assert fake_bot.documents == []

        # After start the proxy is bound and the uploader shares the bot limiter.
        assert runtime.media_uploader is not None
        assert runtime.media_uploader._limiter is limiter
        services = runtime.gateway_services
        assert services is not None
        assert services.artifact is runtime.media_egress
        assert isinstance(services.artifact, MediaArtifactEgress)

        receipt = await services.artifact.send(
            transport.probe_artifact_id, TELEGRAM_OWNER_CHAT_ID, "caption", 30.0
        )
        assert receipt.ok is True
        assert receipt.status == "delivered"
        assert receipt.telegram_message_id == 9001
        assert receipt.size_bytes == len(b"probe artifact")
        assert receipt.sha256 == hashlib.sha256(b"probe artifact").hexdigest()
        assert receipt.kind is MediaKind.document
        assert receipt.send_id == transport.probe_receipt.send_id  # failed retry reused
        assert len(fake_bot.documents) == 1
        upload = fake_bot.documents[0]
        assert upload["chat_id"] == TELEGRAM_OWNER_CHAT_ID
        assert upload["bytes"] == b"probe artifact"
        assert upload["caption"] == "caption"
        assert upload["filename"] == f"{transport.probe_artifact_id}.txt"
        assert upload["parse_mode"] is None
    finally:
        await runtime.stop()


async def test_artifact_egress_fails_closed_when_telegram_is_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without Telegram the gateway egress port returns ``telegram_unavailable``."""
    settings = build_settings(tmp_path, telegram_enabled=False, gateway_enabled=True)
    wiring = make_gateway_runtime(tmp_path, monkeypatch, settings=settings)
    runtime = wiring.runtime
    await runtime.start()
    try:
        assert runtime.telegram is None
        assert runtime.media_store is not None
        assert runtime.media_egress is not None
        assert runtime.media_uploader is not None
        assert runtime.media_uploader._resolve_bot() is None
        services = runtime.gateway_services
        assert services is not None
        assert isinstance(services.artifact, MediaArtifactEgress)

        record = await runtime.media_store.save_artifact(
            b"offline artifact",
            owner_chat_id=TELEGRAM_OWNER_CHAT_ID,
            direction="egress",
            declared_name="offline.txt",
        )
        receipt = await services.artifact.send(
            record.artifact_id, TELEGRAM_OWNER_CHAT_ID, "caption", 30.0
        )
        assert receipt.ok is False
        assert receipt.status == "failed"
        assert receipt.error_code == "telegram_unavailable"
        assert receipt.telegram_message_id is None
        assert receipt.send_id.startswith("snd_")
        assert receipt.size_bytes == len(b"offline artifact")
        assert receipt.kind is MediaKind.document
        assert "media-cleanup" in {task.get_name() for task in asyncio.all_tasks()}
    finally:
        await runtime.stop()


class RecordingUploader:
    """A fake ``TelegramFileUploader`` recording one upload receipt."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def upload(
        self,
        chat_id: int,
        handle: EgressHandle,
        *,
        caption: str | None,
        filename: str,
        mime: str,
        deadline_s: float,
    ) -> UploadReceipt:
        """Record the verified handle contents and report delivery."""
        data = handle.stream.read()
        self.calls.append(
            {
                "chat_id": chat_id,
                "artifact_id": handle.artifact_id,
                "bytes": data,
                "caption": caption,
                "filename": filename,
                "mime": mime,
                "deadline_s": deadline_s,
                "has_path": hasattr(handle, "path"),
            }
        )
        return UploadReceipt(
            ok=True,
            telegram_message_id=7001,
            error_code=None,
            retry_after_s=None,
        )


async def test_gateway_artifact_works_through_injected_uploader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gateway port is the real egress over an injected fake uploader."""
    uploader = RecordingUploader()
    created: list[dict[str, Any]] = []

    def _factory(*, bot_provider: Any, limiter: Any, clock: Any) -> RecordingUploader:
        created.append({"bot_provider": bot_provider, "limiter": limiter, "clock": clock})
        return uploader

    monkeypatch.setattr(lifecycle_module, "TelegramFileUploader", _factory)
    wiring = make_gateway_runtime(tmp_path, monkeypatch)
    runtime = wiring.runtime
    await runtime.start()
    try:
        assert len(created) == 1
        assert callable(created[0]["bot_provider"])
        assert runtime.media_uploader is uploader
        assert runtime.media_store is not None
        assert runtime.media_egress is not None
        services = runtime.gateway_services
        assert services is not None
        assert isinstance(services.artifact, MediaArtifactEgress)

        record = await runtime.media_store.save_artifact(
            b"injected artifact",
            owner_chat_id=TELEGRAM_OWNER_CHAT_ID,
            direction="egress",
            declared_name="report.txt",
        )
        receipt = await services.artifact.send(
            record.artifact_id, TELEGRAM_OWNER_CHAT_ID, "report caption", 45.0
        )
        assert receipt.ok is True
        assert receipt.status == "delivered"
        assert receipt.telegram_message_id == 7001
        assert receipt.error_code is None
        assert receipt.sha256 == hashlib.sha256(b"injected artifact").hexdigest()
        assert len(uploader.calls) == 1
        call = uploader.calls[0]
        assert call["chat_id"] == TELEGRAM_OWNER_CHAT_ID
        assert call["artifact_id"] == record.artifact_id
        assert call["bytes"] == b"injected artifact"
        assert call["caption"] == "report caption"
        assert call["filename"] == f"{record.artifact_id}.txt"
        assert call["mime"] == "text/plain"
        assert call["has_path"] is False
        assert call["deadline_s"] == 45.0
    finally:
        await runtime.stop()


# --------------------------------------------------------------------------- #
# Telegram/media audit hook wiring (P8-2-B1c-W)
# --------------------------------------------------------------------------- #


async def test_telegram_audit_hook_persists_unknown_user_and_notification_rows(
    tmp_path: Path,
) -> None:
    """Unknown-user refusals and delivered notifications reach ``audit_logs``."""
    from telegram.ext import ApplicationHandlerStop

    captured: list[TelegramBot] = []
    fake_bot = FakeBotSurface()
    settings = build_settings(
        tmp_path,
        telegram_enabled=True,
        gateway_enabled=False,
        audit_dir=tmp_path / "audit",
    )
    runtime = Runtime(
        settings,
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        telegram_factory=real_bot_factory(captured, bot=fake_bot),
        studio_client_factory=RecordingStudioClientFactory(),
        studio_chat_factory=RecordingStudioChatFactory(),
    )
    await runtime.start()
    try:
        assert len(captured) == 1
        assert captured[0]._audit is runtime._gateway_audit_sink
        assert runtime.media_store is not None
        assert runtime.media_store.audit_hook is runtime._gateway_audit_sink

        user_id = 987654321
        update = SimpleNamespace(
            update_id=1,
            effective_user=SimpleNamespace(id=user_id, is_bot=False),
            effective_chat=SimpleNamespace(id=user_id, type="private"),
        )
        context = SimpleNamespace(bot=fake_bot)
        with pytest.raises(ApplicationHandlerStop):
            await captured[0].gate(update, context)
        assert fake_bot.messages  # one short refusal went out

        notification_id = "ntf_" + "7" * 16
        body = "PRIVATE-BODY-MARKER-4242"
        origin = Origin(module="mcp", corr_id="corr_" + "0" * 16, received_at=START)
        port = runtime.notification_port
        assert port is not None
        assert port._audit is runtime._gateway_audit_sink
        receipt = await port.submit(
            NotifyRequest(
                notification_id=notification_id,
                owner_chat_id=TELEGRAM_OWNER_CHAT_ID,
                level=NotifyLevel.info,
                task_id=None,
                text=body,
                dedupe_key=None,
                origin=origin,
            ),
            deadline_s=2.0,
        )
        assert receipt.ok is True
        assert receipt.status == "delivered"

        database = runtime.db
        assert database is not None
        rows = await wait_for_audit_rows(database, 2)
        by_event: dict[str, list[AuditRecord]] = {}
        for row in rows:
            by_event.setdefault(row.event, []).append(row)
        assert set(by_event) == {
            "telegram.unknown_user",
            "telegram.notification.delivered",
        }
        unknown = by_event["telegram.unknown_user"][0]
        assert unknown.origin_module == "telegram"
        assert unknown.outcome is Outcome.rejected
        assert unknown.error_code == "forbidden_actor"
        assert unknown.severity == "warning"
        assert unknown.decided_by is None
        assert unknown.notification_id is None
        notification = by_event["telegram.notification.delivered"][0]
        assert notification.origin_module == "telegram"
        assert notification.outcome is Outcome.ok
        assert notification.notification_id == notification_id
        assert notification.error_code is None
        assert notification.severity == "info"

        blob = repr(rows)
        assert str(user_id) not in blob
        assert body not in blob
        for secret in (GATEWAY_TOKEN, TELEGRAM_TOKEN, STUDIO_KEY):
            assert secret not in blob
        assert str(tmp_path) not in blob
    finally:
        await runtime.stop()

    exported = tmp_path / "audit" / audit_file_name(START.date())
    text = exported.read_text(encoding="utf-8")
    assert body not in text
    assert str(user_id) not in text
    assert str(tmp_path) not in text
    for secret in (GATEWAY_TOKEN, TELEGRAM_TOKEN, STUDIO_KEY):
        assert secret not in text
    assert "telegram.unknown_user" in text
    assert "telegram.notification.delivered" in text


async def test_media_audit_hook_persists_ingest_sweep_and_egress_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Media ingest, failed ingest, sweep and egress rows appear with no path/body."""
    uploader = RecordingUploader()

    def _factory(*, bot_provider: Any, limiter: Any, clock: Any) -> RecordingUploader:
        return uploader

    monkeypatch.setattr(lifecycle_module, "TelegramFileUploader", _factory)
    settings = build_settings(
        tmp_path,
        telegram_enabled=True,
        gateway_enabled=True,
        audit_dir=tmp_path / "audit",
    )
    wiring = make_gateway_runtime(tmp_path, monkeypatch, settings=settings)
    runtime = wiring.runtime
    await runtime.start()
    store = runtime.media_store
    egress = runtime.media_egress
    assert store is not None
    assert egress is not None
    try:
        assert store.audit_hook is runtime._gateway_audit_sink
        assert egress.audit_hook is runtime._gateway_audit_sink

        data = b"media-body-marker-4242"
        filename = "secret-filename-marker.txt"
        record = await store.save_artifact(
            data,
            owner_chat_id=TELEGRAM_OWNER_CHAT_ID,
            direction="egress",
            declared_name=filename,
        )
        origin = Origin(module="media", corr_id="corr_" + "0" * 16, received_at=START)
        with pytest.raises(UnslothRemoteError) as info:
            await store.ingest(
                MediaIngestRequest(
                    owner_chat_id=TELEGRAM_OWNER_CHAT_ID,
                    declared_name="../../evil/payload.bin",
                    declared_mime=None,
                    declared_size_bytes=10**9,
                    source_update_id=None,
                    stream=object(),
                    origin=origin,
                ),
                origin=origin,
            )
        assert info.value.code == "media_too_large"
        caption = "SECRET-CAPTION-MARKER"
        receipt = await egress.send(
            record.artifact_id, TELEGRAM_OWNER_CHAT_ID, caption, deadline_s=30.0
        )
        assert receipt.ok is True
        assert receipt.status == "delivered"
        await store.sweep(runtime.clock.now())

        database = runtime.db
        assert database is not None
        rows = await wait_for_audit_rows(database, 4)
        by_event: dict[str, list[AuditRecord]] = {}
        for row in rows:
            by_event.setdefault(row.event, []).append(row)
        assert set(by_event) == {
            "media.ingested",
            "media.ingest_failed",
            "media.swept",
            "media.egress.delivered",
        }
        ingested = by_event["media.ingested"][0]
        assert ingested.origin_module == "media"
        assert ingested.outcome is Outcome.ok
        assert ingested.artifact_id == record.artifact_id
        assert ingested.sha256 == record.sha256
        assert ingested.size_bytes == len(data)
        failed = by_event["media.ingest_failed"][0]
        assert failed.origin_module == "media"
        assert failed.outcome is Outcome.failed
        assert failed.error_code == "media_too_large"
        assert failed.artifact_id is None
        swept = by_event["media.swept"][0]
        assert swept.origin_module == "media"
        assert swept.outcome is Outcome.ok
        delivered = by_event["media.egress.delivered"][0]
        assert delivered.origin_module == "media"
        assert delivered.outcome is Outcome.ok
        assert delivered.send_id == receipt.send_id
        assert delivered.artifact_id == record.artifact_id
        assert delivered.sha256 == record.sha256
        assert delivered.size_bytes == len(data)
        assert delivered.error_code is None

        blob = repr(rows)
        for forbidden in (
            filename,
            caption,
            data.decode("utf-8"),
            str(tmp_path),
            "payload.bin",
            "evil",
            GATEWAY_TOKEN,
            TELEGRAM_TOKEN,
            STUDIO_KEY,
        ):
            assert forbidden not in blob
    finally:
        await runtime.stop()

    # Stop/rollback cleanup: hooks detached and no audit/sweeper task survives.
    assert store.audit_hook is None
    assert egress.audit_hook is None
    assert runtime.media_store is None
    assert runtime.media_egress is None
    await asyncio.sleep(0)
    names = {task.get_name() for task in asyncio.all_tasks()}
    for task_name in ("gateway-audit-sink", "unsloth-audit-exporter", "media-cleanup"):
        assert task_name not in names
    exported = tmp_path / "audit" / audit_file_name(START.date())
    text = exported.read_text(encoding="utf-8")
    for forbidden in (filename, caption, data.decode("utf-8"), str(tmp_path), "payload.bin"):
        assert forbidden not in text


async def test_telegram_and_media_audit_mapping_sanitises_fields(tmp_path: Path) -> None:
    """Queued/failed variants map safely and path-shaped/oversized values are dropped."""
    settings = build_settings(tmp_path, audit_dir=tmp_path / "audit")
    runtime = make_runtime(tmp_path, settings=settings)
    await runtime.start()
    try:
        hook = runtime._gateway_audit_sink
        assert hook is not None
        notification_id = "ntf_" + "8" * 16
        send_id = "snd_" + "9" * 16
        digest = "a" * 64
        hook(
            "telegram.notification.queued",
            {
                "notification_id": notification_id,
                "status": "queued",
                "error_code": "telegram_unavailable",
                "outcome": "queued",
            },
        )
        hook(
            "telegram.notification.failed",
            {
                "notification_id": notification_id,
                "status": "failed",
                "error_code": "telegram_rejected",
                "outcome": "failed",
            },
        )
        hook(
            "media.egress.queued",
            {
                "send_id": send_id,
                "artifact_id": "art_" + "a" * 22,
                "error_code": None,
                "size_bytes": 10,
                "sha256": digest,
            },
        )
        hook(
            "media.egress.failed",
            {
                "send_id": send_id,
                "artifact_id": "/etc/passwd",
                "error_code": "telegram_unavailable",
                "size_bytes": -5,
                "sha256": "not-a-digest",
            },
        )
        hook(
            "media.ingested",
            {
                "artifact_id": "../escape",
                "sha256": "bad",
                "size_bytes": "huge",
                "outcome": "ok",
            },
        )
        hook("media.swept", {"deleted": 2, "failures": 1, "outcome": "partial"})

        database = runtime.db
        assert database is not None
        rows = await wait_for_audit_rows(database, 6)
        by_event: dict[str, list[AuditRecord]] = {}
        for row in rows:
            by_event.setdefault(row.event, []).append(row)
        queued = by_event["telegram.notification.queued"][0]
        assert queued.outcome is Outcome.ok
        assert queued.error_code == "telegram_unavailable"
        assert queued.notification_id == notification_id
        failed = by_event["telegram.notification.failed"][0]
        assert failed.outcome is Outcome.failed
        assert failed.error_code == "telegram_rejected"
        assert failed.severity == "warning"
        egress_queued = by_event["media.egress.queued"][0]
        assert egress_queued.outcome is Outcome.ok
        assert egress_queued.send_id == send_id
        assert egress_queued.sha256 == digest
        assert egress_queued.size_bytes == 10
        egress_failed = by_event["media.egress.failed"][0]
        assert egress_failed.outcome is Outcome.failed
        assert egress_failed.artifact_id is None
        assert egress_failed.sha256 is None
        assert egress_failed.size_bytes is None
        ingested = by_event["media.ingested"][0]
        assert ingested.artifact_id is None
        assert ingested.sha256 is None
        assert ingested.size_bytes is None
        partial = by_event["media.swept"]
        assert len(partial) == 1
        assert partial[0].outcome is Outcome.failed  # partial maps to failed outcome
        assert partial[0].severity == "warning"
    finally:
        await runtime.stop()


async def test_a_failing_audit_hook_never_breaks_telegram_or_media(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A raising hook is swallowed by emitters; startup, notify and ingest still work."""

    def _boom(self: object, _event: str, _fields: Any) -> None:
        raise RuntimeError("forced audit hook failure")

    monkeypatch.setattr(lifecycle_module._GatewayAuditSink, "__call__", _boom)
    settings = build_settings(
        tmp_path,
        telegram_enabled=True,
        gateway_enabled=False,
        audit_dir=tmp_path / "audit",
    )
    fake_bot = FakeBotSurface()
    transport = FakeTransport(sender=fake_bot)
    runtime = Runtime(
        settings,
        clock=ManualClock(START),
        ids=SequenceIdGenerator(),
        cwd=tmp_path,
        telegram_factory=RecordingFactory(transport),
        studio_client_factory=RecordingStudioClientFactory(),
        studio_chat_factory=RecordingStudioChatFactory(),
    )
    await runtime.start()
    try:
        assert runtime.is_running is True
        notification = await runtime.notification_port.submit(  # type: ignore[union-attr]
            NotifyRequest(
                notification_id="ntf_" + "0" * 16,
                owner_chat_id=TELEGRAM_OWNER_CHAT_ID,
                level=NotifyLevel.info,
                task_id=None,
                text="BODY-MARKER-STILL-DELIVERED",
                dedupe_key=None,
                origin=Origin(module="mcp", corr_id="corr_" + "0" * 16, received_at=START),
            ),
            deadline_s=2.0,
        )
        assert notification.ok is True
        assert notification.status == "delivered"
        assert runtime.media_store is not None
        record = await runtime.media_store.save_artifact(
            b"still-ingested",
            owner_chat_id=TELEGRAM_OWNER_CHAT_ID,
            direction="egress",
            declared_name="still.txt",
        )
        assert record.artifact_id.startswith("art_")
        text = (tmp_path / "logs" / "app.jsonl").read_text(encoding="utf-8")
        assert "BODY-MARKER-STILL-DELIVERED" not in text
        assert str(tmp_path) not in text
        for secret in (GATEWAY_TOKEN, TELEGRAM_TOKEN, STUDIO_KEY):
            assert secret not in text
    finally:
        await runtime.stop()


async def test_audit_mapping_failure_is_swallowed_and_logged_without_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sink mapping error logs the event name/class only and never breaks the caller."""

    def _boom(self: object, _event: str, _fields: Any) -> Any:
        raise RuntimeError(f"boom {TELEGRAM_TOKEN} under {tmp_path}")

    monkeypatch.setattr(lifecycle_module._GatewayAuditSink, "_to_record", _boom)
    settings = build_settings(tmp_path, audit_dir=tmp_path / "audit")
    runtime = make_runtime(tmp_path, settings=settings)
    await runtime.start()
    try:
        hook = runtime._gateway_audit_sink
        assert hook is not None
        hook("telegram.unknown_user", {"outcome": "rejected", "error_code": "forbidden_actor"})
        records = log_records(tmp_path)
        failures = [
            record for record in records if record.get("event") == "audit.gateway_map_failed"
        ]
        assert failures
        assert failures[-1].get("audit_event") == "telegram.unknown_user"
        assert failures[-1].get("error_class") == "RuntimeError"
        text = (tmp_path / "logs" / "app.jsonl").read_text(encoding="utf-8")
        assert TELEGRAM_TOKEN not in text
        assert str(tmp_path) not in text
        assert "boom" not in text
    finally:
        await runtime.stop()


async def test_audit_hooks_are_detached_on_rollback(tmp_path: Path) -> None:
    """A failed start clears the media/egress hooks and leaves no audit task."""
    captured: dict[str, Any] = {}

    class _ProbeTransport(FakeTransport):
        async def start(self) -> None:
            runtime = self.runtime
            assert runtime is not None
            captured["store"] = runtime.media_store
            captured["egress"] = runtime.media_egress
            assert runtime.media_store is not None
            assert runtime.media_store.audit_hook is runtime._gateway_audit_sink
            assert runtime.media_egress is not None
            assert runtime.media_egress.audit_hook is runtime._gateway_audit_sink
            raise UnslothRemoteError("telegram_unavailable", message="forced")

    wiring = make_chat_runtime(tmp_path, transport=_ProbeTransport())
    runtime = wiring.runtime
    with pytest.raises(UnslothRemoteError):
        await runtime.start()

    assert runtime.phase is RuntimePhase.FAILED
    assert captured["store"] is not None and captured["store"].audit_hook is None
    assert captured["egress"] is not None and captured["egress"].audit_hook is None
    assert runtime.media_store is None
    assert runtime.media_egress is None
    assert runtime.db is None
    await asyncio.sleep(0)
    names = {task.get_name() for task in asyncio.all_tasks()}
    for task_name in ("gateway-audit-sink", "unsloth-audit-exporter", "media-cleanup"):
        assert task_name not in names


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
        self.telegram_state = TELEGRAM_DISABLED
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
    ("module_path", "wires_telegram"),
    [(Path(lifecycle_module.__file__), True), (Path(main_module.__file__), False)],
    ids=["lifecycle", "main"],
)
def test_core_root_wires_no_forbidden_transport(module_path: Path, wires_telegram: bool) -> None:
    """Only the Telegram and Studio transports may enter the composition root.

    ``unsloth_remote.security`` has been **allowed** since P2-1b: loading the secret file
    is step 3 of the frozen startup order (``ARCHITECTURE.md`` §1.4), and the security
    package is a trust-boundary *source*, not a transport. Since **P3-1b** the
    composition root may also import ``unsloth_remote.telegram`` — it is the one feature
    transport the runtime starts and stops itself (``lifecycle.py``). Since **P3-4b** it
    may import ``unsloth_remote.studio`` as well: the runtime builds and closes the one
    chat client ``/chat`` needs. Since **P7-4a** ``lifecycle.py`` may also import
    ``unsloth_remote.mcp``: it constructs and starts the upstream gateway server and its
    services. Since **P5-8c** ``lifecycle.py`` may import ``unsloth_remote.media``: it
    owns the filesystem media store, the real artifact egress and the cleanup sweeper.
    Everything else that can send, receive, listen or execute stays out until
    its own phase wires it, and ``main.py`` in particular never drives a transport
    directly: it owns the entry point, not the wiring. A direct
    ``python-telegram-bot`` import (``telegram``) stays forbidden in both files, because
    PTB is driven only inside ``unsloth_remote.telegram``.
    """
    forbidden = (
        "unsloth_remote.agents",
        "httpx",
        "uvicorn",
    )
    imported = _imported_modules(module_path)
    violations = [
        name
        for name in sorted(imported)
        if name.startswith(forbidden) or name == "telegram" or name.startswith("telegram.")
    ]
    assert violations == []
    uses_telegram = any(name.startswith("unsloth_remote.telegram") for name in imported)
    assert uses_telegram is wires_telegram
    uses_mcp = any(name.startswith("unsloth_remote.mcp") for name in imported)
    assert uses_mcp is wires_telegram
    # P5-8c: lifecycle constructs the media store/egress and cleanup sweeper; main
    # remains an entry point that imports no feature transport/package directly.
    uses_media = any(name.startswith("unsloth_remote.media") for name in imported)
    assert uses_media is wires_telegram


def test_studio_is_imported_only_by_the_composition_root() -> None:
    """``unsloth_remote.studio`` may be imported by ``lifecycle``/``main`` and nothing else.

    P3-4b moves the Studio client from "a later phase" to "a transport the runtime owns",
    so the allow-list is exactly the two composition-root modules. Everything under
    ``unsloth_remote/studio/`` is skipped (its modules import each other relatively and
    are the package itself); every other module must reach Studio through an injected
    port instead of importing the client.
    """
    package = Path(lifecycle_module.__file__).resolve().parent
    allowed = {"lifecycle.py", "main.py"}
    offenders: list[str] = []
    for path in sorted(package.rglob("*.py")):
        relative = path.relative_to(package)
        if relative.parts[0] == "studio":
            continue
        imported = _imported_modules(path)
        if any(name.startswith("unsloth_remote.studio") for name in imported):
            if str(relative) not in allowed:
                offenders.append(str(relative))
    assert offenders == []
    lifecycle_imports = _imported_modules(Path(lifecycle_module.__file__))
    assert "unsloth_remote.studio" in lifecycle_imports
    assert "unsloth_remote.studio.chat" in lifecycle_imports
