"""Typed configuration for Unsloth Remote (task P2-1, contract ``docs/INTERFACES.md``).

This module is the single owner of the settings tree, the precedence rules and the
non-secret validation. It is a *foundation* module: its only package import is
:mod:`unsloth_remote.errors` (the §4.1.2 import matrix allows ``config -> errors``) and
it performs no I/O at import time.

Precedence (``docs/INTERFACES.md`` section 4.5.1)::

    environment variable  >  secret file (seam)  >  config.yaml  >  built-in default

Precedence is applied by :func:`load_settings`, which merges plain dictionaries in
the reverse order before a single Pydantic validation pass, so one invalid value
produces one typed :class:`ConfigError` naming one field.

Settings are immutable: every model is ``frozen=True`` and ``extra="forbid"``. An
unknown key is a startup error naming the field, because a typo must never silently
disable a control.

Secrets
-------

``telegram.bot_token``, ``studio.api_key``, ``gateway.token`` and
``gateway.token_previous`` are :class:`pydantic.SecretStr` values. They are never
read from YAML (a secret-like YAML key is a startup error, SR-07), never defaulted,
and never rendered: ``repr``, ``str``, ``model_dump`` and error messages mask them.

P2-1 is **environment-only** for secrets. :class:`SecretProvider` is the seam that
``security/secrets.py`` implements in task **P2-1b** (secret file ``KEY=VALUE``
parsing, owner-only ACL verification, pairwise-distinctness). Until then, if
``security.secret_file`` exists on disk and no provider is supplied, startup fails
with a typed error instead of silently ignoring the file.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Final, Literal, Protocol
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
)
from pydantic.fields import FieldInfo

from unsloth_remote.errors import UnslothRemoteError

__all__ = [
    "CONFIG_INVALID",
    "CONFIG_LOOPBACK_REFUSED",
    "CONFIG_PATH_ENV_VAR",
    "CONFIG_SECRET_COLLISION",
    "CONFIG_SECRET_FILE_PERMISSIONS",
    "CONFIG_SECRET_MISSING",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_SECRETS_DIR",
    "DEFAULT_SECRET_FILE",
    "ENV_NESTED_DELIMITER",
    "ENV_PREFIX",
    "HOT_RELOAD_PATHS",
    "SECRET_GATEWAY_TOKEN",
    "SECRET_GATEWAY_TOKEN_PREVIOUS",
    "SECRET_STUDIO_API_KEY",
    "SECRET_TELEGRAM_BOT_TOKEN",
    "AgentSettings",
    "AppSettings",
    "ConfigError",
    "DatabaseSettings",
    "EnvSecretProvider",
    "EventSettings",
    "GatewayRateLimits",
    "GatewaySettings",
    "LoggingSettings",
    "MediaSettings",
    "MonitoringSettings",
    "ReloadResult",
    "SecretProvider",
    "SecurityRateLimits",
    "SecuritySettings",
    "Settings",
    "StudioSettings",
    "TelegramSettings",
    "clear_settings_cache",
    "get_settings",
    "load_settings",
    "reload_settings",
]

_LOG: Final[logging.Logger] = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Environment naming (section 4.5.1)
# --------------------------------------------------------------------------- #

ENV_PREFIX: Final[str] = "UNSLOTH_REMOTE_"
ENV_NESTED_DELIMITER: Final[str] = "__"
CONFIG_PATH_ENV_VAR: Final[str] = "UNSLOTH_REMOTE_CONFIG"
DEFAULT_CONFIG_PATH: Final[Path] = Path("config.yaml")

#: Fixed secret environment names (``docs/SECURITY.md`` section 1, S-1..S-3).
SECRET_STUDIO_API_KEY: Final[str] = "UNSLOTH_REMOTE_STUDIO_API_KEY"
SECRET_GATEWAY_TOKEN: Final[str] = "UNSLOTH_REMOTE_GATEWAY_TOKEN"
SECRET_GATEWAY_TOKEN_PREVIOUS: Final[str] = "UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS"
SECRET_TELEGRAM_BOT_TOKEN: Final[str] = "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN"

#: Settings path -> canonical secret source name. Used to route env/file values into
#: the tree and to report a missing secret without ever showing another value.
_SECRET_FIELDS: Final[dict[tuple[str, str], str]] = {
    ("studio", "api_key"): SECRET_STUDIO_API_KEY,
    ("gateway", "token"): SECRET_GATEWAY_TOKEN,
    ("gateway", "token_previous"): SECRET_GATEWAY_TOKEN_PREVIOUS,
    ("telegram", "bot_token"): SECRET_TELEGRAM_BOT_TOKEN,
}
_SECRET_ENV_VARS: Final[frozenset[str]] = frozenset(_SECRET_FIELDS.values())

DEFAULT_SECRETS_DIR: Final[Path] = Path("secrets")
DEFAULT_SECRET_FILE: Final[Path] = Path("secrets/secrets.env")

#: §4.5.5 hot-reload whitelist. Everything else needs a restart; secrets are never
#: hot-reloaded (§3.4.3 owns rotation).
HOT_RELOAD_PATHS: Final[frozenset[str]] = frozenset(
    {
        "logging.level",
        "logging.console",
        "monitoring.health_interval_s",
        "events.journal_ttl_s",
        "media.cleanup_interval_s",
        "security.rate_limits.telegram_messages_per_min",
        "security.rate_limits.telegram_commands_per_min",
        "security.rate_limits.media_ingest_per_min",
    }
)

# --------------------------------------------------------------------------- #
# Error taxonomy (§4.4.2)
# --------------------------------------------------------------------------- #

CONFIG_INVALID: Final[str] = "config_invalid"
CONFIG_SECRET_MISSING: Final[str] = "config_secret_missing"
CONFIG_SECRET_COLLISION: Final[str] = "config_secret_collision"
CONFIG_LOOPBACK_REFUSED: Final[str] = "config_loopback_refused"
CONFIG_SECRET_FILE_PERMISSIONS: Final[str] = "config_secret_file_permissions"

_USER_MESSAGES: Final[dict[str, str]] = {
    CONFIG_INVALID: "Configuration is invalid: {field}. Fix it and restart.",
    CONFIG_SECRET_MISSING: "A required secret is not set: {field}. Add it to the secret file.",
    CONFIG_SECRET_COLLISION: "Two secrets have the same value. Generate a new gateway token.",
    CONFIG_LOOPBACK_REFUSED: "{field} must point at 127.0.0.1. Remote hosts are not supported.",
    CONFIG_SECRET_FILE_PERMISSIONS: (
        "The secret file is readable by other users. Fix its permissions."
    ),
}


class ConfigError(UnslothRemoteError):
    """A typed configuration failure with a stable code from ``docs/INTERFACES.md`` §4.4.2.

    Only names are carried: a field path, an environment-variable name or a section
    name. A secret value is never stored, formatted or chained, so the exception can
    be logged at any level and shown to the owner.

    Inputs: ``code`` (one of the five ``config_*`` codes), ``field`` (the dotted
    settings path or the environment-variable name it came from) and ``message``
    (one plain sentence, no values).

    Outputs: an :class:`~unsloth_remote.errors.UnslothRemoteError` subclass carrying
    ``code``, ``field``, ``message``, ``retryable`` (always ``False``),
    ``retry_after_s``/``corr_id``/``context`` from the shared base and ``user_message``
    (the fixed vocabulary of §4.4.2, rendered by this module).

    Failure modes: none. Constructing or formatting the error never raises, never
    performs I/O and never reads a secret.
    """

    retryable: bool = False

    def __init__(self, code: str, *, field: str, message: str) -> None:
        super().__init__(code, field=field, message=message)

    @property
    def user_message(self) -> str:
        """Return the fixed owner-facing sentence for this code (§4.4.2, <= 300 chars)."""
        template = _USER_MESSAGES.get(self.code, "Configuration is invalid: {field}.")
        return template.format(field=self.field)[:300]


def _invalid(field: str, message: str) -> ConfigError:
    """Build a ``config_invalid`` error. Input: field name and sentence. Never raises."""
    return ConfigError(CONFIG_INVALID, field=field, message=message)


def _secret_missing(name: str) -> ConfigError:
    """Build a ``config_secret_missing`` error naming the source, never the value."""
    return ConfigError(
        CONFIG_SECRET_MISSING,
        field=name,
        message="required secret is not set; provide it in the environment or the secret file",
    )


# --------------------------------------------------------------------------- #
# Secret seam (P2-1b implements the file-backed variant)
# --------------------------------------------------------------------------- #


class SecretProvider(Protocol):
    """A source of secret values addressed by their canonical environment name.

    The names are fixed by ``docs/SECURITY.md`` §1 (``UNSLOTH_REMOTE_STUDIO_API_KEY``,
    ``UNSLOTH_REMOTE_GATEWAY_TOKEN``, ``UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS``,
    ``UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN``), so the same protocol serves an
    environment mapping and a ``KEY=VALUE`` secret file.

    Task **P2-1b** (``security/secrets.py``) provides the file-backed implementation
    with owner-only ACL verification and the pairwise-distinctness check. When such a
    provider is passed to :func:`load_settings`, this module treats it as
    authoritative for secret-file concerns and stops enforcing the temporary
    environment-only mode.
    """

    def get(self, name: str) -> SecretStr | None:
        """Return one secret value by canonical name.

        Args:
            name: canonical secret source name, e.g. ``UNSLOTH_REMOTE_GATEWAY_TOKEN``.

        Returns:
            The value wrapped in :class:`pydantic.SecretStr`, or ``None`` when the
            source does not define it. A blank value is reported as ``None``.

        Raises:
            ConfigError: a file-backed implementation may raise
                ``config_secret_file_permissions`` (or another ``config_*`` code) when
                the file cannot be trusted. Errors must never embed the value.
        """
        ...


def _env_get(env: Mapping[str, str], name: str) -> str | None:
    """Look up an environment name case-insensitively (Windows semantics everywhere).

    Args:
        env: the environment mapping to search.
        name: variable name, compared case-insensitively.

    Returns:
        The raw value, or ``None`` when the name is absent.
    """
    direct = env.get(name)
    if direct is not None:
        return direct
    wanted = name.upper()
    for key, value in env.items():
        if key.upper() == wanted:
            return value
    return None


class EnvSecretProvider:
    """Read secrets from one environment mapping (the P2-1 default).

    The mapping is snapshotted at construction time, so nothing re-reads the process
    environment later (§4.8.8). An empty or whitespace-only value counts as unset.
    """

    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        """Capture the environment mapping to read from.

        Args:
            env: mapping to snapshot; defaults to a copy of ``os.environ``.
        """
        self._env: Mapping[str, str] = dict(os.environ) if env is None else env

    def get(self, name: str) -> SecretStr | None:
        """Return the named secret, or ``None`` when absent or blank (value never logged)."""
        raw = _env_get(self._env, name)
        if raw is None or not raw.strip():
            return None
        return SecretStr(raw)


# --------------------------------------------------------------------------- #
# Shared validators and helpers
# --------------------------------------------------------------------------- #

_FROZEN: Final[ConfigDict] = ConfigDict(extra="forbid", frozen=True, validate_default=True)

_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"urg_[A-Za-z0-9_-]{36,}")
_TZ_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z][A-Za-z0-9_+\-/]{0,63}$")
_PERSONA_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_THREAD_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9_-]{0,15}$")
_SECRET_KEY_RE: Final[re.Pattern[str]] = re.compile(r"(token|secret|password|api_key|key)$")


def _tz_database_available() -> bool:
    """Report whether the platform can resolve IANA zone keys (Windows may lack tzdata)."""
    try:
        ZoneInfo("UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


_TZ_DATABASE_AVAILABLE: Final[bool] = _tz_database_available()


def _validate_configured_path(value: Path) -> Path:
    """Reject empty paths and ``..`` traversal in a configured path.

    Args:
        value: the path as parsed by Pydantic.

    Returns:
        The same path, unchanged.

    Raises:
        ValueError: the path is empty, ``.`` or contains a ``..`` component.
    """
    if str(value) in {"", "."}:
        raise ValueError("must be a non-empty path")
    if any(part == ".." for part in value.parts):
        raise ValueError("must not contain '..' path components")
    return value


def _validate_timezone(value: str) -> str:
    """Validate an IANA time-zone name.

    Args:
        value: configured zone name, e.g. ``UTC``.

    Returns:
        The stripped zone name.

    Raises:
        ValueError: the name is empty, malformed, or unknown to an available tz database.
    """
    candidate = value.strip()
    if not candidate:
        raise ValueError("app.timezone must not be empty")
    if not _TZ_NAME_RE.match(candidate):
        raise ValueError("app.timezone must be an IANA name such as 'UTC' or 'Europe/Rome'")
    if _TZ_DATABASE_AVAILABLE:
        try:
            ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"app.timezone is not a known IANA zone: {candidate!r}") from None
    return candidate


_PATH_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"[\\/]+")
_WORKSPACE_ROOT_DEVICE_NAMES: Final[frozenset[str]] = frozenset(
    ["CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"]
    + [f"COM{i}" for i in range(1, 10)]
    + [f"LPT{i}" for i in range(1, 10)]
)
_MAX_WORKSPACE_ROOTS: Final[int] = 16


def _resolved_path(path: Path) -> Path:
    """Resolve a configuration path for overlap checks; existence is not required.

    Args:
        path: an absolute or relative path (relative paths resolve against cwd via
            :meth:`Path.resolve`).

    Returns:
        The resolved :class:`Path`. ``strict=False`` means a missing directory is
        normalised lexically without raising.

    Failure modes: falls back to :func:`os.path.abspath` when the platform refuses
    resolution (``OSError``/``RuntimeError``); never raises.
    """
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError):
        return Path(os.path.abspath(str(path)))


def _paths_overlap(first: Path, second: Path) -> bool:
    """Report whether two resolved paths overlap (equal, ancestor or descendant).

    Args:
        first: resolved path (for example a workspace root).
        second: resolved path (for example ``app.data_dir``).

    Returns:
        ``True`` when one path is equal to or contained in the other; ``False``
        otherwise (including across drives on Windows, where ``commonpath`` raises).

    Failure modes: none; paths need not exist.
    """
    first_key = os.path.normcase(str(_resolved_path(first)))
    second_key = os.path.normcase(str(_resolved_path(second)))
    try:
        common = os.path.commonpath([first_key, second_key])
    except ValueError:
        return False
    return common in {first_key, second_key}


def _same_path(first: Path, second: Path) -> bool:
    """Report whether two paths resolve to the same location (case-normalised).

    Inputs: two paths; neither needs to exist.
    Outputs: ``True`` when the resolved, case-normalised paths are equal.
    Failure modes: none.
    """
    return os.path.normcase(str(_resolved_path(first))) == os.path.normcase(
        str(_resolved_path(second))
    )


def _is_same_or_ancestor(candidate: Path, protected: Path) -> bool:
    """Report whether ``candidate`` equals or contains ``protected``.

    Args:
        candidate: path under test (a configured workspace root).
        protected: path that must not be exposed (for example :meth:`Path.home`).

    Returns:
        ``True`` when ``candidate`` and ``protected`` resolve to the same location or
        ``protected`` lies below ``candidate``. ``False`` when ``candidate`` is merely
        *inside* ``protected`` (a descendant) or the paths are on different drives.

    Failure modes: none; neither path needs to exist.
    """
    candidate_key = os.path.normcase(str(_resolved_path(candidate)))
    protected_key = os.path.normcase(str(_resolved_path(protected)))
    try:
        common = os.path.commonpath([candidate_key, protected_key])
    except ValueError:
        return False
    return common == candidate_key


def _workspace_protected_paths() -> list[tuple[str, Path]]:
    """Return the runtime paths a workspace root must not equal or contain (P7-7d C1).

    Inputs: none. Reads :meth:`Path.home`, :func:`tempfile.gettempdir` and, on
        Windows, ``SystemRoot``/``WINDIR``/``PUBLIC``.

    Returns:
        Ordered ``(label, path)`` pairs. Only the label is safe to show in a validation
        error; a path value is never rendered.

    Failure modes: propagates :class:`RuntimeError` from :meth:`Path.home` only when the
        platform cannot determine a home directory; Pydantic converts that to a
        configuration error. Reads environment variables but performs no filesystem I/O.
    """
    home = Path.home()
    protected: list[tuple[str, Path]] = [
        ("the user's home directory", home),
        ("the Unsloth state directory", home / ".unsloth"),
        ("the Studio state directory", home / ".unsloth" / "studio"),
        ("the system temporary directory", Path(tempfile.gettempdir())),
    ]
    if os.name == "nt":
        anchor = home.anchor or "C:\\"
        system_root_value = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
        system_root = Path(system_root_value) if system_root_value else Path(anchor) / "Windows"
        public_value = os.environ.get("PUBLIC")
        public = (
            Path(public_value)
            if public_value and Path(public_value).is_absolute()
            else home.parent / "Public"
        )
        users_dir = public.parent if public.parent != public else Path(anchor) / "Users"
        protected.extend(
            [
                ("the Windows directory", system_root),
                ("the Windows temporary directory", system_root / "Temp"),
                ("the shared Users directory", users_dir),
                ("the shared Public directory", public),
            ]
        )
        canonical_users = Path(anchor) / "Users"
        if not _same_path(canonical_users, users_dir):
            protected.append(("the shared Users directory", canonical_users))
        canonical_public = canonical_users / "Public"
        if not _same_path(canonical_public, public):
            protected.append(("the shared Public directory", canonical_public))
    return protected


def _default_workspace_roots() -> list[Path]:
    """Return the generic workspace sandbox root, resolved at runtime.

    Inputs: none.
    Outputs: a one-element list containing ``Path.home() / ".unsloth" / "studio" / "sandbox"``.
        The user name is never written in source or examples (task P7-7).
    Failure modes: propagates :class:`RuntimeError` from :meth:`Path.home` only when the
        platform cannot determine a home directory; Pydantic converts that to a config error.
    """
    return [Path.home() / ".unsloth" / "studio" / "sandbox"]


def _validate_workspace_root(raw: Any, index: int) -> Path:
    """Validate, expand ``~`` and absolutise one ``media.workspace_roots`` entry.

    Args:
        raw: one configured entry (string from YAML/env, or :class:`Path` at runtime).
        index: zero-based position, used to name the field without echoing the value.

    Returns:
        An absolute, expanded :class:`Path`. The directory itself is **not** required to
        exist here; existence is checked by the workspace resolver at tool time.

    Raises:
        ValueError: the entry is not a path, is empty, is ``.``, contains NUL or ``..``,
            is a UNC/device path, contains a Windows ADS/drive-relative colon, names a
            Windows device, has an unexpandable ``~``, expands to a relative path that
            cannot be made absolute, is a filesystem/drive root, or equals/contains a
            protected runtime path (home, ``~/.unsloth``, ``~/.unsloth/studio``, the
            system temporary directory, and on Windows the Windows, Users and Public
            directories). A root inside the Studio sandbox is allowed because only
            equality or ancestorhood is rejected. Messages name only the field index
            and a fixed label, never a path value.
    """
    field = f"media.workspace_roots[{index}]"
    if isinstance(raw, Path):
        raw_text = str(raw)
    elif isinstance(raw, str):
        raw_text = raw
    else:
        raise ValueError(f"{field} must be a path string")
    if "\x00" in raw_text:
        raise ValueError(f"{field} must not contain NUL characters")
    text = raw_text.strip()
    if not text:
        raise ValueError(f"{field} must not be empty")
    if text == ".":
        raise ValueError(f"{field} must not be '.'; configure an explicit directory")
    if text.startswith("\\") or text.startswith("//"):
        raise ValueError(f"{field} must not be a UNC or device path")
    for position, character in enumerate(text):
        if character != ":":
            continue
        if position == 1 and text[0].isalpha():
            if len(text) < 3 or text[2] not in "\\/":
                raise ValueError(f"{field} must be absolute after a drive letter")
        else:
            raise ValueError(f"{field} must not contain ':' (ADS or drive-relative path)")
    parts = [part for part in _PATH_SPLIT_RE.split(text) if part]
    for part in parts:
        if part == "..":
            raise ValueError(f"{field} must not contain '..' path components")
        stem = part.split(".", 1)[0].rstrip(" ").upper()
        if stem in _WORKSPACE_ROOT_DEVICE_NAMES:
            raise ValueError(f"{field} must not name a Windows device")
    try:
        expanded = Path(text).expanduser()
    except (KeyError, RuntimeError, ValueError):
        raise ValueError(f"{field} home directory could not be expanded") from None
    if str(expanded).startswith("~"):
        raise ValueError(f"{field} contains an unexpanded '~' home reference")
    if not expanded.is_absolute():
        expanded = Path.cwd() / expanded
    candidate = Path(os.path.abspath(str(expanded)))
    if candidate.parent == candidate:
        raise ValueError(f"{field} must not be a filesystem root or drive root")
    for label, protected in _workspace_protected_paths():
        if _is_same_or_ancestor(candidate, protected):
            raise ValueError(f"{field} must not be {label} or an ancestor of it")
    return candidate


def _validate_workspace_roots(value: Any) -> list[Path]:
    """Validate the ``media.workspace_roots`` list, preserving order.

    Args:
        value: the raw list from YAML/env or the default factory. An empty list is legal
            and disables workspace file ingress (the tool reports
            ``workspace_root_not_configured``); at most 16 entries are accepted.

    Returns:
        A new list of validated absolute :class:`Path` entries.

    Raises:
        ValueError: the value is not a list/tuple, has more than 16 entries, or any
            entry fails :func:`_validate_workspace_root`. Messages never contain a path
            value.
    """
    if not isinstance(value, (list, tuple)):
        raise ValueError("media.workspace_roots must be a list of paths")
    if len(value) > _MAX_WORKSPACE_ROOTS:
        raise ValueError("media.workspace_roots must contain at most 16 entries")
    return [_validate_workspace_root(item, index) for index, item in enumerate(value)]


def _validate_patterns(values: list[str], field: str) -> list[str]:
    """Compile every configured regular expression so a bad pattern fails at startup.

    Args:
        values: pattern list from the settings tree.
        field: dotted settings path, used for the error message.

    Returns:
        The same list, unchanged.

    Raises:
        ValueError: one entry is not a valid regular expression (the pattern text is
            not echoed, so a fat-fingered secret cannot reach a log line).
    """
    for index, pattern in enumerate(values):
        try:
            re.compile(pattern)
        except re.error:
            raise ValueError(f"{field}[{index}] is not a valid regular expression") from None
    return values


# --------------------------------------------------------------------------- #
# Settings tree (§4.5.3, §3.17)
# --------------------------------------------------------------------------- #


class AppSettings(BaseModel):
    """``app.*`` — process identity, directories and lifecycle budgets."""

    model_config = _FROZEN

    env: Literal["dev", "prod"] = "prod"
    data_dir: Path = Path("data")
    log_dir: Path = Path("logs")
    secrets_dir: Path = DEFAULT_SECRETS_DIR
    timezone: str = "UTC"
    shutdown_grace_s: int = Field(default=10, ge=1, le=60)
    startup_budget_s: int = Field(default=30, ge=5, le=300)

    @field_validator("data_dir", "log_dir", "secrets_dir")
    @classmethod
    def _check_dir(cls, value: Path) -> Path:
        return _validate_configured_path(value)

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        return _validate_timezone(value)


class DatabaseSettings(BaseModel):
    """``database.*`` — SQLite single-writer invariants (P2-2 opens the engine)."""

    model_config = _FROZEN

    path: Path = Path("data/unsloth_remote.db")
    busy_timeout_ms: int = Field(default=5000, ge=500, le=30000)
    journal_mode: Literal["WAL"] = "WAL"
    synchronous: Literal["NORMAL", "FULL"] = "NORMAL"
    integrity_check: Literal["off", "quick", "full"] = "quick"
    backup_on_start: bool = True
    backup_keep: int = Field(default=7, ge=1, le=90)
    min_free_disk_mb: int = Field(default=512, ge=64, le=102400)
    write_executor_workers: int = Field(default=1, ge=1, le=1)

    @field_validator("path")
    @classmethod
    def _check_path(cls, value: Path) -> Path:
        return _validate_configured_path(value)

    @field_validator("journal_mode", "synchronous", mode="before")
    @classmethod
    def _upper(cls, value: Any) -> Any:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("integrity_check", mode="before")
    @classmethod
    def _lower(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value


class TelegramSettings(BaseModel):
    """``telegram.*`` — long polling only; owner identity and allowlist live here."""

    model_config = _FROZEN

    enabled: bool = True
    bot_token: SecretStr | None = None
    owner_user_id: int | None = Field(default=None, gt=0)
    owner_chat_id: int | None = None
    allowed_user_ids: list[int] = Field(default_factory=list)
    allow_multiple_users: bool = False
    poll_timeout_s: int = Field(default=25, ge=5, le=60)
    poll_limit: int = Field(default=100, ge=1, le=100)
    drop_pending_updates: bool = False
    message_chunk_chars: int = Field(default=4000, ge=100, le=4000)
    edit_interval_ms: int = Field(default=1000, ge=500, le=5000)
    typing_refresh_s: int = Field(default=4, ge=1, le=10)
    outbox_retry_window_s: int = Field(default=120, ge=0, le=600)
    update_dedupe_ttl_s: int = Field(default=600, ge=60, le=86400)
    webhook_url: str | None = None

    @field_validator("owner_chat_id")
    @classmethod
    def _check_chat_id(cls, value: int | None) -> int | None:
        if value == 0:
            raise ValueError("telegram.owner_chat_id must not be 0")
        return value

    @field_validator("allowed_user_ids")
    @classmethod
    def _check_allowlist(cls, value: list[int]) -> list[int]:
        if any(user_id <= 0 for user_id in value):
            raise ValueError("telegram.allowed_user_ids entries must be positive integers")
        return value


class StudioSettings(BaseModel):
    """``studio.*`` — REST client limits and the loopback rule of §4.5.4."""

    model_config = _FROZEN

    base_url: str = "http://127.0.0.1:8888"
    api_key: SecretStr | None = None
    allow_remote_studio: bool = False
    connect_timeout_s: int = Field(default=2, ge=1, le=30)
    read_timeout_s: int = Field(default=30, ge=5, le=300)
    catalog_read_timeout_s: int = Field(default=600, ge=180, le=1800)
    chat_first_token_timeout_s: int = Field(default=600, ge=60, le=1800)
    chat_total_timeout_s: int = Field(default=900, ge=60, le=3600)
    health_interval_s: int = Field(default=15, ge=5, le=300)
    catalog_refresh_interval_s: int = Field(default=300, ge=60, le=3600)
    max_retries: int = Field(default=1, ge=0, le=3)
    thread_id_prefix: str = "ur"
    mcp_enabled_in_chat: bool = False

    @field_validator("base_url")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    @field_validator("thread_id_prefix")
    @classmethod
    def _check_prefix(cls, value: str) -> str:
        if not _THREAD_PREFIX_RE.match(value):
            raise ValueError(
                "studio.thread_id_prefix must be 1-16 chars of [a-z0-9_-], starting alphanumeric"
            )
        return value


class GatewayRateLimits(BaseModel):
    """``gateway.rate_limits.*`` — per-tool sliding windows, requests per 60 s (§3.17)."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, validate_default=True, populate_by_name=True
    )

    notify_user: int = Field(default=30, ge=1)
    request_approval: int = Field(default=10, ge=1)
    wait_for_approval: int = Field(default=60, ge=1)
    ask_user: int = Field(default=10, ge=1)
    send_file: int = Field(default=10, ge=1)
    get_status: int = Field(default=60, ge=1)
    global_: int = Field(default=120, ge=1, alias="global")


