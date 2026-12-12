"""The storage composition object: one engine, one single-writer executor.

Why the executor is the authority
---------------------------------
§4.6.1 freezes "SQLAlchemy (sync) over stdlib ``sqlite3``, one engine, one
**single-writer** executor (``database.write_executor_workers = 1``)". This module
implements exactly that:

* :func:`unsloth_remote.storage.engine.build_engine` builds the one engine (sync
  SQLite dialect, ``AUTOCOMMIT`` so transactions are explicit).
* **Every** statement — read or write — runs in a
  :class:`concurrent.futures.ThreadPoolExecutor` with ``max_workers=1``. One thread
  therefore owns every connection, which makes "one writer" a structural fact
  instead of a convention, keeps SQLite's thread affinity simple, and gives the
  asyncio code an ``await``-able facade without an asyncio extension or a
  ``greenlet`` dependency (§4.6.1).
* Writes open ``BEGIN IMMEDIATE`` explicitly (§4.6.2's dedupe rules require the
  write lock *before* the dedupe ``SELECT``), then ``COMMIT``. A failed write is
  rolled back; a failure while acquiring the lock is retried **once** with jitter
  (§ARCHITECTURE failure table: "one retry with jitter; then retryable
  ``storage_unavailable``"). A failure inside the transaction body is never retried,
  because a half-applied transition must not be replayed.

Nothing is created at import time (§4.1.3): the engine, the executor and the
repositories are per-instance and are injected by the composition root.

Consumers use the repositories (:attr:`Database.approvals`, :attr:`Database.media`,
…) rather than raw SQL; the repository classes are the only place that knows a
column name.
"""

from __future__ import annotations

import asyncio
import functools
import random
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from unsloth_remote.config import Settings
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.ports import Clock, IdGenerator, IdKind
from unsloth_remote.storage import backup as backup_module
from unsloth_remote.storage import faults, models
from unsloth_remote.storage.engine import build_engine
from unsloth_remote.storage.migrations import MigrationResult, apply_migrations
from unsloth_remote.storage.timeutil import epoch_seconds

if TYPE_CHECKING:  # imported for annotations only; see Database.__init__
    from unsloth_remote.storage.repositories import (
        ApprovalRepository,
        AuditRepository,
        EventJournalRepository,
        GatewayTokenRepository,
        MediaRepository,
        NotificationRepository,
        PersonaRepository,
        QuestionRepository,
        SessionRepository,
        SettingsRepository,
        UserRepository,
    )

T = TypeVar("T")

#: Jitter base (seconds) for the single retry of a busy write (§ARCHITECTURE §5).
_RETRY_BASE_S = 0.05


class _LockBusy(Exception):
    """Internal marker: the write lock could not be acquired; retry once."""

    def __init__(self, error: UnslothRemoteError) -> None:
        super().__init__(error.code)
        self.error = error


