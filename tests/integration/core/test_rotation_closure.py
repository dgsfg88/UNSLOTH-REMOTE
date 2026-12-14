"""P7-6 lifecycle closure: startup emergency revocation (``rotation_grace_s = 0``).

These tests start the real composition root over a temporary SQLite database with
only the Telegram transport faked, so no socket or Bot API is used. They prove that
startup revocation expires both pending approval and question records before the
runtime is ready, that an old card can no longer approve/answer anything, and record
the audit gap reported as P7-6 D-1 (strict xfail).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from core_support import START, build_settings, open_database
from pydantic import SecretStr

from unsloth_remote.config import Settings, StudioSettings, TelegramSettings
from unsloth_remote.lifecycle import LifecycleStep, Runtime
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import ApprovalState
from unsloth_remote.security import APPROVAL_EXPIRED, QUESTION_EXPIRED

pytestmark = pytest.mark.integration

OWNER_USER_ID = 111
OWNER_CHAT_ID = 222
STUDIO_KEY = "sk-unsloth-" + "a" * 32
TELEGRAM_TOKEN = "123456789:" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"


class _FakeTransport:
    """A ``TelegramTransport`` that records start/stop without polling."""

    def __init__(self) -> None:
        self.poller = "stopped"
        self.sender = None
        self.limiter = None

    async def start(self) -> None:
        self.poller = "running"

    async def stop(self) -> None:
        self.poller = "stopped"


def _rotation_settings(tmp_path: Path, *, grace_s: int) -> Settings:
    """Build settings with Telegram enabled (faked) so the services are wired."""
    base = build_settings(tmp_path, rotation_grace_s=grace_s)
    return base.model_copy(
        update={
            "studio": StudioSettings(api_key=SecretStr(STUDIO_KEY)),
            "telegram": TelegramSettings(
                enabled=True,
                bot_token=SecretStr(TELEGRAM_TOKEN),
                owner_user_id=OWNER_USER_ID,
                owner_chat_id=OWNER_CHAT_ID,
                allowed_user_ids=[OWNER_USER_ID],
            ),
        }
    )


async def _seed_pending(
    tmp_path: Path,
    settings: Settings,
    clock: ManualClock,
    ids: SequenceIdGenerator,
) -> tuple[str, str]:
    """Seed one pending approval and one pending question; return their ids."""
    database = await open_database(settings, clock, ids, cwd=tmp_path)
    try:
        approval = await database.approvals.create(
            action_fingerprint="f" * 64,
            action="Rotate the gateway token",
            summary="Emergency revocation must cancel this pending approval.",
            details=None,
            risk="high",
            owner_chat_id=OWNER_CHAT_ID,
            card_sha256="c" * 64,
            card_chars=60,
            now=clock.epoch(),
            ttl_s=900,
            replay_window_s=300,
            max_joiners=8,
        )
        assert approval.record is not None
        question = await database.questions.create(
            question="Continue the old run?",
            options=None,
            allow_free_text=True,
            owner_chat_id=OWNER_CHAT_ID,
            card_sha256="d" * 64,
            card_chars=40,
            now=clock.epoch(),
            ttl_s=900,
        )
        return approval.record.approval_id, question.question_id
    finally:
        await database.aclose(checkpoint=False)


async def test_startup_with_zero_grace_expires_both_kinds_and_old_cards_cannot_answer(
    tmp_path: Path,
) -> None:
    settings = _rotation_settings(tmp_path, grace_s=0)
    clock = ManualClock(START)
    ids = SequenceIdGenerator()
    approval_id, question_id = await _seed_pending(tmp_path, settings, clock, ids)
    transport = _FakeTransport()

    def telegram_factory(*_args: object, **_kwargs: object) -> _FakeTransport:
        return transport

    runtime = Runtime(
        settings,
        clock=clock,
        ids=ids,
        cwd=tmp_path,
        telegram_factory=telegram_factory,
    )
    await runtime.start()
    try:
        report = runtime.reconcile_report
        assert report is not None
        assert report.approvals_revoked == 1
        assert report.questions_revoked == 1
        assert runtime.steps.index(LifecycleStep.RECONCILE) < runtime.steps.index(
            LifecycleStep.TELEGRAM
        )
        database = runtime.db
        assert database is not None
        approval_row = await database.approvals.get_row(approval_id)
        question_row = await database.questions.get_row(question_id)
        assert approval_row is not None
        assert approval_row.state == "expired"
        assert approval_row.expired_reason == "token_rotated"
        assert approval_row.terminal_at == clock.epoch()
        assert question_row is not None
        assert question_row.state == "expired"
        assert question_row.expired_reason == "token_rotated"
        assert question_row.terminal_at == clock.epoch()
        assert await database.approvals.count_pending() == 0
        assert await database.questions.count_pending() == 0

        approvals = runtime.approval_service
        questions = runtime.question_service
        assert approvals is not None
        assert questions is not None
        assert await approvals.pending_count() == 0
        assert await questions.pending_count() == 0

        stale_decision = await approvals.decide(
            approval_id, decision="approved", decided_by=OWNER_USER_ID
        )
        assert stale_decision.state is ApprovalState.expired
        after_approval = await database.approvals.get_row(approval_id)
        assert after_approval is not None
        assert after_approval.state == "expired"
        assert after_approval.decided_by is None
        assert after_approval.decided_at is None

        stale_answer = await questions.answer(
            question_id,
            text="late answer",
            choice_index=None,
            choice_text=None,
            decided_by=OWNER_USER_ID,
        )
        assert stale_answer is None
        after_question = await database.questions.get_row(question_id)
        assert after_question is not None
        assert after_question.state == "expired"
        assert after_question.answer_text is None
        assert after_question.answered_at is None
    finally:
        await runtime.stop()


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P7-6 D-1: storage reconcile expires the rows before the services are built, so "
        "startup emergency revocation writes no per-record expiry audit rows "
        "(owner: architecture-engineer / security-engineer)"
    ),
)
async def test_startup_emergency_revocation_audits_each_expired_record_once(
    tmp_path: Path,
) -> None:
    settings = _rotation_settings(tmp_path, grace_s=0)
    clock = ManualClock(START)
    ids = SequenceIdGenerator()
    approval_id, question_id = await _seed_pending(tmp_path, settings, clock, ids)
    transport = _FakeTransport()

    def telegram_factory(*_args: object, **_kwargs: object) -> _FakeTransport:
        return transport

    runtime = Runtime(
        settings,
        clock=clock,
        ids=ids,
        cwd=tmp_path,
        telegram_factory=telegram_factory,
    )
    await runtime.start()
    try:
        database = runtime.db
        assert database is not None
        rows = await database.audit.pending_export(limit=1000)
        approval_expired = [
            row for row in rows if row.event == APPROVAL_EXPIRED and row.approval_id == approval_id
        ]
        question_expired = [
            row for row in rows if row.event == QUESTION_EXPIRED and row.question_id == question_id
        ]
        assert len(approval_expired) == 1
        assert len(question_expired) == 1
    finally:
        await runtime.stop()
