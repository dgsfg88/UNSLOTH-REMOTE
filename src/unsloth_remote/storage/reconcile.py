"""Startup reconciliation — the frozen repairs of §4.6.3, in the frozen order.

Every process-local structure is empty on start and the database is the only
authority, so this pass is the complete list of "the process died with work in
flight" repairs. It runs **after** migrations and the integrity check and **before**
the MCP listener answers anything but ``/healthz``, so no caller can observe a
half-reconciled state.

Frozen order and meaning (each row is one step, and the numbering is the contract):

1. approvals past their deadline → ``expired``/``timeout`` (§3.15 query 1);
2. revocation, only when the caller says so (``rotation_grace_s = 0``) →
   ``expired``/``token_rotated`` (§3.15 query 3, H-3);
3. cards whose commit never happened → ``expired``/``undeliverable`` (SR-25, TM-87);
4. queued notifications → ``failed`` with ``last_error_code = 'restart'`` (Q-4.6);
5. queued artifact sends → ``failed`` with the same code (§3.7.5);
6. the audit export backlog is re-queued oldest-first — there is nothing to write,
   the backlog *is* ``exported_at IS NULL``; the step only reports the size;
7. the events journal is pruned by TTL and row cap (Q-4.12);
8. ``media_files.ref_count`` is recomputed from the pending sends (MC-11);
9. the WAL checkpoint happens on **shutdown**, not here (§4.6.3 row 9).

Reconciliation never re-sends a Telegram message, never re-creates a card, never
revives a decided record and never deletes anything a human made a decision about
(SR-27, SR-40). It is idempotent: running it twice changes nothing the second time.

Questions follow the same rules as approvals, so steps 1 and 3 also expire due and
undeliverable **question** rows. That is the same frozen rule applied to the sibling
table, not an extra step: a question card nobody can answer must not stay
answerable either.

The caller audits the result (``app.started`` carries the counts; the P7-6a startup
revocation also returns the exact expired ids so the lifecycle can write one expiry
audit row per record) — storage has no audit sink of its own, because the audit
append must be able to fail the operation that owns it and reconciliation owns no
user-visible operation.
"""

from __future__ import annotations

from dataclasses import dataclass

from unsloth_remote.storage.database import Database
from unsloth_remote.storage.records import ReconciliationReport


@dataclass(frozen=True, slots=True)
class ReconcileOptions:
    """What the caller wants repaired, and the bounds it wants applied.

    Attributes:
        now: epoch seconds from the injected clock.
        revoke_pending: expire every pending record with
            ``expired_reason='token_rotated'`` (H-3, only when
            ``gateway.rotation_grace_s = 0``).
        events_ttl_s: ``events.journal_ttl_s``; ``0`` disables the TTL bound.
        events_max_rows: ``events.journal_max_rows``; ``0`` disables the row cap.
        close_retention_s: ``gateway.retention_s``; when set, records whose retention
            elapsed are closed as well (retention discloses nothing, H-1).
    """

    now: int
    revoke_pending: bool = False
    events_ttl_s: int = 86400
    events_max_rows: int = 200_000
    close_retention_s: int | None = None


@dataclass(frozen=True, slots=True)
class DetailedReconciliationReport(ReconciliationReport):
    """The §4.6.3 report plus the ids the startup revocation expired (P7-6a).

    Storage owns the revocation *transition* but has no audit sink, so the caller
    (``Runtime``) audits each expired record once the audit trail and event bus exist.
    ``ReconciliationReport`` stays the frozen carrier; this subtype carries the ids
    without changing any existing field or count.

    Attributes:
        revoked_approval_ids: ``apr_`` ids expired with ``token_rotated`` by step 2,
            ordered by the repository's pending query (created_at, id).
        revoked_question_ids: ``qst_`` ids expired with ``token_rotated`` by step 2,
            in the same order.

    Failure modes: none; it is a frozen value and performs no I/O.
    """

    revoked_approval_ids: tuple[str, ...] = ()
    revoked_question_ids: tuple[str, ...] = ()


