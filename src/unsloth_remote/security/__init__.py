"""Security-owned trust boundary (``docs/TEAM.md``: ``security-engineer``).

The package may import ``config``, ``monitoring``, ``events``, ``storage``, ``errors``
and ``ports`` and **must never** import ``telegram``, ``mcp``, ``studio`` or ``media``
(``docs/INTERFACES.md`` §4.1.2): approval authority has to be testable without a
transport and must not be able to send anything.

What is here
------------

* :mod:`.secrets` — :class:`~unsloth_remote.security.secrets.SecretFileProvider`, the
  ``config.SecretProvider`` implementation for ``secrets/secrets.env`` (P2-1b): a
  deliberately small ``KEY=VALUE`` grammar, symlink/traversal refusal, owner-only ACL
  verification on Windows and POSIX, and the pairwise-distinctness check of
  ``docs/SECURITY.md`` §1 (SR-06). Every error, ``repr`` and log line is value-free.
  :func:`~unsloth_remote.security.secrets.verify_effective_secrets` re-runs the
  distinctness check over a loaded settings tree, so a collision between an
  environment value and a file value is caught too.
* :mod:`._win_acl` — the Win32 DACL reader used by the ACL check. Imported lazily, on
  Windows only; it applies no policy itself.

Deliberately not here yet (later tasks, one module each): ``auth.py`` (Telegram
allowlist), ``allowlist.py``, ``approvals.py`` (P7-2), ``gateway_auth.py`` and
``gateway_policy.py`` (P4-10), and the audit log (P2-2/P2-4).
"""

from __future__ import annotations

from .secrets import (
    ENV_REQUIRE_OWNER_ONLY_ACL,
    ENV_SECRET_FILE,
    ENV_SECRETS_DIR,
    MAX_SECRET_FILE_BYTES,
    MAX_SECRET_VALUE_CHARS,
    REQUIRED_SECRET_NAMES,
    SECRET_NAMES,
    AclVerdict,
    SecretFileProvider,
    find_secret_collision,
    mode_policy_violation,
    parse_secret_text,
    require_pairwise_distinct,
    secrets_from_settings,
    sid_policy_violation,
    verify_effective_secrets,
    verify_secret_file_permissions,
)

__all__ = [
    "ENV_REQUIRE_OWNER_ONLY_ACL",
    "ENV_SECRETS_DIR",
    "ENV_SECRET_FILE",
    "MAX_SECRET_FILE_BYTES",
    "MAX_SECRET_VALUE_CHARS",
    "REQUIRED_SECRET_NAMES",
    "SECRET_NAMES",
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