class GatewaySettings(BaseModel):
    """``gateway.*`` — exactly §3.17. Names are frozen; values are validated here."""

    model_config = _FROZEN

    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = Field(default=8790, ge=1024, le=65535)
    path: str = "/mcp"
    token: SecretStr | None = None
    token_previous: SecretStr | None = None
    rotation_grace_s: int = Field(default=600, ge=0, le=3600)
    block_default_s: int = Field(default=60, ge=5, le=240)
    block_max_s: int = Field(default=240, ge=5, le=240)
    pending_margin_s: int = Field(default=5, ge=2, le=10)
    max_concurrent_waits: int = Field(default=4, ge=1, le=16)
    max_pending_approvals: int = Field(default=32, ge=1, le=256)
    max_joiners_per_approval: int = Field(default=8, ge=1, le=32)
    max_pending_questions: int = Field(default=32, ge=1, le=256)
    approval_ttl_s: int = Field(default=900, ge=60, le=86400)
    approval_replay_window_s: int = Field(default=300, ge=0, le=3600)
    approval_cards_per_hour: int = Field(default=30, ge=1, le=300)
    card_max_chars: int = Field(default=3500, ge=500, le=3500)
    question_ttl_s: int = Field(default=900, ge=60, le=86400)
    notify_dedupe_window_s: int = Field(default=600, ge=0, le=86400)
    artifact_dedupe_window_s: int = Field(default=600, ge=0, le=86400)
    max_sessions: int = Field(default=16, ge=1, le=64)
    session_idle_s: int = Field(default=900, ge=60, le=3600)
    max_body_bytes: int = Field(default=262144, ge=4096, le=4194304)
    send_file_budget_s: int = Field(default=60, ge=5, le=120)
    max_artifact_bytes: int = Field(default=52428800, ge=1, le=52428800)
    max_message_chars: int = Field(default=4000, ge=100, le=4000)
    rate_limits: GatewayRateLimits = Field(default_factory=GatewayRateLimits)
    retention_s: int = Field(default=86400, ge=3600, le=604800)
    log_message_bodies: bool = False
    secret_scan_enabled: bool = True
    secret_scan_min_length: int = Field(default=32, ge=16, le=128)
    secret_scan_entropy_bits_per_char: float = Field(default=4.0, ge=2.0, le=6.0)
    secret_scan_extra_patterns: list[str] = Field(default_factory=list)

    @field_validator("secret_scan_extra_patterns")
    @classmethod
    def _check_patterns(cls, value: list[str]) -> list[str]:
        return _validate_patterns(value, "gateway.secret_scan_extra_patterns")


