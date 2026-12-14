"""Structural seams the Telegram approval/question UI depends on (task P7-3).

The callback and fallback-command handlers must call the storage-backed
:class:`~unsloth_remote.security.approvals.ApprovalService` and
:class:`~unsloth_remote.security.questions.QuestionService` without importing
concrete implementations everywhere, and a unit test must be able to drive the
handlers with a recording fake. These protocols are the narrow shapes those
handlers actually use; the security services satisfy them structurally.

Nothing here performs I/O or contains policy: ownership, expiry, single use and
replay protection remain in ``security``.
"""

from __future__ import annotations

from typing import Protocol

from unsloth_remote.ports import Answer, Decision
from unsloth_remote.storage import QuestionRecord

__all__ = [
    "ApprovalDecider",
    "CardLookup",
    "QuestionAsker",
]


class ApprovalDecider(Protocol):
    """The slice of ``ApprovalService`` the Telegram UI calls."""

    async def decide(
        self,
        approval_id: str,
        *,
        decision: str,
        decided_by: int,
        reason: str | None = None,
    ) -> Decision:
        """Apply the owner's decision; the first tap wins."""
        ...


class QuestionAsker(Protocol):
    """The slice of ``QuestionService`` the Telegram UI calls."""

    async def get(self, question_id: str) -> QuestionRecord | None:
        """Return the resolvable question record, or ``None``."""
        ...

    async def answer(
        self,
        question_id: str,
        *,
        text: str | None,
        choice_index: int | None,
        choice_text: str | None,
        decided_by: int,
    ) -> Answer | None:
        """Record the owner's answer; the first answer wins."""
        ...


class CardLookup(Protocol):
    """Maps a card Telegram message id back to the question it belongs to.

    Implemented by :class:`~unsloth_remote.telegram.cards.TelegramCardSender`; used
    only to route a reply to a question card to its ``qst_`` id.
    """

    def question_id_for_message(self, message_id: int) -> str | None:
        """Return the ``qst_`` id whose card has ``message_id``, or ``None``."""
        ...
