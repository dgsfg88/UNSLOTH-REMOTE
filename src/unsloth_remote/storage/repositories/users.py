"""``users`` repository — a mirror of the configured allowlist (SR-10).

Configuration stays authoritative: this table exists for joins, for an owner-only
local block (never a Telegram ban) and for the audit. Storage therefore stores what
``security/allowlist`` tells it and never decides who is allowed.
"""

from __future__ import annotations

from sqlalchemy import Connection, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from unsloth_remote.storage.models import users
from unsloth_remote.storage.records import UserRecord
from unsloth_remote.storage.repositories.base import Repository

#: The two frozen roles (§4.6.2).
ROLES: frozenset[str] = frozenset({"owner", "allowlisted"})


class UserRepository(Repository):
    """Upsert, read and locally block Telegram users."""

    async def upsert(self, user_id: int, *, chat_id: int, role: str, now: int) -> UserRecord:
        """Insert a user or refresh ``chat_id``/``role``/``last_seen_at``.

        Args:
            user_id: Telegram user id (primary key).
            chat_id: the private chat id last seen for this user.
            role: ``owner`` or ``allowlisted`` (the table CHECK rejects anything else).
            now: epoch seconds.

        Returns:
            The row after the upsert.

        Failure modes:
            * :class:`ValueError` for a role outside the frozen pair.
            * ``storage_constraint`` when the CHECK or the primary key rejects the row.
        """
        if role not in ROLES:
            raise ValueError("role must be 'owner' or 'allowlisted'")

        def _op(conn: Connection) -> UserRecord:
            conn.execute(
                sqlite_insert(users)
                .values(
                    user_id=user_id,
                    chat_id=chat_id,
                    role=role,
                    first_seen_at=now,
                    last_seen_at=now,
                    is_blocked=0,
                    schema_version=self._schema_version,
                )
                .on_conflict_do_update(
                    index_elements=[users.c.user_id],
                    set_={
                        "chat_id": chat_id,
                        "role": role,
                        "last_seen_at": now,
                    },
                )
            )
            record = self._read(conn, user_id)
            if record is None:  # pragma: no cover - the upsert above just wrote it
                raise RuntimeError("user row disappeared after upsert")
            return record

        return await self._db.write(_op)

    async def get(self, user_id: int) -> UserRecord | None:
        """Return one user, or ``None`` when unknown."""

        def _op(conn: Connection) -> UserRecord | None:
            return self._read(conn, user_id)

        return await self._db.read(_op)

    async def touch(self, user_id: int, *, now: int, chat_id: int | None = None) -> bool:
        """Update ``last_seen_at`` (and optionally ``chat_id``) for a known user.

        Args:
            user_id: Telegram user id.
            now: epoch seconds.
            chat_id: optional new chat id.

        Returns:
            ``True`` when the row exists and was updated.
        """
        values: dict[str, object] = {"last_seen_at": now}
        if chat_id is not None:
            values["chat_id"] = chat_id
        statement = update(users).where(users.c.user_id == user_id).values(**values)
        return await self._db.write(lambda conn: conn.execute(statement).rowcount == 1)

    async def set_blocked(self, user_id: int, *, blocked: bool, now: int) -> bool:
        """Set the local block flag; this is never a Telegram-side ban.

        Args:
            user_id: Telegram user id.
            blocked: the new flag.
            now: epoch seconds, recorded as ``last_seen_at``.

        Returns:
            ``True`` when the row exists and was updated.
        """
        statement = (
            update(users)
            .where(users.c.user_id == user_id)
            .values(is_blocked=1 if blocked else 0, last_seen_at=now)
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount == 1)

    async def list_users(self) -> tuple[UserRecord, ...]:
        """Return every mirrored user, ordered by ``user_id``."""

        def _op(conn: Connection) -> tuple[UserRecord, ...]:
            rows = conn.execute(select(users).order_by(users.c.user_id)).mappings()
            return tuple(UserRecord.from_row(row) for row in rows)

        return await self._db.read(_op)

    @staticmethod
    def _read(conn: Connection, user_id: int) -> UserRecord | None:
        """Read one row inside the current transaction."""
        row = conn.execute(select(users).where(users.c.user_id == user_id)).mappings().first()
        return None if row is None else UserRecord.from_row(row)


__all__ = ["ROLES", "UserRepository"]
