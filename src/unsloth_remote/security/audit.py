"""Audit trail: tier-1 rows and the tier-2 JSONL export (tasks P7-2 and P8-2-B2).

The gateway's audit trail has two tiers (``docs/INTERFACES.md`` §4.8.4, ``Q-4.4``):

* **Tier 1** is a row per security-relevant event, written transactionally and allowed
  to **fail the operation it belongs to** (``SR-32``/``M-9``: "an unaudited decision is
  not allowed"). :class:`AuditTrail` is the small seam the P7-2 services use for that,
  so the event vocabulary and the field mapping live in one place.
* **Tier 2** is a copy of committed rows in ``security.audit_dir/audit-YYYY-MM-DD.jsonl``,
  rotated daily in UTC, `fsync`-ed on rotation/close, retained for at least
  ``security.audit_retention_days`` (>= 30) and owner-only. :class:`AuditExporter`
  implements it as a background task over the pending-export queue in ``audit_logs``:
  a failure **degrades :class:`~unsloth_remote.ports.AuditHealth`** and leaves the rows
  pending (``exported_at IS NULL``); it never fails an operation whose tier-1 row was
  already committed.

What a row may carry (``docs/INTERFACES.md`` §3.16, §4.2.9):

* ids (``apr_``/``qst_``/``aud_``), the owner's Telegram user id on a decision, the
  ``tok_`` token **id** (never the token), correlation and session ids, the model's
  ``task_id`` hint, the card **digest** and its length, counts and enums.
* It can never carry a card body, an answer text, an action text, a summary, a token or
  a chat id in a model-facing field: :class:`~unsloth_remote.ports.AuditRecord` has no
  field for them, and every call site here passes digests and ids only. The exporter
  additionally runs every line through the bounded redactor before writing, so a
  secret-shaped value that reached a text field by mistake is masked rather than
  persisted.

Export-once and append-only
---------------------------
The DB row is append-only (``trg_audit_no_delete``, ``trg_audit_no_update``) and the
only mutable column is the one-way ``exported_at`` marker (``trg_audit_export_once``).
The exporter reads ``AuditRepository.pending_export`` (ordered by ``ts_ms``,
``audit_id``), appends one JSON object per row, flushes/fsyncs, and only then calls
``mark_exported``. If the process dies between the file write and the marker update,
the next run scans the retained audit files for existing ``audit_id`` values and skips
a row already present, so a retry is idempotent and never duplicates a line. A partial
trailing line (a crash mid-write) is trimmed to the last complete line before append.

Two known contract gaps are recorded in the task report instead of being worked around
here: ``audit_logs`` has no ``join_count`` column (L-6 asks for it on every
approval-related row; the record itself carries ``join_count`` and is reachable by
``approval_id``), and there is no per-record ``expired_reason`` column (the row names
``expired`` and the reason lives on the record).
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, Final, Protocol

from unsloth_remote.config import ConfigError, SecuritySettings
from unsloth_remote.monitoring.redaction import Redactor, default_redactor
from unsloth_remote.ports import (
    AuditHealth,
    AuditRecord,
    AuditSink,
    Clock,
    IdKind,
    Origin,
    Outcome,
)
from unsloth_remote.storage import Database
from unsloth_remote.storage.timeutil import epoch_seconds

from .secrets import (
    WINDOWS_ADMINISTRATORS_SID,
    WINDOWS_SYSTEM_SID,
    verify_secret_file_permissions,
)

__all__ = [
    "APPROVAL_DECIDED",
    "APPROVAL_EXPIRED",
    "APPROVAL_REJECTED",
    "APPROVAL_REQUESTED",
    "AUDIT_REASON_ACL_INVALID",
    "AUDIT_REASON_DIR_UNWRITABLE",
    "AUDIT_REASON_EXPORT_FAILED",
    "AUDIT_REASON_RETENTION_FAILED",
    "MIN_AUDIT_RETENTION_DAYS",
    "QUESTION_ANSWERED",
    "QUESTION_EXPIRED",
    "QUESTION_REJECTED",
    "QUESTION_REQUESTED",
    "AuditExporter",
    "AuditFlushResult",
    "AuditTrail",
    "AuditWriter",
    "as_audit_sink",
    "audit_file_name",
    "expired_audit_file_names",
    "parse_audit_file_date",
    "serialize_audit_record",
]

_LOG: Final[logging.Logger] = logging.getLogger(__name__)

#: Event names, aligned with the ``events/types.py`` taxonomy (§4.3) so an audit row
#: and its event can be correlated by name.
APPROVAL_REQUESTED: Final[str] = "gateway.approval.requested"
APPROVAL_DECIDED: Final[str] = "gateway.approval.decided"
APPROVAL_REJECTED: Final[str] = "gateway.approval.callback_rejected"
APPROVAL_EXPIRED: Final[str] = "gateway.approval.expired"
QUESTION_REQUESTED: Final[str] = "gateway.question.requested"
QUESTION_ANSWERED: Final[str] = "gateway.question.answered"
QUESTION_REJECTED: Final[str] = "gateway.question.callback_rejected"
QUESTION_EXPIRED: Final[str] = "gateway.question.expired"

#: Severity vocabulary of ``audit_logs.severity``.
SEVERITIES: Final[frozenset[str]] = frozenset({"info", "warning", "error"})

#: Frozen field order of ``audit_logs`` / ``AuditRecord`` (§4.8.4). One JSON object
#: per row is written with these keys in this order, so the export is deterministic.
_AUDIT_FIELDS: Final[tuple[str, ...]] = (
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
)

#: ``audit-YYYY-MM-DD.jsonl`` is the only filename shape retention ever deletes.
_AUDIT_FILE_RE: Final[re.Pattern[str]] = re.compile(r"^audit-(\d{4}-\d{2}-\d{2})\.jsonl$")

#: SR-33: retention is at least 30 days; a smaller value is refused, not silently used.
MIN_AUDIT_RETENTION_DAYS: Final[int] = 30

#: Path-free health reason codes (``AuditHealth.reason_code``).
AUDIT_REASON_DIR_UNWRITABLE: Final[str] = "audit_dir_unwritable"
AUDIT_REASON_ACL_INVALID: Final[str] = "audit_acl_invalid"
AUDIT_REASON_EXPORT_FAILED: Final[str] = "audit_export_failed"
AUDIT_REASON_RETENTION_FAILED: Final[str] = "audit_retention_failed"

#: Bounds of one background cycle. The DB queue is the durable spill; these only keep
#: a single cycle finite and a failing disk from spinning.
_DEFAULT_MAX_BATCHES_PER_FLUSH: Final[int] = 16
_DEFAULT_RETRY_ATTEMPTS: Final[int] = 5
_DEFAULT_RETRY_BACKOFF_S: Final[float] = 0.25
_DEFAULT_RETRY_BACKOFF_MAX_S: Final[float] = 5.0
_DEFAULT_EXPORT_INTERVAL_S: Final[float] = 5.0
_BACKWARD_SCAN_CHUNK: Final[int] = 4096

#: Windows attributes/flags for the owner-only ACL writer.
_FILE_ATTRIBUTE_REPARSE_POINT: Final[int] = 0x00000400
_SE_FILE_OBJECT: Final[int] = 1
_DACL_SECURITY_INFORMATION: Final[int] = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION: Final[int] = 0x80000000
_GRANT_ACCESS: Final[int] = 1
_TRUSTEE_IS_SID: Final[int] = 0
_TRUSTEE_IS_UNKNOWN: Final[int] = 0
_FILE_ALL_ACCESS: Final[int] = 0x001F01FF
_OBJECT_INHERIT_ACE: Final[int] = 0x00000001
_CONTAINER_INHERIT_ACE: Final[int] = 0x00000002
_SUB_CONTAINERS_AND_OBJECTS_INHERIT: Final[int] = _OBJECT_INHERIT_ACE | _CONTAINER_INHERIT_ACE

#: POSIX owner-only modes for the audit directory and its JSONL files.
_DIR_MODE: Final[int] = 0o700
_FILE_MODE: Final[int] = 0o600


class AuditWriter(Protocol):
    """The one method the services need from a tier-1 audit sink (§4.2.9).

    ``storage.repositories.audit.AuditRepository`` satisfies this structurally, so the
    composition root passes ``database.audit``; :class:`AuditExporter` also satisfies it
    (tier-1 ``append`` plus cached ``health()``) so the full ``AuditSink`` port of
    §4.2.7 can be wired without two objects.
    """

    async def append(self, record: AuditRecord) -> None:
        """Append one row.

        Inputs: a frozen :class:`~unsloth_remote.ports.AuditRecord` (no body field exists).
        Outputs: ``None``.
        Failure modes: raises :class:`~unsloth_remote.errors.AuditAppendError`, which the
        caller must let fail the operation it belongs to.
        """
        ...


class AuditTrail:
    """Build and append the audit rows of the approval/question lifecycle.

    Inputs: the open :class:`~unsloth_remote.storage.Database` (for the id generator, the
    injected clock and the schema version) and an :class:`AuditWriter`.

    Outputs: nothing of its own; :meth:`write` appends one row per call.

    Failure modes: :class:`~unsloth_remote.errors.AuditAppendError` propagates — an
    unaudited decision is not allowed (§3.16). Nothing here reads a card body or a
    secret, and nothing here swallows an error.
    """

    def __init__(self, *, database: Database, sink: AuditWriter) -> None:
        """Bind the trail to one database and one sink.

        Args:
            database: the open database; used for ``new_id``, the clock and
                ``schema_version``.
            sink: the append target, normally ``database.audit`` or an
                :class:`AuditExporter`.
        """
        self._database = database
        self._sink = sink

    async def write(
        self,
        *,
        event: str,
        origin: Origin,
        tool: str | None = None,
        outcome: Outcome = Outcome.ok,
        severity: str = "info",
        decision: str | None = None,
        decided_by: int | None = None,
        error_code: str | None = None,
        approval_id: str | None = None,
        question_id: str | None = None,
        sha256: str | None = None,
        size_bytes: int | None = None,
        latency_ms: int | None = None,
    ) -> None:
        """Append one audit row built from ids, enums and digests only.

        Args:
            event: a name from this module's constants.
            origin: the trigger's origin; contributes ``module``, ``corr_id``,
                ``token_id``, ``mcp_session_id`` and ``task_id``.
            tool: the MCP tool that caused the row, when one did.
            outcome: ``ok``/``rejected``/``failed``/``dropped``.
            severity: ``info``/``warning``/``error``.
            decision: ``approved``/``denied``/``expired``/``answered`` when the row is
                about a terminal outcome.
            decided_by: the owner's Telegram user id; mandatory on a decision (M-9).
            error_code: a §4.4.2 code when the row records a refusal or failure.
            approval_id: the ``apr_`` id, when the row is about an approval.
            question_id: the ``qst_`` id, when the row is about a question.
            sha256: the card digest (never the card text).
            size_bytes: the rendered card length.
            latency_ms: a duration when the caller measured one.

        Returns:
            ``None`` after the row is committed.

        Failure modes:
            * :class:`ValueError` for a severity outside the frozen enum (a programming
              error, §4.2.1).
            * :class:`~unsloth_remote.errors.AuditAppendError` from the sink.
        """
        if severity not in SEVERITIES:
            raise ValueError("severity must be one of 'info', 'warning', 'error'")
        record = AuditRecord(
            audit_id=self._database.new_id(IdKind.AUDIT),
            ts_ms=int(self._database.clock.now().timestamp() * 1000),
            event=event,
            severity=severity,
            origin_module=origin.module,
            corr_id=origin.corr_id,
            tool=tool,
            token_id=origin.token_id,
            mcp_session_id=origin.mcp_session_id,
            task_id=origin.task_id,
            approval_id=approval_id,
            question_id=question_id,
            notification_id=None,
            artifact_id=None,
            send_id=None,
            decision=decision,
            decided_by=decided_by,
            outcome=outcome,
            error_code=error_code,
            latency_ms=latency_ms,
            args_digest=None,
            sha256=sha256,
            size_bytes=size_bytes,
            schema_version=self._database.schema_version,
        )
        await self._sink.append(record)


# --------------------------------------------------------------------------- #
# Pure export policy helpers
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class AuditFlushResult:
    """Outcome of one bounded export cycle (no path, body or secret).

    Attributes:
        ok: ``True`` when the cycle completed without an export, ACL, writability or
            retention failure.
        exported: number of JSONL lines actually appended during this cycle.
        marked: number of ``audit_logs.exported_at`` markers moved.
        batches: number of pending-export batches processed.
        error_code: path-free reason code when ``ok`` is ``False``; ``None`` otherwise.
    """

    ok: bool
    exported: int
    marked: int
    batches: int
    error_code: str | None = None


def audit_file_name(day: date) -> str:
    """Return the frozen daily tier-2 filename for one UTC date.

    Args:
        day: UTC calendar date.

    Returns:
        ``audit-YYYY-MM-DD.jsonl``.
    """
    return f"audit-{day.isoformat()}.jsonl"


def parse_audit_file_date(name: str) -> date | None:
    """Parse the date of a tier-2 filename, or ``None`` when it is not one.

    Only the exact ``audit-YYYY-MM-DD.jsonl`` shape is accepted; a name with a path
    separator, a time component, a non-canonical date (e.g. without zero padding) or
    any other extension is not an audit file and is never touched by retention.

    Args:
        name: a single directory entry name.

    Returns:
        The parsed UTC date, or ``None``. Failure modes: none.
    """
    match = _AUDIT_FILE_RE.fullmatch(name)
    if match is None:
        return None
    text = match.group(1)
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return None
    if parsed.isoformat() != text:
        return None
    return parsed


def expired_audit_file_names(
    names: Iterable[str], *, today: date, retention_days: int
) -> tuple[str, ...]:
    """Select the whole audit files that are older than the retention window.

    The rule is deliberately conservative: only names matching ``audit-YYYY-MM-DD``
    are considered, the current UTC day is never selected, future-dated files are
    never selected, and anything not shaped like an audit file is ignored. The caller
    unlinks the returned whole files; no file is ever truncated.

    Args:
        names: directory entry names (not paths).
        today: current UTC date.
        retention_days: configured ``security.audit_retention_days``; must be >= 30.

    Returns:
        Expired audit filenames, sorted, so deletion order is deterministic.

    Failure modes:
        :class:`ValueError` when ``retention_days`` is below the SR-33 floor of 30.
    """
    if retention_days < MIN_AUDIT_RETENTION_DAYS:
        raise ValueError(
            f"audit retention must be at least {MIN_AUDIT_RETENTION_DAYS} days (SR-33)"
        )
    cutoff = today - timedelta(days=retention_days)
    expired: list[str] = []
    for name in sorted(set(names)):
        day = parse_audit_file_date(name)
        if day is None:
            continue
        if day == today or day > today:
            continue
        if day < cutoff:
            expired.append(name)
    return tuple(expired)


def serialize_audit_record(record: AuditRecord, *, redactor: Redactor | None = None) -> str:
    """Serialise one audit row as a single deterministic JSON object.

    Every frozen field of ``AuditRecord`` is written exactly once, in the §4.8.4 order.
    The mapping is passed through the bounded redactor, so a secret-shaped value in a
    text field is masked while id keys such as ``token_id`` are preserved. The result
    contains no raw newline: ``json.dumps`` escapes control characters, keeping one
    JSON object per line.

    Args:
        record: the frozen tier-1 record.
        redactor: redactor to apply; ``None`` uses the pattern-only default.

    Returns:
        One compact JSON object as text (without the trailing newline).

    Failure modes: none for a valid record; ``TypeError``/``ValueError`` from
    ``json.dumps`` would signal a programming error (unserialisable field value).
    """
    raw: dict[str, object] = {field: getattr(record, field) for field in _AUDIT_FIELDS}
    active = redactor if redactor is not None else default_redactor()
    safe = active.value(raw)
    return json.dumps(safe, ensure_ascii=False, separators=(",", ":"))


# --------------------------------------------------------------------------- #
# Filesystem safety: owner-only directory/files, no links, fsync
# --------------------------------------------------------------------------- #


class _AuditFailure(Exception):
    """Internal path-free failure carrying one ``AuditHealth.reason_code``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _TrusteeW(ctypes.Structure):
    """Win32 ``TRUSTEE_W`` (used only on Windows)."""

    _fields_ = [
        ("pMultipleTrustee", ctypes.c_void_p),
        ("MultipleTrusteeOperation", ctypes.c_int),
        ("TrusteeForm", ctypes.c_int),
        ("TrusteeType", ctypes.c_int),
        ("ptstrName", ctypes.c_void_p),
    ]


