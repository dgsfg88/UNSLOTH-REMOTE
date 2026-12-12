"""The card-delivery seam and the shared card/deadline checks (task P7-2).

The approval and question services own the **record**; they never talk to Telegram. A
:class:`CardSender` — supplied by P7-3 — transmits an already-rendered card and returns
the message id, exactly as ``ports.ApprovalPort.present``/``QuestionPort.present`` are
specified. Keeping the sender behind one narrow protocol is what makes the state machine
testable without a transport and keeps "the gateway sends nothing itself" true
(``docs/INTERFACES.md`` §3.18).

The helpers here enforce the two card invariants the services must never skip:

* ``card_sha256`` is the digest of exactly ``card_text`` — the stored digest is the only
  form of the card that is persisted, so a mismatch means display no longer equals the
  fingerprint (§3.6.3 rule 2, TM-76);
* the rendered card fits ``gateway.card_max_chars`` (B-1/TM-77) — the service refuses
  rather than presenting an over-budget card, because truncation is forbidden.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from math import ceil
from typing import Final, Protocol

from unsloth_remote.config import GatewaySettings
from unsloth_remote.errors import error_for
from unsloth_remote.ports import ApprovalRequest, CardReceipt, QuestionRequest

__all__ = [
    "CardSender",
    "card_digest",
    "require_card",
    "ttl_seconds",
]

#: ``sha256`` of the rendered card, hex. The one and only persisted representation of a
#: card's text (§3.6.3 rule 6).
_HASH_CHARS: Final[int] = 64


class CardSender(Protocol):
    """The transport seam for approval and question cards (§3.18, implemented by P7-3).

    One protocol for both card kinds: a sender dispatches on the request type. It must
    transmit ``request.card_text`` byte-for-byte (no re-format, truncation or
    localisation), must never present the same record twice, and must never raise for a
    delivery failure.
    """

    async def present(self, request: ApprovalRequest | QuestionRequest) -> CardReceipt:
        """Send one card and its inline keyboard.

        Args:
            request: the rendered card, its digest, the ids and the origin.

        Returns:
            A :class:`~unsloth_remote.ports.CardReceipt`; ``ok=False`` makes the service
            close the record (fail closed, §3.9 rule 6).

        Failure modes: never raises for a delivery failure; propagates
        :class:`asyncio.CancelledError` only.
        """
        ...

    async def cancel(self, record_id: str, reason: str) -> None:
        """Withdraw or edit a card after emergency revocation (H-3).

        Args:
            record_id: the ``apr_``/``qst_`` id.
            reason: a short reason code (``token_rotated``).

        Returns:
            ``None``.

        Failure modes: never raises; a failed edit is audited by the caller and the
        record has already expired, so the card can no longer authorise anything.
        """
        ...


def card_digest(card_text: str) -> str:
    """Return the hex SHA-256 of one rendered card.

    Args:
        card_text: the exact string the sender will transmit.

    Returns:
        The 64-character hex digest stored as ``card_sha256``.

    Failure modes: none; a pure function.
    """
    return hashlib.sha256(card_text.encode("utf-8")).hexdigest()


def require_card(*, card_text: str, card_sha256: str, settings: GatewaySettings) -> None:
    """Validate one rendered card before anything is stored or sent (B-1, TM-76/TM-77).

    Args:
        card_text: the rendered card.
        card_sha256: the digest the caller claims for it.
        settings: the gateway settings, for ``card_max_chars``.

    Raises:
        ValueError: the digest is not the digest of ``card_text`` — a programming error
            that would break *display equals fingerprint*, so it must never reach the
            owner as a card.
        UnslothRemoteError: ``invalid_argument`` naming ``card_text`` when the card
            exceeds the budget. It is never truncated (§3.7.2 "Card measure").
    """
    expected = card_digest(card_text)
    if card_sha256 != expected or len(card_sha256) != _HASH_CHARS:
        raise ValueError("card_sha256 must be sha256(card_text) (docs/INTERFACES.md 3.6.3)")
    if len(card_text) > settings.card_max_chars:
        raise error_for(
            "invalid_argument",
            field="card_text",
            user_message=(
                "Error: invalid argument 'card_text': the rendered card exceeds "
                f"{settings.card_max_chars} characters. Shorten the text and call again."
            ),
        )


def ttl_seconds(expires_at: datetime, *, now: int) -> int:
    """Translate an absolute deadline into the ``ttl_s`` the repositories store.

    Expiry is stored at second resolution, so the deadline is rounded **up**: a record
    must never expire before the instant the owner was told. A deadline that has already
    passed is a programming error — a card for an expired deadline must not be sent.

    Args:
        expires_at: the deadline the caller rendered/decided, UTC-aware.
        now: epoch seconds from the injected clock.

    Returns:
        A positive whole number of seconds.

    Raises:
        ValueError: ``expires_at`` is naive, or it is not in the future relative to
            ``now``.
    """
    if expires_at.tzinfo is None or expires_at.utcoffset() is None:
        raise ValueError("expires_at must be timezone-aware (UTC)")
    remaining = (expires_at - datetime.fromtimestamp(now, UTC)).total_seconds()
    if remaining <= 0:
        raise ValueError("expires_at must be in the future")
    return max(1, ceil(remaining))
