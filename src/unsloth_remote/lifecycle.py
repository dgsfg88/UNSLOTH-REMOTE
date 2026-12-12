"""Process lifecycle and composition root (task P2-5, ``ARCHITECTURE.md`` §1.4).

One :class:`Runtime` object owns the start and stop sequence of the core platform.
It is the only place that knows the concrete storage, events, monitoring and secret
classes (§2.2 rule 5) and it holds **no business logic**: it wires, starts, reports
health and stops. Telegram, Studio, the MCP gateway and media are deliberately absent —
later phases add them at the marked points, not here.

Startup order (``ARCHITECTURE.md`` §1.4, steps 1-6 plus readiness)
------------------------------------------------------------------

#. **config** — the immutable :class:`~unsloth_remote.config.Settings` snapshot;
   refuse a non-loopback ``gateway.host`` (§4.5.4, ``SECURITY.md`` §2 rule 1).
   When the runtime loads the configuration itself it first builds a
   :class:`~unsloth_remote.security.secrets.SecretFileProvider` from the environment
   and passes it to ``load_settings``, so ``secrets/secrets.env`` is a real source
   (P2-1b) and never silently ignored.
#. **logging** — :func:`~unsloth_remote.monitoring.logging.configure_logging`, kept
   as one :class:`~unsloth_remote.monitoring.logging.LoggingSetup`; logging is second
   so every later failure is recorded.
#. **secrets** — the real §1.4 step 3 check (SR-06, SR-09): the provider's loaded
   path is compared with the validated ``security.secret_file`` (a mismatch or an
   unread file fails closed before storage), then
   :func:`~unsloth_remote.security.secrets.verify_effective_secrets` re-checks
   distinctness over the merged tree.
#. **storage** — ``Database.open``: create, integrity-check, back up and migrate.
#. **reconcile** — the frozen §4.6.3 repair pass, **before** the bus and before any
   listener. With ``gateway.rotation_grace_s = 0`` every pending approval and
   question is expired with ``token_rotated`` first (H-3, §3.6).
#. **events** — the bounded journal plus the bus, started as one unit.
#. **health** — register ``config``/``storage``/``events``/``logging``, take the
   first observation, and require readiness before serving anything.
#. **ready** — the runtime is running.

Shutdown is the reverse order (§1.3): mark not ready, drain and stop the bus, close
the database with ``PRAGMA wal_checkpoint(TRUNCATE)``, flush the log handlers.
Every step is idempotent; a failed start rolls back what it created and leaves the
runtime ``failed``, never half-running.

Secrets never hot-reload (§4.5.5)
---------------------------------

The provider is built from one environment snapshot when the runtime is constructed,
and that snapshot stays authoritative for the process lifetime. A rotation takes
effect through a **new runtime** (a process restart), which builds a fresh provider:
:func:`build_secret_provider` is the single seam a reload path must call, and the
tests assert a second runtime sees the rotated file while the first one does not.
The frozen §4.5.5 reload entry point is not wired yet — it also owes a
``config.reloaded`` audit row, which the audit sink (P7-2) does not provide.

No module-level state
---------------------

There is no global runtime, database, bus, provider or settings cache in this module:
a test can create two runtimes and they do not see each other. The only module-level
objects are an immutable enum and a logger handle.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Final

from unsloth_remote.config import (
    CONFIG_INVALID,
    CONFIG_LOOPBACK_REFUSED,
    ConfigError,
    Settings,
    load_settings,
)
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.events import EventBus, EventJournal, RepositoryJournalStore
from unsloth_remote.monitoring.clock import SystemClock
from unsloth_remote.monitoring.health import (
    CheckOutcome,
    HealthCheck,
    HealthRegistry,
    HealthSnapshot,
)
from unsloth_remote.monitoring.ids import SystemIdGenerator
from unsloth_remote.monitoring.logging import (
    ComponentLogger,
    LoggingSetup,
    configure_logging,
    get_logger,
)
from unsloth_remote.ports import Clock, IdGenerator
from unsloth_remote.security.secrets import SecretFileProvider, verify_effective_secrets
from unsloth_remote.storage import Database, ReconcileOptions, reconcile
from unsloth_remote.storage.records import ReconciliationReport

__all__ = [
    "CHECK_TIMEOUT_S",
    "HEALTH_COMPONENTS",
    "LifecycleStep",
    "Runtime",
    "RuntimePhase",
    "build_secret_provider",
]

_LOG: Final[ComponentLogger] = get_logger("main")

#: Per-probe budget for the four startup health components (§4.7). A local probe that
#: takes longer than this is a `down`, not a slow start.
CHECK_TIMEOUT_S: Final[float] = 5.0

#: The components this composition root registers. Later phases add ``studio``,
#: ``telegram`` and ``gateway``; none of them exists yet, and an unregistered component
#: is never reported as ``down`` (§4.7).
HEALTH_COMPONENTS: Final[tuple[str, ...]] = ("config", "storage", "events", "logging")

#: The only loopback literal the gateway may bind (§2 rule 1, §4.5.4).
_LOOPBACK_HOST: Final[str] = "127.0.0.1"


def build_secret_provider(env: Mapping[str, str] | None = None) -> SecretFileProvider:
    """Build a fresh secret-file provider from one environment snapshot (P2-1b).

    This is the one seam through which the composition root reaches ``secrets/``: it
    performs the file read, the owner-only ACL check, the grammar check and the
    effective-distinctness check, and it never re-reads afterwards. A reload must call
    it again rather than reuse a snapshot, because secrets never hot-reload (§4.5.5).

    Args:
        env: the environment snapshot (already copied by the caller); ``None`` means
            ``os.environ``.

    Returns:
        A ready :class:`~unsloth_remote.security.secrets.SecretFileProvider`. A missing
        secret file yields a provider that defines nothing — whether a secret is
        *required* stays ``config``'s decision.

    Failure modes:
        :class:`~unsloth_remote.config.ConfigError`: ``config_secret_file_permissions``
        (ACL), ``config_secret_collision`` (two effective secrets equal) or
        ``config_invalid`` (link, traversal, oversized or malformed file). No error
        carries a secret value or a filesystem path.
    """
    return SecretFileProvider.from_environment(env)


def _canonical(path: Path) -> Path:
    """Return the resolved absolute form of a configured path.

    The provider exposes the canonical identity of the file it loaded
    (``SecretFileProvider.path``), so the configured side must be canonicalised the
    same way before the two are compared: otherwise ``./secrets/../secrets/x.env`` and
    ``secrets/x.env`` would look different when they are the same file.

    Args:
        path: an absolute or relative path; a relative one is resolved by the caller
            against the process working directory, as ``security.secrets`` does.

    Returns:
        ``path.resolve()``, or ``os.path.abspath(path)`` when the platform cannot
        canonicalise it — the same fallback ``security.secrets._resolve_identity`` uses,
        so the two values stay comparable.

    Failure modes: none; the fallback never raises for a path under test.
    """
    try:
        return path.resolve()
    except OSError:  # pragma: no cover - resolve() succeeds for these paths in practice
        return Path(os.path.abspath(path))


class RuntimePhase(StrEnum):
    """The coarse lifecycle state of one :class:`Runtime`.

    ``created`` → ``starting`` → ``running`` → ``stopping`` → ``stopped``, with
    ``failed`` when a start rolled back. The phase is what :meth:`Runtime.start` and
    :meth:`Runtime.stop` switch on to stay idempotent; it is never derived from the
    presence of an attribute.
    """

    CREATED = "created"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


class LifecycleStep(StrEnum):
    """One completed lifecycle step, recorded for diagnostics and tests.

    :attr:`Runtime.steps` is the ordered trace. It is the executable form of
    ``ARCHITECTURE.md`` §1.4, so a test can assert the contract without patching
    internals: a startup trace always begins
    ``config, logging, secrets, storage, reconcile, events, health, ready``.
    """

    CONFIG = "config"
    LOGGING = "logging"
    SECRETS = "secrets"
    STORAGE = "storage"
    RECONCILE = "reconcile"
    EVENTS = "events"
    HEALTH = "health"
    READY = "ready"
    ROLLBACK = "rollback"
    STOP = "stop"
    DRAIN = "drain"
    STORAGE_CLOSED = "storage_closed"
    LOGS_FLUSHED = "logs_flushed"
    STOPPED = "stopped"


def _internal(message: str) -> UnslothRemoteError:
    """Build the §4.4.2 catch-all error used for a lifecycle wiring defect.

    Args:
        message: one plain sentence naming the step, never a path or a secret.

    Returns:
        ``UnslothRemoteError("internal")`` with ``retryable=False``.

    Failure modes: none.
    """
    return UnslothRemoteError("internal", message=message)


class Runtime:
    """The composition root of the core platform: wire, start, report, stop.

    One instance per process, created by :mod:`unsloth_remote.main` and nowhere else.
    It owns the clock, the id generator, the database, the event journal/bus and the
    health registry; it exposes them as read-only attributes for the modules that will
    be wired in later phases (Telegram, MCP gateway, media, agents).

    Args:
        settings: the immutable snapshot. ``None`` loads it once through
            :func:`~unsloth_remote.config.load_settings` **with a fresh secret-file
            provider** (see :func:`build_secret_provider`). A runtime never re-reads
            the environment or the secret file (§4.8.8).
        clock: injected :class:`~unsloth_remote.ports.Clock`; defaults to
            :class:`~unsloth_remote.monitoring.clock.SystemClock`.
        ids: injected :class:`~unsloth_remote.ports.IdGenerator`; defaults to
            :class:`~unsloth_remote.monitoring.ids.SystemIdGenerator`.
        cwd: base directory for relative configured paths (``database.path``,
            ``logging.file``); defaults to :func:`pathlib.Path.cwd`.
        env: the environment snapshot used for the settings load and the secret-file
            provider. It is copied once here, so the provider and ``load_settings``
            always see the same mapping (that is what lets the provider detect an
            environment/file collision). ``None`` means ``os.environ``; tests and
            embedding pass a mapping and never touch the process environment.

    Failure modes of the constructor:
        * :class:`~unsloth_remote.config.ConfigError` (``config_*``) when the snapshot is
          loaded and invalid, including a secret-file ACL failure, a malformed or
          linked secret file and a collision between two effective secrets. No handler
          is installed yet, so ``main`` prints only the fixed §4.4.2 sentence.
        * Nothing else: no file, engine, thread, task or listener is created before
          :meth:`start`.

    The class is not thread-safe; it is driven by one asyncio task on one loop.
    """

    __slots__ = (
        "_bus",
        "_checkpoint_result",
        "_clock",
        "_cwd",
        "_db",
        "_env",
        "_health",
        "_ids",
        "_journal",
        "_lock",
        "_log_setup",
        "_phase",
        "_provider",
        "_reconcile_report",
        "_settings",
        "_steps",
    )

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        """Build an unstarted runtime (see the class docstring)."""
        snapshot: Mapping[str, str] = dict(os.environ) if env is None else dict(env)
        self._env: Mapping[str, str] = snapshot
        provider: SecretFileProvider | None
        if settings is None:
            provider = build_secret_provider(snapshot)
            resolved = load_settings(env=snapshot, secret_provider=provider)
        else:
            # An injected snapshot is authoritative: the calling process owns secret
            # loading, so this runtime holds no provider (step 3 still re-checks the
            # merged tree and refuses an unread secret file).
            provider = None
            resolved = settings
        self._provider: SecretFileProvider | None = provider
        self._settings: Settings = resolved
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._ids: IdGenerator = ids if ids is not None else SystemIdGenerator()
        self._cwd: Path = Path.cwd() if cwd is None else Path(cwd)
        self._phase: RuntimePhase = RuntimePhase.CREATED
        self._steps: list[LifecycleStep] = []
        self._lock = asyncio.Lock()
        self._db: Database | None = None
        self._bus: EventBus | None = None
        self._journal: EventJournal | None = None
        self._log_setup: LoggingSetup | None = None
        self._reconcile_report: ReconciliationReport | None = None
        self._checkpoint_result: tuple[int, int, int] | None = None
        self._health = HealthRegistry.from_settings(self._settings, now=self._clock.now)
        # Not live until `ready`: a snapshot taken before startup must not advertise
        # readiness, and HealthRegistry treats an empty registry as "unknown".
        self._health.mark_stopped()

    # -- inspection -------------------------------------------------------- #

    @property
    def settings(self) -> Settings:
        """The immutable settings snapshot this runtime was built with (§4.8.8)."""
        return self._settings

    @property
    def clock(self) -> Clock:
        """The injected clock — the only time source of the process (§4.8.1)."""
        return self._clock

    @property
    def ids(self) -> IdGenerator:
        """The injected id generator (§4.8.2, Q-4.5)."""
        return self._ids

    @property
    def secret_provider(self) -> SecretFileProvider | None:
        """The secret-file snapshot built at construction, or ``None`` when injected.

        It is the provider that supplied the secrets of :attr:`settings`; it never
        re-reads the file and it is shared by nothing else. A rotation is visible only
        through a new runtime (§4.5.5, "secrets never hot-reload").
        """
        return self._provider

    @property
    def phase(self) -> RuntimePhase:
        """The current :class:`RuntimePhase`."""
        return self._phase

    @property
    def steps(self) -> tuple[LifecycleStep, ...]:
        """Every completed lifecycle step, oldest first (``ARCHITECTURE.md`` §1.4)."""
        return tuple(self._steps)

    @property
    def db(self) -> Database | None:
        """The open database, or ``None`` before start / after stop or rollback."""
        return self._db

    @property
    def bus(self) -> EventBus | None:
        """The running event bus, or ``None`` before start / after stop."""
        return self._bus

    @property
    def journal(self) -> EventJournal | None:
        """The event journal attached to the bus, if the events step completed."""
        return self._journal

    @property
    def log_setup(self) -> LoggingSetup | None:
        """The installed logging pipeline, or ``None`` before start / after flush."""
        return self._log_setup

    @property
    def health_registry(self) -> HealthRegistry:
        """The health registry (immutable snapshots, injected probes, §4.7)."""
        return self._health

    @property
    def reconcile_report(self) -> ReconciliationReport | None:
        """The §4.6.3 startup repair report, or ``None`` before the reconcile step."""
        return self._reconcile_report

    @property
    def checkpoint_result(self) -> tuple[int, int, int] | None:
        """SQLite's ``(busy, log_frames, checkpointed_frames)`` from shutdown, if any."""
        return self._checkpoint_result

    @property
    def is_running(self) -> bool:
        """``True`` between a completed :meth:`start` and the beginning of :meth:`stop`."""
        return self._phase is RuntimePhase.RUNNING

    # -- startup ----------------------------------------------------------- #

    async def start(self) -> None:
        """Start the core platform in the frozen §1.4 order.

        Inputs: none.
        Outputs: ``None``. On success :attr:`phase` is ``running``, :attr:`db` and
        :attr:`bus` are set, the four health components report ``ok`` and the runtime
        is ready.

        Failure modes:
            * Propagates the underlying :class:`~unsloth_remote.errors.UnslothRemoteError`
              (``config_*``, ``storage_*``) or the wiring defect it hit. Everything
              already created is rolled back first, so a failed start leaves no open
              database, no bus task and no log handler.
            * :class:`~unsloth_remote.errors.UnslothRemoteError` (``internal``) when the
              runtime is not in ``created`` — a second start after stop, or a re-entrant
              start, is refused rather than half-applied.
            * Propagates :class:`asyncio.CancelledError` after the same rollback.

        Calling it twice while already ``running`` is a no-op.
        """
        async with self._lock:
            if self._phase is RuntimePhase.RUNNING:
                return
            if self._phase is RuntimePhase.STARTING:
                raise _internal("start() is not re-entrant")
            if self._phase is not RuntimePhase.CREATED:
                raise _internal(f"start() is refused from phase {self._phase.value!r}")
            self._phase = RuntimePhase.STARTING
            try:
                self._verify_config()
                self._record(LifecycleStep.CONFIG)
                self._install_logging()
                self._record(LifecycleStep.LOGGING)
                self._verify_secrets()
                self._record(LifecycleStep.SECRETS)
                await self._open_storage()
                self._record(LifecycleStep.STORAGE)
                await self._reconcile()
                self._record(LifecycleStep.RECONCILE)
                await self._start_events()
                self._record(LifecycleStep.EVENTS)
                await self._start_health()
                self._record(LifecycleStep.HEALTH)
                self._record(LifecycleStep.READY)
            except BaseException as exc:
                # BaseException: a cancellation must also close what it opened.
                await self._rollback(exc)
                self._phase = RuntimePhase.FAILED
                raise
            self._phase = RuntimePhase.RUNNING

    def _verify_config(self) -> None:
        """Enforce the loopback invariant the root depends on (§1.4 step 1, §4.5.4).

        ``load_settings`` already applies every cross-field rule; this repeats the one
        that must hold even for an injected snapshot (tests, embedding), because a
        non-loopback gateway would be a public exposure.

        Failure modes:
            :class:`~unsloth_remote.config.ConfigError` (``config_loopback_refused``)
            for a non-loopback ``gateway.host``.
        """
        if self._settings.gateway.host != _LOOPBACK_HOST:
            raise ConfigError(
                CONFIG_LOOPBACK_REFUSED,
                field="gateway.host",
                message="must be the IPv4 literal 127.0.0.1; the gateway has no override",
            )

    def _install_logging(self) -> None:
        """Install the structured logging pipeline and keep its handle (§1.4 step 2).

        Failure modes:
            :class:`ValueError` for a settings-independent defect (bad level, unusable
            redaction pattern). An unusable log file is *not* a failure: it degrades to
            console-only and is visible in the ``logging`` health component.
        """
        self._log_setup = configure_logging(self._settings, now=self._clock.now)
        _LOG.info(
            "app.starting",
            env=self._settings.app.env,
            log_level=self._settings.logging.level,
            gateway_enabled=self._settings.gateway.enabled,
        )

    def _verify_secrets(self) -> None:
        """Run the real §1.4 step 3 secret check (SR-06, SR-09).

        Two independent questions, both fail-closed and both before storage:

        1. **Is the file the provider read the file the settings name?**
           :meth:`~unsloth_remote.security.secrets.SecretFileProvider.from_environment`
           locates the file from the environment (``UNSLOTH_REMOTE_SECURITY__SECRET_FILE``
           or the ``secrets/`` default), while ``security.secret_file`` may also come
           from ``config.yaml``. The provider exposes the resolved identity of what it
           actually loaded, so :meth:`_verify_secret_identity` compares the two: both
           present must be equal, no file loaded must mean nothing exists to be read,
           and an injected snapshot with no provider keeps the unread-file refusal.
        2. **Are the effective secrets pairwise distinct?**
           :func:`~unsloth_remote.security.secrets.verify_effective_secrets` re-checks
           the merged tree, so an environment value colliding with a file value is
           caught even if the provider saw another snapshot.

        The provider has already enforced the file rules itself: one read, no link or
        traversal, size bound, owner-only ACL and pairwise distinctness of the values it
        saw. Only booleans and counts are logged — never a path and never a value.

        Failure modes:
            * ``config_secret_collision`` when two effective secrets are equal.
            * ``config_invalid`` naming ``security.secret_file`` for a path mismatch or
              for an existing file this process did not read.
            Both are value-free and path-free; startup fails closed before storage.
        """
        provider = self._provider
        matched = self._verify_secret_identity()
        verify_effective_secrets(self._settings)
        _LOG.info(
            "app.secrets_verified",
            source="secret_provider" if provider is not None else "settings",
            acl_enforced=None if provider is None else provider.acl_required,
            defined=0 if provider is None else provider.defined,
            file_keys=0 if provider is None else len(provider.names),
            file_matched=matched,
        )

    def _verify_secret_identity(self) -> bool:
        """Compare the loaded secret file with the validated settings path.

        Returns:
            ``True`` when the provider loaded exactly the file
            ``settings.security.secret_file`` names; ``False`` when no file was loaded
            (environment-only secrets) or when the snapshot was supplied by the caller
            (no provider).

        Failure modes:
            * ``config_invalid`` naming ``security.secret_file`` when the settings name
              a file the provider did not load — the case a ``config.yaml``-only path
              creates, because the bootstrap provider reads the environment.
            * ``config_invalid`` naming ``security.secret_file`` when a file exists that
              no provider read (either branch below).
            The messages carry neither the path nor a value.
        """
        provider = self._provider
        if provider is None:
            self._reject_unloaded_secret_file()
            return False

        loaded = provider.path
        configured = _canonical(self._configured_secret_file())
        if loaded is None:
            if configured.exists():
                # The provider looked and found nothing, yet the settings name an
                # existing file: it would be silently ignored, so refuse it.
                raise ConfigError(
                    CONFIG_INVALID,
                    field="security.secret_file",
                    message=(
                        "exists but was not loaded: the secret provider read a different "
                        "location; set security.secret_file in the environment or remove "
                        "it from config.yaml"
                    ),
                )
            # No file anywhere: every secret came from the environment, and ``config``
            # has already refused a missing required one.
            return False
        if loaded != configured:
            raise ConfigError(
                CONFIG_INVALID,
                field="security.secret_file",
                message=(
                    "is not the file the secret provider loaded; set "
                    "security.secret_file in the environment or remove it from "
                    "config.yaml"
                ),
            )
        return True

    def _configured_secret_file(self) -> Path:
        """Return the validated secret-file path, resolved like the provider does.

        Relative configured paths are resolved against the process working directory,
        which is what :mod:`unsloth_remote.security.secrets` uses for the file it reads;
        returning anything else would compare two different files.
        """
        configured = self._settings.security.secret_file
        return configured if configured.is_absolute() else Path.cwd() / configured

    def _reject_unloaded_secret_file(self) -> None:
        """Refuse injected settings whose configured secret file was never read.

        ``config.load_settings`` raises this guard only when *no* provider is passed;
        this runtime always passes one when it loads the configuration, so the guard
        would never fire for the production path. The remaining case is a snapshot
        supplied by an embedding caller: if it names an existing secret file, that
        file was silently ignored, which the P2-1 brief forbids.

        Paths are resolved exactly as the provider would, so the check answers "would a
        provider have read something here?".

        Failure modes:
            :class:`~unsloth_remote.config.ConfigError` ``config_invalid`` naming
            ``security.secret_file``; the message carries neither the path nor a value.
        """
        if not _canonical(self._configured_secret_file()).exists():
            return
        raise ConfigError(
            CONFIG_INVALID,
            field="security.secret_file",
            message=(
                "exists but the supplied settings were not loaded with a secret provider; "
                "let the runtime load the configuration or remove the file"
            ),
        )

    async def _open_storage(self) -> None:
        """Open, verify and migrate SQLite (§1.4 step 4).

        Failure modes: the ``storage_*`` taxonomy from
        :meth:`~unsloth_remote.storage.database.Database.open`.
        """
        self._db = await Database.open(
            self._settings,
            clock=self._clock,
            ids=self._ids,
            cwd=self._cwd,
        )

    async def _reconcile(self) -> None:
        """Run the frozen §4.6.3 repair pass before anything can serve (§1.4 step 5).

        A ``rotation_grace_s`` of ``0`` sets ``revoke_pending``: every pending approval
        and question is expired with ``token_rotated`` here, which is the last moment
        before a listener could answer a request with the previous token (H-3, §3.6).

        Failure modes:
            * :class:`~unsloth_remote.errors.UnslothRemoteError` (``storage_*``) when a
              step cannot run; startup then fails closed and the listener — which does
              not exist yet — is never opened.
            * ``internal`` when the storage step did not produce a database.
        """
        db = self._require_db()
        options = ReconcileOptions(
            now=db.now_epoch(),
            revoke_pending=self._settings.gateway.rotation_grace_s == 0,
            events_ttl_s=self._settings.events.journal_ttl_s,
            events_max_rows=self._settings.events.journal_max_rows,
            close_retention_s=self._settings.gateway.retention_s,
        )
        report = await reconcile(db, options)
        self._reconcile_report = report
        _LOG.info(
            "app.reconciled",
            approvals_expired=report.approvals_expired,
            approvals_revoked=report.approvals_revoked,
            questions_revoked=report.questions_revoked,
            cards_failed=report.approvals_card_failed + report.questions_card_failed,
            notifications_failed=report.notifications_failed,
            sends_failed=report.sends_failed,
            audit_requeued=report.audit_requeued,
            events_pruned=report.events_pruned,
            media_refs_cleared=report.media_refs_cleared,
            step_count=len(report.steps),
            revoked=options.revoke_pending,
        )

    async def _start_events(self) -> None:
        """Build the journal and the bus and start them as one unit (§1.4 step 6).

        The journal is attached at construction, so ``bus.stop`` also stops it and the
        two can never leak separate tasks. Subscriptions are added by the phases that
        own the consumers; ``EventBus.subscribe`` supports being called later, and a
        subscription registered before ``start`` is honoured by ``start``.

        Failure modes:
            * :class:`ValueError` from a journal/store defect (a wiring error).
            * Any exception from ``EventBus.start``; it is rolled back by the caller
              and no partial bus is left behind.
        """
        db = self._require_db()
        store = RepositoryJournalStore(db.events_journal)
        journal = EventJournal(store, clock=self._clock, settings=self._settings.events)
        bus = EventBus(self._settings.events, journal=journal)
        self._journal = journal
        self._bus = bus
        await bus.start()
        _LOG.info(
            "app.events_started",
            journal_enabled=journal.enabled,
            queue_size=self._settings.events.queue_size,
        )

    async def _start_health(self) -> None:
        """Register the four components, observe them once and require readiness.

        Readiness is required *before* the ``ready`` step: a required component that is
        ``down`` or ``unknown`` after one observation means this process must not serve
        anything (``ARCHITECTURE.md`` §1.4, ``INTERFACES.md`` §4.7).

        Failure modes:
            * :class:`ValueError` for a duplicate/malformed component registration (a
              programming error).
            * :class:`~unsloth_remote.errors.UnslothRemoteError` (``internal``) when the
              fresh snapshot is not ready.
        """
        now = self._clock.now()
        self._health.mark_started(now)
        checks: dict[str, HealthCheck] = {
            "config": self._check_config,
            "storage": self._check_storage,
            "events": self._check_events,
            "logging": self._check_logging,
        }
        if tuple(checks) != HEALTH_COMPONENTS:  # pragma: no cover - static wiring guard
            raise _internal("the registered health components drifted from the contract")
        for name, check in checks.items():
            self._health.register(name, check, required=True, timeout_s=CHECK_TIMEOUT_S)
        snapshot = await self._health.run()
        if not snapshot.ready:
            failing = sorted(
                component.name
                for component in snapshot.components
                if component.status.value != "ok"
            )
            raise _internal(
                "a required component is not ready after startup: "
                + (", ".join(failing) if failing else "no observation")
            )
        _LOG.info(
            "app.ready",
            status=snapshot.status.value,
            components=len(snapshot.components),
        )

    # -- health probes ------------------------------------------------------ #

    def _check_config(self) -> CheckOutcome:
        """Probe the settings invariants the root depends on (no I/O).

        Returns:
            ``ok`` when ``gateway.host`` is the loopback literal, otherwise
            ``down('config_loopback_refused')``.

        Failure modes: none.
        """
        if self._settings.gateway.host != _LOOPBACK_HOST:
            return CheckOutcome.down(CONFIG_LOOPBACK_REFUSED)
        return CheckOutcome.ok()

    async def _check_storage(self) -> CheckOutcome:
        """Probe SQLite with a read-only ``SELECT 1`` through the single-writer queue.

        Returns:
            ``ok`` when the statement answered, ``down('storage_unavailable')`` before
            the database is open or after it closed, and ``down(code)`` for the storage
            taxonomy.

        Failure modes: none — every failure becomes a verdict; a cancellation
        propagates so an aborted probe leaves the previous observation in place.
        """
        db = self._db
        if db is None:
            return CheckOutcome.down("storage_unavailable")
        try:
            await db.read(lambda connection: connection.exec_driver_sql("SELECT 1").scalar_one())
        except asyncio.CancelledError:
            raise
        except UnslothRemoteError as exc:
            return CheckOutcome.down(exc.code)
        except Exception:  # noqa: BLE001 - a probe must never fail the registry
            return CheckOutcome.down("internal")
        return CheckOutcome.ok()

    def _check_events(self) -> CheckOutcome:
        """Probe the event bus (in-memory, no I/O).

        Returns:
            ``ok`` while the bus is running, ``down('internal')`` before ``start`` and
            after ``stop``.

        Failure modes: none.
        """
        bus = self._bus
        if bus is None or not bus.running:
            return CheckOutcome.down("internal")
        return CheckOutcome.ok()

    def _check_logging(self) -> CheckOutcome:
        """Probe the logging pipeline (in-memory, no I/O).

        Returns:
            ``ok`` when a file sink is attached, ``degraded`` when only the console sink
            survived an unusable log file (startup continues, §4.1), and
            ``down('internal')`` when no handler is attached at all.

        Failure modes: none.
        """
        setup = self._log_setup
        if setup is None or not setup.handlers:
            return CheckOutcome.down("internal")
        if setup.file_path is None:
            return CheckOutcome.degraded()
        return CheckOutcome.ok()

    async def health(self) -> HealthSnapshot:
        """Run every registered probe once and return the immutable snapshot.

        Inputs: none.
        Outputs: a :class:`~unsloth_remote.monitoring.health.HealthSnapshot` for
        ``/healthz`` and ``get_status``. Before ``start`` it reports ``live=False``,
        ``ready=False`` and no components; after ``stop`` the components are observed
        as ``down`` but readiness is already false.

        Failure modes:
            Never raises for a failing probe (it is isolated per component); propagates
            :class:`asyncio.CancelledError`.
        """
        return await self._health.run()

    def snapshot(self) -> HealthSnapshot:
        """Return the current health view without running any probe.

        Returns:
            The last observed :class:`~unsloth_remote.monitoring.health.HealthSnapshot`.

        Failure modes: none.
        """
        return self._health.snapshot()

    # -- shutdown ----------------------------------------------------------- #

    async def stop(self) -> None:
        """Stop in the reverse §1.3 order. Idempotent and never raises.

        Order: mark not ready (readiness false immediately) → drain and stop the bus
        (which also stops the journal) → close the database with a WAL checkpoint →
        flush and close the log handlers.

        Inputs: none. Outputs: ``None``; :attr:`phase` is ``stopped``.

        Failure modes:
            None surfaced: a failing drain, checkpoint or handler close is logged at
            ERROR and the remaining steps still run, because a shutdown must not be
            able to lose the database close. Propagates
            :class:`asyncio.CancelledError` (a cancelled shutdown is retried by the
            caller).
        """
        async with self._lock:
            if self._phase is RuntimePhase.CREATED:
                self._phase = RuntimePhase.STOPPED
                self._record(LifecycleStep.STOPPED)
                return
            if self._phase in (RuntimePhase.STOPPED, RuntimePhase.FAILED):
                return
            self._phase = RuntimePhase.STOPPING
            self._record(LifecycleStep.STOP)
            self._health.mark_shutting_down()
            _LOG.info("app.stopping", steps=len(self._steps))

            await self._close_bus()
            self._record(LifecycleStep.DRAIN)
            await self._close_storage()
            self._record(LifecycleStep.STORAGE_CLOSED)
            self._flush_logs()
            self._record(LifecycleStep.LOGS_FLUSHED)

            self._phase = RuntimePhase.STOPPED
            self._health.mark_stopped()
            self._record(LifecycleStep.STOPPED)

    async def _close_bus(self) -> None:
        """Drain and stop the bus and the journal; log, never raise."""
        bus, self._bus = self._bus, None
        journal, self._journal = self._journal, None
        grace = float(self._settings.app.shutdown_grace_s)
        if bus is not None:
            try:
                await bus.drain(grace)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a slow consumer cannot block shutdown
                _LOG.error("app.bus_drain_failed", step="drain")
            try:
                await bus.stop(grace)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - stop must reach the database close
                _LOG.error("app.bus_stop_failed", step="drain")
        if journal is not None:
            try:
                await journal.stop(grace)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - idempotent second stop, never fatal
                _LOG.error("app.journal_stop_failed", step="drain")

    async def _close_storage(self) -> None:
        """Close the database and checkpoint the WAL; log, never raise."""
        db, self._db = self._db, None
        if db is None:
            return
        try:
            self._checkpoint_result = await db.aclose(checkpoint=True)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - shutdown must not raise
            self._checkpoint_result = None
            _LOG.error("app.storage_close_failed", step="storage_closed")
            return
        busy, frames, checkpointed = self._checkpoint_result or (0, 0, 0)
        _LOG.info(
            "app.storage_closed",
            wal_busy=busy,
            wal_frames=frames,
            wal_checkpointed=checkpointed,
            schema_version=db.schema_version,
        )

    def _flush_logs(self) -> None:
        """Close the log handlers (a close flushes) and drop the handle.

        Failure modes: none; a handler that fails to close cannot fail shutdown.
        """
        setup, self._log_setup = self._log_setup, None
        if setup is None:
            return
        try:
            setup.close()
        except Exception:  # noqa: BLE001 - closing a handler cannot fail shutdown
            return

    async def _rollback(self, error: BaseException) -> None:
        """Undo a partial start: bus, database, then the log handlers.

        Args:
            error: the exception that aborted startup. It is logged (redacted) before
                the log handlers are closed, so the failure survives in the record even
                though the process then fails closed.

        Steps already recorded stay recorded (they are the diagnosis of the failure);
        a final ``rollback`` step is appended. Every closer swallows its own error so
        the original exception is the one the caller sees.

        Failure modes: none surfaced; propagates :class:`asyncio.CancelledError`.
        """
        await self._close_bus()
        await self._close_storage()
        _LOG.error(
            "app.startup_failed",
            exc=error,
            step="rollback",
            completed=len(self._steps),
            error_code=getattr(error, "code", "internal"),
        )
        self._flush_logs()
        self._record(LifecycleStep.ROLLBACK)

    # -- helpers ------------------------------------------------------------ #

    def _record(self, step: LifecycleStep) -> None:
        """Append one completed step to the trace.

        Args:
            step: the step that just finished.

        Returns: ``None``. Failure modes: none.
        """
        self._steps.append(step)

    def _require_db(self) -> Database:
        """Return the open database or refuse the step.

        Returns:
            The open :class:`~unsloth_remote.storage.database.Database`.

        Failure modes:
            :class:`~unsloth_remote.errors.UnslothRemoteError` (``internal``) when the
            storage step did not run — a composition-root defect, not a runtime state.
        """
        if self._db is None:
            raise _internal("the storage step must complete before this one")
        return self._db

    # -- convenience -------------------------------------------------------- #

    async def __aenter__(self) -> Runtime:
        """Start the runtime and return it (``async with Runtime(...) as runtime``)."""
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Stop the runtime; a shutdown never replaces the exception being handled."""
        await self.stop()

    def health_summary(self) -> dict[str, object]:
        """Return the cheap diagnostic view used by the startup log and tests.

        Returns:
            ``{"phase", "ready", "live", "at", "steps", "schema_version",
            "checkpoint"}`` where ``steps`` is the names of the completed lifecycle
            steps. It contains no path, URL, id or secret.

        Failure modes: none.
        """
        snapshot = self._health.snapshot()
        return {
            "phase": self._phase.value,
            "ready": snapshot.ready,
            "live": snapshot.live,
            "at": snapshot.generated_at.isoformat(),
            "steps": [step.value for step in self._steps],
            "schema_version": None if self._db is None else self._db.schema_version,
            "checkpoint": self._checkpoint_result,
        }