class _ExplicitAccessW(ctypes.Structure):
    """Win32 ``EXPLICIT_ACCESS_W`` (used only on Windows)."""

    _fields_ = [
        ("grfAccessPermissions", ctypes.c_uint32),
        ("grfAccessMode", ctypes.c_int),
        ("grfInheritance", ctypes.c_uint32),
        ("Trustee", _TrusteeW),
    ]


def _is_link_like(info: os.stat_result) -> bool:
    """Report whether an ``lstat`` result is a symlink, junction or reparse point."""
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & _FILE_ATTRIBUTE_REPARSE_POINT)


def _windows_set_owner_only(path: Path, *, directory: bool) -> None:
    """Apply a protected owner-only DACL (SYSTEM, Administrators, owner) on Windows.

    The existing file/directory owner SID is read through the shared ``_win_acl``
    reader and reused for the allow ACE, together with the two built-in principals the
    ACL policy accepts (``docs/SECURITY.md`` §1.1). Inheritance is removed
    (``PROTECTED_DACL_SECURITY_INFORMATION``); for a directory the three ACEs are
    marked container/object-inherited so newly created files inherit them.

    Args:
        path: existing file or directory owned by the current user.
        directory: ``True`` to set inherit flags and protect a directory.

    Raises:
        OSError: any Win32 call fails; the message carries no path or secret.
    """
    from ._win_acl import acl_snapshot

    snapshot = acl_snapshot(str(path))
    owner_sid = snapshot.owner_sid
    if not owner_sid:
        raise OSError(1337, "audit ACL owner could not be read")

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.ConvertStringSidToSidW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertStringSidToSidW.restype = ctypes.c_int
    advapi32.SetEntriesInAclW.argtypes = [
        ctypes.c_uint32,
        ctypes.POINTER(_ExplicitAccessW),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.SetEntriesInAclW.restype = ctypes.c_uint32
    advapi32.SetNamedSecurityInfoW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = ctypes.c_uint32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    sid_pointers: list[ctypes.c_void_p] = []
    try:
        for sid_text in (owner_sid, WINDOWS_SYSTEM_SID, WINDOWS_ADMINISTRATORS_SID):
            sid_pointer = ctypes.c_void_p()
            if not advapi32.ConvertStringSidToSidW(sid_text, ctypes.byref(sid_pointer)):
                raise OSError(ctypes.get_last_error(), "audit ACL SID conversion failed")
            sid_pointers.append(sid_pointer)

        entries = (_ExplicitAccessW * len(sid_pointers))()
        inheritance = _SUB_CONTAINERS_AND_OBJECTS_INHERIT if directory else 0
        for index, sid_pointer in enumerate(sid_pointers):
            entry = entries[index]
            entry.grfAccessPermissions = _FILE_ALL_ACCESS
            entry.grfAccessMode = _GRANT_ACCESS
            entry.grfInheritance = inheritance
            entry.Trustee.pMultipleTrustee = None
            entry.Trustee.MultipleTrusteeOperation = 0
            entry.Trustee.TrusteeForm = _TRUSTEE_IS_SID
            entry.Trustee.TrusteeType = _TRUSTEE_IS_UNKNOWN
            entry.Trustee.ptstrName = sid_pointer

        new_acl = ctypes.c_void_p()
        status = advapi32.SetEntriesInAclW(len(sid_pointers), entries, None, ctypes.byref(new_acl))
        if status != 0:
            raise OSError(status, "audit ACL build failed")
        try:
            status = advapi32.SetNamedSecurityInfoW(
                str(path),
                _SE_FILE_OBJECT,
                _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION,
                None,
                None,
                new_acl,
                None,
            )
            if status != 0:
                raise OSError(status, "audit ACL apply failed")
        finally:
            if new_acl.value:
                kernel32.LocalFree(new_acl)
    finally:
        for sid_pointer in sid_pointers:
            if sid_pointer.value:
                kernel32.LocalFree(sid_pointer)


def _apply_owner_only(path: Path, *, directory: bool) -> None:
    """Tighten one audit directory or file to owner-only access.

    POSIX uses ``chmod`` (``0700`` directory, ``0600`` file). Windows uses
    :func:`_windows_set_owner_only`. The result is verified afterwards by the same ACL
    check the secret file uses, so a platform that silently ignores the tightening is
    refused rather than assumed safe.

    Args:
        path: existing directory or regular file.
        directory: whether ``path`` is a directory.

    Raises:
        _AuditFailure: ``audit_acl_invalid`` when the ACL cannot be set or verified.
    """
    try:
        if os.name == "nt":
            _windows_set_owner_only(path, directory=directory)
        else:
            os.chmod(path, _DIR_MODE if directory else _FILE_MODE)
        verify_secret_file_permissions(path)
    except (OSError, ConfigError, ImportError):
        raise _AuditFailure(AUDIT_REASON_ACL_INVALID) from None


def _verify_owner_only(path: Path) -> None:
    """Verify an existing audit path is owner-only; fail closed otherwise."""
    try:
        verify_secret_file_permissions(path)
    except (OSError, ConfigError, ImportError):
        raise _AuditFailure(AUDIT_REASON_ACL_INVALID) from None


def _ensure_audit_directory(directory: Path) -> None:
    """Create the audit directory if needed and enforce owner-only access."""
    try:
        info = directory.lstat()
    except FileNotFoundError:
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise _AuditFailure(AUDIT_REASON_DIR_UNWRITABLE) from None
        _apply_owner_only(directory, directory=True)
        return
    except OSError:
        raise _AuditFailure(AUDIT_REASON_DIR_UNWRITABLE) from None

    if _is_link_like(info):
        raise _AuditFailure(AUDIT_REASON_DIR_UNWRITABLE)
    if not stat.S_ISDIR(info.st_mode):
        raise _AuditFailure(AUDIT_REASON_DIR_UNWRITABLE)
    try:
        verify_secret_file_permissions(directory)
    except (OSError, ConfigError, ImportError):
        _apply_owner_only(directory, directory=True)


def _trim_incomplete_tail(handle: BinaryIO, *, fsync: bool) -> None:
    """Trim a partial trailing line left by an interrupted write.

    Complete lines are never modified or removed. If the file does not end with a
    newline, only the bytes after the last newline are discarded; if there is no
    newline at all the partial first line is discarded.
    """
    handle.seek(0, os.SEEK_END)
    size = handle.tell()
    if size == 0:
        return
    handle.seek(size - 1)
    if handle.read(1) == b"\n":
        return
    position = size
    last_newline = -1
    while position > 0:
        start = max(0, position - _BACKWARD_SCAN_CHUNK)
        handle.seek(start)
        chunk = handle.read(position - start)
        found = chunk.rfind(b"\n")
        if found != -1:
            last_newline = start + found
            break
        position = start
    handle.truncate(0 if last_newline == -1 else last_newline + 1)
    handle.flush()
    if fsync:
        os.fsync(handle.fileno())


def _scan_existing_audit_ids(directory: Path, pattern: re.Pattern[str]) -> set[str]:
    """Collect ``audit_id`` values already present in retained JSONL files.

    Used once after the exporter opens the directory so a retry after a crash between
    the file append and the ``exported_at`` marker update does not write a duplicate
    line. Malformed lines are ignored (a complete line is never rewritten here).
    """
    known: set[str] = set()
    try:
        entries = sorted(directory.iterdir(), key=lambda entry: entry.name)
    except OSError:
        raise _AuditFailure(AUDIT_REASON_DIR_UNWRITABLE) from None
    for entry in entries:
        if pattern.fullmatch(entry.name) is None:
            continue
        try:
            info = entry.lstat()
        except OSError:
            raise _AuditFailure(AUDIT_REASON_EXPORT_FAILED) from None
        if _is_link_like(info) or not stat.S_ISREG(info.st_mode):
            continue
        try:
            with entry.open("rb") as handle:
                for raw_line in handle:
                    try:
                        parsed = json.loads(raw_line.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if not isinstance(parsed, dict):
                        continue
                    audit_id = parsed.get("audit_id")
                    if isinstance(audit_id, str):
                        known.add(audit_id)
        except OSError:
            raise _AuditFailure(AUDIT_REASON_EXPORT_FAILED) from None
    return known


# --------------------------------------------------------------------------- #
# Tier-2 exporter / AuditSink
# --------------------------------------------------------------------------- #


class AuditExporter:
    """Tier-1 ``AuditSink`` and bounded tier-2 JSONL exporter with ``AuditHealth``.

    Inputs:
        database: the open :class:`~unsloth_remote.storage.Database`. Its ``audit``
            repository is the tier-1 append target and the durable export queue
            (``pending_export`` / ``mark_exported``); its injected ``clock`` supplies
            every timestamp unless ``clock`` overrides it.
        settings: the immutable ``security.*`` snapshot (``audit_dir``,
            ``audit_retention_days`` >= 30, ``audit_export_batch``, ``audit_fsync_on_rotate``).
        cwd: base directory for a relative ``security.audit_dir``; defaults to the
            process working directory, as ``config``/``Database`` resolve paths.
        clock: optional clock override (tests); defaults to ``database.clock``.
        redactor: optional bounded redactor; defaults to the pattern-only
            :func:`~unsloth_remote.monitoring.redaction.default_redactor`.
        max_batches_per_flush: bound on batches handled in one cycle (default 16).
        export_interval_s: background poll interval in real seconds.
        retry_attempts: bounded attempts per background failure event (default 5).
        retry_backoff_s / retry_backoff_max_s: exponential retry delays.

    Outputs:
        * :meth:`append` — tier-1 row only, never file I/O on the caller's stack.
        * :meth:`start` / :meth:`stop` — startup writable/ACL check, background task
          lifecycle, final flush + ``fsync`` + close.
        * :meth:`flush_once` — one bounded export cycle (batch size
          ``security.audit_export_batch``, bounded by ``max_batches_per_flush``).
        * :meth:`health` — cached :class:`~unsloth_remote.ports.AuditHealth`, no I/O,
          never raises and carries no path, body or secret. ``rows_written`` counts
          tier-1 rows appended through this object, ``export_backlog`` is the cached
          ``audit_logs`` pending count, ``last_rotation_at`` is the UTC time of the
          last successful export/rotation, ``degraded``/``reason_code`` report the
          last failure (including an unwritable directory or invalid ACL).
        * :attr:`writable`, :attr:`last_export_at`, :attr:`last_error_code` — explicit
          path-free views of the same state.

    Failure modes:
        * :class:`~unsloth_remote.errors.AuditAppendError` from :meth:`append` (tier 1).
        * Tier-2 failures never raise to :meth:`append`: they set ``degraded`` with a
          path-free reason code, log an ERROR with counts/code only, and leave the rows
          pending in ``audit_logs`` for the next cycle (Q-4.4).
        * :class:`asyncio.CancelledError` propagates from asynchronous cleanup.
    """

    __slots__ = (
        "_audit_dir",
        "_backlog_known",
        "_clock",
        "_database",
        "_degraded",
        "_dir_ready",
        "_export_backlog",
        "_export_batch",
        "_fsync_on_rotate",
        "_handle",
        "_handle_day",
        "_interval_s",
        "_known_ids",
        "_known_loaded",
        "_last_export_at",
        "_max_batches",
        "_reason_code",
        "_redactor",
        "_retention_day",
        "_retention_days",
        "_retention_error",
        "_retry_attempts",
        "_retry_backoff_max_s",
        "_retry_backoff_s",
        "_rows_written",
        "_started",
        "_task",
        "_wake",
        "_writable",
    )

    def __init__(
        self,
        database: Database,
        settings: SecuritySettings,
        *,
        cwd: Path | None = None,
        clock: Clock | None = None,
        redactor: Redactor | None = None,
        max_batches_per_flush: int = _DEFAULT_MAX_BATCHES_PER_FLUSH,
        export_interval_s: float = _DEFAULT_EXPORT_INTERVAL_S,
        retry_attempts: int = _DEFAULT_RETRY_ATTEMPTS,
        retry_backoff_s: float = _DEFAULT_RETRY_BACKOFF_S,
        retry_backoff_max_s: float = _DEFAULT_RETRY_BACKOFF_MAX_S,
    ) -> None:
        """Build an unstarted exporter. No file is created before :meth:`start`."""
        if settings.audit_retention_days < MIN_AUDIT_RETENTION_DAYS:
            raise ValueError(
                f"audit retention must be at least {MIN_AUDIT_RETENTION_DAYS} days (SR-33)"
            )
        if max_batches_per_flush < 1:
            raise ValueError("max_batches_per_flush must be positive")
        if export_interval_s <= 0.0:
            raise ValueError("export_interval_s must be positive")
        if retry_attempts < 1:
            raise ValueError("retry_attempts must be positive")
        if retry_backoff_s < 0.0 or retry_backoff_max_s < 0.0:
            raise ValueError("retry backoff must not be negative")

        self._database = database
        base = Path.cwd() if cwd is None else Path(cwd)
        configured_dir = settings.audit_dir
        self._audit_dir = configured_dir if configured_dir.is_absolute() else base / configured_dir
        self._export_batch = int(settings.audit_export_batch)
        self._fsync_on_rotate = bool(settings.audit_fsync_on_rotate)
        self._retention_days = int(settings.audit_retention_days)
        self._clock = database.clock if clock is None else clock
        self._redactor = redactor if redactor is not None else default_redactor()
        self._max_batches = int(max_batches_per_flush)
        self._interval_s = float(export_interval_s)
        self._retry_attempts = int(retry_attempts)
        self._retry_backoff_s = float(retry_backoff_s)
        self._retry_backoff_max_s = float(retry_backoff_max_s)

        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._started = False
        self._dir_ready = False
        self._handle: BinaryIO | None = None
        self._handle_day: date | None = None
        self._known_ids: set[str] = set()
        self._known_loaded = False
        self._retention_day: date | None = None
        self._retention_error: str | None = None

        self._rows_written = 0
        self._export_backlog = 0
        self._backlog_known = True
        self._last_export_at: datetime | None = None
        self._degraded = False
        self._reason_code: str | None = None
        self._writable = False

    # -- read-only state --------------------------------------------------- #

    def health(self) -> AuditHealth:
        """Return the cached :class:`~unsloth_remote.ports.AuditHealth` without I/O.

        Returns:
            The frozen health snapshot. No path, body or secret is ever included.
        Failure modes: never raises.
        """
        return AuditHealth(
            rows_written=self._rows_written,
            export_backlog=self._export_backlog,
            last_rotation_at=self._last_export_at,
            degraded=self._degraded,
            reason_code=self._reason_code,
        )

    @property
    def writable(self) -> bool:
        """Whether the current audit directory/file could be opened for append."""
        return self._writable

    @property
    def last_export_at(self) -> datetime | None:
        """UTC instant of the last successful export/rotation (``None`` before one)."""
        return self._last_export_at

    @property
    def last_error_code(self) -> str | None:
        """Path-free reason code of the current degraded state, or ``None``."""
        return self._reason_code

    def __repr__(self) -> str:
        """Render a diagnostic form with no path, body or secret."""
        return (
            f"AuditExporter(writable={self._writable}, backlog={self._export_backlog}, "
            f"degraded={self._degraded})"
        )

    # -- tier-1 sink -------------------------------------------------------- #

    async def append(self, record: AuditRecord) -> None:
        """Append one tier-1 audit row and wake the background exporter.

        No file I/O, no ``fsync`` and no wait on the exporter happen on this path:
        the committed ``audit_logs`` row is the durable queue. A background failure is
        never raised here (Q-4.4).

        Args:
            record: the frozen record (ids, digests, enums only).

        Returns:
            ``None`` after the row is committed.

        Failure modes:
            :class:`~unsloth_remote.errors.AuditAppendError` from
            ``database.audit.append``; the caller must fail the operation it belongs to.
        """
        await self._database.audit.append(record)
        self._rows_written += 1
        if self._backlog_known:
            self._export_backlog += 1
        self._wake.set()

    # -- lifecycle ---------------------------------------------------------- #

    async def start(self) -> None:
        """Check the audit directory/file and start the background export loop.

        The startup check creates ``security.audit_dir`` if needed, enforces its
        owner-only ACL, opens (or creates, owner-only) the current UTC file and runs
        one bounded export cycle. A failure does not raise: it sets ``degraded`` and a
        path-free ``reason_code`` and the background loop retries (Q-4.4). Calling it
        twice while the task runs is a no-op.

        Failure modes: propagates :class:`asyncio.CancelledError`; every tier-2
        problem is represented in :meth:`health` instead of raising.
        """
        if self._task is not None and not self._task.done():
            return
        self._started = True
        await self.flush_once()
        self._task = asyncio.create_task(self._run(), name="unsloth-audit-exporter")

    async def stop(self) -> None:
        """Stop the background loop, flush once, ``fsync`` and close the file.

        Idempotent and never raises for a tier-2 failure. The final flush is bounded;
        any remaining rows stay pending in ``audit_logs`` for the next start. It must
        run before the database is closed.

        Failure modes: propagates :class:`asyncio.CancelledError` if the stop itself is
        cancelled; the open file handle is still closed in that case.
        """
        task, self._task = self._task, None
        if task is not None:
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001 - a crashed loop cannot block shutdown
                _LOG.error(
                    "audit.exporter_failed",
                    extra={"error_class": type(exc).__name__, "phase": "stop"},
                )
        try:
            if self._started:
                try:
                    await self.flush_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - tier-2 never fails shutdown
                    _LOG.error(
                        "audit.export_failed",
                        extra={
                            "error_class": type(exc).__name__,
                            "reason_code": AUDIT_REASON_EXPORT_FAILED,
                        },
                    )
        finally:
            self._started = False
            try:
                self._close_handle_sync(True, False)
            except Exception:  # noqa: BLE001 - closing must not block shutdown
                pass
            self._writable = False

    async def __aenter__(self) -> AuditExporter:
        """Start the exporter and return it."""
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object | None,
    ) -> None:
        """Stop the exporter."""
        await self.stop()

    # -- export cycle ------------------------------------------------------- #

    async def flush_once(self, *, max_batches: int | None = None) -> AuditFlushResult:
        """Run one bounded export cycle (pending rows -> JSONL -> mark exported).

        Each batch is at most ``security.audit_export_batch`` rows, read oldest first
        (``ts_ms``, ``audit_id``). Lines are written in that order, flushed/``fsync``-ed
        when configured, and only then marked ``exported_at``. A partial failure stops
        the cycle, leaves the rows pending and sets a degraded health reason; the next
        cycle resumes without duplicating lines already written.

        Args:
            max_batches: override the cycle's batch bound; ``None`` uses the instance
                default (16).

        Returns:
            :class:`AuditFlushResult` with counts and the path-free error code.

        Failure modes:
            Never raises for a tier-2/storage failure; propagates
            :class:`asyncio.CancelledError`.
        """
        limit_batches = self._max_batches if max_batches is None else int(max_batches)
        if limit_batches < 1:
            raise ValueError("max_batches must be positive")
        exported = 0
        marked = 0
        batches = 0
        failure: str | None = None
        now = self._clock.now().astimezone(UTC)
        today = now.date()

        try:
            self._ensure_open_sync(today)
        except _AuditFailure as exc:
            failure = exc.code
            self._writable = False
        except Exception as exc:  # noqa: BLE001 - tier-2 failure is degraded, never raised
            failure = _code_of(exc)
            self._writable = False
            _LOG.error(
                "audit.open_failed",
                extra={"reason_code": failure, "error_class": type(exc).__name__},
            )

        if failure is None:
            for _ in range(limit_batches):
                try:
                    records = await self._database.audit.pending_export(limit=self._export_batch)
                except Exception as exc:  # noqa: BLE001
                    failure = _code_of(exc)
                    _LOG.error(
                        "audit.pending_read_failed",
                        extra={"reason_code": failure, "error_class": type(exc).__name__},
                    )
                    break
                if not records:
                    break
                batches += 1
                try:
                    written = self._append_records_sync(today, records)
                except _AuditFailure as exc:
                    failure = exc.code
                    break
                except Exception as exc:  # noqa: BLE001
                    failure = _code_of(exc)
                    _LOG.error(
                        "audit.write_failed",
                        extra={"reason_code": failure, "error_class": type(exc).__name__},
                    )
                    break
                exported += written
                try:
                    moved = await self._database.audit.mark_exported(
                        tuple(record.audit_id for record in records),
                        now=epoch_seconds(now),
                    )
                except Exception as exc:  # noqa: BLE001
                    failure = _code_of(exc)
                    _LOG.error(
                        "audit.mark_failed",
                        extra={"reason_code": failure, "error_class": type(exc).__name__},
                    )
                    break
                marked += int(moved)
                if len(records) < self._export_batch:
                    break

        if self._retention_error is not None and failure is None:
            failure = self._retention_error

        await self._refresh_backlog()
        if failure is None:
            self._last_export_at = now
            self._degraded = False
            self._reason_code = None
            if exported or batches:
                _LOG.info(
                    "audit.exported",
                    extra={
                        "exported": exported,
                        "marked": marked,
                        "batches": batches,
                        "backlog": self._export_backlog,
                    },
                )
        else:
            self._degraded = True
            self._reason_code = failure

        return AuditFlushResult(
            ok=failure is None,
            exported=exported,
            marked=marked,
            batches=batches,
            error_code=failure,
        )

    async def _refresh_backlog(self) -> None:
        """Refresh the cached pending count; a storage failure keeps the old value."""
        try:
            self._export_backlog = await self._database.audit.count_pending_export()
            self._backlog_known = True
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - health refresh cannot fail the caller
            return

    async def _run(self) -> None:
        """Background loop: wait for a wake event or interval, then export/retry."""
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._interval_s)
            except TimeoutError:
                pass
            except asyncio.CancelledError:
                raise
            self._wake.clear()
            for attempt in range(self._retry_attempts):
                result = await self.flush_once()
                if result.ok:
                    break
                if attempt + 1 < self._retry_attempts:
                    delay = min(
                        self._retry_backoff_s * (2**attempt),
                        self._retry_backoff_max_s,
                    )
                    if delay > 0.0:
                        await asyncio.sleep(delay)

    # -- synchronous filesystem work (never on the append hot path) --------- #

    def _ensure_open_sync(self, day: date) -> None:
        """Ensure the audit directory/file for ``day`` is open and owner-only."""
        if not self._dir_ready:
            try:
                _ensure_audit_directory(self._audit_dir)
            except _AuditFailure:
                self._dir_ready = False
                self._writable = False
                raise
            self._dir_ready = True
        if self._handle is not None and self._handle_day == day:
            self._writable = True
            return

        if self._handle is not None:
            try:
                self._close_handle_sync(True, True)
            except _AuditFailure:
                self._writable = False
                self._dir_ready = False
                raise

        target = self._audit_dir / audit_file_name(day)
        if self._retention_day != day or self._retention_error is not None:
            try:
                self._apply_retention_sync(day, current_path=target)
            except _AuditFailure as exc:
                self._retention_error = exc.code
                _LOG.warning(
                    "audit.retention_failed",
                    extra={"reason_code": exc.code},
                )
            else:
                self._retention_error = None
            self._retention_day = day

        if not self._known_loaded:
            self._known_ids = _scan_existing_audit_ids(self._audit_dir, _AUDIT_FILE_RE)
            self._known_loaded = True

        try:
            handle = self._open_file_sync(target)
        except _AuditFailure:
            self._writable = False
            self._dir_ready = False
            raise
        self._handle = handle
        self._handle_day = day
        self._writable = True

    def _apply_retention_sync(self, today: date, *, current_path: Path) -> None:
        """Unlink whole expired ``audit-YYYY-MM-DD.jsonl`` files; never the current one."""
        try:
            entries = sorted(self._audit_dir.iterdir(), key=lambda entry: entry.name)
        except OSError:
            raise _AuditFailure(AUDIT_REASON_RETENTION_FAILED) from None
        candidates: list[Path] = []
        names: list[str] = []
        for entry in entries:
            try:
                info = entry.lstat()
            except OSError:
                raise _AuditFailure(AUDIT_REASON_RETENTION_FAILED) from None
            if _is_link_like(info) or not stat.S_ISREG(info.st_mode):
                continue
            candidates.append(entry)
            names.append(entry.name)
        expired_names = set(
            expired_audit_file_names(names, today=today, retention_days=self._retention_days)
        )
        if not expired_names:
            return
        current_resolved = _safe_resolve(current_path)
        for entry in candidates:
            if entry.name not in expired_names:
                continue
            if _safe_resolve(entry) == current_resolved:
                continue
            try:
                entry.unlink()
            except OSError:
                raise _AuditFailure(AUDIT_REASON_RETENTION_FAILED) from None

    def _open_file_sync(self, target: Path) -> BinaryIO:
        """Open (or create owner-only) one audit file for append."""
        flags = os.O_RDWR | os.O_APPEND | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            info = target.lstat()
        except FileNotFoundError:
            try:
                fd = os.open(target, flags | os.O_CREAT | os.O_EXCL, _FILE_MODE)
            except OSError:
                raise _AuditFailure(AUDIT_REASON_DIR_UNWRITABLE) from None
            try:
                _apply_owner_only(target, directory=False)
                opened = os.fstat(fd)
                if not stat.S_ISREG(opened.st_mode):
                    raise _AuditFailure(AUDIT_REASON_DIR_UNWRITABLE)
                handle = os.fdopen(fd, "a+b")
            except _AuditFailure:
                _close_fd_quietly(fd)
                _remove_empty_quietly(target)
                raise
            except OSError:
                _close_fd_quietly(fd)
                _remove_empty_quietly(target)
                raise _AuditFailure(AUDIT_REASON_ACL_INVALID) from None
            return handle
        except OSError:
            raise _AuditFailure(AUDIT_REASON_DIR_UNWRITABLE) from None

        if _is_link_like(info):
            raise _AuditFailure(AUDIT_REASON_DIR_UNWRITABLE)
        if not stat.S_ISREG(info.st_mode):
            raise _AuditFailure(AUDIT_REASON_DIR_UNWRITABLE)
        _verify_owner_only(target)
        try:
            fd = os.open(target, flags)
        except OSError:
            raise _AuditFailure(AUDIT_REASON_DIR_UNWRITABLE) from None
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                raise _AuditFailure(AUDIT_REASON_DIR_UNWRITABLE)
            handle = os.fdopen(fd, "a+b")
            _trim_incomplete_tail(handle, fsync=self._fsync_on_rotate)
        except _AuditFailure:
            _close_fd_quietly(fd)
            raise
        except OSError:
            _close_fd_quietly(fd)
            raise _AuditFailure(AUDIT_REASON_EXPORT_FAILED) from None
        return handle

    def _append_records_sync(self, day: date, records: tuple[AuditRecord, ...]) -> int:
        """Append the records not already present in the file, flush and fsync.

        Returns:
            Number of lines newly written (records already present in the retained
            files are skipped, which makes a retry after a marker failure idempotent).

        Raises:
            _AuditFailure: ``audit_export_failed`` when the write/fsync fails; the
                handle is closed and the known-id cache is invalidated so the next
                cycle rescans and trims any incomplete tail instead of duplicating.
        """
        self._ensure_open_sync(day)
        new_records = [record for record in records if record.audit_id not in self._known_ids]
        if not new_records:
            return 0
        payload = b"".join(
            (serialize_audit_record(record, redactor=self._redactor) + "\n").encode("utf-8")
            for record in new_records
        )
        handle = self._handle
        if handle is None:
            raise _AuditFailure(AUDIT_REASON_EXPORT_FAILED)
        try:
            handle.write(payload)
            handle.flush()
            if self._fsync_on_rotate:
                os.fsync(handle.fileno())
        except OSError:
            self._known_loaded = False
            self._close_handle_sync(False, False)
            self._writable = False
            self._dir_ready = False
            raise _AuditFailure(AUDIT_REASON_EXPORT_FAILED) from None
        for record in new_records:
            self._known_ids.add(record.audit_id)
        return len(new_records)

    def _close_handle_sync(self, sync: bool, raise_on_error: bool) -> None:
        """Flush, optionally ``fsync``, and close the current file handle."""
        handle, self._handle = self._handle, None
        self._handle_day = None
        if handle is None:
            return
        try:
            handle.flush()
            if sync and self._fsync_on_rotate:
                os.fsync(handle.fileno())
        except OSError:
            try:
                handle.close()
            except OSError:
                pass
            if raise_on_error:
                raise _AuditFailure(AUDIT_REASON_EXPORT_FAILED) from None
            return
        try:
            handle.close()
        except OSError:
            if raise_on_error:
                raise _AuditFailure(AUDIT_REASON_EXPORT_FAILED) from None