class MediaSettings(BaseModel):
    """``media.*`` — sizes, quotas and directories (directories stay under ``app.data_dir``).

    ``workspace_roots`` lists the owner-configured directories that
    ``send_workspace_file`` may read from (ADR-004, task P7-7). Roots may live outside
    ``app.data_dir`` by design, are expanded/absolutised at load time, may be missing on
    disk (checked at tool time), and are never logged or echoed in validation errors.
    A root must not equal or contain the user's home directory, ``~/.unsloth``,
    ``~/.unsloth/studio``, the system temporary directory or, on Windows, the Windows,
    Users or Public directories; roots inside the Studio sandbox remain allowed. An
    empty list disables workspace file ingress.
    """

    model_config = _FROZEN

    root: Path = Path("data/media")
    tmp_root: Path = Path("data/tmp")
    max_download_bytes: int = Field(default=20971520, ge=1, le=20971520)
    max_upload_bytes: int = Field(default=52428800, ge=1, le=52428800)
    max_text_bytes: int = Field(default=1048576, ge=1024, le=10485760)
    artifact_ttl_h: int = Field(default=168, ge=1, le=8760)
    quota_bytes: int = Field(default=5368709120, ge=104857600, le=107374182400)
    cleanup_interval_s: int = Field(default=900, ge=60, le=86400)
    tmp_ttl_s: int = Field(default=3600, ge=60, le=86400)
    dedupe_window_s: int = Field(default=600, ge=0, le=86400)
    probe_timeout_s: int = Field(default=10, ge=1, le=60)
    max_image_pixels: int = Field(default=40000000, ge=1000000, le=100000000)
    zip_max_entries: int = Field(default=1000, ge=1, le=10000)
    zip_max_total_uncompressed: int = Field(default=209715200, ge=1048576, le=1073741824)
    zip_max_ratio: int = Field(default=100, ge=1, le=1000)
    ffmpeg_path: Path | None = None
    workspace_roots: list[Path] = Field(default_factory=_default_workspace_roots)

    @field_validator("workspace_roots", mode="before")
    @classmethod
    def _check_workspace_roots(cls, value: Any) -> list[Path]:
        return _validate_workspace_roots(value)

    @field_validator("root", "tmp_root")
    @classmethod
    def _check_dir(cls, value: Path) -> Path:
        return _validate_configured_path(value)

    @field_validator("ffmpeg_path")
    @classmethod
    def _check_ffmpeg(cls, value: Path | None) -> Path | None:
        if value is None:
            return None
        if not value.is_absolute():
            raise ValueError("media.ffmpeg_path must be an absolute path or null")
        if str(value) in {"", "."} or any(part == ".." for part in value.parts):
            raise ValueError("media.ffmpeg_path must not contain '..' path components")
        return value


