"""``settings`` repository — non-secret runtime state as key/value JSON.

Frozen rules (§4.6.2):

* ``value_json`` holds canonical JSON, validated by the caller before the write;
  storage makes the text deterministic so two equal values are byte-identical.
* **A secret-shaped key is refused.** Startup refuses a key matching the
  secret-name pattern, so this table cannot become a secret store by accident
  (SR-07). The pattern is the one ``config`` uses for YAML keys.
* The table holds things like the last seen Studio versions, the update offset, the
  instance id and the last audit rotation — never a credential, never a body.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy import Connection, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from unsloth_remote.storage.models import settings as settings_table
from unsloth_remote.storage.records import SettingRecord
from unsloth_remote.storage.repositories.base import (
    SECRET_NAME_PATTERN,
    Repository,
    canonical_json,
)

#: Compiled secret-name pattern (same expression as ``config``, SR-07).
_SECRET_KEY_RE: Final[re.Pattern[str]] = re.compile(SECRET_NAME_PATTERN)

#: The longest accepted settings key (a guard against a value smuggled into the key).
MAX_KEY_CHARS: Final[int] = 128


class SettingsRepository(Repository):
    """Read and write the non-secret key/value store."""

    async def get(self, key: str) -> Any | None:
        """Return the decoded value of one key.

        Args:
            key: the settings key.

        Returns:
            The decoded JSON value, or ``None`` when the key is absent.

        Failure modes:
            * :class:`ValueError` when the stored text is not valid JSON (a corrupt
              row; the caller should treat it as missing state rather than fail the
              product).
            * ``storage_constraint`` when the key is secret-shaped (defence in depth:
              such a row must not exist, and reading one would be a smell).
        """
        self._require_allowed_key(key)

        def _op(conn: Connection) -> str | None:
            return conn.execute(
                select(settings_table.c.value_json).where(settings_table.c.key == key)
            ).scalar()

        raw = await self._db.read(_op)
        return None if raw is None else json.loads(str(raw))

    async def get_record(self, key: str) -> SettingRecord | None:
        """Return the whole row (value text, timestamp, schema version) for one key."""

        def _op(conn: Connection) -> SettingRecord | None:
            row = (
                conn.execute(select(settings_table).where(settings_table.c.key == key))
                .mappings()
                .first()
            )
            return None if row is None else SettingRecord.from_row(row)

        return await self._db.read(_op)

    async def get_all(self, *, prefix: str | None = None) -> Mapping[str, Any]:
        """Return every setting, optionally restricted to a key prefix.

        Args:
            prefix: when given, only keys starting with it are returned.

        Returns:
            A read-only mapping of key to decoded value. Rows that are not valid JSON
            are omitted rather than raising, so one bad row cannot break a status view.
        """

        def _op(conn: Connection) -> tuple[tuple[str, str], ...]:
            statement = select(settings_table.c.key, settings_table.c.value_json)
            if prefix is not None:
                statement = statement.where(settings_table.c.key.startswith(prefix))
            rows = conn.execute(statement.order_by(settings_table.c.key)).all()
            return tuple((str(row[0]), str(row[1])) for row in rows)

        rows = await self._db.read(_op)
        decoded: dict[str, Any] = {}
        for key, raw in rows:
            try:
                decoded[key] = json.loads(raw)
            except ValueError:
                continue
        return decoded

    async def set(self, key: str, value: Any, *, now: int) -> SettingRecord:
        """Insert or replace one setting.

        Args:
            key: the settings key (<= 128 characters, not secret-shaped).
            value: any JSON-serialisable value; the caller validates its shape.
            now: epoch seconds.

        Returns:
            The stored row.

        Failure modes:
            * :class:`ValueError` for a secret-shaped or over-long key, or a value that
              cannot be serialised to JSON.
            * ``storage_constraint`` when the write is rejected by the database.
        """
        self._require_allowed_key(key)
        text_value = canonical_json(value)

        def _op(conn: Connection) -> SettingRecord:
            conn.execute(
                sqlite_insert(settings_table)
                .values(
                    key=key,
                    value_json=text_value,
                    updated_at=now,
                    schema_version=self._schema_version,
                )
                .on_conflict_do_update(
                    index_elements=[settings_table.c.key],
                    set_={
                        "value_json": text_value,
                        "updated_at": now,
                        "schema_version": self._schema_version,
                    },
                )
            )
            row = (
                conn.execute(select(settings_table).where(settings_table.c.key == key))
                .mappings()
                .one()
            )
            return SettingRecord.from_row(row)

        return await self._db.write(_op)

    @staticmethod
    def _require_allowed_key(key: str) -> None:
        """Reject a key that could turn this table into a secret store (§4.6.2).

        Args:
            key: the settings key.

        Raises:
            ValueError: the key is empty, too long or matches the secret-name pattern.
                The message names the rule, never the key's value.
        """
        if not key:
            raise ValueError("a settings key cannot be empty")
        if len(key) > MAX_KEY_CHARS:
            raise ValueError(f"a settings key is capped at {MAX_KEY_CHARS} characters")
        if _SECRET_KEY_RE.search(key.lower()):
            raise ValueError("secret-shaped settings keys are refused (docs/INTERFACES.md 4.6.2)")


__all__ = ["MAX_KEY_CHARS", "SettingsRepository"]
