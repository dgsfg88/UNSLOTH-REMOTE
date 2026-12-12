"""Secret-file loading, owner-only ACL verification and pairwise distinctness (P2-1b).

This module implements the :class:`unsloth_remote.config.SecretProvider` seam that
:func:`unsloth_remote.config.load_settings` consumes. It owns everything
``docs/INTERFACES.md`` §4.5.1 assigns to ``security/secrets.py``:

* loading, ACL verification and the distinctness check of the secret file;
* the canonical secret names of ``docs/SECURITY.md`` §1 (S-1…S-3 plus the optional
  previous gateway token);
* masking: values are only ever handed out as :class:`pydantic.SecretStr`, and every
  error, ``repr`` and log line of this module is value-free and path-free.

Contract (``docs/INTERFACES.md`` §4.5.1)::

    environment variable  >  secret file (secrets/)  >  config.yaml  >  built-in default

:class:`SecretFileProvider` never overrides an environment-provided secret: when it is
constructed with the same ``env`` snapshot ``load_settings`` uses, an environment value
wins in :meth:`SecretFileProvider.get` *and* in the distinctness check, so a collision
between an environment value and a file value is detected too.

Control summary (fail closed at every step, in this order):

1. the path must exist (a missing file yields no values: ``config`` decides whether a
   required secret is missing);
2. it must be a regular file and not a symbolic link or reparse point;
3. its resolved location must stay inside ``app.secrets_dir`` when a root is given;
4. it must be at most :data:`MAX_SECRET_FILE_BYTES`;
5. its ACL must be owner-only (Windows: only SYSTEM, Administrators and the owner —
   no ``Users``/``Everyone``/world; POSIX: mode ``0600`` or stricter, owned by us);
6. it must be valid UTF-8 without NUL bytes, and every line must be ``KEY=VALUE`` with
   a canonical secret name and no shell expansion, duplicate key or control character;
7. the effective values must be pairwise distinct (SHA-256 compared with
   :func:`hmac.compare_digest`).

Nothing here writes to disk, spawns a process, imports ``telegram``/``mcp``/``studio``/
``media`` (§4.1.2) or puts a value into a log record. The module is a *source*: it
never sends, never authenticates and never decides policy beyond the rules above.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pydantic import SecretStr

from unsloth_remote.config import (
    CONFIG_INVALID,
    CONFIG_SECRET_COLLISION,
    CONFIG_SECRET_FILE_PERMISSIONS,
    DEFAULT_SECRET_FILE,
    DEFAULT_SECRETS_DIR,
    ENV_NESTED_DELIMITER,
    ENV_PREFIX,
    SECRET_GATEWAY_TOKEN,
    SECRET_GATEWAY_TOKEN_PREVIOUS,
    SECRET_STUDIO_API_KEY,
    SECRET_TELEGRAM_BOT_TOKEN,
    ConfigError,
    Settings,
)

__all__ = [
    "ENV_REQUIRE_OWNER_ONLY_ACL",
    "ENV_SECRETS_DIR",
    "ENV_SECRET_FILE",
    "MAX_SECRET_FILE_BYTES",
    "MAX_SECRET_VALUE_CHARS",
    "REQUIRED_SECRET_NAMES",
    "SECRET_NAMES",
    "WINDOWS_ADMINISTRATORS_SID",
    "WINDOWS_CREATOR_OWNER_SID",
    "WINDOWS_OWNER_RIGHTS_SID",
    "WINDOWS_SYSTEM_SID",
    "AclVerdict",
    "SecretFileProvider",
    "find_secret_collision",
    "mode_policy_violation",
    "parse_secret_text",
    "require_pairwise_distinct",
    "secrets_from_settings",
    "sid_policy_violation",
    "verify_effective_secrets",
    "verify_secret_file_permissions",
]

_LOG: Final[logging.Logger] = logging.getLogger(__name__)

#: Canonical secret names, in the order errors and summaries report them
#: (``docs/SECURITY.md`` §1 S-1, S-2, S-3, then the optional previous token).
SECRET_NAMES: Final[tuple[str, ...]] = (
    SECRET_STUDIO_API_KEY,
    SECRET_GATEWAY_TOKEN,
    SECRET_TELEGRAM_BOT_TOKEN,
    SECRET_GATEWAY_TOKEN_PREVIOUS,
)

#: The three secrets of ``docs/SECURITY.md`` §1 (S-1…S-3); the previous gateway token is
#: the optional fourth entry. Whether one of them is *required* depends on the feature
#: switch and is decided by ``config``.
REQUIRED_SECRET_NAMES: Final[tuple[str, ...]] = SECRET_NAMES[:3]

#: Environment names used to *locate* the secret file during bootstrap (P2-5 wiring).
#: They mirror §4.5.3 (``security.secret_file``, ``app.secrets_dir`` and
#: ``security.require_owner_only_acl``) so a provider can be built before
#: ``load_settings`` has validated the tree; ``load_settings`` stays authoritative.
ENV_SECRET_FILE: Final[str] = f"{ENV_PREFIX}SECURITY{ENV_NESTED_DELIMITER}SECRET_FILE"
ENV_SECRETS_DIR: Final[str] = f"{ENV_PREFIX}APP{ENV_NESTED_DELIMITER}SECRETS_DIR"
ENV_REQUIRE_OWNER_ONLY_ACL: Final[str] = (
    f"{ENV_PREFIX}SECURITY{ENV_NESTED_DELIMITER}REQUIRE_OWNER_ONLY_ACL"
)

#: A secret file is a handful of lines; this bounds a pathological or hostile file.
MAX_SECRET_FILE_BYTES: Final[int] = 64 * 1024

#: A single secret value is a token, never prose; this bounds a copy/paste accident.
MAX_SECRET_VALUE_CHARS: Final[int] = 4096

#: ``KEY`` grammar: environment-variable shape, so a stray shell snippet cannot parse.
_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")

#: Printable ASCII plus space; a token never contains a control character.
_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")

#: Windows ``FILE_ATTRIBUTE_REPARSE_POINT``: a symlink, junction or mount point.
_FILE_ATTRIBUTE_REPARSE_POINT: Final[int] = 0x00000400

#: Built-in Windows principals that may keep access to the secret file: SYSTEM and
#: Administrators (``docs/SECURITY.md`` §1.1). The owner is allowed on top of these.
WINDOWS_SYSTEM_SID: Final[str] = "S-1-5-18"
WINDOWS_ADMINISTRATORS_SID: Final[str] = "S-1-5-32-544"
#: ``CREATOR OWNER`` (S-1-3-0) and ``OWNER RIGHTS`` (S-1-3-4) are placeholders the
#: system resolves to the object's own owner. Inherited variants are common on
#: ``%TEMP%`` and drive roots (``pytest``'s temporary tree grants ``DIRITTI
#: PROPRIETARIO``, i.e. OWNER RIGHTS, on every file it creates), so refusing them would
#: fail-close on a legitimately owner-only file. Neither can widen the audience beyond
#: the owner; ``OWNER RIGHTS`` can only restrict the owner.
WINDOWS_CREATOR_OWNER_SID: Final[str] = "S-1-3-0"
WINDOWS_OWNER_RIGHTS_SID: Final[str] = "S-1-3-4"

#: Group/other permission bits that must all be clear (POSIX).
_POSIX_FORBIDDEN_BITS: Final[int] = 0o077


# --------------------------------------------------------------------------- #
# Typed, value-free errors
# --------------------------------------------------------------------------- #


def _permissions_error(detail: str) -> ConfigError:
    """Build a ``config_secret_file_permissions`` error without path or value.

    Args:
        detail: a short sentence fragment describing the unmet rule.

    Returns:
        The typed error; ``str()``, ``repr()`` and ``user_message`` carry no secret and
        no filesystem path.
    """
    return ConfigError(
        CONFIG_SECRET_FILE_PERMISSIONS,
        field="security.secret_file",
        message=f"the secret file {detail}; values and paths are not logged",
    )


def _invalid_error(field: str, message: str) -> ConfigError:
    """Build a ``config_invalid`` error naming a key or the file, never a value."""
    return ConfigError(CONFIG_INVALID, field=field, message=message)


def _line_error(lineno: int, key: str | None, detail: str) -> ConfigError:
    """Build a ``config_invalid`` error for one malformed line.

    Args:
        lineno: 1-based line number.
        key: the key whose line failed, when the key itself parsed.
        detail: what is wrong, phrased without the value.

    Returns:
        A typed error whose ``field`` is the key name, or ``security.secret_file`` when
        no key could be read. The value is never included.
    """
    field = key if key else "security.secret_file"
    return _invalid_error(field, f"secret file line {lineno} {detail}; the value is not shown")


def _collision_error(first: str, second: str) -> ConfigError:
    """Build a ``config_secret_collision`` error naming the two secrets only."""
    return ConfigError(
        CONFIG_SECRET_COLLISION,
        field=second,
        message=f"{second} must differ from {first}; secret values are never shown",
    )


# --------------------------------------------------------------------------- #
# ACL policy — pure functions, so the rule is testable with plain strings
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class AclVerdict:
    """Outcome of an owner-only ACL check.

    Attributes:
        ok: ``True`` when the file is reachable only by the owner (plus the built-in
            Windows principals).
        detail: a value-free, path-free reason when ``ok`` is ``False``; ``""`` otherwise.

    Failure modes: none; the type is a frozen value.
    """

    ok: bool
    detail: str = ""

    def require(self) -> None:
        """Raise the typed permission error when the verdict is negative.

        Raises:
            ConfigError: ``config_secret_file_permissions`` with a value-free message.
        """
        if not self.ok:
            raise _permissions_error(self.detail)


def sid_policy_violation(owner_sid: str, grantees: tuple[str, ...] | None) -> AclVerdict:
    """Decide whether a Windows DACL is owner-only.

    Args:
        owner_sid: the file owner SID (``S-1-5-…``).
        grantees: SIDs of the applicable allow ACEs, or ``None`` when the file has no
            DACL at all.

    Returns:
        An :class:`AclVerdict`. Only SYSTEM, Administrators, the owner and the two
        owner-resolved placeholders (``CREATOR OWNER``, ``OWNER RIGHTS``) may appear; a
        NULL DACL, an unresolved owner or any other principal (``Users``, ``Everyone``,
        ``Authenticated Users``, a second user) is a violation.

    Failure modes: none; the function performs no I/O and never raises.
    """
    if grantees is None:
        return AclVerdict(False, "has no access-control list, so it is unrestricted")
    if not owner_sid:
        return AclVerdict(False, "has no readable owner")
    allowed = {
        WINDOWS_SYSTEM_SID,
        WINDOWS_ADMINISTRATORS_SID,
        WINDOWS_CREATOR_OWNER_SID,
        WINDOWS_OWNER_RIGHTS_SID,
        owner_sid,
    }
    extra = sorted({sid for sid in grantees if sid not in allowed})
    if extra:
        return AclVerdict(
            False,
            "grants access to a principal other than SYSTEM, Administrators and the owner",
        )
    return AclVerdict(True)


def mode_policy_violation(permission_bits: int) -> AclVerdict:
    """Decide whether POSIX permission bits are owner-only.

    Args:
        permission_bits: the mode's permission part, e.g. ``0o600``.

    Returns:
        An :class:`AclVerdict`. ``0600`` and stricter (``0400``, ``0600``) pass; any
        group or other right (``0640``, ``0604``, ``0777``) fails.

    Failure modes: none; the function performs no I/O and never raises.
    """
    if permission_bits & _POSIX_FORBIDDEN_BITS:
        return AclVerdict(False, "is readable or writable by group or other users")
    return AclVerdict(True)


# --------------------------------------------------------------------------- #
# ACL verification — thin platform layers
# --------------------------------------------------------------------------- #


def _windows_acl_snapshot(path: Path) -> tuple[str, tuple[str, ...] | None]:
    """Return ``(owner_sid, grantees)`` for one file through the Win32 security API.

    Args:
        path: absolute path of the file.

    Returns:
        The owner SID and the applicable allow-grantees (``None`` for a NULL DACL).

    Raises:
        OSError: the platform layer is unavailable (import or call failure).
    """
    from ._win_acl import WinAclError, acl_snapshot

    try:
        snapshot = acl_snapshot(str(path))
    except WinAclError as exc:
        raise OSError(exc.code, "the file ACL could not be read") from None
    return snapshot.owner_sid, snapshot.grantees


def _windows_verdict(path: Path) -> AclVerdict:
    """Apply :func:`sid_policy_violation` to the real DACL of ``path``.

    Args:
        path: absolute path of the file.

    Returns:
        The verdict. A platform failure (a Win32 error or a missing ``_win_acl`` module)
        is reported as a negative verdict, so an unreadable ACL can never be mistaken
        for a restrictive one.

    Failure modes: none; every platform error becomes ``ok=False``.
    """
    try:
        owner_sid, grantees = _windows_acl_snapshot(path)
    except (OSError, ImportError):
        return AclVerdict(False, "permissions could not be verified")
    return sid_policy_violation(owner_sid, grantees)


def _posix_verdict(info: os.stat_result) -> AclVerdict:
    """Check mode bits and ownership of one POSIX file.

    Args:
        info: the ``lstat`` result of the path.

    Returns:
        The verdict. Group/other bits, or an owner other than the current user, fail.
        A named-user POSIX ACL always shows up in the mask, i.e. in the group bits, so
        the mode test is also an ACL test (the residual case is documented in
        ``docs/SECURITY.md``).

    Failure modes: none; the function returns a verdict instead of raising.
    """
    verdict = mode_policy_violation(stat.S_IMODE(info.st_mode))
    if not verdict.ok:
        return verdict
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None:  # pragma: no cover - POSIX always has geteuid
        return AclVerdict(False, "ownership could not be verified")
    if info.st_uid != geteuid():
        return AclVerdict(False, "is owned by another user")
    return AclVerdict(True)


def verify_secret_file_permissions(path: Path | str, *, info: os.stat_result | None = None) -> None:
    """Fail unless the secret file is owner-only (``docs/SECURITY.md`` §1.1, SR-09).

    Args:
        path: the secret file; it must already exist (a missing file is not this
            function's concern).
        info: an optional ``lstat`` result, to avoid a second stat call.

    Raises:
        ConfigError: ``config_secret_file_permissions`` when the ACL grants any other
            principal, when the mode is wider than ``0600``, when the owner is not the
            current user, or when the ACL cannot be read at all. Neither the path nor a
            value appears in the error.
        FileNotFoundError: the path does not exist. Callers that treat a missing file as
            "no secrets" (the provider) skip this call instead.
    """
    target = Path(path)
    stat_result = info if info is not None else target.lstat()
    if os.name == "nt":
        verdict = _windows_verdict(target.resolve())
    else:
        verdict = _posix_verdict(stat_result)
    verdict.require()


# --------------------------------------------------------------------------- #
# File reading
# --------------------------------------------------------------------------- #


def _is_link(info: os.stat_result) -> bool:
    """Report whether an ``lstat`` result is a symlink, junction or reparse point."""
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & _FILE_ATTRIBUTE_REPARSE_POINT)


def _inside(path: Path, root: Path) -> bool:
    """Report whether ``path`` resolves to ``root`` or below it."""
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _identity_changed(before: os.stat_result, after: os.stat_result) -> bool:
    """Report whether two ``stat`` results describe different files.

    A platform that reports ``st_ino`` as ``0`` cannot answer the question, so the check
    is skipped there rather than refusing a legitimate file.

    Args:
        before: the ``lstat`` result taken before the permission check.
        after: the ``fstat`` result of the opened descriptor.

    Returns:
        ``True`` when both identity fields are known and differ.

    Failure modes: none; the function never raises.
    """
    if not before.st_ino or not after.st_ino:
        return False
    return (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)


def _read_bytes(path: Path, info: os.stat_result) -> bytes:
    """Read at most :data:`MAX_SECRET_FILE_BYTES` + 1 bytes without following a link.

    The descriptor is compared with the ``lstat`` result taken before the ACL check, so
    a file swapped in between the permission check and the read is detected instead of
    read (the residual race is documented as an accepted risk).

    Args:
        path: the file to read.
        info: the earlier ``lstat`` result, used for the identity check.

    Returns:
        The raw content (the caller checks the size).

    Raises:
        ConfigError: ``config_invalid`` when the file cannot be opened, is a link
            (``O_NOFOLLOW``), changed identity, or is not a regular file. The message
            carries the OS reason class, not the path.
    """
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise _invalid_error(
            "security.secret_file",
            f"cannot be opened: {exc.strerror or type(exc).__name__}",
        ) from None
    with os.fdopen(fd, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise _invalid_error("security.secret_file", "must be a regular file")
        if _identity_changed(info, opened):
            raise _invalid_error("security.secret_file", "changed while it was being read")
        return handle.read(MAX_SECRET_FILE_BYTES + 1)


def _decode(data: bytes) -> str:
    """Decode secret-file bytes as UTF-8, dropping a single leading BOM.

    Raises:
        ConfigError: ``config_invalid`` when the content is not UTF-8.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise _invalid_error("security.secret_file", "is not valid UTF-8") from None
    return text[1:] if text.startswith("\ufeff") else text


def _parse_value(lineno: int, key: str, raw: str) -> str:
    """Parse one ``KEY=VALUE`` value with shell rules deliberately absent.

    Args:
        lineno: 1-based line number, for the error message.
        key: the key on this line (already validated), for the error field.
        raw: everything after the first ``=``.

    Returns:
        The literal value with surrounding quotes removed. An empty value is returned
        as ``""`` (the caller treats it as "unset").

    Raises:
        ConfigError: ``config_invalid`` for an unterminated quote, a control character,
            a value that is too long, or an unquoted value containing whitespace or
            ``#`` (which would otherwise silently absorb an inline comment).
    """
    value = raw.strip()
    if not value:
        return ""
    if value[0] in {'"', "'"}:
        quote = value[0]
        if len(value) < 2 or value[-1] != quote:
            raise _line_error(lineno, key, "has an unterminated quoted value")
        value = value[1:-1]
    elif _CONTROL_RE.search(value) or any(char.isspace() for char in value) or "#" in value:
        raise _line_error(
            lineno,
            key,
            "has an unquoted value with whitespace, '#' or a control character; "
            "quote it (inline comments are not supported)",
        )
    if _CONTROL_RE.search(value):
        raise _line_error(lineno, key, "has a value with a control character")
    if len(value) > MAX_SECRET_VALUE_CHARS:
        raise _line_error(lineno, key, f"has a value longer than {MAX_SECRET_VALUE_CHARS} chars")
    return value


def parse_secret_text(text: str) -> dict[str, str]:
    """Parse ``secrets.env`` content into canonical name → raw value.

    The grammar is intentionally smaller than a shell's: ``KEY=VALUE`` lines, blank
    lines, whole-line ``#`` comments, and optionally quoted values. There is no
    expansion, no ``export``, no inline comment, no ``${...}``, no ``\\n`` escape and no
    duplicate key. Every value is returned literally so a secret is never transformed.

    Args:
        text: the decoded file content.

    Returns:
        A mapping of canonical secret name → raw value, in file order. A blank value is
        omitted (blank means "unset", matching ``EnvSecretProvider``).

    Raises:
        ConfigError: ``config_invalid`` naming the offending key (or the file) and the
            line number when a line is malformed, a key is unknown or duplicated, or a
            NUL byte appears. Values are never included.
    """
    if "\x00" in text:
        raise _invalid_error("security.secret_file", "contains a NUL byte")
    values: dict[str, str] = {}
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, raw_value = line.partition("=")
        key = key.strip()
        if not separator or not key:
            raise _line_error(lineno, None, "is not a KEY=VALUE assignment")
        if not _KEY_RE.match(key):
            raise _line_error(lineno, None, "has a key that is not a valid variable name")
        if key not in SECRET_NAMES:
            raise _line_error(lineno, key, "is not a recognised secret name")
        if key in values:
            raise _line_error(lineno, key, "is a duplicate of an earlier key")
        value = _parse_value(lineno, key, raw_value)
        if value:
            values[key] = value
    return values


def _resolve_identity(path: Path) -> Path:
    """Return the canonical absolute location of an existing file.

    The composition root compares this value with
    ``settings.security.secret_file``, which may come from ``config.yaml`` and may be
    relative, so the identity must be absolute and normalised.

    Args:
        path: the path that was just validated (regular file, no link, ACL checked).

    Returns:
        ``path.resolve()``; ``os.path.abspath`` as a fallback when the platform cannot
        canonicalise it (the file is already known to exist).

    Failure modes: none; the fallback never raises for a validated path.
    """
    try:
        return path.resolve()
    except OSError:  # pragma: no cover - a validated path is resolvable in practice
        return Path(os.path.abspath(path))


def _read_secret_file(
    path: Path,
    *,
    require_owner_only_acl: bool,
    root: Path | None,
) -> tuple[Path | None, dict[str, str]]:
    """Load and validate the secret file, in the order the brief requires.

    Args:
        path: the configured secret-file path (absolute or relative to the cwd).
        require_owner_only_acl: when ``True`` (prod default) the ACL check is enforced;
            ``False`` exists only for a test profile (``config`` refuses it in prod).
        root: ``app.secrets_dir``; when given, the resolved file must stay inside it.

    Returns:
        ``(identity, values)``. ``identity`` is the canonical absolute path of the file
        that was loaded, or ``None`` when the file does not exist; ``values`` is an empty
        mapping in that case. The identity is a location only — never content.

    Raises:
        ConfigError: ``config_invalid`` for a missing parent, a link, a non-regular
            file, a path outside ``root``, an oversized or unreadable or malformed file;
            ``config_secret_file_permissions`` for a non-owner-only ACL. Every message
            is value-free and path-free.
    """
    target = path if path.is_absolute() else Path.cwd() / path
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None, {}
    except OSError as exc:
        raise _invalid_error(
            "security.secret_file",
            f"cannot be inspected: {exc.strerror or type(exc).__name__}",
        ) from None

    if _is_link(info):
        raise _invalid_error("security.secret_file", "must not be a symbolic link")
    if not stat.S_ISREG(info.st_mode):
        raise _invalid_error("security.secret_file", "must be a regular file")
    if root is not None and not _inside(target, root):
        raise _invalid_error("security.secret_file", "must stay inside app.secrets_dir")
    if info.st_size > MAX_SECRET_FILE_BYTES:
        raise _invalid_error(
            "security.secret_file", f"must be smaller than {MAX_SECRET_FILE_BYTES} bytes"
        )
    if require_owner_only_acl:
        verify_secret_file_permissions(target, info=info)

    data = _read_bytes(target, info)
    if len(data) > MAX_SECRET_FILE_BYTES:
        raise _invalid_error(
            "security.secret_file", f"must be smaller than {MAX_SECRET_FILE_BYTES} bytes"
        )
    return _resolve_identity(target), parse_secret_text(_decode(data))


# --------------------------------------------------------------------------- #
# Pairwise distinctness (SR-06)
# --------------------------------------------------------------------------- #


def _lookup(env: Mapping[str, str], name: str) -> str | None:
    """Look up an environment name case-insensitively (Windows semantics everywhere)."""
    direct = env.get(name)
    if direct is not None:
        return direct
    upper = name.upper()
    for key, value in env.items():
        if key.upper() == upper:
            return value
    return None


def _raw(value: SecretStr | str | None) -> str | None:
    """Normalise one candidate secret to ``str`` (``None``/blank mean "unset")."""
    text = value.get_secret_value() if isinstance(value, SecretStr) else value
    if text is None or not text.strip():
        return None
    return text


def _digest(value: str) -> bytes:
    """Return the SHA-256 digest of one secret value (never logged, never returned)."""
    return hashlib.sha256(value.encode("utf-8")).digest()


def find_secret_collision(
    values: Mapping[str, SecretStr | str | None],
) -> tuple[str, str] | None:
    """Return the first pair of canonical secret names holding the same value.

    The comparison is on SHA-256 digests with :func:`hmac.compare_digest`, so the check
    is constant-time and never compares (or keeps) the raw values.

    Args:
        values: canonical name → secret (``SecretStr``, ``str``, ``None`` or blank).

    Returns:
        ``(first, second)`` in :data:`SECRET_NAMES` order, or ``None`` when every pair
        differs.

    Failure modes: none; an unknown name in ``values`` is ignored and never raises.
    """
    resolved: dict[str, bytes] = {}
    for name in SECRET_NAMES:
        text = _raw(values.get(name))
        if text is not None:
            resolved[name] = _digest(text)
    ordered = [name for name in SECRET_NAMES if name in resolved]
    for index, first in enumerate(ordered):
        for second in ordered[index + 1 :]:
            if hmac.compare_digest(resolved[first], resolved[second]):
                return first, second
    return None


def require_pairwise_distinct(values: Mapping[str, SecretStr | str | None]) -> None:
    """Fail when two configured secrets share a value (``docs/SECURITY.md`` §1, SR-06).

    Args:
        values: canonical name → secret. Missing and blank entries are ignored, so a
            disabled gateway (no token) never collides with anything.

    Raises:
        ConfigError: ``config_secret_collision`` naming the two secrets only.
    """
    collision = find_secret_collision(values)
    if collision is not None:
        raise _collision_error(*collision)


#: Settings path → canonical secret name. Mirrors ``config._SECRET_FIELDS`` (private
#: there); a unit test asserts the two tables agree, so this copy cannot drift.
_SETTINGS_SECRET_FIELDS: Final[tuple[tuple[str, str, str], ...]] = (
    ("studio", "api_key", SECRET_STUDIO_API_KEY),
    ("gateway", "token", SECRET_GATEWAY_TOKEN),
    ("telegram", "bot_token", SECRET_TELEGRAM_BOT_TOKEN),
    ("gateway", "token_previous", SECRET_GATEWAY_TOKEN_PREVIOUS),
)


def secrets_from_settings(settings: Settings) -> dict[str, SecretStr | None]:
    """Collect the four secret fields of a loaded settings tree by canonical name.

    A provider validates the secrets *it* can see. This bridge closes the remaining
    case: an environment value colliding with a file value when the provider was built
    without an environment snapshot, or two environment values colliding. The
    composition root (P2-5) calls :func:`verify_effective_secrets` once after
    ``load_settings``.

    Args:
        settings: a validated :class:`~unsloth_remote.config.Settings` tree.

    Returns:
        Canonical name → :class:`~pydantic.SecretStr` or ``None``; never a raw string.

    Failure modes: none; the function performs no I/O and never raises.
    """
    collected: dict[str, SecretStr | None] = {}
    for section_name, field_name, canonical in _SETTINGS_SECRET_FIELDS:
        value = getattr(getattr(settings, section_name), field_name)
        collected[canonical] = value if isinstance(value, SecretStr) else None
    return collected


def verify_effective_secrets(settings: Settings) -> None:
    """Run the pairwise-distinctness check over a fully loaded settings tree.

    Args:
        settings: a validated :class:`~unsloth_remote.config.Settings` tree.

    Raises:
        ConfigError: ``config_secret_collision`` when two of the four secrets hold the
            same value, whichever source (environment or file) supplied them.
    """
    require_pairwise_distinct(secrets_from_settings(settings))


# --------------------------------------------------------------------------- #
# The provider
# --------------------------------------------------------------------------- #


class SecretFileProvider:
    """A ``config.SecretProvider`` backed by ``secrets/secrets.env``.

    Construction performs every security check once, so :meth:`get` is a pure lookup:
    the file is parsed and validated, the ACL is verified, and the effective values are
    checked for pairwise distinctness.

    Snapshot semantics (§1.1 "values are read once into memory"): nothing re-reads the
    file afterwards, and :meth:`get` returns the same :class:`~pydantic.SecretStr`
    objects, whose ``repr``/``str`` are masked.

    Precedence (§4.5.1): when ``env`` is supplied, an environment value wins over the
    file value for the same canonical name in both :meth:`get` and the distinctness
    check, so this source can never override the environment.

    Inputs: ``path``, ``require_owner_only_acl`` (prod default ``True``), ``root``
    (``app.secrets_dir`` containment) and ``env`` (the snapshot ``load_settings`` uses).

    Outputs: an immutable provider; :attr:`names` lists the file's keys, :attr:`path` is
    the resolved absolute location of the loaded file (``None`` when no file was loaded),
    :attr:`defined` counts the effective secrets, :meth:`get` returns a masked value or
    ``None``.

    Failure modes: :class:`~unsloth_remote.config.ConfigError` with
    ``config_secret_file_permissions``, ``config_secret_collision`` or
    ``config_invalid``. No error, ``repr`` or log line ever carries a value or a path.
    """

    def __init__(
        self,
        path: Path | str,
        *,
        require_owner_only_acl: bool = True,
        root: Path | str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        """Load, validate and freeze one secret file.

        Args:
            path: the secret-file path (relative paths resolve against the cwd).
            require_owner_only_acl: enforce the owner-only ACL rule (never ``False`` in
                prod; ``config`` refuses that).
            root: directory the resolved file must stay inside, normally
                ``app.secrets_dir``.
            env: environment snapshot; values defined there win over the file.
        """
        target = Path(path)
        root_path = Path(root) if root is not None else None
        env_map = dict(env) if env is not None else None
        self._require_acl = require_owner_only_acl

        resolved, raw = _read_secret_file(
            target,
            require_owner_only_acl=require_owner_only_acl,
            root=root_path,
        )
        self._path: Path | None = resolved
        self._file_names: tuple[str, ...] = tuple(name for name in SECRET_NAMES if name in raw)

        effective: dict[str, str] = {}
        for name in SECRET_NAMES:
            from_env = _raw(_lookup(env_map, name)) if env_map is not None else None
            candidate = from_env if from_env is not None else raw.get(name)
            if candidate is not None:
                effective[name] = candidate
        require_pairwise_distinct(effective)

        self._values: dict[str, SecretStr] = {
            name: SecretStr(value) for name, value in effective.items()
        }
        _LOG.debug(
            "secret file snapshot: %d file key(s), %d effective secret(s), acl_checked=%s",
            len(self._file_names),
            len(self._values),
            require_owner_only_acl,
        )

    @classmethod
    def from_environment(
        cls, env: Mapping[str, str] | None = None, *, require_owner_only_acl: bool | None = None
    ) -> SecretFileProvider:
        """Build the provider from the environment, before ``load_settings`` runs.

        The composition root needs a provider to *pass into* ``load_settings``, but the
        validated ``security.secret_file`` path only exists afterwards. This bootstrap
        helper reads the same three variables ``config`` reads, so both agree; the
        validated tree stays authoritative and ``config`` re-checks the path.

        Args:
            env: environment snapshot; ``None`` means ``os.environ``.
            require_owner_only_acl: overrides the environment; ``None`` reads
                ``UNSLOTH_REMOTE_SECURITY__REQUIRE_OWNER_ONLY_ACL`` (default ``True``).

        Returns:
            A ready provider (or one that reports no values when the file is absent).

        Raises:
            ConfigError: the same failures as the constructor.
        """
        snapshot: Mapping[str, str] = dict(os.environ) if env is None else env
        file_setting = _raw(_lookup(snapshot, ENV_SECRET_FILE))
        dir_setting = _raw(_lookup(snapshot, ENV_SECRETS_DIR))
        if require_owner_only_acl is None:
            flag = _raw(_lookup(snapshot, ENV_REQUIRE_OWNER_ONLY_ACL))
            require_owner_only_acl = flag is None or flag.strip().lower() not in {
                "0",
                "false",
                "no",
                "off",
            }
        return cls(
            Path(file_setting) if file_setting is not None else DEFAULT_SECRET_FILE,
            require_owner_only_acl=require_owner_only_acl,
            root=Path(dir_setting) if dir_setting is not None else DEFAULT_SECRETS_DIR,
            env=snapshot,
        )

    def get(self, name: str) -> SecretStr | None:
        """Return one secret by canonical name.

        Args:
            name: one of :data:`SECRET_NAMES`; any other name yields ``None`` (the
                provider never guesses and never reads the file again).

        Returns:
            The masked value, or ``None`` when neither the environment nor the file
            defines it.

        Failure modes: none; a constructed provider never raises.
        """
        return self._values.get(name)

    @property
    def names(self) -> tuple[str, ...]:
        """Canonical names defined by the file itself (never the environment)."""
        return self._file_names

    @property
    def path(self) -> Path | None:
        """Canonical absolute path of the loaded secret file, or ``None``.

        This is the identity the composition root compares with the validated
        ``settings.security.secret_file`` — which may come from ``config.yaml`` and may be
        relative — so it is always resolved and absolute, and a mismatch must fail closed
        (the provider would otherwise have read a different file than the one the
        settings describe).

        Returns:
            The resolved path of the file that was loaded, or ``None`` when no file was
            loaded (it does not exist). It is a *location* only: the property never
            exposes content or a secret value, and it never re-reads the file.

        Failure modes: none; the value is frozen at construction.
        """
        return self._path

    @property
    def defined(self) -> int:
        """Number of effective secrets (environment included) — a count, never a value."""
        return len(self._values)

    @property
    def acl_required(self) -> bool:
        """Whether the owner-only ACL rule was enforced for this snapshot."""
        return self._require_acl

    def __repr__(self) -> str:
        """Render a diagnostic form with no path and no value."""
        return f"SecretFileProvider(keys={len(self._file_names)}, defined={len(self._values)})"