async def reconcile(database: Database, options: ReconcileOptions) -> DetailedReconciliationReport:
    """Run the frozen startup repair pass and report the counts plus revoked ids.

    Args:
        database: the open database (migrations and integrity already done).
        options: the bounds and the revocation decision.

    Returns:
        A :class:`DetailedReconciliationReport` (a
        :class:`~unsloth_remote.storage.records.ReconciliationReport`) whose fields
        are the number of rows changed per step, whose ``revoked_*_ids`` tuples name
        every record expired by the ``token_rotated`` step for the caller's per-record
        audit, and whose ``steps`` tuple names the steps that ran, in order, for the
        audit row.

    Failure modes:
        * ``storage_busy`` / ``storage_unavailable`` when a step cannot run; the pass
          is then aborted and startup must not open the listener (a half-reconciled
          state is never served).
        * ``storage_corrupt`` if the file became unreadable between the integrity
          check and this pass.
    """
    now = options.now
    approvals_expired = await database.approvals.expire_due(now=now)
    questions_expired = await database.questions.expire_due(now=now)
    steps: list[str] = ["approvals.expire_due", "questions.expire_due"]
    if questions_expired:
        steps.append(f"questions.expired:{questions_expired}")

    approvals_revoked = 0
    questions_revoked = 0
    revoked_approval_ids: tuple[str, ...] = ()
    revoked_question_ids: tuple[str, ...] = ()
    if options.revoke_pending:
        # Step 1 already expired every due row, so these are exactly the pending rows
        # step 2 is about to expire with token_rotated. Capture the ids before the
        # update so the caller can audit each one (P7-6a); storage itself has no audit
        # sink and must not invent one.
        pending_approvals = await database.approvals.list_pending(now=now)
        pending_questions = await database.questions.list_pending(now=now)
        approvals_revoked = await database.approvals.expire_pending(now=now, reason="token_rotated")
        questions_revoked = await database.questions.expire_pending(now=now, reason="token_rotated")
        revoked_approval_ids = tuple(record.approval_id for record in pending_approvals)
        revoked_question_ids = tuple(record.question_id for record in pending_questions)
        steps.append("revocation")

    approvals_card_failed = await database.approvals.fail_unsent_cards(now=now)
    questions_card_failed = await database.questions.fail_unsent_cards(now=now)
    steps.append("cards.failed")

    notifications_failed = await database.notifications.fail_queued()
    steps.append("notifications.fail_queued")

    sends_failed = await database.media.fail_queued_sends()
    steps.append("sends.fail_queued")

    audit_requeued = await database.audit.count_pending_export()
    steps.append("audit.requeue")

    events_pruned = await database.events_journal.prune(
        now=now, ttl_s=options.events_ttl_s, max_rows=options.events_max_rows
    )
    steps.append("events.prune")

    media_refs_cleared = await database.media.reconcile_refs(now=now)
    steps.append("media.reconcile_refs")

    if options.close_retention_s is not None:
        await database.approvals.close_due(now=now, retention_s=options.close_retention_s)
        await database.questions.close_due(now=now, retention_s=options.close_retention_s)
        steps.append("retention.close")

    return DetailedReconciliationReport(
        approvals_expired=approvals_expired,
        approvals_revoked=approvals_revoked,
        questions_revoked=questions_revoked,
        approvals_card_failed=approvals_card_failed,
        questions_card_failed=questions_card_failed,
        notifications_failed=notifications_failed,
        sends_failed=sends_failed,
        audit_requeued=audit_requeued,
        events_pruned=events_pruned,
        media_refs_cleared=media_refs_cleared,
        steps=tuple(steps),
        revoked_approval_ids=revoked_approval_ids,
        revoked_question_ids=revoked_question_ids,
    )


__all__ = ["DetailedReconciliationReport", "ReconcileOptions", "reconcile"]
