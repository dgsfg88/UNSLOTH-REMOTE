#!/usr/bin/env python3
"""Stdlib-only operations helper for Unsloth Remote (task P8-4).

The PowerShell and POSIX shell operations scripts call this helper so both
platforms share one implementation of the sensitive operations:

* ``gateway-token`` — generate ``urg_`` + 43 URL-safe characters and store it in
  ``secrets/secrets.env`` without ever echoing the value, applying owner-only
  permissions (POSIX ``chmod 600`` / Windows ``icacls``). Refuses to overwrite an
  existing token unless ``--force`` is given.
* ``backup`` — consistent SQLite snapshot via :meth:`sqlite3.Connection.backup`
  (never a raw copy of a WAL database), the media directory, ``config.yaml`` and
  a ``manifest.json`` with sha256/size/timestamps. ``secrets/`` is never included.
* ``restore`` — verify manifest checksums and database integrity, take a
  pre-restore safety copy, then restore database, media and config. Refuses to
  act without an explicit ``--yes``; supports ``--dry-run`` (read-only preview).
* ``count-errors`` — count recent ``ERROR``/``CRITICAL`` records in the JSON log.
* ``probe-gateway`` / ``probe-http`` — loopback TCP and HTTP health probes that
  never print a response body or a secret.

No command prints a secret value. The helper needs only the Python standard
library and Python 3.11+.

Exit codes: ``0`` success, ``1`` operational failure, ``2`` usage/refusal.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Final, TextIO

__all__ = [
    "BACKUP_FORMAT",
    "EXIT_FAILURE",
    "EXIT_OK",
    "EXIT_USAGE",
    "GATEWAY_PREVIOUS_KEY",
    "GATEWAY_TOKEN_KEY",
    "OpsError",
    "TOKEN_PATTERN",
    "generate_gateway_token",
    "main",
]

EXIT_OK: Final[int] = 0
EXIT_FAILURE: Final[int] = 1
EXIT_USAGE: Final[int] = 2

#: Gateway token shape frozen in docs/INTERFACES.md §3.4 (47 characters total).
TOKEN_PREFIX: Final[str] = "urg_"
TOKEN_PATTERN: Final[re.Pattern[str]] = re.compile(r"^urg_[A-Za-z0-9_-]{43}$")

GATEWAY_TOKEN_KEY: Final[str] = "UNSLOTH_REMOTE_GATEWAY_TOKEN"
GATEWAY_PREVIOUS_KEY: Final[str] = "UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS"

#: Ops backup manifest format identifier (not a secret).
BACKUP_FORMAT: Final[str] = "unsloth-remote-ops-backup/1"

#: Database/journal sidecar suffixes that must not survive a restore.
_SQLITE_SIDECARS: Final[tuple[str, ...]] = ("-wal", "-shm")

#: Default relative paths (documented in config.example.yaml).
DEFAULT_DB: Final[str] = "data/unsloth_remote.db"
DEFAULT_MEDIA: Final[str] = "data/media"
DEFAULT_CONFIG: Final[str] = "config.yaml"
DEFAULT_SECRETS: Final[str] = "secrets/secrets.env"
DEFAULT_BACKUP_OUTPUT: Final[str] = "data/backups/ops"
DEFAULT_LOG: Final[str] = "logs/app.jsonl"


class OpsError(Exception):
    """A safe, value-free failure: the message never contains a secret value."""


def utc_now() -> datetime:
    """Return the current UTC instant (injectable in tests via function arguments)."""
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _resolve_path(root: Path, value: str | Path) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    return path


def _free_path(directory: Path, name: str, *, mkdir: bool = False) -> Path:
    """Return the first free ``directory/name`` (appending ``-1``, ``-2`` ...)."""
    if mkdir:
        directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / name
    if not candidate.exists() and not candidate.is_symlink():
        return candidate
    stem = Path(name).stem
    suffix = Path(name).suffix
    for counter in range(1, 100):
        alternative = directory / f"{stem}-{counter}{suffix}"
        if not alternative.exists() and not alternative.is_symlink():
            return alternative
    raise OpsError(f"too many files share the name {name} in {directory}")


# --------------------------------------------------------------------------- #
# Hashing and safe paths
# --------------------------------------------------------------------------- #


def sha256_file(path: Path) -> str:
    """Return the lower-case hex SHA-256 of a file (chunked read)."""
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        raise OpsError(f"cannot read file for hashing: {path}") from None
    return digest.hexdigest()


def _safe_join(base: Path, relative: str) -> Path:
    """Resolve a manifest-relative POSIX path inside ``base`` (no traversal)."""
    if not isinstance(relative, str) or not relative:
        raise OpsError("invalid relative path in backup manifest")
    if "\\" in relative or relative.startswith("/") or re.match(r"^[A-Za-z]:", relative):
        raise OpsError("invalid relative path in backup manifest")
    pure = PurePosixPath(relative)
    if any(part in ("", ".", "..") for part in pure.parts) or pure.is_absolute():
        raise OpsError("invalid relative path in backup manifest")
    base_resolved = base.resolve()
    candidate = (base_resolved / Path(*pure.parts)).resolve()
    if candidate != base_resolved and base_resolved not in candidate.parents:
        raise OpsError("backup manifest path escapes its directory")
    return candidate


def _atomic_copy(source: Path, target: Path) -> None:
    """Copy a file through a temporary sibling and ``os.replace``."""
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(dir=target.parent, prefix=".ur-restore-")
        temp_path = Path(temp_name)
        os.close(handle)
        try:
            shutil.copyfile(source, temp_path)
            shutil.copystat(source, temp_path)
            os.replace(temp_path, target)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
    except OSError:
        raise OpsError(f"cannot write target file: {target}") from None


# --------------------------------------------------------------------------- #
# Gateway token
# --------------------------------------------------------------------------- #


def generate_gateway_token() -> str:
    """Return a fresh gateway token: ``urg_`` + 43 URL-safe characters."""
    for _ in range(16):
        candidate = TOKEN_PREFIX + secrets.token_urlsafe(32)
        if TOKEN_PATTERN.match(candidate):
            return candidate
    raise OpsError("could not generate a gateway token matching the frozen format")


def _is_placeholder(value: str) -> bool:
    stripped = value.strip()
    return not stripped or "REPLACE" in stripped.upper()


def _assignment_re(key: str) -> re.Pattern[str]:
    return re.compile(rf"^\s*{re.escape(key)}\s*=(.*)$")


def _commented_assignment_re(key: str) -> re.Pattern[str]:
    return re.compile(rf"^\s*#\s*{re.escape(key)}\s*=(.*)$")


def _active_value(lines: Sequence[str], key: str) -> str | None:
    pattern = _assignment_re(key)
    for line in lines:
        match = pattern.match(line)
        if match:
            return match.group(1).strip()
    return None


def _upsert_assignment(lines: list[str], key: str, value: str) -> list[str]:
    """Set ``key=value``, updating the first active or commented template line."""
    active = _assignment_re(key)
    commented = _commented_assignment_re(key)
    replacement = f"{key}={value}"
    result: list[str] = []
    placed = False
    for line in lines:
        if active.match(line):
            if not placed:
                result.append(replacement)
                placed = True
            continue
        if not placed and commented.match(line):
            result.append(replacement)
            placed = True
            continue
        result.append(line)
    if not placed:
        result.append(replacement)
    return result


def _comment_out_assignment(lines: list[str], key: str) -> list[str]:
    """Replace every active ``key=`` line with a commented template line."""
    active = _assignment_re(key)
    template = f"#{key}="
    replaced = False
    result: list[str] = []
    for line in lines:
        if active.match(line):
            if not replaced:
                result.append(template)
                replaced = True
            continue
        result.append(line)
    return result


def _apply_owner_only_acl(path: Path) -> None:
    """Restrict a file to the current user (POSIX 0600 / Windows icacls)."""
    if os.name == "nt":
        user = os.environ.get("USERNAME") or getpass.getuser()
        try:
            completed = subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(R,W)"],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            raise OpsError(
                "icacls is not available to restrict the secret file permissions"
            ) from None
        if completed.returncode != 0:
            raise OpsError(
                "could not restrict secret file permissions with icacls; "
                f'run: icacls "{path}" /inheritance:r /grant:r "{user}:(R,W)"'
            )
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        raise OpsError(f"could not set owner-only permissions on {path}") from None


def _write_owner_only_file(path: Path, content: str) -> None:
    """Atomically write a UTF-8 file with owner-only permissions."""
    if path.is_symlink():
        raise OpsError(f"refusing to write through a symlink: {path}")
    if path.exists() and not path.is_file():
        raise OpsError(f"target exists but is not a regular file: {path}")
    try:
        if not path.parent.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                os.chmod(path.parent, 0o700)
    except OSError:
        raise OpsError(f"cannot create directory for secret file: {path.parent}") from None
    temp_path: Path | None = None
    try:
        handle, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".ur-secret-")
        temp_path = Path(temp_name)
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        _apply_owner_only_acl(temp_path)
        os.replace(temp_path, path)
        temp_path = None
    except OSError:
        raise OpsError(f"cannot write secret file: {path}") from None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def run_gateway_token(
    *,
    root: Path,
    secret_file: str | Path = DEFAULT_SECRETS,
    force: bool = False,
    keep_previous: bool = False,
    drop_previous: bool = False,
    dry_run: bool = False,
    out: TextIO,
    err: TextIO,
) -> int:
    """Generate and store a gateway token without printing it."""
    if keep_previous and drop_previous:
        print("gateway-token: --keep-previous and --drop-previous are mutually exclusive", file=err)
        return EXIT_USAGE
    root_path = Path(root).resolve()
    target = _resolve_path(root_path, secret_file)
    existed = target.exists()
    if existed and (target.is_symlink() or not target.is_file()):
        print(f"gateway-token: refusing non-regular secret file: {target}", file=err)
        return EXIT_FAILURE
    try:
        lines = target.read_text(encoding="utf-8").splitlines() if existed else []
    except (OSError, UnicodeDecodeError):
        print(f"gateway-token: cannot read secret file: {target}", file=err)
        return EXIT_FAILURE

    existing = _active_value(lines, GATEWAY_TOKEN_KEY)
    has_real_token = existing is not None and not _is_placeholder(existing)
    if has_real_token and not force:
        print(
            "gateway-token: refusing to overwrite an existing UNSLOTH_REMOTE_GATEWAY_TOKEN "
            "without --force",
            file=err,
        )
        return EXIT_USAGE

    previous = _active_value(lines, GATEWAY_PREVIOUS_KEY)
    has_real_previous = previous is not None and not _is_placeholder(previous)

    new_token = generate_gateway_token()
    while new_token == existing or (has_real_previous and new_token == previous):
        new_token = generate_gateway_token()

    if dry_run:
        action = "overwrite" if has_real_token else "write"
        print(
            f"[dry-run] would {action} UNSLOTH_REMOTE_GATEWAY_TOKEN in {target} "
            "(value not shown; no file changed)",
            file=out,
        )
        if keep_previous and has_real_token:
            print(
                "[dry-run] would store the old token in UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS",
                file=out,
            )
        if drop_previous:
            print("[dry-run] would remove UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS", file=out)
        return EXIT_OK

    updated_lines = list(lines)
    if not updated_lines:
        updated_lines = [
            "# Unsloth Remote secrets (owner-only). Created by scripts/gateway-token.",
        ]
    updated_lines = _upsert_assignment(updated_lines, GATEWAY_TOKEN_KEY, new_token)
    if keep_previous and has_real_token and existing is not None:
        updated_lines = _upsert_assignment(updated_lines, GATEWAY_PREVIOUS_KEY, existing)
    elif drop_previous:
        updated_lines = _comment_out_assignment(updated_lines, GATEWAY_PREVIOUS_KEY)

    content = "\n".join(updated_lines) + "\n"
    try:
        _write_owner_only_file(target, content)
    except OpsError as exc:
        print(f"gateway-token: {exc}", file=err)
        return EXIT_FAILURE

    verb = "updated" if has_real_token else "wrote"
    print(
        f"gateway-token: {verb} UNSLOTH_REMOTE_GATEWAY_TOKEN in {target} "
        "(value not shown; owner-only permissions applied)",
        file=out,
    )
    if keep_previous and has_real_token:
        print(
            "gateway-token: moved the previous token to UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS",
            file=out,
        )
    elif drop_previous:
        print("gateway-token: removed UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS", file=out)
    elif has_real_previous:
        print(
            "gateway-token: note: UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS was left unchanged "
            "(remove it after the rotation grace window)",
            file=out,
        )
    print(
        "gateway-token: restart the service, then run "
        "scripts/register_studio_gateway.py --register to update Studio",
        file=out,
    )
    return EXIT_OK


# --------------------------------------------------------------------------- #
# SQLite snapshot / integrity
# --------------------------------------------------------------------------- #


def snapshot_sqlite(source: Path, destination: Path, *, timeout: float = 5.0) -> None:
    """Write a consistent snapshot using ``sqlite3.Connection.backup``."""
    if not source.is_file():
        raise OpsError(f"SQLite database not found: {source}")
    if destination.exists() or destination.is_symlink():
        raise OpsError(f"snapshot destination already exists: {destination}")
    if not destination.parent.is_dir():
        raise OpsError(f"snapshot directory does not exist: {destination.parent}")
    try:
        source_conn = sqlite3.connect(str(source), timeout=timeout)
    except sqlite3.Error:
        raise OpsError(f"cannot open SQLite database: {source}") from None
    try:
        try:
            destination_conn = sqlite3.connect(str(destination))
        except sqlite3.Error:
            raise OpsError(f"cannot create snapshot file: {destination}") from None
        try:
            source_conn.backup(destination_conn)
        except sqlite3.Error:
            raise OpsError(f"SQLite snapshot failed for: {source}") from None
        finally:
            destination_conn.close()
    finally:
        source_conn.close()


def sqlite_integrity_check(path: Path) -> str:
    """Return the result of ``PRAGMA quick_check`` for a SQLite file."""
    if not path.is_file():
        raise OpsError(f"SQLite database not found: {path}")
    try:
        connection = sqlite3.connect(str(path))
    except sqlite3.Error:
        raise OpsError(f"cannot open SQLite database for integrity check: {path}") from None
    try:
        rows = connection.execute("PRAGMA quick_check").fetchall()
    except sqlite3.Error:
        raise OpsError(f"SQLite integrity check failed to run: {path}") from None
    finally:
        connection.close()
    findings = [str(row[0]) for row in rows] if rows else []
    return "ok" if findings == ["ok"] else "; ".join(findings) or "unknown"


# --------------------------------------------------------------------------- #
# Backup
# --------------------------------------------------------------------------- #


def _iter_regular_files(root: Path) -> list[Path]:
    """Return regular files under ``root`` sorted, skipping symlinks."""
    found: list[Path] = []
    if not root.is_dir():
        return found
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        current = Path(dirpath)
        for name in sorted(filenames):
            path = current / name
            if path.is_symlink() or not path.is_file():
                continue
            found.append(path)
    return found


def _relative_label(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path)


def _verify_file_entry(backup_root: Path, entry: dict[str, Any], *, key: str = "path") -> Path:
    rel = entry.get(key)
    path = _safe_join(backup_root, rel if isinstance(rel, str) else "")
    if path.is_symlink() or not path.is_file():
        raise OpsError(f"backup file is missing: {rel}")
    expected_size = entry.get("size")
    if isinstance(expected_size, int) and path.stat().st_size != expected_size:
        raise OpsError(f"backup file size mismatch: {rel}")
    expected_hash = entry.get("sha256")
    if not isinstance(expected_hash, str) or sha256_file(path) != expected_hash:
        raise OpsError(f"backup file checksum mismatch: {rel}")
    return path


def run_backup(
    *,
    root: Path,
    output_dir: str | Path = DEFAULT_BACKUP_OUTPUT,
    db_path: str | Path = DEFAULT_DB,
    media_dir: str | Path = DEFAULT_MEDIA,
    config_path: str | Path = DEFAULT_CONFIG,
    dry_run: bool = False,
    now: datetime | None = None,
    out: TextIO,
    err: TextIO,
) -> int:
    """Create an ops backup: SQLite snapshot, media, config.yaml and manifest."""
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise OpsError(f"repository root not found: {root_path}")
    db_source = _resolve_path(root_path, db_path)
    media_source = _resolve_path(root_path, media_dir)
    config_source = _resolve_path(root_path, config_path)
    output_root = _resolve_path(root_path, output_dir)

    if not db_source.is_file():
        raise OpsError(f"database file not found: {db_source}")

    moment = now if now is not None else utc_now()
    stamp = moment.astimezone(UTC).strftime("%Y%m%d-%H%M%S")

    if dry_run:
        print(f"[dry-run] would create backup directory under {output_root}", file=out)
        print(f"[dry-run] database snapshot (sqlite3 Connection.backup): {db_source}", file=out)
        if media_source.is_dir():
            print(f"[dry-run] media directory: {media_source}", file=out)
        else:
            print(f"[dry-run] media directory missing, would skip: {media_source}", file=out)
        if config_source.is_file():
            print(f"[dry-run] configuration file: {config_source}", file=out)
        else:
            print(f"[dry-run] configuration file missing, would skip: {config_source}", file=out)
        print("[dry-run] secrets are never included; no file changed", file=out)
        return EXIT_OK

    target_dir = _free_path(output_root, f"ops-{stamp}", mkdir=True)
    try:
        target_dir.mkdir(exist_ok=False)
    except OSError:
        raise OpsError(f"cannot create backup directory: {target_dir}") from None

    try:
        db_backup = target_dir / "db" / "unsloth_remote.db"
        db_backup.parent.mkdir(parents=True, exist_ok=True)
        snapshot_sqlite(db_source, db_backup)
        integrity = sqlite_integrity_check(db_backup)
        if integrity != "ok":
            raise OpsError(f"backup database failed integrity check: {integrity}")
        database_entry = {
            "source_path": _relative_label(root_path, db_source),
            "backup_path": "db/unsloth_remote.db",
            "size": db_backup.stat().st_size,
            "sha256": sha256_file(db_backup),
            "integrity_check": integrity,
        }

        config_entry: dict[str, Any] | None = None
        if config_source.is_file():
            config_backup = target_dir / "config.yaml"
            _atomic_copy(config_source, config_backup)
            config_entry = {
                "source_path": _relative_label(root_path, config_source),
                "backup_path": "config.yaml",
                "size": config_backup.stat().st_size,
                "sha256": sha256_file(config_backup),
            }

        media_entries: list[dict[str, Any]] = []
        skipped_symlinks = 0
        if media_source.is_dir():
            media_target = target_dir / "media"
            media_target.mkdir(parents=True, exist_ok=True)
            for source_file in _iter_regular_files(media_source):
                relative = source_file.relative_to(media_source).as_posix()
                destination = media_target / Path(*PurePosixPath(relative).parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                _atomic_copy(source_file, destination)
                media_entries.append(
                    {
                        "path": f"media/{relative}",
                        "size": destination.stat().st_size,
                        "sha256": sha256_file(destination),
                        "source_modified_at": _iso(
                            datetime.fromtimestamp(source_file.stat().st_mtime, tz=UTC)
                        ),
                    }
                )
            # Symlinks are not copied; count them so the summary is honest.
            for dirpath, dirnames, filenames in os.walk(media_source, followlinks=False):
                for name in list(dirnames) + list(filenames):
                    if (Path(dirpath) / name).is_symlink():
                        skipped_symlinks += 1

        manifest: dict[str, Any] = {
            "format": BACKUP_FORMAT,
            "created_at": _iso(moment),
            "database": database_entry,
            "config": config_entry,
            "media": {
                "source_path": _relative_label(root_path, media_source),
                "included": media_source.is_dir(),
                "files": media_entries,
                "skipped_symlinks": skipped_symlinks,
            },
            "excluded": ["secrets/ (not backed up by design)"],
        }
        manifest_path = target_dir / "manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    except Exception:
        # Only the freshly created target directory is removed on failure.
        shutil.rmtree(target_dir, ignore_errors=True)
        raise

    print(f"backup: created {target_dir}", file=out)
    print(
        f"backup: database snapshot {database_entry['size']} bytes, integrity=ok; "
        f"media files={len(media_entries)}; "
        f"config={'included' if config_entry is not None else 'absent'}; "
        "secrets not included",
        file=out,
    )
    if skipped_symlinks:
        print(f"backup: skipped {skipped_symlinks} symlink(s) in media", file=err)
    print(f"backup: manifest {manifest_path}", file=out)
    return EXIT_OK


# --------------------------------------------------------------------------- #
# Restore
# --------------------------------------------------------------------------- #


def _load_manifest(backup_dir: Path) -> dict[str, Any]:
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise OpsError(f"backup manifest.json is missing in {backup_dir}")
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise OpsError("backup manifest.json cannot be read or is not valid JSON") from None
    if not isinstance(data, dict) or data.get("format") != BACKUP_FORMAT:
        raise OpsError("unsupported backup manifest format")
    database = data.get("database")
    if not isinstance(database, dict) or not isinstance(database.get("backup_path"), str):
        raise OpsError("backup manifest has no database entry")
    config = data.get("config")
    if config is not None and (
        not isinstance(config, dict) or not isinstance(config.get("backup_path"), str)
    ):
        raise OpsError("backup manifest has an invalid config entry")
    media = data.get("media")
    if media is not None:
        if not isinstance(media, dict):
            raise OpsError("backup manifest has an invalid media entry")
        files = media.get("files", [])
        if not isinstance(files, list):
            raise OpsError("backup manifest has an invalid media file list")
        for entry in files:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                raise OpsError("backup manifest has an invalid media file entry")
            if not entry["path"].startswith("media/"):
                raise OpsError("backup manifest media path must start with media/")
    return data


def run_restore(
    *,
    root: Path,
    backup_dir: str | Path,
    db_path: str | Path = DEFAULT_DB,
    media_dir: str | Path = DEFAULT_MEDIA,
    config_path: str | Path = DEFAULT_CONFIG,
    confirmed: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
    out: TextIO,
    err: TextIO,
) -> int:
    """Verify and restore a backup created by :func:`run_backup`."""
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise OpsError(f"repository root not found: {root_path}")
    source_dir = _resolve_path(root_path, backup_dir)
    if not source_dir.is_dir():
        raise OpsError(f"backup directory not found: {source_dir}")
    if not confirmed and not dry_run:
        print("restore: refusing to restore without --yes (explicit confirmation)", file=err)
        return EXIT_USAGE

    manifest = _load_manifest(source_dir)

    # Verify every checksum before touching any target file.
    database = manifest["database"]
    db_backup = _verify_file_entry(source_dir, database, key="backup_path")
    integrity = sqlite_integrity_check(db_backup)
    if integrity != "ok":
        raise OpsError(f"backup database failed integrity check: {integrity}")

    config = manifest.get("config")
    config_backup: Path | None = None
    if isinstance(config, dict):
        config_backup = _verify_file_entry(source_dir, config, key="backup_path")

    media_files: list[tuple[dict[str, Any], Path]] = []
    media = manifest.get("media")
    if isinstance(media, dict):
        for entry in media.get("files", []):
            media_files.append((entry, _verify_file_entry(source_dir, entry)))

    target_db = _resolve_path(root_path, db_path)
    target_media = _resolve_path(root_path, media_dir)
    target_config = _resolve_path(root_path, config_path)

    # Pre-validate every restore destination path before acting.
    media_plan: list[tuple[Path, Path]] = []
    for entry, source_file in media_files:
        relative = entry["path"][len("media/") :]
        destination = _safe_join(target_media, relative)
        media_plan.append((source_file, destination))

    if dry_run:
        print(f"[dry-run] backup verified: {source_dir}", file=out)
        print(f"[dry-run] database -> {target_db} (verified sha256 + integrity ok)", file=out)
        if target_db.exists():
            print("[dry-run] current database would be saved as a pre-restore snapshot", file=out)
        if config_backup is not None:
            print(f"[dry-run] config.yaml -> {target_config}", file=out)
        print(f"[dry-run] media files -> {target_media}: {len(media_plan)}", file=out)
        print("[dry-run] no file changed", file=out)
        return EXIT_OK

    moment = now if now is not None else utc_now()
    stamp = moment.astimezone(UTC).strftime("%Y%m%d-%H%M%S")

    # 1. Database: safety snapshot, restore through temp file, drop stale WAL files.
    target_db.parent.mkdir(parents=True, exist_ok=True)
    safety_db: Path | None = None
    if target_db.exists():
        safety_dir = target_db.parent / "backups"
        safety_db = _free_path(safety_dir, f"pre-restore-{stamp}.db", mkdir=True)
        snapshot_sqlite(target_db, safety_db)
    temp_dir = Path(tempfile.mkdtemp(prefix=".ur-restore-", dir=target_db.parent))
    try:
        restored_db = temp_dir / "restored.db"
        snapshot_sqlite(db_backup, restored_db)
        restored_integrity = sqlite_integrity_check(restored_db)
        if restored_integrity != "ok":
            raise OpsError(f"restored database failed integrity check: {restored_integrity}")
        for suffix in _SQLITE_SIDECARS:
            sidecar = Path(f"{target_db}{suffix}")
            if sidecar.exists():
                sidecar.unlink()
        try:
            os.replace(restored_db, target_db)
        except OSError:
            raise OpsError(f"cannot replace database (is it in use?): {target_db}") from None
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    # 2. Configuration (current file preserved as *.pre-restore-*.yaml).
    safety_config: Path | None = None
    if config_backup is not None:
        target_config.parent.mkdir(parents=True, exist_ok=True)
        if target_config.exists():
            safety_config = _free_path(
                target_config.parent,
                f"{target_config.stem}.pre-restore-{stamp}{target_config.suffix}",
            )
            _atomic_copy(target_config, safety_config)
        _atomic_copy(config_backup, target_config)

    # 3. Media files (existing extra files are left untouched).
    restored_media = 0
    for source_file, destination in media_plan:
        _atomic_copy(source_file, destination)
        restored_media += 1

    print(f"restore: database restored to {target_db} (integrity check ok)", file=out)
    if safety_db is not None:
        print(f"restore: previous database saved as {safety_db}", file=out)
    if config_backup is not None:
        print(f"restore: configuration restored to {target_config}", file=out)
        if safety_config is not None:
            print(f"restore: previous configuration saved as {safety_config}", file=out)
    print(f"restore: media files restored: {restored_media}", file=out)
    print("restore: start the service again, then run scripts/healthcheck", file=out)
    return EXIT_OK


# --------------------------------------------------------------------------- #
# Log errors and probes
# --------------------------------------------------------------------------- #


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def count_recent_errors(
    log_path: Path, *, window_minutes: int, now: datetime | None = None
) -> tuple[bool, int, int]:
    """Count ERROR/CRITICAL JSON log lines within the window.

    Returns ``(present, errors, malformed_lines)``. A missing log file returns
    ``(False, 0, 0)``. Lines that are not JSON objects with a parseable ``ts`` are
    counted as malformed and ignored.
    """
    if not log_path.is_file():
        return False, 0, 0
    cutoff = (now if now is not None else utc_now()) - timedelta(minutes=window_minutes)
    errors = 0
    malformed = 0
    try:
        with log_path.open("r", encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    malformed += 1
                    continue
                if not isinstance(record, dict):
                    malformed += 1
                    continue
                level = str(record.get("level", "")).upper()
                if level not in ("ERROR", "CRITICAL"):
                    continue
                moment = _parse_ts(record.get("ts"))
                if moment is None:
                    malformed += 1
                    continue
                if moment >= cutoff:
                    errors += 1
    except OSError:
        raise OpsError(f"cannot read log file: {log_path}") from None
    return True, errors, malformed


def run_count_errors(
    *,
    root: Path,
    log_path: str | Path = DEFAULT_LOG,
    window_minutes: int = 60,
    now: datetime | None = None,
    out: TextIO,
    err: TextIO,
) -> int:
    if window_minutes <= 0:
        print("count-errors: --window-minutes must be positive", file=err)
        return EXIT_USAGE
    target = _resolve_path(Path(root).resolve(), log_path)
    present, errors, malformed = count_recent_errors(target, window_minutes=window_minutes, now=now)
    print(f"state={'present' if present else 'absent'}", file=out)
    print(f"errors={errors}", file=out)
    print(f"malformed={malformed}", file=out)
    print(f"window_minutes={window_minutes}", file=out)
    print(f"log_path={target}", file=out)
    return EXIT_OK if present else EXIT_FAILURE


def run_probe_gateway(*, host: str, port: int, timeout: float, out: TextIO, err: TextIO) -> int:
    if not (1 <= port <= 65535):
        print("probe-gateway: port must be between 1 and 65535", file=err)
        return EXIT_USAGE
    if timeout <= 0:
        print("probe-gateway: timeout must be positive", file=err)
        return EXIT_USAGE
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
    except OSError:
        print("unreachable", file=out)
        return EXIT_FAILURE
    print("reachable", file=out)
    return EXIT_OK


def run_probe_http(*, url: str, timeout: float, out: TextIO, err: TextIO) -> int:
    if not (url.startswith("http://") or url.startswith("https://")):
        print("probe-http: URL must start with http:// or https://", file=err)
        return EXIT_USAGE
    if timeout <= 0:
        print("probe-http: timeout must be positive", file=err)
        return EXIT_USAGE
    # Never send the loopback request through an environment proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with opener.open(request, timeout=timeout) as response:
            status = int(response.status)
            # Read nothing from the body: only the status is reported.
            if 200 <= status < 300:
                print(f"ok status={status}", file=out)
                return EXIT_OK
            print(f"bad status={status}", file=out)
            return EXIT_FAILURE
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        exc.close()
        print(f"bad status={status}", file=out)
        return EXIT_FAILURE
    except (urllib.error.URLError, OSError, ValueError):
        print("unreachable", file=out)
        return EXIT_FAILURE


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ops_helper.py",
        description=(
            "Operations helper for Unsloth Remote: gateway token, SQLite backup/restore, "
            "health probes and log error counts. Never prints a secret value."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    token = sub.add_parser("gateway-token", help="Generate and store the gateway token")
    token.add_argument("--root", default=".")
    token.add_argument("--secret-file", default=DEFAULT_SECRETS)
    token.add_argument("--force", action="store_true", help="overwrite an existing token")
    token.add_argument(
        "--keep-previous",
        action="store_true",
        help="store the old token as UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS",
    )
    token.add_argument(
        "--drop-previous",
        action="store_true",
        help="remove the UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS line",
    )
    token.add_argument("--dry-run", action="store_true")

    backup = sub.add_parser("backup", help="Create a consistent backup")
    backup.add_argument("--root", default=".")
    backup.add_argument("--output-dir", default=DEFAULT_BACKUP_OUTPUT)
    backup.add_argument("--db", default=DEFAULT_DB)
    backup.add_argument("--media", default=DEFAULT_MEDIA)
    backup.add_argument("--config", default=DEFAULT_CONFIG)
    backup.add_argument("--dry-run", action="store_true")

    restore = sub.add_parser("restore", help="Restore a backup")
    restore.add_argument("backup_dir")
    restore.add_argument("--root", default=".")
    restore.add_argument("--db", default=DEFAULT_DB)
    restore.add_argument("--media", default=DEFAULT_MEDIA)
    restore.add_argument("--config", default=DEFAULT_CONFIG)
    restore.add_argument("--yes", action="store_true", help="confirm the restore")
    restore.add_argument("--dry-run", action="store_true")

    errors = sub.add_parser("count-errors", help="Count recent ERROR/CRITICAL log records")
    errors.add_argument("--root", default=".")
    errors.add_argument("--log", default=DEFAULT_LOG)
    errors.add_argument("--window-minutes", type=int, default=60)

    gateway = sub.add_parser("probe-gateway", help="TCP probe of the loopback gateway port")
    gateway.add_argument("--host", default="127.0.0.1")
    gateway.add_argument("--port", type=int, default=8790)
    gateway.add_argument("--timeout", type=float, default=2.0)

    http = sub.add_parser("probe-http", help="HTTP status probe (never prints the body)")
    http.add_argument("--url", default="http://127.0.0.1:8888/api/health")
    http.add_argument("--timeout", type=float, default=3.0)
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Parse arguments, dispatch a subcommand and return the exit code."""
    stdout: TextIO = sys.stdout if out is None else out
    stderr: TextIO = sys.stderr if err is None else err
    parser = _build_parser()
    args = parser.parse_args(list(sys.argv[1:]) if argv is None else list(argv))
    try:
        if args.command == "gateway-token":
            return run_gateway_token(
                root=Path(args.root),
                secret_file=args.secret_file,
                force=args.force,
                keep_previous=args.keep_previous,
                drop_previous=args.drop_previous,
                dry_run=args.dry_run,
                out=stdout,
                err=stderr,
            )
        if args.command == "backup":
            return run_backup(
                root=Path(args.root),
                output_dir=args.output_dir,
                db_path=args.db,
                media_dir=args.media,
                config_path=args.config,
                dry_run=args.dry_run,
                out=stdout,
                err=stderr,
            )
        if args.command == "restore":
            return run_restore(
                root=Path(args.root),
                backup_dir=args.backup_dir,
                db_path=args.db,
                media_dir=args.media,
                config_path=args.config,
                confirmed=args.yes,
                dry_run=args.dry_run,
                out=stdout,
                err=stderr,
            )
        if args.command == "count-errors":
            return run_count_errors(
                root=Path(args.root),
                log_path=args.log,
                window_minutes=args.window_minutes,
                out=stdout,
                err=stderr,
            )
        if args.command == "probe-gateway":
            return run_probe_gateway(
                host=args.host,
                port=args.port,
                timeout=args.timeout,
                out=stdout,
                err=stderr,
            )
        if args.command == "probe-http":
            return run_probe_http(
                url=args.url,
                timeout=args.timeout,
                out=stdout,
                err=stderr,
            )
    except OpsError as exc:
        print(f"ops-helper: {exc}", file=stderr)
        return EXIT_FAILURE
    print(f"ops-helper: unknown command: {args.command}", file=stderr)
    return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
