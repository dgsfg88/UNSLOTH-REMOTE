"""``gateway_approvals`` repository — the §3.9 state machine on top of SQLite.

Invariants this module owns (all frozen):

* **Atomic transitions only.** Every state change is a single guarded
  ``UPDATE … WHERE`` and ``rowcount`` is the only authority (§3.15). There is no
  read-then-write path, so a double tap, a retry and a racing expiry cannot produce
  two decisions.
* **One pending record per fingerprint** — enforced by the partial unique index
  ``ux_approvals_pending_fp``; a second ``request_approval`` for the same
  fingerprint **joins** the existing record (``join_count`` + 1, capped by
  ``gateway.max_joiners_per_approval``) or **replays** a recent **decided** record
  (``approved``/``denied`` only — an ``expired`` row never replays, §3.7.2,
  TM-37A); it never creates a second card (§3.9 rules 1 and 6, §3.13).
* **One window, one meaning (H-1).** Resolvability is always computed from
  ``terminal_at + replay_window_s`` — never from ``created_at`` and never from
  retention. A retained (``closed``) row answers "unknown", so retention discloses
  nothing.
* **Monotonic expiry.** ``expires_at <= now`` can never return to ``pending``, so a
  backwards clock jump cannot resurrect a record (§3.15).
* **At-most-once delivery marking.** ``delivered_at`` is set by a guarded update;
  ``rowcount = 1`` means this call is the first report (§3.15).
"""

from __future__ import annotations

from typing import Final

import sqlalchemy as sa
from sqlalchemy import Connection, select, update
from sqlalchemy.exc import IntegrityError

from unsloth_remote.ports import IdKind
from unsloth_remote.storage import faults
from unsloth_remote.storage.identifiers import require_short_id
from unsloth_remote.storage.models import gateway_approvals
from unsloth_remote.storage.records import (
    ADMISSION_CREATED,
    ADMISSION_JOINED,
    ADMISSION_REFUSED,
    ADMISSION_REPLAYED,
    Admission,
    ApprovalRecord,
    DecisionOutcome,
    DeliveryMark,
)
from unsloth_remote.storage.repositories.base import Repository

#: The two decisions an owner can make (§3.9).
DECISIONS: Final[frozenset[str]] = frozenset({"approved", "denied"})

#: The two terminal states a decision produces; used by the replay query.
_DECIDED_STATES: Final[tuple[str, ...]] = ("approved", "denied")

#: States a resolvability query may report (§3.9 table).
_RESOLVABLE_STATES: Final[tuple[str, ...]] = ("approved", "denied", "expired")