def as_audit_sink(exporter: AuditExporter) -> AuditSink:
    """Type-check the exporter against the frozen §4.2.7 ``AuditSink`` protocol.

    The composition root may pass an :class:`AuditExporter` wherever an
    :class:`~unsloth_remote.ports.AuditSink` is expected (tier-1 ``append`` plus a
    cached ``health()`` with no I/O). This identity helper exists so the structural
    conformance is checked by mypy instead of assumed.

    Args:
        exporter: an exporter instance.

    Returns:
        The same object, typed as the protocol. Failure modes: none.
    """
    return exporter


def _code_of(exc: BaseException) -> str:
    """Return a path-free error code for an operational failure."""
    if isinstance(exc, _AuditFailure):
        return exc.code
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code and "/" not in code and "\\" not in code:
        return code
    return AUDIT_REASON_EXPORT_FAILED


def _safe_resolve(path: Path) -> Path:
    """Resolve a path for comparison without raising on a platform edge."""
    try:
        return path.resolve()
    except OSError:  # pragma: no cover - defensive on a transient filesystem error
        return path


def _close_fd_quietly(fd: int) -> None:
    """Close one raw descriptor, ignoring a secondary close error."""
    try:
        os.close(fd)
    except OSError:
        pass


def _remove_empty_quietly(path: Path) -> None:
    """Remove a newly created, still-empty file after a failed ACL setup."""
    try:
        if path.exists() and path.stat().st_size == 0:
            path.unlink()
    except OSError:
        pass
