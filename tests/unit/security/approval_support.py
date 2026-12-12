"""Shared fixtures for the P7-2 approval/question tests.

Everything here is a fixture: a frozen clock, a deterministic id generator, a real
temporary SQLite database and a fake card sender. There is no Telegram client, no
network, no real token and no real media — the services are exercised against the same
storage stack the composition root uses, which is the point of the task.

Imported by ``tests/unit/security`` and (through its ``conftest.py``) by
``tests/integration/security`` so both suites drive the same fakes.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

import pytest

from unsloth_remote.config import (
    AppSettings,
    DatabaseSettings,
    GatewaySettings,
    Settings,
)
from unsloth_remote.events.latch import SingleResolutionLatch
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import (
    ApprovalRequest,
    CardReceipt,
    Origin,
    QuestionRequest,
)
from unsloth_remote.security import (
    ApprovalDraft,
    ApprovalService,
    AuditTrail,
    QuestionDraft,
    QuestionService,
    card_digest,
)
from unsloth_remote.storage import ApprovalRecord, Database, QuestionRecord

#: Fixed instant every test starts from (2026-12-12 12:00:00 UTC).
START: Final[datetime] = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

#: The owner identity used by every fixture (§3.12 single-owner product).
OWNER_USER_ID: Final[int] = 111
OWNER_CHAT_ID: Final[int] = 222

#: A string that must never appear in an audit row or a log record: it stands in for the
#: card/action/answer body (no bodies, §3.16).
BODY_MARKER: Final[str] = "BODY-MARKER-do-not-audit-9f3c"

#: The frozen replay window default (M-1), restated so a test reads without settings.
REPLAY_WINDOW_S: Final[int] = 300


class FakeCardSender:
    """A deterministic ``CardSender`` (P7-3 will provide the Telegram one).

    Attributes:
        presented: every request the service asked to send, in order.
        cancelled: ``(record_id, reason)`` pairs from ``cancel``.
        fail: when ``True`` every ``present`` fails (the fail-closed path).
        raise_on_present: when ``True`` ``present`` raises instead of returning.
    """

    def __init__(
        self, *, message_id_start: int = 500, fail: bool = False, raise_on_present: bool = False
    ) -> None:
        self.presented: list[ApprovalRequest | QuestionRequest] = []
        self.cancelled: list[tuple[str, str]] = []
        self.fail = fail
        self.raise_on_present = raise_on_present
        self._next_message_id = message_id_start

    async def present(self, request: ApprovalRequest | QuestionRequest) -> CardReceipt:
        """Record the request and return the next message id (or a failure)."""
        if self.raise_on_present:
            raise RuntimeError("transport exploded")
        if self.fail:
            return CardReceipt(
                ok=False, telegram_message_id=None, error_code="telegram_unavailable"
            )
        self.presented.append(request)
        self._next_message_id += 1
        return CardReceipt(ok=True, telegram_message_id=self._next_message_id, error_code=None)

    async def cancel(self, record_id: str, reason: str) -> None:
        """Record a best-effort withdrawal."""
        self.cancelled.append((record_id, reason))

    @property
    def sent_ids(self) -> tuple[str, ...]:
        """The record ids of every card that was actually sent."""
        return tuple(
            request.approval_id if isinstance(request, ApprovalRequest) else request.question_id
            for request in self.presented
        )


def build_settings(tmp_path: Path) -> Settings:
    """Build an immutable settings snapshot rooted at ``tmp_path`` (no backups)."""
    data_dir = tmp_path / "data"
    return Settings(
        app=AppSettings(
            data_dir=data_dir,
            log_dir=tmp_path / "logs",
            secrets_dir=tmp_path / "secrets",
        ),
        database=DatabaseSettings(
            path=data_dir / "unsloth_remote.db",
            backup_on_start=False,
            integrity_check="quick",
        ),
    )


async def open_database(
    settings: Settings, clock: ManualClock, ids: SequenceIdGenerator
) -> Database:
    """Open (create, migrate) the temporary database the services will use."""
    return await Database.open(settings, clock=clock, ids=ids)


def make_origin(*, module: str = "mcp", token_id: str = "tok_0123456789ab") -> Origin:
    """Build one trigger origin (§4.2.3). The token *id* only, never a token."""
    return Origin(
        module=module, corr_id="corr_0123456789abcdef", received_at=START, token_id=token_id
    )


def approval_draft(
    *,
    approval_id: str = "apr_00000000000000a1",
    action: str = "Delete 3 old checkpoints",
    summary: str = f"Remove the three oldest checkpoints. {BODY_MARKER}",
    details: str | None = None,
    risk: str = "medium",
    ttl_s: int = 900,
    fingerprint: str = "f" * 64,
    now: datetime = START,
    origin: Origin | None = None,
    card_text: str | None = None,
) -> ApprovalDraft:
    """Build one approval draft with a synthetic, body-marked card."""
    from unsloth_remote.ports import RiskLevel

    card = (
        card_text
        if card_text is not None
        else (
            "Studio agent request via Unsloth Remote\n"
            f"Action: {action}\n"
            f"{summary}\n"
            "This approves only the text above. Nothing else is authorised.\n"
            f"approval_id {approval_id}"
        )
    )
    return ApprovalDraft(
        approval_id=approval_id,
        owner_chat_id=OWNER_CHAT_ID,
        action=action,
        summary=summary,
        details=details,
        risk=RiskLevel(risk),
        action_fingerprint=fingerprint,
        card_text=card,
        card_sha256=card_digest(card),
        expires_at=now + timedelta(seconds=ttl_s),
        origin=origin if origin is not None else make_origin(),
    )


def question_draft(
    *,
    question_id: str = "qst_00000000000000b1",
    question: str = f"Which dataset should I use? {BODY_MARKER}",
    options: tuple[str, ...] | None = ("train-a", "train-b"),
    allow_free_text: bool = False,
    ttl_s: int = 900,
    now: datetime = START,
    origin: Origin | None = None,
) -> QuestionDraft:
    """Build one question draft with a synthetic, body-marked card."""
    card = (
        "Studio agent request via Unsloth Remote\n"
        f"{question}\n"
        "This approves only the text above.\n"
        f"question_id {question_id}"
    )
    return QuestionDraft(
        question_id=question_id,
        owner_chat_id=OWNER_CHAT_ID,
        question=question,
        options=options,
        allow_free_text=allow_free_text,
        card_text=card,
        card_sha256=card_digest(card),
        expires_at=now + timedelta(seconds=ttl_s),
        origin=origin if origin is not None else make_origin(),
    )


class Harness:
    """The wired collaborators of one test: database, clock, latch, sender, services."""

    def __init__(
        self,
        *,
        database: Database,
        clock: ManualClock,
        ids: SequenceIdGenerator,
        cards: FakeCardSender,
        settings: Settings,
    ) -> None:
        self.database = database
        self.clock = clock
        self.ids = ids
        self.cards = cards
        self.settings = settings
        self.latch = SingleResolutionLatch(clock=clock)
        self.audit = AuditTrail(database=database, sink=database.audit)
        self.approvals = ApprovalService(
            database=database,
            latch=self.latch,
            cards=cards,
            audit=self.audit,
            settings=settings.gateway,
            owner_user_id=OWNER_USER_ID,
        )
        self.questions = QuestionService(
            database=database,
            latch=self.latch,
            cards=cards,
            audit=self.audit,
            settings=settings.gateway,
            owner_user_id=OWNER_USER_ID,
        )

    async def audit_rows(self) -> tuple[object, ...]:
        """Return every audit row written so far (all are still unexported)."""
        return await self.database.audit.pending_export(limit=1000)

    async def close(self) -> None:
        """Close the database (checkpoint is irrelevant for a temp file)."""
        await self.database.aclose(checkpoint=False)

    def deadline(self, seconds: float) -> float:
        """Return a monotonic deadline relative to the frozen clock."""
        return self.clock.monotonic() + seconds


def gateway_settings() -> GatewaySettings:
    """The frozen gateway defaults (replay window 300 s, joiners 8, card 3500)."""
    return GatewaySettings()


def approval_record(**overrides: object) -> ApprovalRecord:
    """Build a synthetic ``gateway_approvals`` row for the pure predicate tests."""
    base: dict[str, object] = {
        "approval_id": "apr_00000000000000a1",
        "action_fingerprint": "f" * 64,
        "action": "Delete 3 old checkpoints",
        "summary": "Remove the three oldest checkpoints.",
        "details": None,
        "risk": "medium",
        "task_id": None,
        "mcp_session_id": None,
        "owner_chat_id": OWNER_CHAT_ID,
        "card_sha256": "c" * 64,
        "card_chars": 120,
        "card_state": "sent",
        "telegram_message_id": 501,
        "state": "pending",
        "created_at": int(START.timestamp()),
        "expires_at": int(START.timestamp()) + 900,
        "terminal_at": None,
        "decided_at": None,
        "decided_by": None,
        "reason": None,
        "expired_reason": None,
        "delivered_at": None,
        "delivery_count": 0,
        "join_count": 0,
        "closed_at": None,
        "schema_version": 1,
    }
    base.update(overrides)
    return ApprovalRecord(**base)  # type: ignore[arg-type]


def question_record(**overrides: object) -> QuestionRecord:
    """Build a synthetic ``gateway_questions`` row for the pure predicate tests."""
    base: dict[str, object] = {
        "question_id": "qst_00000000000000b1",
        "question": "Which dataset should I use?",
        "question_sha256": "d" * 64,
        "question_chars": 40,
        "options_json": None,
        "allow_free_text": True,
        "owner_chat_id": OWNER_CHAT_ID,
        "mcp_session_id": None,
        "task_id": None,
        "card_sha256": "c" * 64,
        "card_chars": 80,
        "card_state": "sent",
        "telegram_message_id": 502,
        "state": "pending",
        "answer_text": None,
        "answer_choice_index": None,
        "answer_choice_text": None,
        "answered_at": None,
        "expires_at": int(START.timestamp()) + 900,
        "terminal_at": None,
        "closed_at": None,
        "decided_by": None,
        "expired_reason": None,
        "delivered_at": None,
        "delivery_count": 0,
        "created_at": int(START.timestamp()),
        "schema_version": 1,
    }
    base.update(overrides)
    return QuestionRecord(**base)  # type: ignore[arg-type]


@pytest.fixture
def clock() -> ManualClock:
    """A frozen, deterministic clock at :data:`START`."""
    return ManualClock(START)


@pytest.fixture
def ids() -> SequenceIdGenerator:
    """A deterministic, format-correct id generator."""
    return SequenceIdGenerator()


@pytest.fixture
async def harness(
    tmp_path: Path, clock: ManualClock, ids: SequenceIdGenerator
) -> Iterator[Harness]:
    """A real temporary database plus the two services and fakes (P7-2)."""
    settings = build_settings(tmp_path)
    database = await open_database(settings, clock, ids)
    cards = FakeCardSender()
    wired = Harness(database=database, clock=clock, ids=ids, cards=cards, settings=settings)
    try:
        yield wired
    finally:
        await wired.close()


__all__ = [
    "BODY_MARKER",
    "OWNER_CHAT_ID",
    "OWNER_USER_ID",
    "REPLAY_WINDOW_S",
    "START",
    "FakeCardSender",
    "Harness",
    "approval_draft",
    "approval_record",
    "build_settings",
    "clock",
    "gateway_settings",
    "harness",
    "ids",
    "make_origin",
    "open_database",
    "question_draft",
    "question_record",
]
