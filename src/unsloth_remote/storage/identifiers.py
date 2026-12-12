"""Identifier **validation** for the frozen formats (§4.8.2).

Storage never *formats* an id: Q-4.5 requires every id to be minted through the
injected ``IdGenerator``. What it does do is validate an id a caller supplies (an
approval id minted by ``mcp`` before the card is rendered, an artifact id supplied
by ``media``) so a malformed value can never reach a primary key.

Patterns are transcribed from §4.8.2; they are the only regexes in the storage
layer and they are used for ``fullmatch`` checks only.
"""

from __future__ import annotations

import re
from typing import Final

#: ``apr_``/``qst_``/``ntf_``/``snd_``/``evt_``/``aud_``/``ses_``/``msg_``/``per_`` + 16 hex.
_SHORT_HEX: Final[re.Pattern[str]] = re.compile(r"^[a-z]{3}_[0-9a-f]{16}$")

#: ``art_`` + 22–40 base64url characters (§4.8.2, M-3).
ARTIFACT_ID: Final[re.Pattern[str]] = re.compile(r"^art_[A-Za-z0-9_-]{22,40}$")

#: ``tok_`` + 12 hex (``sha256(token)[:12]``, L-3).
TOKEN_ID: Final[re.Pattern[str]] = re.compile(r"^tok_[0-9a-f]{12}$")

#: ``urms_`` + 32 hex (§3.2.4).
MCP_SESSION_ID: Final[re.Pattern[str]] = re.compile(r"^urms_[0-9a-f]{32}$")


def is_short_id(value: str) -> bool:
    """Report whether ``value`` matches the ``<prefix>_<16 hex>`` family.

    Args:
        value: candidate id.

    Returns:
        ``True`` for a well-formed short id, ``False`` otherwise. Never raises.
    """
    return bool(_SHORT_HEX.fullmatch(value))


def require_short_id(value: str, *, field: str) -> str:
    """Return ``value`` when it is a well-formed short id.

    Args:
        value: candidate id supplied by a caller.
        field: field name used in the error message (never the value).

    Returns:
        ``value`` unchanged.

    Raises:
        ValueError: the id does not match the §4.8.2 short-id family. Storage
            treats this as a programming error (§4.2.1); the ``mcp`` layer validates
            the same shape and answers ``invalid_argument`` before dispatch.
    """
    if not is_short_id(value):
        raise ValueError(f"{field} is not a valid identifier (docs/INTERFACES.md 4.8.2)")
    return value


def require_artifact_id(value: str) -> str:
    """Return ``value`` when it is a well-formed ``artifact_id``.

    Args:
        value: candidate artifact id.

    Returns:
        ``value`` unchanged.

    Raises:
        ValueError: the id does not match ``^art_[A-Za-z0-9_-]{22,40}$``.
    """
    if not ARTIFACT_ID.fullmatch(value):
        raise ValueError("artifact_id is not a valid identifier (4.8.2)")
    return value


def require_token_id(value: str) -> str:
    """Return ``value`` when it is a well-formed ``token_id``.

    Args:
        value: candidate token id (never a token).

    Returns:
        ``value`` unchanged.

    Raises:
        ValueError: the id does not match ``^tok_[0-9a-f]{12}$``.
    """
    if not TOKEN_ID.fullmatch(value):
        raise ValueError("token_id is not a valid identifier (4.8.2)")
    return value


__all__ = [
    "ARTIFACT_ID",
    "MCP_SESSION_ID",
    "TOKEN_ID",
    "is_short_id",
    "require_artifact_id",
    "require_short_id",
    "require_token_id",
]
