"""Allowlist, chat scope and refusal throttle (P3-1, SECURITY.md §4.1, SR-10..SR-13)."""

from __future__ import annotations

import pytest
from telegram_support import (
    OTHER_ID,
    OWNER_CHAT_ID,
    OWNER_ID,
    FakeClock,
    telegram_settings,
)

from unsloth_remote.telegram.access import (
    REFUSAL_COOLDOWN_S,
    AccessDecision,
    AccessPolicy,
    RefusalThrottle,
)

pytestmark = pytest.mark.unit


def policy(**overrides: object) -> AccessPolicy:
    """Build a policy from a valid settings snapshot with overrides."""
    return AccessPolicy.from_settings(telegram_settings(**overrides))


# --------------------------------------------------------------------------- #
# Allowlist
# --------------------------------------------------------------------------- #


def test_owner_in_owner_chat_is_allowed() -> None:
    """The documented single-owner default accepts the owner's private chat."""
    decision = policy().permits(user_id=OWNER_ID, chat_id=OWNER_CHAT_ID, chat_type="private")
    assert decision is AccessDecision.ALLOWED


def test_second_user_is_refused_when_multi_user_is_off() -> None:
    """A stale allowlist entry cannot widen the product while the switch is off."""
    gate = policy(allowed_user_ids=[OWNER_ID, OTHER_ID], allow_multiple_users=False)
    decision = gate.permits(user_id=OTHER_ID, chat_id=OTHER_ID, chat_type="private")
    assert decision is AccessDecision.UNKNOWN_USER


def test_second_user_is_allowed_when_multi_user_is_on() -> None:
    """SR-13: an explicitly enabled multi-user allowlist is honoured."""
    gate = policy(allowed_user_ids=[OWNER_ID, OTHER_ID], allow_multiple_users=True)
    decision = gate.permits(user_id=OTHER_ID, chat_id=OTHER_ID, chat_type="private")
    assert decision is AccessDecision.ALLOWED


def test_unknown_user_is_refused_when_multi_user_is_on() -> None:
    """Enabling multi-user does not open the bot: only listed ids pass."""
    gate = policy(allowed_user_ids=[OWNER_ID, OTHER_ID], allow_multiple_users=True)
    decision = gate.permits(user_id=OTHER_ID + 1, chat_id=OTHER_ID + 1, chat_type="private")
    assert decision is AccessDecision.UNKNOWN_USER


def test_owner_is_accepted_in_a_private_chat_without_a_chat_binding() -> None:
    """A policy without ``owner_chat_id`` still admits the owner (policy seam only)."""
    gate = AccessPolicy(
        owner_user_id=OWNER_ID,
        owner_chat_id=None,
        allowed_user_ids=frozenset({OWNER_ID}),
        allow_multiple_users=False,
    )
    assert (
        gate.permits(user_id=OWNER_ID, chat_id=OWNER_ID + 99, chat_type="private")
        is AccessDecision.ALLOWED
    )


# --------------------------------------------------------------------------- #
# Chat scope (SECURITY.md §4.1: groups, channels and foreign chats are not routed)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("chat_type", ["group", "supergroup", "channel"])
def test_owner_message_from_a_group_chat_is_refused_silently(chat_type: str) -> None:
    """No routing and no refusal into a group: the transport stays private."""
    decision = policy().permits(user_id=OWNER_ID, chat_id=OWNER_CHAT_ID, chat_type=chat_type)
    assert decision is AccessDecision.FOREIGN_CHAT


def test_owner_message_from_another_private_chat_is_refused() -> None:
    """The owner is bound to ``telegram.owner_chat_id``, not to "any chat"."""
    decision = policy().permits(user_id=OWNER_ID, chat_id=OWNER_CHAT_ID + 1, chat_type="private")
    assert decision is AccessDecision.FOREIGN_CHAT


def test_a_bot_sender_has_no_identity() -> None:
    """A bot account is not a person and is dropped without a refusal."""
    decision = policy().permits(
        user_id=OWNER_ID, chat_id=OWNER_CHAT_ID, chat_type="private", is_bot=True
    )
    assert decision is AccessDecision.MISSING_IDENTITY


def test_an_update_without_user_or_chat_has_no_identity() -> None:
    """Missing attributes can only come from a malformed update; they are refused."""
    assert (
        policy().permits(user_id=None, chat_id=OWNER_CHAT_ID, chat_type="private")
        is AccessDecision.MISSING_IDENTITY
    )
    assert (
        policy().permits(user_id=OWNER_ID, chat_id=None, chat_type="private")
        is AccessDecision.MISSING_IDENTITY
    )


def test_single_owner_flag_reflects_the_switch() -> None:
    """``is_single_owner`` is the inverse of ``allow_multiple_users``."""
    assert policy().is_single_owner is True
    assert policy(allow_multiple_users=True).is_single_owner is False


# --------------------------------------------------------------------------- #
# Refusal throttle (TM-90: exactly one short refusal)
# --------------------------------------------------------------------------- #


def test_first_refusal_is_allowed_and_the_next_is_suppressed() -> None:
    """Two updates from the same unknown user produce one refusal, not two."""
    clock = FakeClock()
    throttle = RefusalThrottle(clock=clock)
    assert throttle.allow(OTHER_ID) is True
    clock.advance(1.0)
    assert throttle.allow(OTHER_ID) is False
    assert len(throttle) == 1


def test_refusal_is_allowed_again_after_the_cooldown() -> None:
    """A misconfigured human eventually learns; the cooldown is not permanent."""
    clock = FakeClock()
    throttle = RefusalThrottle(clock=clock)
    assert throttle.allow(OTHER_ID) is True
    clock.advance(REFUSAL_COOLDOWN_S)
    assert throttle.allow(OTHER_ID) is True


def test_another_user_has_its_own_window() -> None:
    """The cooldown is per user id, not global."""
    clock = FakeClock()
    throttle = RefusalThrottle(clock=clock)
    assert throttle.allow(OTHER_ID) is True
    assert throttle.allow(OTHER_ID + 1) is True
    assert len(throttle) == 2


def test_throttle_map_is_bounded() -> None:
    """A scan from many ids cannot grow the map without limit."""
    clock = FakeClock()
    throttle = RefusalThrottle(max_entries=3, clock=clock)
    for user_id in range(10):
        assert throttle.allow(user_id) is True
    assert len(throttle) == 3


def test_reset_forgets_every_entry() -> None:
    """A restart can start from an empty throttle."""
    throttle = RefusalThrottle(clock=FakeClock())
    throttle.allow(OTHER_ID)
    throttle.reset()
    assert len(throttle) == 0
