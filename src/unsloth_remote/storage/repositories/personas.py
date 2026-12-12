"""``personas`` repository — configuration rows, not an agent runtime (Q-4.10).

A persona is a system prompt plus sampling parameters rendered into a
``ChatRequest``. ``model_id`` is advisory display only and nothing branches on it.
The database — not discipline — enforces "exactly one default" through the partial
unique index ``ux_personas_default``; :meth:`PersonaRepository.set_default`
therefore clears the previous default inside the same transaction.
"""

from __future__ import annotations

import json
from typing import Any

import sqlalchemy as sa
from sqlalchemy import Connection, select, update
from sqlalchemy.exc import IntegrityError

from unsloth_remote.ports import IdKind
from unsloth_remote.storage import faults
from unsloth_remote.storage.models import personas
from unsloth_remote.storage.records import PersonaRecord
from unsloth_remote.storage.repositories.base import Repository, canonical_json


class PersonaRepository(Repository):
    """Persistence for persona configuration."""

    async def upsert(
        self,
        *,
        slug: str,
        display_name: str,
        system_prompt: str,
        params: dict[str, Any],
        enabled: bool,
        is_default: bool,
        now: int,
        persona_id: str | None = None,
        model_id: str | None = None,
    ) -> PersonaRecord:
        """Insert or update the persona identified by ``slug``.

        Args:
            slug: the stable persona slug (``assistant``, ``developer``, …); unique.
            display_name: the human label.
            system_prompt: the prompt, capped by the caller at
                ``agents.system_prompt_max_chars``.
            params: ``temperature``/``top_p``/``max_tokens`` as a JSON-serialisable
                mapping. There is deliberately no model pinning (Q-4.10).
            enabled: whether the persona is selectable.
            is_default: whether this is the default persona. ``True`` clears the
                previous default in the same transaction.
            now: epoch seconds.
            persona_id: the id minted by ``agents``; ``None`` mints one.
            model_id: advisory display only.

        Returns:
            The stored row.

        Failure modes:
            * ``storage_constraint`` when a different persona already holds the slug or
              the default flag in a way this transaction cannot resolve.
        """
        new_id = persona_id if persona_id is not None else self._new_id(IdKind.PERSONA)
        params_json = canonical_json(params)

        def _op(conn: Connection) -> PersonaRecord:
            existing_id = conn.execute(
                select(personas.c.persona_id).where(personas.c.slug == slug)
            ).scalar()
            if is_default:
                conn.execute(
                    update(personas)
                    .where(personas.c.is_default == 1)
                    .values(is_default=0, updated_at=now)
                )
            if existing_id is not None:
                conn.execute(
                    update(personas)
                    .where(personas.c.persona_id == existing_id)
                    .values(
                        display_name=display_name,
                        system_prompt=system_prompt,
                        params_json=params_json,
                        model_id=model_id,
                        enabled=1 if enabled else 0,
                        is_default=1 if is_default else 0,
                        updated_at=now,
                        schema_version=self._schema_version,
                    )
                )
                return self._require(conn, str(existing_id))
            try:
                conn.execute(
                    sa.insert(personas).values(
                        persona_id=new_id,
                        slug=slug,
                        display_name=display_name,
                        system_prompt=system_prompt,
                        params_json=params_json,
                        model_id=model_id,
                        enabled=1 if enabled else 0,
                        is_default=1 if is_default else 0,
                        created_at=now,
                        updated_at=now,
                        schema_version=self._schema_version,
                    )
                )
            except IntegrityError as exc:
                raise faults.map_dbapi_error(exc, table="personas") from None
            return self._require(conn, new_id)

        return await self._db.write(_op)

    async def list_all(self) -> tuple[PersonaRecord, ...]:
        """Return every persona ordered by slug."""

        def _op(conn: Connection) -> tuple[PersonaRecord, ...]:
            rows = conn.execute(select(personas).order_by(personas.c.slug)).mappings()
            return tuple(PersonaRecord.from_row(row) for row in rows)

        return await self._db.read(_op)

    async def get_by_slug(self, slug: str) -> PersonaRecord | None:
        """Return the persona with this slug, or ``None``."""

        def _op(conn: Connection) -> PersonaRecord | None:
            row = conn.execute(select(personas).where(personas.c.slug == slug)).mappings().first()
            return None if row is None else PersonaRecord.from_row(row)

        return await self._db.read(_op)

    async def get_by_id(self, persona_id: str) -> PersonaRecord | None:
        """Return the persona with this id, or ``None``."""

        def _op(conn: Connection) -> PersonaRecord | None:
            row = (
                conn.execute(select(personas).where(personas.c.persona_id == persona_id))
                .mappings()
                .first()
            )
            return None if row is None else PersonaRecord.from_row(row)

        return await self._db.read(_op)

    async def get(self, key: str) -> PersonaRecord | None:
        """Resolve a slug **or** a ``per_…`` id (``PersonaRegistry.get`` semantics).

        Args:
            key: a slug or a persona id.

        Returns:
            The persona, or ``None`` when unknown (never a raise).
        """
        by_slug = await self.get_by_slug(key)
        if by_slug is not None:
            return by_slug
        return await self.get_by_id(key)

    async def default(self) -> PersonaRecord | None:
        """Return the default persona, or ``None`` when none is configured."""

        def _op(conn: Connection) -> PersonaRecord | None:
            row = (
                conn.execute(select(personas).where(personas.c.is_default == 1)).mappings().first()
            )
            return None if row is None else PersonaRecord.from_row(row)

        return await self._db.read(_op)

    async def set_default(self, persona_id: str, *, now: int) -> bool:
        """Make one persona the only default (single transaction, one default).

        Args:
            persona_id: the persona to promote.
            now: epoch seconds.

        Returns:
            ``True`` when the persona exists and is now the default.
        """

        def _op(conn: Connection) -> bool:
            exists = conn.execute(
                select(personas.c.persona_id).where(personas.c.persona_id == persona_id)
            ).scalar()
            if exists is None:
                return False
            conn.execute(
                update(personas)
                .where(personas.c.is_default == 1, personas.c.persona_id != persona_id)
                .values(is_default=0, updated_at=now)
            )
            conn.execute(
                update(personas)
                .where(personas.c.persona_id == persona_id)
                .values(is_default=1, updated_at=now)
            )
            return True

        return await self._db.write(_op)

    async def count(self) -> int:
        """Return the number of persona rows."""

        def _op(conn: Connection) -> int:
            return int(conn.execute(select(sa.func.count()).select_from(personas)).scalar() or 0)

        return await self._db.read(_op)

    def decode_params(self, record: PersonaRecord) -> dict[str, Any]:
        """Decode ``params_json`` into the sampling mapping.

        Args:
            record: a persona row.

        Returns:
            The decoded mapping; an empty mapping when the text is not valid JSON (the
            caller falls back to Studio's defaults rather than failing a chat).

        Failure modes: none; malformed text is swallowed deliberately.
        """
        try:
            decoded = json.loads(record.params_json)
        except ValueError:
            return {}
        return decoded if isinstance(decoded, dict) else {}

    @staticmethod
    def _require(conn: Connection, persona_id: str) -> PersonaRecord:
        """Read a row that must exist."""
        row = (
            conn.execute(select(personas).where(personas.c.persona_id == persona_id))
            .mappings()
            .first()
        )
        if row is None:  # pragma: no cover - the insert/update above just wrote it
            raise faults.constraint_violated(
                "a just-written persona row disappeared", table="personas"
            )
        return PersonaRecord.from_row(row)


__all__ = ["PersonaRepository"]