class ApprovalRepository(Repository):
    """Persistence and atomic transitions for approval records."""

    async def create(
        self,
        *,
        action_fingerprint: str,
        action: str,
        summary: str,
        details: str | None,
        risk: str,
        owner_chat_id: int,
        card_sha256: str,
        card_chars: int,
        now: int,
        ttl_s: int,
        replay_window_s: int,
        max_joiners: int,
        task_id: str | None = None,
        mcp_session_id: str | None = None,
        approval_id: str | None = None,
        card_state: str = "sent",
    ) -> Admission:
        """Create, join or replay the record for one fingerprint (§3.9 rule 1).

        Args:
            action_fingerprint: sha256 hex of the canonical ``{action,summary,details,
                risk}``. It is the binding: display equals fingerprint (§3.16).
            action: the rendered action text, stored so a replay is byte-identical.
            summary: the rendered summary text.
            details: the rendered details, or ``None``.
            risk: ``low``/``medium``/``high`` as declared by the agent (the CHECK
                constraint rejects anything else).
            owner_chat_id: the Telegram chat that will show the card (§3.12).
            card_sha256: digest of the rendered card; the text itself is never stored.
            card_chars: rendered card length, <= ``gateway.card_max_chars`` at insert.
            now: epoch seconds from the injected clock.
            ttl_s: ``gateway.approval_ttl_s`` — the new record's lifetime.
            replay_window_s: ``gateway.approval_replay_window_s``, anchored on
                ``terminal_at``.
            max_joiners: ``gateway.max_joiners_per_approval``; a joiner beyond it is
                refused with ``rate_limited`` and nothing changes.
            task_id: display/dedupe hint only, never a key (§3.12).
            mcp_session_id: audit correlation only.
            approval_id: the id minted by ``mcp`` before rendering the card. When
                ``None`` one is minted through the injected generator.
            card_state: ``sent`` (default) or ``failed``.

        Returns:
            An :class:`Admission` whose ``outcome`` is ``created``, ``joined``,
            ``replayed`` or ``refused``. Nothing is written when the outcome is
            ``replayed`` or ``refused``.

        Failure modes:
            * ``storage_constraint`` on an invalid enum, a duplicate
              ``approval_id`` or a second pending row for the fingerprint (should be
              impossible under the single writer).
            * :class:`ValueError` for a malformed supplied ``approval_id`` or
              ``card_state`` (a programming error, §4.2.1).
        """
        if card_state not in ("sent", "failed"):
            raise ValueError("card_state must be 'sent' or 'failed'")
        if approval_id is not None:
            require_short_id(approval_id, field="approval_id")
        expires_at = now + ttl_s
        new_id = approval_id if approval_id is not None else self._new_id(IdKind.APPROVAL)

        def _op(conn: Connection) -> Admission:
            existing = self._pending_for_fingerprint(conn, action_fingerprint)
            if existing is not None:
                if existing.expires_at > now:
                    if existing.join_count + 1 > max_joiners:
                        return Admission(
                            ADMISSION_REFUSED, existing, existing.join_count, "rate_limited"
                        )
                    applied = conn.execute(
                        update(gateway_approvals)
                        .where(
                            gateway_approvals.c.approval_id == existing.approval_id,
                            gateway_approvals.c.state == "pending",
                        )
                        .values(join_count=gateway_approvals.c.join_count + 1)
                    ).rowcount
                    if applied == 1:
                        fresh = self._require(conn, existing.approval_id)
                        return Admission(ADMISSION_JOINED, fresh, fresh.join_count)
                else:
                    # Fail closed first, so the expired row can never be joined and the
                    # partial unique index stays free for the new record.
                    self._expire_one(conn, existing.approval_id, now, "timeout")

            replayed = self._recent_terminal(
                conn, action_fingerprint, now=now, replay_window_s=replay_window_s
            )
            if replayed is not None:
                return Admission(ADMISSION_REPLAYED, replayed, replayed.join_count)

            try:
                conn.execute(
                    sa.insert(gateway_approvals).values(
                        approval_id=new_id,
                        action_fingerprint=action_fingerprint,
                        action=action,
                        summary=summary,
                        details=details,
                        risk=risk,
                        task_id=task_id,
                        mcp_session_id=mcp_session_id,
                        owner_chat_id=owner_chat_id,
                        card_sha256=card_sha256,
                        card_chars=card_chars,
                        card_state=card_state,
                        telegram_message_id=None,
                        state="pending",
                        created_at=now,
                        expires_at=expires_at,
                        terminal_at=None,
                        decided_at=None,
                        decided_by=None,
                        reason=None,
                        expired_reason=None,
                        delivered_at=None,
                        delivery_count=0,
                        join_count=0,
                        closed_at=None,
                        schema_version=self._schema_version,
                    )
                )
            except IntegrityError as exc:
                raise faults.map_dbapi_error(exc, table="gateway_approvals") from None
            return Admission(ADMISSION_CREATED, self._require(conn, new_id), 0)

        return await self._db.write(_op)

    async def get(
        self, approval_id: str, *, now: int, replay_window_s: int
    ) -> ApprovalRecord | None:
        """Return the record only while it is resolvable, expiring lazily (H-1).

        §3.9 rule 3 says expiry happens "lazily on every read plus a 30 s sweeper",
        so this read runs inside a write transaction: a ``pending`` row whose
        ``expires_at`` has passed is expired first (``timeout``,
        ``terminal_at = expires_at``) and then reported as ``expired`` inside its
        window. That is what makes a just-expired record answer ``expired`` instead
        of ``unknown_approval``.

        Args:
            approval_id: the record id.
            now: epoch seconds.
            replay_window_s: the resolvability window, anchored on ``terminal_at``.

        Returns:
            The record when it is ``pending`` and unexpired, or terminal inside its
            window; ``None`` for an unknown, ``closed`` or out-of-window id. The
            caller maps ``None`` to ``unknown_approval`` (§3.14.2).

        Failure modes: mapped storage errors only.
        """

        def _op(conn: Connection) -> ApprovalRecord | None:
            record = self._read(conn, approval_id)
            if record is None:
                return None
            if record.state == "pending" and record.expires_at <= now:
                self._expire_one(conn, approval_id, now, "timeout")
                record = self._read(conn, approval_id)
                if record is None:  # pragma: no cover - a just-read row vanished
                    return None
            if record.state == "pending":
                return record
            if (
                record.state in _RESOLVABLE_STATES
                and record.terminal_at is not None
                and record.terminal_at + replay_window_s >= now
            ):
                return record
            return None

        return await self._db.write(_op)

    async def get_row(self, approval_id: str) -> ApprovalRecord | None:
        """Return the row in any state, for audit and support only.

        Args:
            approval_id: the record id.

        Returns:
            The record regardless of state, or ``None``. Callers must not treat this
            as a resolvability answer (retention discloses nothing, H-1).
        """

        def _op(conn: Connection) -> ApprovalRecord | None:
            row = (
                conn.execute(
                    select(gateway_approvals).where(gateway_approvals.c.approval_id == approval_id)
                )
                .mappings()
                .first()
            )
            return None if row is None else ApprovalRecord.from_row(row)

        return await self._db.read(_op)

    async def decide(
        self,
        approval_id: str,
        *,
        decision: str,
        decided_by: int,
        now: int,
        reason: str | None = None,
    ) -> DecisionOutcome:
        """Apply an owner decision with the frozen guarded update (§3.9 rule 2).

        Args:
            approval_id: the record id.
            decision: ``approved`` or ``denied``.
            decided_by: the owner's Telegram user id; mandatory on any decision (M-9).
            now: epoch seconds.
            reason: an optional capped, sanitised reason.

        Returns:
            A :class:`DecisionOutcome`. ``applied`` is ``True`` only when this call
            won the guard; ``False`` means a first tap or an expiry already won and
            nothing changed (double-click safety).

        Failure modes:
            * :class:`ValueError` for a decision outside the §3.9 vocabulary or a
              missing ``decided_by``.
            * mapped storage errors only.
        """
        if decision not in DECISIONS:
            raise ValueError("decision must be 'approved' or 'denied'")
        if decided_by <= 0:
            raise ValueError("decided_by is mandatory on a decision (M-9)")

        def _op(conn: Connection) -> DecisionOutcome:
            previous = self._state_of(conn, approval_id)
            applied = conn.execute(
                update(gateway_approvals)
                .where(
                    gateway_approvals.c.approval_id == approval_id,
                    gateway_approvals.c.state == "pending",
                    gateway_approvals.c.expires_at > now,
                )
                .values(
                    state=decision,
                    decided_at=now,
                    terminal_at=now,
                    decided_by=decided_by,
                    reason=reason,
                )
            ).rowcount
            if applied == 0:
                # Lazy expiry on read (§3.9 rule 3): a tap on a record past its
                # deadline must see "expired", never a still-answerable pending row.
                self._expire_one(conn, approval_id, now, "timeout")
            record = self._read(conn, approval_id)
            return DecisionOutcome(applied=applied == 1, record=record, previous_state=previous)

        return await self._db.write(_op)

    async def expire_due(self, *, now: int) -> int:
        """Expire every pending record whose deadline has passed (§3.15 query 1).

        ``terminal_at`` is set to ``expires_at`` (not ``now``) so the resolvability
        window stays anchored on the deadline, which keeps expiry monotonic.

        Args:
            now: epoch seconds.

        Returns:
            Number of rows expired.
        """
        statement = (
            update(gateway_approvals)
            .where(
                gateway_approvals.c.state == "pending",
                gateway_approvals.c.expires_at <= now,
            )
            .values(
                state="expired",
                expired_reason="timeout",
                terminal_at=gateway_approvals.c.expires_at,
            )
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount)

    async def expire_pending(self, *, now: int, reason: str) -> int:
        """Expire every pending record with an explicit reason (§3.9 rule 5, H-3).

        Args:
            now: epoch seconds, recorded as ``terminal_at``.
            reason: ``undeliverable`` or ``token_rotated``.

        Returns:
            Number of rows expired.

        Failure modes:
            * :class:`ValueError` for a reason outside the frozen enum.
        """
        if reason not in ("undeliverable", "token_rotated"):
            raise ValueError("expired_reason must be 'undeliverable' or 'token_rotated'")
        statement = (
            update(gateway_approvals)
            .where(gateway_approvals.c.state == "pending")
            .values(state="expired", expired_reason=reason, terminal_at=now)
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount)

    async def fail_unsent_cards(self, *, now: int) -> int:
        """Expire pending records whose card commit never happened (SR-25, TM-87).

        A record with ``card_state = 'failed'`` is one nobody can resolve, so it must
        not keep looking answerable (§4.6.3 row 3).

        Args:
            now: epoch seconds, recorded as ``terminal_at``.

        Returns:
            Number of rows expired with ``expired_reason = 'undeliverable'``.
        """
        statement = (
            update(gateway_approvals)
            .where(
                gateway_approvals.c.state == "pending",
                gateway_approvals.c.card_state == "failed",
            )
            .values(state="expired", expired_reason="undeliverable", terminal_at=now)
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount)

    async def attach_card(self, approval_id: str, *, telegram_message_id: int) -> bool:
        """Record the Telegram message id of a sent card.

        Args:
            approval_id: the record id.
            telegram_message_id: the message id captured after the send.

        Returns:
            ``True`` when this call stored the id, ``False`` when the record is
            unknown or already carries one (a card is never re-sent, §3.15).
        """

        def _op(conn: Connection) -> bool:
            applied = conn.execute(
                update(gateway_approvals)
                .where(
                    gateway_approvals.c.approval_id == approval_id,
                    gateway_approvals.c.telegram_message_id.is_(None),
                )
                .values(telegram_message_id=telegram_message_id)
            ).rowcount
            return applied == 1

        return await self._db.write(_op)

    async def mark_card_failed(self, approval_id: str, *, now: int) -> bool:
        """Record that the card commit failed and fail closed (TM-87).

        Args:
            approval_id: the record id.
            now: epoch seconds, recorded as ``terminal_at``.

        Returns:
            ``True`` when a pending record was expired this way, ``False`` when the
            record is unknown or no longer pending.
        """

        def _op(conn: Connection) -> bool:
            applied = conn.execute(
                update(gateway_approvals)
                .where(
                    gateway_approvals.c.approval_id == approval_id,
                    gateway_approvals.c.state == "pending",
                )
                .values(
                    card_state="failed",
                    state="expired",
                    expired_reason="undeliverable",
                    terminal_at=now,
                )
            ).rowcount
            return applied == 1

        return await self._db.write(_op)

    async def mark_delivered(self, approval_id: str, *, now: int) -> DeliveryMark:
        """Mark a report delivered at most once and count every report (§3.9 rule 4).

        Args:
            approval_id: the record id.
            now: epoch seconds stored in ``delivered_at`` the first time.

        Returns:
            A :class:`DeliveryMark`: ``first`` is ``True`` only for the call that set
            ``delivered_at`` (guarded update, ``rowcount = 1``); ``known`` is
            ``False`` when the id does not exist. ``delivery_count`` is incremented
            on every report so a fan-out is reconstructable (L-6).
        """

        def _op(conn: Connection) -> DeliveryMark:
            if self._state_of(conn, approval_id) is None:
                return DeliveryMark(first=False, known=False)
            first = conn.execute(
                update(gateway_approvals)
                .where(
                    gateway_approvals.c.approval_id == approval_id,
                    gateway_approvals.c.delivered_at.is_(None),
                )
                .values(delivered_at=now)
            ).rowcount
            conn.execute(
                update(gateway_approvals)
                .where(gateway_approvals.c.approval_id == approval_id)
                .values(delivery_count=gateway_approvals.c.delivery_count + 1)
            )
            return DeliveryMark(first=first == 1, known=True)

        return await self._db.write(_op)

    async def close_due(self, *, now: int, retention_s: int) -> int:
        """Close retained records whose retention has elapsed (§3.9 rule 7).

        Args:
            now: epoch seconds.
            retention_s: ``gateway.retention_s``; the window starts at
                ``terminal_at``.

        Returns:
            Number of rows closed. Closing never discloses anything: a closed row
            answers ``unknown_approval`` (H-1).
        """
        statement = (
            update(gateway_approvals)
            .where(
                gateway_approvals.c.state.in_(_RESOLVABLE_STATES),
                gateway_approvals.c.terminal_at.is_not(None),
                gateway_approvals.c.terminal_at + retention_s <= now,
            )
            .values(state="closed", closed_at=now)
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount)

    async def list_pending(self, *, now: int) -> tuple[ApprovalRecord, ...]:
        """List the pending, unexpired records a restart must re-arm (§3.15 query 2).

        Args:
            now: epoch seconds.

        Returns:
            The records ordered by ``created_at`` then ``approval_id``. A card is
            never re-sent for them; only an in-memory waiter is created.
        """

        def _op(conn: Connection) -> tuple[ApprovalRecord, ...]:
            rows = conn.execute(
                select(gateway_approvals)
                .where(
                    gateway_approvals.c.state == "pending",
                    gateway_approvals.c.expires_at > now,
                )
                .order_by(gateway_approvals.c.created_at, gateway_approvals.c.approval_id)
            ).mappings()
            return tuple(ApprovalRecord.from_row(row) for row in rows)

        return await self._db.read(_op)

    async def count_pending(self) -> int:
        """Return the number of pending records (§3.13 pending cap)."""

        def _op(conn: Connection) -> int:
            return int(
                conn.execute(
                    select(sa.func.count())
                    .select_from(gateway_approvals)
                    .where(gateway_approvals.c.state == "pending")
                ).scalar()
                or 0
            )

        return await self._db.read(_op)

    async def count_created_since(self, since: int) -> int:
        """Count records created at or after ``since`` (§3.13 hourly card cap, M-2).

        Args:
            since: inclusive lower bound on ``created_at`` in epoch seconds.

        Returns:
            The count, derived from durable state so a crash loop cannot reset the
            fatigue guard (Q-4.11).
        """

        def _op(conn: Connection) -> int:
            return int(
                conn.execute(
                    select(sa.func.count())
                    .select_from(gateway_approvals)
                    .where(gateway_approvals.c.created_at >= since)
                ).scalar()
                or 0
            )

        return await self._db.read(_op)

    # ------------------------------------------------------------------ #
    # Internal helpers (always inside the caller's transaction)
    # ------------------------------------------------------------------ #

    @staticmethod
    def _read(conn: Connection, approval_id: str) -> ApprovalRecord | None:
        """Read one row inside the current transaction."""
        row = (
            conn.execute(
                select(gateway_approvals).where(gateway_approvals.c.approval_id == approval_id)
            )
            .mappings()
            .first()
        )
        return None if row is None else ApprovalRecord.from_row(row)

    def _require(self, conn: Connection, approval_id: str) -> ApprovalRecord:
        """Read one row that must exist (a programming error otherwise)."""
        record = self._read(conn, approval_id)
        if record is None:
            raise faults.constraint_violated(
                "a just-written approval row disappeared", table="gateway_approvals"
            )
        return record

    def _state_of(self, conn: Connection, approval_id: str) -> str | None:
        """Return the current ``state`` of a row, or ``None`` when unknown."""
        return conn.execute(
            select(gateway_approvals.c.state).where(gateway_approvals.c.approval_id == approval_id)
        ).scalar()

    def _pending_for_fingerprint(
        self, conn: Connection, action_fingerprint: str
    ) -> ApprovalRecord | None:
        """Return the pending record for a fingerprint, if any (unique by index)."""
        row = (
            conn.execute(
                select(gateway_approvals).where(
                    gateway_approvals.c.action_fingerprint == action_fingerprint,
                    gateway_approvals.c.state == "pending",
                )
            )
            .mappings()
            .first()
        )
        return None if row is None else ApprovalRecord.from_row(row)

    def _recent_terminal(
        self,
        conn: Connection,
        action_fingerprint: str,
        *,
        now: int,
        replay_window_s: int,
    ) -> ApprovalRecord | None:
        """Return a **decided** record for the fingerprint inside its window (H-1).

        Only ``approved``/``denied`` rows satisfy replay (§3.7.2 fingerprint-reuse
        table, TM-37A). An ``expired`` row (``timeout``, ``undeliverable`` or
        ``token_rotated``, any age) is history, never a reusable grant: the admission
        path must mint a new ``approval_id`` and send a new card instead.
        """
        row = (
            conn.execute(
                select(gateway_approvals)
                .where(
                    gateway_approvals.c.action_fingerprint == action_fingerprint,
                    gateway_approvals.c.state.in_(_DECIDED_STATES),
                    gateway_approvals.c.terminal_at.is_not(None),
                    gateway_approvals.c.terminal_at + replay_window_s >= now,
                )
                .order_by(gateway_approvals.c.terminal_at.desc())
                .limit(1)
            )
            .mappings()
            .first()
        )
        return None if row is None else ApprovalRecord.from_row(row)

    def _expire_one(self, conn: Connection, approval_id: str, now: int, reason: str) -> int:
        """Expire one record lazily on read (§3.9 rule 3).

        Args:
            conn: connection inside the write transaction.
            approval_id: the record id.
            now: epoch seconds; the guard is ``expires_at <= now`` so an unexpired
                record can never be expired by this path.
            reason: the frozen ``expired_reason`` value.

        Returns:
            ``rowcount`` of the guarded update (0 when it was already terminal).
        """
        return conn.execute(
            update(gateway_approvals)
            .where(
                gateway_approvals.c.approval_id == approval_id,
                gateway_approvals.c.state == "pending",
                gateway_approvals.c.expires_at <= now,
            )
            .values(
                state="expired",
                expired_reason=reason,
                terminal_at=gateway_approvals.c.expires_at,
            )
        ).rowcount


__all__ = ["DECISIONS", "ApprovalRepository"]