class SecurityRateLimits(BaseModel):
    """``security.rate_limits.*`` — Telegram/media ingress windows, per 60 s."""

    model_config = _FROZEN

    telegram_messages_per_min: int = Field(default=20, ge=1, le=120)
    telegram_commands_per_min: int = Field(default=30, ge=1, le=120)
    media_ingest_per_min: int = Field(default=10, ge=1, le=120)


class SecuritySettings(BaseModel):
    """``security.*`` — secret-file location, audit retention and redaction patterns."""

    model_config = _FROZEN

    secret_file: Path = DEFAULT_SECRET_FILE
    require_owner_only_acl: bool = True
    audit_dir: Path = Path("logs")
    audit_retention_days: int = Field(default=30, ge=30, le=3650)
    audit_export_batch: int = Field(default=200, ge=1, le=1000)
    audit_fsync_on_rotate: bool = True
    skew_tolerance_s: int = Field(default=2, ge=0, le=10)
    redaction_extra_patterns: list[str] = Field(default_factory=list)
    rate_limits: SecurityRateLimits = Field(default_factory=SecurityRateLimits)

    @field_validator("secret_file", "audit_dir")
    @classmethod
    def _check_path(cls, value: Path) -> Path:
        return _validate_configured_path(value)

    @field_validator("redaction_extra_patterns")
    @classmethod
    def _check_patterns(cls, value: list[str]) -> list[str]:
        return _validate_patterns(value, "security.redaction_extra_patterns")


