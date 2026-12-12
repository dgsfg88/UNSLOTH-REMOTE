"""Shared base class for the storage repositories.

A repository is a thin, stateless view over one :class:`Database`: it never owns a
connection, never opens a transaction of its own beyond calling ``Database.read`` /
``Database.write``, and never formats an id (Q-4.5). It knows column names and the
frozen transition rules, and nothing else.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Final

from unsloth_remote.ports import IdKind

if TYPE_CHECKING:
    from unsloth_remote.storage.database import Database

#: Reference pattern for a secret-shaped settings key or field name (SR-07, §4.6.2).
SECRET_NAME_PATTERN: Final = r"(token|secret|password|api_key|key)$"


def canonical_json(value: Any) -> str:
    """Serialise a value as the canonical JSON the schema stores.

    Args:
        value: any JSON-serialisable value (``dict``, ``list``, scalars). Callers
            validate the shape first; storage only makes the text deterministic.

    Returns:
        Compact JSON with sorted keys and UTF-8 preserved (``ensure_ascii=False``),
        so two equal values always produce byte-identical text.

    Failure modes:
        * :class:`TypeError` when ``value`` is not JSON-serialisable (a programming
          error: the caller must validate before writing).
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class Repository:
    """Base class holding the ``Database`` reference and id helpers."""

    def __init__(self, database: Database) -> None:
        """Bind the repository to one database instance.

        Args:
            database: the open (or opening) :class:`Database`; repositories are
                constructed by it and never by a module global.
        """
        self._db = database

    @property
    def _schema_version(self) -> int:
        """The applied schema version, stamped into every row this repository writes."""
        return self._db.schema_version

    def _new_id(self, kind: IdKind) -> str:
        """Mint an id through the injected generator (§4.8.2, Q-4.5).

        Args:
            kind: the :class:`~unsloth_remote.ports.IdKind` of the row.

        Returns:
            A fresh id in the frozen format.
        """
        return self._db.new_id(kind)


__all__ = ["Repository", "SECRET_NAME_PATTERN", "canonical_json"]
