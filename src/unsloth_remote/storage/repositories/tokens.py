"""``gateway_tokens`` repository — metadata only (§3.4.3, §4.6.2).

There is **no value column and there must never be one**: the table records which
token *generation* is current, where it came from (``env`` or ``secret_file``) and
when it was retired, so the audit and the rotation procedure can be reasoned about
including the ``token_id`` (12 hex, L-3/L-4).

The partial unique index ``ux_tokens_current`` enforces "at most one current token";
:meth:`GatewayTokenRepository.register` demotes the previous current row in the same
transaction so a rotation is atomic.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy import Connection, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from unsloth_remote.storage import faults
from unsloth_remote.storage.identifiers import require_token_id
from unsloth_remote.storage.models import gateway_tokens
from unsloth_remote.storage.records import GatewayTokenRecord
from unsloth_remote.storage.repositories.base import Repository

#: The three frozen token states (§3.4.3).
STATES: frozenset[str] = frozenset({"current", "previous", "retired"})

#: The two frozen token sources (never a third one; a value is never stored).
SOURCES: frozenset[str] = frozenset({"env", "secret_file"})


class GatewayTokenRepository(Repository):
    """Metadata for the gateway token generations."""

    async def register(
        self,
        token_id: str,
        *,
        generation: int,
        source: str,
        now: int,
        state: str = "current",
        note: str | None = None,
    ) -> GatewayTokenRecord:
        """Record a token generation (or re-state an existing one).

        Args:
            token_id: ``sha256(token)[:12]`` with the ``tok_`` prefix (never the token).
            generation: 1, 2, … — monotonic per product instance.
            source: ``env`` or ``secret_file``.
            now: epoch seconds recorded as ``issued_at``.
            state: ``current`` (default), ``previous`` or ``retired``.
            note: operator note; never a value.

        Returns:
            The stored row.

        Failure modes:
            * :class:`ValueError` for a malformed ``token_id`` or an unknown
              ``state``/``source``.
            * ``storage_constraint`` when the row cannot be written.
        """
        require_token_id(token_id)
        if state not in STATES:
            raise ValueError("state must be 'current', 'previous' or 'retired'")
        if source not in SOURCES:
            raise ValueError("source must be 'env' or 'secret_file'")

        def _op(conn: Connection) -> GatewayTokenRecord:
            if state == "current":
                conn.execute(
                    update(gateway_tokens)
                    .where(
                        gateway_tokens.c.state == "current",
                        gateway_tokens.c.token_id != token_id,
                    )
                    .values(state="previous")
                )
            try:
                conn.execute(
                    sqlite_insert(gateway_tokens)
                    .values(
                        token_id=token_id,
                        generation=generation,
                        state=state,
                        source=source,
                        issued_at=now,
                        retired_at=None if state != "retired" else now,
                        note=note,
                    )
                    .on_conflict_do_update(
                        index_elements=[gateway_tokens.c.token_id],
                        set_={
                            "generation": generation,
                            "state": state,
                            "source": source,
                            "note": note,
                        },
                    )
                )
            except IntegrityError as exc:
                raise faults.map_dbapi_error(exc, table="gateway_tokens") from None
            return self._require(conn, token_id)

        return await self._db.write(_op)

    async def retire(self, token_id: str, *, now: int) -> bool:
        """Mark a token generation retired and stamp ``retired_at`` (H-3).

        Args:
            token_id: the token id.
            now: epoch seconds.

        Returns:
            ``True`` when the row existed and was retired.
        """
        statement = (
            update(gateway_tokens)
            .where(gateway_tokens.c.token_id == token_id)
            .values(state="retired", retired_at=now)
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount == 1)

    async def current(self) -> GatewayTokenRecord | None:
        """Return the current token's metadata, or ``None``."""

        def _op(conn: Connection) -> GatewayTokenRecord | None:
            row = (
                conn.execute(select(gateway_tokens).where(gateway_tokens.c.state == "current"))
                .mappings()
                .first()
            )
            return None if row is None else GatewayTokenRecord.from_row(row)

        return await self._db.read(_op)

    async def get(self, token_id: str) -> GatewayTokenRecord | None:
        """Return one token generation's metadata, or ``None``."""
        require_token_id(token_id)

        def _op(conn: Connection) -> GatewayTokenRecord | None:
            row = (
                conn.execute(select(gateway_tokens).where(gateway_tokens.c.token_id == token_id))
                .mappings()
                .first()
            )
            return None if row is None else GatewayTokenRecord.from_row(row)

        return await self._db.read(_op)

    async def list_all(self) -> tuple[GatewayTokenRecord, ...]:
        """Return every token generation, oldest first."""

        def _op(conn: Connection) -> tuple[GatewayTokenRecord, ...]:
            rows = conn.execute(
                select(gateway_tokens).order_by(
                    gateway_tokens.c.generation, gateway_tokens.c.issued_at
                )
            ).mappings()
            return tuple(GatewayTokenRecord.from_row(row) for row in rows)

        return await self._db.read(_op)

    async def next_generation(self) -> int:
        """Return the generation number a new token should use (highest + 1)."""

        def _op(conn: Connection) -> int:
            highest = conn.execute(select(sa.func.max(gateway_tokens.c.generation))).scalar()
            return int(highest or 0) + 1

        return await self._db.read(_op)

    @staticmethod
    def _require(conn: Connection, token_id: str) -> GatewayTokenRecord:
        """Read a row that must exist."""
        row = (
            conn.execute(select(gateway_tokens).where(gateway_tokens.c.token_id == token_id))
            .mappings()
            .first()
        )
        if row is None:  # pragma: no cover - the upsert above just wrote it
            raise faults.constraint_violated(
                "a just-written token row disappeared", table="gateway_tokens"
            )
        return GatewayTokenRecord.from_row(row)


__all__ = ["SOURCES", "STATES", "GatewayTokenRepository"]