class LoggingSettings(BaseModel):
    """``logging.*`` — structured JSON lines, rotation and console mirroring."""

    model_config = _FROZEN

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    format: Literal["json", "text"] = "json"
    file: Path = Path("logs/app.jsonl")
    rotate_max_bytes: int = Field(default=20971520, ge=1048576, le=1073741824)
    rotate_keep: int = Field(default=10, ge=1, le=100)
    console: bool = True
    slow_operation_ms: int = Field(default=500, ge=50, le=60000)

    @field_validator("level", mode="before")
    @classmethod
    def _upper(cls, value: Any) -> Any:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("file")
    @classmethod
    def _check_path(cls, value: Path) -> Path:
        return _validate_configured_path(value)


class EventSettings(BaseModel):
    """``events.*`` — bounded queues, subscriber timeout and the event journal."""

    model_config = _FROZEN

    queue_size: int = Field(default=1024, ge=16, le=65536)
    subscriber_timeout_s: int = Field(default=2, ge=1, le=60)
    journal_enabled: bool = True
    journal_ttl_s: int = Field(default=86400, ge=0, le=604800)
    journal_max_rows: int = Field(default=200000, ge=1000, le=10000000)
    drop_warn_threshold: int = Field(default=100, ge=1, le=100000)


class MonitoringSettings(BaseModel):
    """``monitoring.*`` — health cadence, staleness bound and disk/busy warnings."""

    model_config = _FROZEN

    health_interval_s: int = Field(default=15, ge=5, le=300)
    health_ttl_s: int = Field(default=30, ge=5, le=600)
    disk_warn_free_mb: int = Field(default=1024, ge=64, le=1048576)
    db_busy_warn_ms: int = Field(default=200, ge=10, le=60000)


class AgentSettings(BaseModel):
    """``agents.*`` — persona default and conversation-history limits (no agent loop)."""

    model_config = _FROZEN

    default_persona: str = "assistant"
    history_retention_days: int = Field(default=30, ge=1, le=3650)
    context_max_messages: int = Field(default=20, ge=1, le=200)
    context_max_chars: int = Field(default=12000, ge=1000, le=200000)
    system_prompt_max_chars: int = Field(default=8000, ge=1000, le=64000)

    @field_validator("default_persona")
    @classmethod
    def _check_persona(cls, value: str) -> str:
        if not _PERSONA_SLUG_RE.match(value):
            raise ValueError("agents.default_persona must be a slug of [a-z0-9_-]")
        return value


