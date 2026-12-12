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
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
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
    SecuritySettings,
    Settings,
    StudioSettings,
    TelegramSettings,
)
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.events import EventBus
from unsloth_remote.lifecycle import (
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
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.health import ComponentStatus, HealthSnapshot
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import (
    ChatRequest,
    ChatResult,
    LoadedModel,
    MessageRecord,
    SessionKey,
    SessionRecord,
    TelegramHealth,
)
from unsloth_remote.storage import Database, ReconcileOptions, faults
from unsloth_remote.studio import StudioClient
from unsloth_remote.studio.chat import StudioChat
from unsloth_remote.telegram import BotState, ChatLimits, TelegramBot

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
    telegram_enabled: bool = False,
    telegram_token: str | None = TELEGRAM_TOKEN,
    telegram_owner: bool = True,
    studio_api_key: str | None = STUDIO_KEY,
) -> Settings:
    """Build one valid, immutable settings snapshot rooted at ``tmp_path``.

    The gateway is disabled: P2-5 does not bind a listener, and a disabled gateway
    needs no token, so no secret is ever created by a test. ``security.secret_file``
    is an absolute path under ``tmp_path`` that does not exist, so the unloaded-file
    guard stays quiet unless a test creates it on purpose.

    ``telegram`` is disabled by default (the P2-5 contract). A test that exercises
    P3-1b passes ``telegram_enabled=True`` and gets a synthetic token plus the owner
    identity; ``telegram_owner=False`` builds settings the transport must refuse.

    ``studio`` carries a synthetic API key by default because P3-4b builds the real
    ``StudioClient`` whenever the transport is enabled (it refuses to exist without a
    credential). ``studio_api_key=None`` is the "no Studio credential" case a test
    asserts fails closed.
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
    ) -> None:
        """Create the fake transport. Failure modes: none."""
        self.poller = POLL_STOPPED
        self.started = 0
        self.stopped = 0
        self.fail_start = fail_start
        self.fail_stop = fail_stop
        self.runtime = runtime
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

    def __init__(self, *, fail_initialize: BaseException | None = None) -> None:
        """Create the fake application. Failure modes: none."""
        self.updater = FakeUpdater()
        self.bot = object()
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
    captured: list[TelegramBot], *, fail_initialize: BaseException | None = None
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
    ) -> TelegramBot:
        def _application_factory(_settings: TelegramSettings) -> FakeApplication:
            return FakeApplication(fail_initialize=fail_initialize)

        bot = TelegramBot(
            settings,
            health=health,
            application_factory=_application_factory,
            ids=ids,
            clock=clock,
            chat=chat,
            sessions=sessions,
            persona_slug=persona_slug,
            chat_limits=chat_limits,
        )
        captured.append(bot)
        return bot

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
    chat client ``/chat`` needs. Everything else that can send, receive, listen or
    execute stays out until its own phase wires it, and ``main.py`` in particular never
    drives a transport directly: it owns the entry point, not the wiring. A direct
    ``python-telegram-bot`` import (``telegram``) stays forbidden in both files, because
    PTB is driven only inside ``unsloth_remote.telegram``.
    """
    forbidden = (
        "unsloth_remote.mcp",
        "unsloth_remote.media",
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