class Database:
    """Owns the engine, the single-writer executor and the repositories.

    Create one instance with :meth:`open` (an async context manager is available via
    :meth:`aclose` in a ``try/finally``) and pass it to the modules that need
    persistence. It is never a module-level global.

    Attributes:
        settings: the frozen ``Settings`` snapshot this instance was opened with
            (§4.8.8: the snapshot is held, never re-read).
        path: absolute path of the database file.
        backup_dir: ``<app.data_dir>/backups`` (§4.6.1).
        schema_version: the applied schema version after migration.
    """

    users: UserRepository
    sessions: SessionRepository
    approvals: ApprovalRepository
    questions: QuestionRepository
    notifications: NotificationRepository
    media: MediaRepository
    audit: AuditRepository
    settings_kv: SettingsRepository
    events_journal: EventJournalRepository
    personas: PersonaRepository
    tokens: GatewayTokenRepository

    def __init__(
        self,
        settings: Settings,
        *,
        clock: Clock,
        ids: IdGenerator,
        cwd: Path | None = None,
    ) -> None:
        """Build an unopened instance.

        Args:
            settings: the immutable settings snapshot.
            clock: injected clock (§4.8.1); the only source of "now".
            ids: injected id generator (§4.8.2, Q-4.5).
            cwd: base directory used to resolve relative configured paths; defaults
                to :func:`pathlib.Path.cwd`.

        Failure modes: none; no file, engine or thread is created until
        :meth:`open`/:meth:`_start`.
        """
        base = Path.cwd() if cwd is None else cwd
        self.settings = settings
        self._clock = clock
        self._ids = ids
        self._base = base
        self.path = self._resolve(settings.database.path)
        self.backup_dir = self._resolve(settings.app.data_dir) / "backups"
        self.schema_version = 0
        self._engine: Engine | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._closed = False

        # Repositories are cheap value objects bound to this instance. The import is
        # local because ``unsloth_remote.storage`` imports this module; by the time
        # an instance exists the package is fully initialised.
        from unsloth_remote.storage import repositories as repos

        self.users = repos.UserRepository(self)
        self.sessions = repos.SessionRepository(self)
        self.approvals = repos.ApprovalRepository(self)
        self.questions = repos.QuestionRepository(self)
        self.notifications = repos.NotificationRepository(self)
        self.media = repos.MediaRepository(self)
        self.audit = repos.AuditRepository(self)
        self.settings_kv = repos.SettingsRepository(self)
        self.events_journal = repos.EventJournalRepository(self)
        self.personas = repos.PersonaRepository(self)
        self.tokens = repos.GatewayTokenRepository(self)

    # ------------------------------------------------------------------ #
    # Construction
    # ------------------------------------------------------------------ #

    def _resolve(self, configured: Path) -> Path:
        """Resolve a configured path against the instance's base directory.

        Args:
            configured: ``database.path`` or ``app.data_dir`` from the settings
                snapshot; ``config`` already validated that it is creatable and that
                the database lives inside ``app.data_dir``.

        Returns:
            An absolute path. A relative value is resolved against ``cwd`` (the
            directory the process was started in, which is what ``config`` used when
            it validated containment).
        """
        return configured if configured.is_absolute() else (self._base / configured)

    @classmethod
    async def open(
        cls,
        settings: Settings,
        *,
        clock: Clock,
        ids: IdGenerator,
        cwd: Path | None = None,
        backup: bool | None = None,
        integrity: backup_module.IntegrityMode | None = None,
    ) -> Database:
        """Open (and, when needed, create, back up and migrate) the database.

        Args:
            settings: the immutable settings snapshot.
            clock: injected clock.
            ids: injected id generator.
            cwd: base directory for relative configured paths.
            backup: take a ``VACUUM INTO`` snapshot before migrating. ``None`` uses
                ``database.backup_on_start``; a snapshot is skipped when the file
                does not exist yet or is empty.
            integrity: integrity-check depth. ``None`` uses
                ``database.integrity_check``.

        Returns:
            A ready instance. It is the caller's job to run the startup
            reconciliation (§4.6.3) before serving traffic.

        Failure modes:
            * ``storage_unavailable`` when the file, its directory or a backup cannot
              be created.
            * ``storage_corrupt`` when the configured integrity check reports a
              problem (the process must not migrate a corrupt file).
            * ``storage_migration_failed`` when the schema is newer than this build,
              a recorded migration is missing or edited, or a migration statement
              fails (nothing is changed in that case).
        """
        instance = cls(settings, clock=clock, ids=ids, cwd=cwd)
        await instance._start(
            backup=settings.database.backup_on_start if backup is None else backup,
            integrity=settings.database.integrity_check if integrity is None else integrity,
        )
        return instance

    async def _start(self, *, backup: bool, integrity: backup_module.IntegrityMode) -> None:
        """Create the engine, snapshot, verify and migrate. See :meth:`open`."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise faults.storage_unavailable("database directory cannot be created") from None

        self._engine = build_engine(self.settings.database, path=self.path)
        self._executor = ThreadPoolExecutor(
            max_workers=self.settings.database.write_executor_workers,
            thread_name_prefix="unsloth-db",
        )

        if integrity != "off":
            findings = await self.read(lambda conn: backup_module.integrity_report(conn, integrity))
            if findings:
                raise faults.storage_corrupt(f"integrity check reported {len(findings)} problem(s)")

        # Snapshot only after the file proved sound: never ``VACUUM INTO`` a corrupt
        # database, and never migrate one either (no auto-repair, §4.6.1).
        if backup and self.path.exists() and self.path.stat().st_size > 0:
            target = backup_module.next_backup_path(self.backup_dir, self._clock.now())
            await self.read(lambda conn: backup_module.backup_to(conn, target))
            backup_module.prune_backups(self.backup_dir, self.settings.database.backup_keep)

        now = self.now_epoch()
        result = await self.write(
            lambda conn: apply_migrations(conn, now=now, monotonic=self._clock.monotonic)
        )
        self._adopt_migrations(result)

    def _adopt_migrations(self, result: MigrationResult) -> None:
        """Record the applied schema version and refuse a models/migrations drift.

        Args:
            result: the just-applied migration result.

        Raises:
            UnslothRemoteError: ``storage_migration_failed`` when the mirrored
                ``models.SCHEMA_VERSION`` disagrees with the migrations on disk (a
                code defect that would stamp wrong ``schema_version`` values).
        """
        if result.version != models.SCHEMA_VERSION:
            raise faults.migration_failed(
                "storage models and migrations disagree on the schema version",
                version=result.version,
            )
        self.schema_version = result.version

    # ------------------------------------------------------------------ #
    # Access
    # ------------------------------------------------------------------ #

    @property
    def clock(self) -> Clock:
        """The injected clock (read-only; storage never creates one)."""
        return self._clock

    @property
    def ids(self) -> IdGenerator:
        """The injected id generator (Q-4.5: every id is minted through it)."""
        return self._ids

    @property
    def engine(self) -> Engine:
        """The one engine. Raises ``RuntimeError`` before :meth:`open`."""
        if self._engine is None:
            raise RuntimeError("Database.open() must be awaited before use")
        return self._engine

    def now_epoch(self) -> int:
        """Return the injected clock's current instant as stored epoch seconds.

        Returns:
            INTEGER epoch seconds (UTC) for ``now`` columns.

        Failure modes: :class:`ValueError` if the clock returns a naive datetime.
        """
        return epoch_seconds(self._clock.now())

    def new_id(self, kind: IdKind) -> str:
        """Mint an id through the injected generator (§4.8.2).

        Args:
            kind: an :class:`unsloth_remote.ports.IdKind` member.

        Returns:
            A fresh id in the frozen format.
        """
        return self._ids.new(kind)

    # ------------------------------------------------------------------ #
    # Execution
    # ------------------------------------------------------------------ #

    async def read(self, op: Callable[[Connection], T]) -> T:
        """Run one read operation in the single-writer executor.

        Args:
            op: a synchronous callable receiving an open :class:`Connection`. It must
                not write; ``AUTOCOMMIT`` means every statement it runs is its own
                transaction.

        Returns:
            Whatever ``op`` returns.

        Failure modes:
            * ``storage_busy`` (retried once with jitter) when the file is locked
              longer than ``database.busy_timeout_ms``.
            * ``storage_corrupt`` / ``storage_unavailable`` mapped from the driver.
            * ``storage_unavailable`` when the database is closed.
        """
        self._require_open()
        for attempt in (0, 1):
            try:
                return await self._submit(self._read_sync, op)
            except UnslothRemoteError as exc:
                if exc.code == "storage_busy" and attempt == 0:
                    await asyncio.sleep(_RETRY_BASE_S * (1.0 + random.random()))
                    continue
                raise
        raise AssertionError("unreachable: retry loop always returns or raises")

    async def write(self, op: Callable[[Connection], T]) -> T:
        """Run one operation inside ``BEGIN IMMEDIATE … COMMIT``.

        The transaction is the unit of atomicity for every state transition
        (§3.15). ``op`` must be safe to run again only if it fails to *acquire* the
        lock — a failure inside the body is never retried.

        Args:
            op: a synchronous callable receiving the connection inside the write
                transaction.

        Returns:
            Whatever ``op`` returns, after the commit succeeded.

        Failure modes:
            * ``storage_busy`` when the lock is still unavailable after one retry, or
              when the commit cannot complete.
            * ``storage_constraint`` for an integrity violation raised by ``op``.
            * Any :class:`~unsloth_remote.errors.UnslothRemoteError` raised by ``op``
              is propagated unchanged after a rollback.
            * ``storage_unavailable`` when the database is closed.
        """
        self._require_open()
        for attempt in (0, 1):
            try:
                return await self._submit(self._write_sync, op)
            except _LockBusy as exc:
                if attempt == 0:
                    await asyncio.sleep(_RETRY_BASE_S * (1.0 + random.random()))
                    continue
                raise exc.error from None
        raise AssertionError("unreachable: retry loop always returns or raises")

    def _require_open(self) -> None:
        """Refuse use after :meth:`aclose` (or before :meth:`open`)."""
        if self._closed:
            raise faults.storage_unavailable("database is closed")
        if self._engine is None or self._executor is None:
            raise faults.storage_unavailable("database is not open")

    async def _submit(self, fn: Callable[..., T], *args: object) -> T:
        """Run ``fn(*args)`` in the single-writer thread and await the result.

        Args:
            fn: synchronous function to execute.
            *args: positional arguments for ``fn``.

        Returns:
            The function's return value.

        Failure modes: whatever ``fn`` raises is re-raised in the awaiting
        coroutine. Cancelling the await does **not** cancel the SQLite call; the
        worker finishes the statement (each operation is a transaction, so this is
        safe and leaves no half state).
        """
        if self._executor is None:
            raise faults.storage_unavailable("database is not open")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, functools.partial(fn, *args))

    def _read_sync(self, op: Callable[[Connection], T]) -> T:
        """Body of :meth:`read`, executed in the worker thread."""
        try:
            with self.engine.connect() as connection:
                try:
                    return op(connection)
                except UnslothRemoteError:
                    raise
                except SQLAlchemyError as exc:
                    raise faults.map_dbapi_error(exc) from None
        except UnslothRemoteError:
            raise
        except SQLAlchemyError as exc:
            # A connect-time failure (corrupt file, unreadable disk) is still a
            # storage failure and must not surface as a raw driver exception.
            raise faults.map_dbapi_error(exc) from None

    def _write_sync(self, op: Callable[[Connection], T]) -> T:
        """Body of :meth:`write`, executed in the worker thread."""
        try:
            connection = self.engine.connect()
        except SQLAlchemyError as exc:
            raise _LockBusy(faults.map_dbapi_error(exc)) from None
        try:
            try:
                connection.execute(text("BEGIN IMMEDIATE"))
            except SQLAlchemyError as exc:
                raise _LockBusy(faults.map_dbapi_error(exc)) from None
            try:
                result = op(connection)
            except BaseException as exc:
                self._rollback(connection)
                if isinstance(exc, SQLAlchemyError) and not isinstance(exc, UnslothRemoteError):
                    raise faults.map_dbapi_error(exc) from None
                raise
            try:
                connection.execute(text("COMMIT"))
            except SQLAlchemyError as exc:
                self._rollback(connection)
                raise faults.map_dbapi_error(exc) from None
            return result
        finally:
            connection.close()

    @staticmethod
    def _rollback(connection: Connection) -> None:
        """Best-effort ``ROLLBACK``; a secondary failure is swallowed.

        Args:
            connection: the connection whose transaction is being abandoned.

        Returns:
            ``None``. The original error is what the caller must see, so a failing
            rollback (already-closed connection, disk gone) is not re-raised.
        """
        try:
            connection.execute(text("ROLLBACK"))
        except SQLAlchemyError:
            return

    # ------------------------------------------------------------------ #
    # Shutdown
    # ------------------------------------------------------------------ #

    async def aclose(self, *, checkpoint: bool = True) -> tuple[int, int, int] | None:
        """Checkpoint the WAL and release the engine and the executor.

        Args:
            checkpoint: run ``PRAGMA wal_checkpoint(TRUNCATE)`` (§4.6.3 row 9). A
                checkpoint failure is not fatal at shutdown: the WAL is valid and is
                recovered on the next open.

        Returns:
            SQLite's ``(busy, log_frames, checkpointed_frames)`` triple, or ``None``
            when no checkpoint ran or it failed.

        Failure modes: none surfaced; shutdown must not raise. The database is
        marked closed even when the checkpoint fails.
        """
        if self._closed:
            return None
        result: tuple[int, int, int] | None = None
        if checkpoint and self._engine is not None and self._executor is not None:
            try:
                result = await self._submit(lambda: self._checkpoint_sync())
            except (UnslothRemoteError, SQLAlchemyError, RuntimeError):
                result = None
        self._closed = True
        if self._engine is not None:
            try:
                self._engine.dispose()
            except SQLAlchemyError:
                pass
        if self._executor is not None:
            self._executor.shutdown(wait=False)
        return result

    def _checkpoint_sync(self) -> tuple[int, int, int]:
        """Run the shutdown checkpoint in the worker thread."""
        with self.engine.connect() as connection:
            return backup_module.checkpoint(connection, "TRUNCATE")

    # ------------------------------------------------------------------ #
    # Cross-table helpers used by more than one module
    # ------------------------------------------------------------------ #

    async def count_cards_since(self, since: int) -> int:
        """Count interactive cards created since an epoch second (§3.13 M-2).

        The hourly approval-card cap is the one rate limit derived from durable
        state (Q-4.11) and counts **approvals and questions** together.

        Args:
            since: inclusive lower bound on ``created_at`` (epoch seconds).

        Returns:
            ``approvals + questions`` created at or after ``since``.
        """
        approvals = await self.approvals.count_created_since(since)
        questions = await self.questions.count_created_since(since)
        return approvals + questions


__all__ = ["Database"]