class Settings(BaseModel):
    """The immutable settings snapshot (§4.8.8).

    Inputs: a fully merged mapping (§4.5.3 keys only; unknown keys are rejected).
    Outputs: a frozen tree, one nested model per section.
    Failure modes: :class:`pydantic.ValidationError` for a type/range problem
    (always converted to :class:`ConfigError` by :func:`load_settings`) and
    :class:`ConfigError` for the cross-field rules in ``_finalize``. Never mutates.
    """

    model_config = _FROZEN

    app: AppSettings = Field(default_factory=AppSettings)
    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    telegram: TelegramSettings = Field(default_factory=TelegramSettings)
    studio: StudioSettings = Field(default_factory=StudioSettings)
    gateway: GatewaySettings = Field(default_factory=GatewaySettings)
    media: MediaSettings = Field(default_factory=MediaSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    events: EventSettings = Field(default_factory=EventSettings)
    monitoring: MonitoringSettings = Field(default_factory=MonitoringSettings)
    agents: AgentSettings = Field(default_factory=AgentSettings)

    def redacted_dump(self) -> dict[str, Any]:
        """Return a JSON-serialisable copy of the tree with every secret masked.

        Returns:
            A nested ``dict`` where each secret value (and ``token_previous``) is the
            literal ``"***"``, ``None`` values stay ``None`` and paths become strings.

        Failure modes: none; the method never raises and never touches disk.
        """
        return _redact(self.model_dump(by_alias=True))


@dataclass(frozen=True, slots=True)
class ReloadResult:
    """Outcome of :func:`reload_settings` (§4.5.5).

    Attributes:
        settings: the effective snapshot after the call (the previous one when a
            restart-required change was detected).
        applied: ``True`` when the returned snapshot reflects the newly loaded
            configuration; ``False`` when a restart is required.
        hot_changed: dotted paths of whitelisted fields that changed.
        restart_required: dotted paths of fields that changed and need a restart
            (names only; a secret is reported when its digest changed, never its value).
    """

    settings: Settings
    applied: bool
    hot_changed: tuple[str, ...]
    restart_required: tuple[str, ...]


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #


def _redact(node: Any) -> Any:
    """Recursively replace secrets with ``***`` and normalise carrier types.

    Args:
        node: a ``model_dump`` result.

    Returns:
        A structure made only of ``dict``/``list``/``str``/``int``/``float``/``bool``
        and ``None``.
    """
    if isinstance(node, SecretStr):
        return "***"
    if isinstance(node, Mapping):
        return {str(key): _redact(value) for key, value in node.items()}
    if isinstance(node, (list, tuple)):
        return [_redact(item) for item in node]
    if isinstance(node, Path):
        return str(node)
    return node


# --------------------------------------------------------------------------- #
# Loading: YAML, secrets, environment, precedence
# --------------------------------------------------------------------------- #


def _deep_merge(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """Merge ``overlay`` onto ``base`` without mutating either argument.

    Args:
        base: lower-precedence mapping.
        overlay: higher-precedence mapping; a scalar replaces a scalar or a section.

    Returns:
        A new nested ``dict`` where ``overlay`` wins at every leaf.
    """
    result: dict[str, Any] = dict(base)
    for key, value in overlay.items():
        existing = result.get(key)
        if isinstance(existing, Mapping) and isinstance(value, Mapping):
            result[key] = _deep_merge(existing, value)
        else:
            result[key] = value
    return result


def _assign(target: dict[str, Any], parts: tuple[str, ...], value: Any) -> None:
    """Write ``value`` at the nested ``parts`` path, creating mappings as needed."""
    node = target
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = value


def _load_yaml(path: Path) -> dict[str, Any]:
    """Read ``config.yaml`` and reject anything that is not a top-level mapping.

    Args:
        path: configuration file; a missing file is not an error (defaults apply).

    Returns:
        The parsed mapping, or ``{}`` when the file is absent.

    Raises:
        ConfigError: the path is not a readable regular file, the YAML is malformed
            (line/column only, never file content) or the document is not a mapping.
    """
    if not path.exists():
        return {}
    if not path.is_file():
        raise _invalid(str(path), "configuration path is not a regular file")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise _invalid(str(path), f"configuration file cannot be read: {reason}") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        raise _invalid(str(path), f"is not valid YAML{where}; content is not shown") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise _invalid(str(path), "must contain a mapping at the top level")
    return data


def _reject_secret_keys_in_yaml(node: Mapping[str, Any], prefix: str = "") -> None:
    """Fail on any secret-shaped key or known secret field inside ``config.yaml`` (SR-07).

    Args:
        node: mapping to inspect.
        prefix: dotted path of ``node`` used for the error message.

    Raises:
        ConfigError: ``config_invalid`` naming the offending key path. The value is
            never read into the message.
    """
    for key, value in node.items():
        if not isinstance(key, str):
            raise _invalid(f"{prefix}.{key}" if prefix else str(key), "keys must be strings")
        path = f"{prefix}.{key}" if prefix else key
        lowered = key.lower()
        if _SECRET_KEY_RE.search(lowered) or tuple(path.lower().split(".")) in _SECRET_FIELDS:
            raise _invalid(
                path,
                "secret-like keys are not allowed in config.yaml; "
                "secrets come from the environment or the secret file",
            )
        if isinstance(value, Mapping):
            _reject_secret_keys_in_yaml(value, path)


def _field_info(model: type[BaseModel], name: str) -> FieldInfo | None:
    """Resolve a field by name or alias inside one settings model."""
    for field_name, info in model.model_fields.items():
        if field_name == name or info.alias == name:
            return info
    return None


def _nested_model(info: FieldInfo) -> type[BaseModel] | None:
    """Return the nested settings model of a field, or ``None`` for a leaf."""
    annotation = info.annotation
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    return None


def _is_complex(info: FieldInfo) -> bool:
    """Report whether a field needs JSON decoding from an environment string."""
    origin = getattr(info.annotation, "__origin__", None)
    return origin in {list, tuple, set, frozenset, dict}


def _env_parts(raw_name: str) -> tuple[str, ...]:
    """Translate an environment variable name into lower-case settings path parts.

    Args:
        raw_name: variable name, e.g. ``UNSLOTH_REMOTE_TELEGRAM__OWNER_CHAT_ID``.

    Returns:
        The path parts, e.g. ``("telegram", "owner_chat_id")``.

    Raises:
        ConfigError: ``config_invalid`` when the name has more than three segments.
    """
    remainder = raw_name.upper()[len(ENV_PREFIX) :]
    parts = remainder.split(ENV_NESTED_DELIMITER)
    if len(parts) > 3 or any(not part for part in parts):
        raise _invalid(
            raw_name,
            "unknown configuration environment variable; sections nest with '__' "
            "and depth is limited to three keys",
        )
    return tuple(part.lower() for part in parts)


def _resolve_env_path(parts: tuple[str, ...]) -> FieldInfo:
    """Resolve an environment path against the settings tree.

    Args:
        parts: lower-case path parts, at most three.

    Returns:
        The leaf :class:`~pydantic.fields.FieldInfo`.

    Raises:
        ConfigError: ``config_invalid`` naming the variable; the message distinguishes
            an unknown key from a section name used as a leaf.
    """
    model: type[BaseModel] = Settings
    for index, part in enumerate(parts):
        info = _field_info(model, part)
        dotted = ".".join(parts)
        if info is None:
            raise _invalid(
                ENV_PREFIX + ENV_NESTED_DELIMITER.join(p.upper() for p in parts),
                f"unknown configuration environment variable; no setting '{dotted}'",
            )
        if index == len(parts) - 1:
            nested = _nested_model(info)
            if nested is not None:
                raise _invalid(
                    ENV_PREFIX + ENV_NESTED_DELIMITER.join(p.upper() for p in parts),
                    f"'{dotted}' is a section, not a value; set one of its keys instead",
                )
            return info
        nested = _nested_model(info)
        if nested is None:
            raise _invalid(
                ENV_PREFIX + ENV_NESTED_DELIMITER.join(p.upper() for p in parts),
                f"unknown configuration environment variable; '{dotted}' has no sub-keys",
            )
        model = nested
    raise _invalid(  # pragma: no cover - unreachable: parts is never empty
        ENV_PREFIX,
        "unknown configuration environment variable",
    )


def _coerce_env_value(parts: tuple[str, ...], info: FieldInfo, raw: str) -> Any:
    """Turn one environment string into a value Pydantic can validate.

    Args:
        parts: settings path (used for the error field).
        info: the leaf field.
        raw: raw environment value.

    Returns:
        The raw string for scalar fields, or the decoded JSON structure for a list.

    Raises:
        ConfigError: ``config_invalid`` when a list field is not valid JSON.
    """
    if not _is_complex(info):
        return raw
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise _invalid(
            ENV_PREFIX + ENV_NESTED_DELIMITER.join(p.upper() for p in parts),
            "must be a JSON value (for example [111, 222])",
        ) from None


def _env_layer(env: Mapping[str, str]) -> dict[str, Any]:
    """Collect every non-secret environment override under the project prefix.

    Blank values are ignored (they mean "unset"), secret names are skipped because
    :class:`EnvSecretProvider` owns them, and ``UNSLOTH_REMOTE_CONFIG`` is the
    bootstrap path, not a setting.

    Args:
        env: environment mapping snapshot.

    Returns:
        A nested mapping with lower-case keys, ready to merge at highest precedence.

    Raises:
        ConfigError: ``config_invalid`` naming any unknown or malformed variable, so a
            typo cannot silently leave a safety control at its default.
    """
    layer: dict[str, Any] = {}
    for raw_name, raw_value in env.items():
        if raw_value is None or not str(raw_value).strip():
            continue
        name = raw_name.upper()
        if not name.startswith(ENV_PREFIX):
            continue
        if name == CONFIG_PATH_ENV_VAR or name in _SECRET_ENV_VARS:
            continue
        parts = _env_parts(raw_name)
        info = _resolve_env_path(parts)
        _assign(layer, parts, _coerce_env_value(parts, info, str(raw_value)))
    return layer


def _secret_layer(env: Mapping[str, str], provider: SecretProvider | None) -> dict[str, Any]:
    """Resolve the secret fields from the environment first, then the provider seam.

    Args:
        env: environment mapping snapshot (highest precedence, §4.5.1).
        provider: optional P2-1b secret source; when ``None`` the environment is the
            only source.

    Returns:
        A nested mapping of :class:`~pydantic.SecretStr` values for the secret fields
        that are configured.
    """
    env_provider = EnvSecretProvider(env)
    layer: dict[str, Any] = {}
    for path, name in _SECRET_FIELDS.items():
        value = env_provider.get(name)
        if value is None and provider is not None:
            value = provider.get(name)
        if value is not None:
            _assign(layer, path, value)
    return layer


def _configured_secret_file(merged: Mapping[str, Any]) -> Path:
    """Return the secret-file path a merged mapping points at (default when unset)."""
    section = merged.get("security")
    raw = section.get("secret_file") if isinstance(section, Mapping) else None
    path = Path(str(raw)) if raw is not None else DEFAULT_SECRET_FILE
    return path if path.is_absolute() else Path.cwd() / path


def _reject_unloaded_secret_file(
    merged: Mapping[str, Any], provider: SecretProvider | None
) -> None:
    """Fail loudly when a configured secret file exists but cannot be read.

    Secret-file loading is provided by :mod:`unsloth_remote.security.secrets`
    (P2-1b): ``SecretFileProvider`` is the ``SecretProvider`` implementation that
    reads, ACL-checks and parses ``secrets/secrets.env``. Passing a provider is
    therefore the supported way to use a secret file, and the composition root always
    does — it also compares the provider's loaded path with the validated
    ``security.secret_file`` (P2-5), so a file named only by ``config.yaml`` cannot be
    ignored either.

    Args:
        merged: merged configuration mapping (YAML + secrets + environment).
        provider: the caller-supplied secret source.

    Raises:
        ConfigError: ``config_invalid`` naming ``security.secret_file`` when the file
            exists and no provider was supplied to read it. Silently ignoring a
            configured secret file is forbidden by the P2-1 brief.
    """
    if provider is not None:
        return
    secret_file = _configured_secret_file(merged)
    if not secret_file.exists():
        return
    raise _invalid(
        "security.secret_file",
        "the configured secret file exists but no secret provider was supplied; "
        "read it with SecretFileProvider (security/secrets.py) or remove the file",
    )


def _config_error_from_validation(exc: ValidationError) -> ConfigError:
    """Convert one Pydantic failure into a typed :class:`ConfigError`, value-free.

    Args:
        exc: the validation failure.

    Returns:
        A ``config_secret_missing`` error when a secret field is missing, otherwise a
        ``config_invalid`` error naming the offending field path. Only ``loc`` and
        ``msg`` are used; ``input`` and ``ctx`` are discarded so a secret value can
        never reach a log line.
    """
    error = exc.errors()[0]
    loc = tuple(str(part) for part in error.get("loc", ()))
    field = ".".join(loc) if loc else "<root>"
    message = str(error.get("msg", "invalid value"))
    secret_name = _SECRET_FIELDS.get((loc[0], loc[1])) if len(loc) == 2 else None
    if error.get("type") == "missing" and secret_name is not None:
        return _secret_missing(secret_name)
    return _invalid(field, message)


# --------------------------------------------------------------------------- #
# Cross-field validation (§4.5.4, §3.17, SR-*)
# --------------------------------------------------------------------------- #


def _absolute(path: Path, cwd: Path) -> Path:
    """Resolve a configured path against the process working directory."""
    return (path if path.is_absolute() else cwd / path).resolve()


def _is_within(child: Path, parent: Path, cwd: Path) -> bool:
    """Report whether ``child`` resolves to ``parent`` or below it."""
    try:
        _absolute(child, cwd).relative_to(_absolute(parent, cwd))
    except ValueError:
        return False
    return True


def _require_creatable_dir(path: Path, field: str, cwd: Path) -> None:
    """Validate that a configured directory exists or has an existing ancestor.

    Args:
        path: configured directory (relative paths are resolved against ``cwd``).
        field: dotted settings path for the error message.
        cwd: working directory used for relative paths.

    Raises:
        ConfigError: ``config_invalid`` when the path is a file or has no existing
            directory ancestor. Directory creation and ACLs belong to later tasks.
    """
    target = _absolute(path, cwd)
    if target.exists():
        if not target.is_dir():
            raise _invalid(field, "must be a directory")
        return
    ancestor = target.parent
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    if not ancestor.is_dir():
        raise _invalid(field, "must be an existing or creatable directory")


def _is_loopback_host(host: str) -> bool:
    """Report whether a URL host is a loopback literal (``localhost`` included)."""
    if host.lower().rstrip(".") == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _require_gateway_token(secret: SecretStr, field: str) -> None:
    """Enforce §3.4.1 token shape without ever rendering the value.

    Raises:
        ConfigError: ``config_invalid`` naming the field when the token is not
            ``urg_`` + at least 36 URL-safe characters.
    """
    if not _TOKEN_RE.fullmatch(secret.get_secret_value()):
        raise _invalid(
            field,
            "must be 'urg_' followed by at least 36 URL-safe characters "
            "(40 characters or more); the value is never shown",
        )


def _check_app(app: AppSettings, cwd: Path) -> None:
    """Validate ``app.*`` directories (ACLs are P2-1b/P2-4; nothing is created here)."""
    _require_creatable_dir(app.data_dir, "app.data_dir", cwd)
    _require_creatable_dir(app.log_dir, "app.log_dir", cwd)
    _require_creatable_dir(app.secrets_dir, "app.secrets_dir", cwd)


def _check_database(database: DatabaseSettings, app: AppSettings, cwd: Path) -> None:
    """Keep the database file inside ``app.data_dir`` and warn about slow checks."""
    if not _is_within(database.path, app.data_dir, cwd):
        raise _invalid("database.path", "must be inside app.data_dir")
    if database.integrity_check == "full":
        _LOG.warning(
            "config: database.integrity_check=full performs a start-blocking integrity check"
        )


def _check_telegram(telegram: TelegramSettings) -> None:
    """Enforce long polling, owner identity and allowlist rules (§4.5.3, SR-10..SR-13)."""
    if telegram.webhook_url is not None:
        raise _invalid("telegram.webhook_url", "must be null: the bot uses long polling only")
    if not telegram.enabled:
        return
    if telegram.owner_user_id is None:
        raise _invalid("telegram.owner_user_id", "is required when telegram.enabled is true")
    if telegram.owner_chat_id is None:
        raise _invalid("telegram.owner_chat_id", "is required when telegram.enabled is true")
    if telegram.bot_token is None:
        raise _secret_missing(SECRET_TELEGRAM_BOT_TOKEN)
    allowed = telegram.allowed_user_ids
    if not allowed:
        raise _invalid(
            "telegram.allowed_user_ids",
            "must list at least the owner when telegram.enabled is true",
        )
    if len(allowed) > 1 and not telegram.allow_multiple_users:
        raise _invalid(
            "telegram.allow_multiple_users",
            "must be true to accept an allowlist with more than one entry",
        )
    if telegram.owner_user_id not in allowed:
        _LOG.warning("config: telegram.owner_user_id is not present in telegram.allowed_user_ids")
    if any(user_id != telegram.owner_user_id for user_id in allowed):
        _LOG.warning(
            "config: multiple_users_configured - telegram.allowed_user_ids has non-owner entries"
        )


def _check_studio(studio: StudioSettings) -> None:
    """Validate the Studio base URL shape and the loopback rule of §4.5.4."""
    if studio.api_key is None:
        raise _secret_missing(SECRET_STUDIO_API_KEY)
    parts = urlsplit(studio.base_url)
    if parts.scheme not in {"http", "https"}:
        raise _invalid("studio.base_url", "must be an http:// or https:// URL")
    if parts.username is not None or parts.password is not None:
        raise _invalid("studio.base_url", "must not embed credentials")
    if parts.query or parts.fragment:
        raise _invalid("studio.base_url", "must not carry a query string or fragment")
    if parts.path not in {"", "/"}:
        raise _invalid("studio.base_url", "must be the base URL without a path")
    host = parts.hostname
    if not host:
        raise _invalid("studio.base_url", "must include a host")
    try:
        port = parts.port
    except ValueError:
        raise _invalid("studio.base_url", "has an invalid port") from None
    if port is None:
        raise _invalid("studio.base_url", "must include an explicit port, e.g. :8888")
    if not _is_loopback_host(host):
        if not studio.allow_remote_studio:
            raise ConfigError(
                CONFIG_LOOPBACK_REFUSED,
                field="studio.base_url",
                message="host must be loopback; set studio.allow_remote_studio only if intended",
            )
        _LOG.warning(
            "config: studio.allow_remote_studio is enabled and studio.base_url is not loopback"
        )
    if studio.mcp_enabled_in_chat:
        _LOG.warning(
            "config: studio.mcp_enabled_in_chat=true is a Q-4.8 contract change "
            "(streaming plus X-Unsloth-Events are then required)"
        )


def _check_gateway(gateway: GatewaySettings, app: AppSettings) -> None:
    """Enforce §3.17 and the immutable gateway rules of §4.5.4."""
    if gateway.host != "127.0.0.1":
        raise ConfigError(
            CONFIG_LOOPBACK_REFUSED,
            field="gateway.host",
            message="must be the IPv4 literal 127.0.0.1; the gateway has no override",
        )
    if gateway.port == 8888:
        raise _invalid("gateway.port", "must not be 8888 (Unsloth Studio)")
    if gateway.path != "/mcp":
        raise _invalid(
            "gateway.path",
            "must be '/mcp' (never '/mcp/decisions', '/mcp/studio-tools' or an sse path)",
        )
    if gateway.block_max_s < gateway.block_default_s:
        raise _invalid(
            "gateway.block_max_s", "must be greater than or equal to gateway.block_default_s"
        )
    if gateway.token is None:
        if gateway.enabled:
            raise _secret_missing(SECRET_GATEWAY_TOKEN)
    else:
        _require_gateway_token(gateway.token, "gateway.token")
    if gateway.token_previous is not None:
        _require_gateway_token(gateway.token_previous, "gateway.token_previous")
        if gateway.rotation_grace_s == 0:
            raise _invalid(
                "gateway.token_previous",
                "must be null when gateway.rotation_grace_s is 0 (emergency revocation)",
            )
    if not gateway.secret_scan_enabled and app.env == "prod":
        _LOG.warning(
            "config: gateway.secret_scan_enabled=false in prod; only a test profile may do this"
        )


def _check_workspace_roots(
    media: MediaSettings,
    app: AppSettings,
    security: SecuritySettings,
    cwd: Path,
    config_path: Path | None,
) -> None:
    """Reject workspace roots that overlap protected state or secrets (P7-7b).

    Args:
        media: validated media settings carrying ``workspace_roots``.
        app: validated app paths (``data_dir``, ``secrets_dir``, ``log_dir``).
        security: validated security paths (secret file, audit directory).
        cwd: working directory for relative paths.
        config_path: the configuration file selected for this load, or ``None`` when
            not known (protected even when the file does not exist yet).

    Returns:
        ``None`` when every root is disjoint from every protected path. Emits one
        non-fatal warning (no path values) when the roots differ from the default
        sandbox, reminding the owner to use dedicated narrow directories.

    Raises:
        ConfigError: ``config_invalid`` naming ``media.workspace_roots`` when a root
            equals, contains or is contained in a protected path. The message names
            the protected label only, never either path value.
    """
    if not media.workspace_roots:
        return
    protected: list[tuple[str, Path]] = [
        ("app.data_dir", app.data_dir),
        ("app.secrets_dir", app.secrets_dir),
        ("app.log_dir", app.log_dir),
        ("security.secret_file", security.secret_file),
        ("security.audit_dir", security.audit_dir),
    ]
    if config_path is not None:
        protected.append(("the config file", config_path))
    for index, root in enumerate(media.workspace_roots):
        resolved_root = _resolved_path(_absolute(root, cwd))
        for label, protected_path in protected:
            resolved_protected = _resolved_path(_absolute(protected_path, cwd))
            if _paths_overlap(resolved_root, resolved_protected):
                raise _invalid(
                    "media.workspace_roots",
                    f"entry {index} must not overlap {label}",
                )
    default_roots = _default_workspace_roots()
    if len(media.workspace_roots) != 1 or not _same_path(
        media.workspace_roots[0], default_roots[0]
    ):
        _LOG.warning(
            "config: media.workspace_roots uses owner-configured directories; "
            "use dedicated narrow roots and never a project root with .env/.git "
            "or an OS/system directory"
        )


def _check_media(
    media: MediaSettings,
    app: AppSettings,
    security: SecuritySettings,
    cwd: Path,
    config_path: Path | None,
) -> None:
    """Keep media directories under ``app.data_dir`` and out of the system temp dir."""
    if not _is_within(media.root, app.data_dir, cwd):
        raise _invalid("media.root", "must be inside app.data_dir")
    if not _is_within(media.tmp_root, app.data_dir, cwd):
        raise _invalid("media.tmp_root", "must be inside app.data_dir")
    system_temp = Path(tempfile.gettempdir()).resolve()
    if _absolute(media.tmp_root, cwd) == system_temp:
        raise _invalid(
            "media.tmp_root",
            "must not be the system temporary directory (MC-16); keep it under app.data_dir",
        )
    if _absolute(media.root, cwd) == _absolute(media.tmp_root, cwd):
        raise _invalid("media.tmp_root", "must differ from media.root")
    _check_workspace_roots(media, app, security, cwd, config_path)


def _check_security(security: SecuritySettings, app: AppSettings, cwd: Path) -> None:
    """Keep the secret file under ``secrets/`` and enforce the prod ACL requirement."""
    if not _is_within(security.secret_file, app.secrets_dir, cwd):
        raise _invalid("security.secret_file", "must be inside app.secrets_dir")
    if app.env == "prod" and not security.require_owner_only_acl:
        raise _invalid(
            "security.require_owner_only_acl", "must stay true in prod (the ACL is mandatory)"
        )
    _require_creatable_dir(security.audit_dir, "security.audit_dir", cwd)


def _check_logging(logging_settings: LoggingSettings, app: AppSettings, cwd: Path) -> None:
    """Keep the log file under ``app.log_dir`` and structured logging in prod (SR-34)."""
    if not _is_within(logging_settings.file, app.log_dir, cwd):
        raise _invalid("logging.file", "must be inside app.log_dir")
    if app.env == "prod" and logging_settings.format != "json":
        raise _invalid("logging.format", "must be 'json' in prod (structured logging is mandatory)")


def _finalize(settings: Settings, *, cwd: Path, config_path: Path | None = None) -> None:
    """Run every cross-field and safety rule that Pydantic cannot express alone.

    Args:
        settings: the freshly validated tree.
        cwd: working directory used to resolve relative paths.
        config_path: the configuration file selected for this load; protected against
            workspace-root overlap even when it does not exist yet.

    Raises:
        ConfigError: the first violated rule, with its §4.4.2 code and the field name.
            Warnings (non-fatal degradations) are logged instead of raised.
    """
    _check_app(settings.app, cwd)
    _check_database(settings.database, settings.app, cwd)
    _check_telegram(settings.telegram)
    _check_studio(settings.studio)
    _check_gateway(settings.gateway, settings.app)
    _check_media(settings.media, settings.app, settings.security, cwd, config_path)
    _check_security(settings.security, settings.app, cwd)
    _check_logging(settings.logging, settings.app, cwd)


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def load_settings(
    config_path: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    secret_provider: SecretProvider | None = None,
) -> Settings:
    """Build one validated, immutable :class:`Settings` snapshot.

    Precedence (§4.5.1): environment variable > secret file (via ``secret_provider``)
    > ``config.yaml`` > built-in default.

    Args:
        config_path: YAML path; defaults to ``$UNSLOTH_REMOTE_CONFIG`` and then
            ``./config.yaml``. A missing file is not an error.
        env: environment snapshot; defaults to ``os.environ``. It is read once, never
            cached, and never mutated.
        secret_provider: P2-1b secret source. When ``None`` only the environment is
            used, and an existing secret file is a startup error rather than being
            ignored.

    Returns:
        A frozen :class:`Settings` tree. Nested models are guaranteed to satisfy every
        range and safety rule of §4.5.3/§3.17.

    Raises:
        ConfigError: ``config_invalid`` for an unknown key or a failed rule,
            ``config_secret_missing`` for an unset required secret,
            ``config_loopback_refused`` for a non-loopback Studio/gateway target. The
            message names the field or environment variable and never contains a value.
    """
    env_map: Mapping[str, str] = dict(os.environ) if env is None else env
    cwd = Path.cwd()

    if config_path is None:
        configured = _env_get(env_map, CONFIG_PATH_ENV_VAR)
        path = Path(configured) if configured and configured.strip() else DEFAULT_CONFIG_PATH
    else:
        path = Path(config_path)
    if not path.is_absolute():
        path = cwd / path

    yaml_data = _load_yaml(path)
    _reject_secret_keys_in_yaml(yaml_data)

    secret_data = _secret_layer(env_map, secret_provider)
    env_data = _env_layer(env_map)

    merged: dict[str, Any] = {}
    for layer in (yaml_data, secret_data, env_data):
        merged = _deep_merge(merged, layer)

    _apply_default_allowlist(merged)
    _reject_unloaded_secret_file(merged, secret_provider)

    try:
        settings = Settings(**merged)
    except ValidationError as exc:
        raise _config_error_from_validation(exc) from None

    _finalize(settings, cwd=cwd, config_path=path)
    return settings


def _apply_default_allowlist(merged: dict[str, Any]) -> None:
    """Default ``telegram.allowed_user_ids`` to ``[owner_user_id]`` (§4.5.3).

    The default depends on another key, so it cannot live in the field definition.
    """
    telegram = merged.get("telegram")
    if not isinstance(telegram, dict) or "allowed_user_ids" in telegram:
        return
    owner = telegram.get("owner_user_id")
    if owner is None:
        return
    telegram["allowed_user_ids"] = [owner]


_CACHE_LOCK: Final[threading.Lock] = threading.Lock()
_cached_settings: Settings | None = None


def get_settings() -> Settings:
    """Return the process-wide snapshot, loading it on first use.

    Returns:
        The cached :class:`Settings`. The object is immutable, so sharing it is safe.

    Raises:
        ConfigError: the same failures as :func:`load_settings`.
    """
    global _cached_settings
    with _CACHE_LOCK:
        if _cached_settings is None:
            _cached_settings = load_settings()
        return _cached_settings


def clear_settings_cache() -> None:
    """Drop the cached snapshot (tests and the composition root's shutdown path).

    Returns: ``None``. Failure modes: none.
    """
    global _cached_settings
    with _CACHE_LOCK:
        _cached_settings = None


def _comparable(settings: Settings) -> dict[str, str]:
    """Flatten a snapshot into comparable string tokens (§4.5.5).

    Secret values are replaced by their SHA-256 so a rotation is detectable without
    the digest or the value ever leaving this function.
    """
    flat: dict[str, str] = {}

    def walk(node: Any, prefix: str) -> None:
        if isinstance(node, Mapping):
            for key, value in node.items():
                walk(value, f"{prefix}.{key}" if prefix else str(key))
        elif isinstance(node, SecretStr):
            digest = hashlib.sha256(node.get_secret_value().encode("utf-8")).hexdigest()
            flat[prefix] = f"sha256:{digest}"
        elif isinstance(node, Path):
            flat[prefix] = str(node)
        elif node is None:
            flat[prefix] = "<unset>"
        else:
            flat[prefix] = repr(node)

    walk(settings.model_dump(by_alias=True), "")
    return flat


def reload_settings(
    config_path: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    secret_provider: SecretProvider | None = None,
) -> ReloadResult:
    """Reload the configuration without violating the §4.5.5 whitelist.

    A new snapshot is built and compared with the cached one. If only whitelisted
    fields changed it is swapped in atomically; if any other field changed (including
    a secret, detected by digest) nothing is swapped and the caller is told a restart
    is required. Secrets never hot-reload.

    Args:
        config_path: see :func:`load_settings`.
        env: see :func:`load_settings`.
        secret_provider: see :func:`load_settings`.

    Returns:
        A :class:`ReloadResult` with the effective snapshot, whether it was applied and
        the changed field names (never values).

    Raises:
        ConfigError: the candidate configuration is invalid; the cached snapshot is
            left untouched in that case.
    """
    current = get_settings()
    global _cached_settings
    candidate = load_settings(config_path, env=env, secret_provider=secret_provider)
    before = _comparable(current)
    after = _comparable(candidate)
    changed = tuple(sorted(path for path in after if before.get(path) != after.get(path)))
    hot_changed = tuple(path for path in changed if path in HOT_RELOAD_PATHS)
    restart_required = tuple(path for path in changed if path not in HOT_RELOAD_PATHS)

    if restart_required:
        _LOG.warning(
            "config: reload ignored; restart required for: %s", ", ".join(restart_required)
        )
        return ReloadResult(
            settings=current,
            applied=False,
            hot_changed=hot_changed,
            restart_required=restart_required,
        )
    if not hot_changed:
        return ReloadResult(settings=current, applied=True, hot_changed=(), restart_required=())
    with _CACHE_LOCK:
        _cached_settings = candidate
    _LOG.warning("config: reload applied for: %s", ", ".join(hot_changed))
    return ReloadResult(
        settings=candidate, applied=True, hot_changed=hot_changed, restart_required=()
    )
