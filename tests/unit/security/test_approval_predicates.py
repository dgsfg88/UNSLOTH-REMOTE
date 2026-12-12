"""Pure checks of the P7-2 approval/question seams (no database, no I/O).

The security-relevant decisions that can be proven without storage live here: the card
digest and budget checks (display equals fingerprint, B-1/TM-76), the deadline
translation, the displayed resolvability instant (H-1), and the audit row builder's field
mapping (ids/digests only — never a body).

The state machine itself (present/wait/decide/revoke/restart) is proven against a real
temporary SQLite database in ``tests/integration/security``.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from approval_support import (
    BODY_MARKER,
    REPLAY_WINDOW_S,
    START,
    approval_record,
    gateway_settings,
    make_origin,
    question_record,
)

from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import AuditRecord, IdKind, Outcome
from unsloth_remote.security import (
    ApprovalService,
    ApprovalText,
    AuditTrail,
    approval_resolvable_until,
    card_digest,
    question_resolvable_until,
    require_card,
    ttl_seconds,
)

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# Card digest and budget (B-1, TM-76, TM-77)
# --------------------------------------------------------------------------- #


def test_card_digest_is_the_sha256_of_the_exact_text() -> None:
    text = f"Studio agent request via Unsloth Remote\nAction: delete\n{BODY_MARKER}"

    assert card_digest(text) == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert card_digest("a") != card_digest("a ")


def test_require_card_accepts_a_matching_digest_within_budget() -> None:
    text = "card text"
    require_card(card_text=text, card_sha256=card_digest(text), settings=gateway_settings())


def test_require_card_rejects_a_digest_that_does_not_cover_the_text() -> None:
    with pytest.raises(ValueError):
        require_card(
            card_text="the card the owner sees",
            card_sha256=card_digest("a different card"),
            settings=gateway_settings(),
        )


def test_require_card_rejects_a_short_or_unhashed_value() -> None:
    with pytest.raises(ValueError):
        require_card(card_text="x", card_sha256="deadbeef", settings=gateway_settings())


def test_require_card_refuses_an_over_budget_card_instead_of_truncating() -> None:
    text = "x" * (gateway_settings().card_max_chars + 1)

    with pytest.raises(Exception) as excinfo:
        require_card(card_text=text, card_sha256=card_digest(text), settings=gateway_settings())

    error = excinfo.value
    assert getattr(error, "code", None) == "invalid_argument"
    assert "card_text" in str(error)
    assert text[:32] not in str(error)  # the card body is never echoed


# --------------------------------------------------------------------------- #
# Deadline translation (§3.7.2 expiry, §3.9 terminal_at)
# --------------------------------------------------------------------------- #


def test_ttl_is_rounded_up_so_a_record_never_expires_early() -> None:
    now = int(START.timestamp())

    assert ttl_seconds(START + timedelta(seconds=60), now=now) == 60
    assert ttl_seconds(START + timedelta(seconds=0.2), now=now) == 1
    assert ttl_seconds(START + timedelta(seconds=60.5), now=now) == 61


def test_ttl_rejects_a_past_or_naive_deadline() -> None:
    now = int(START.timestamp())

    with pytest.raises(ValueError):
        ttl_seconds(START - timedelta(seconds=1), now=now)
    with pytest.raises(ValueError):
        ttl_seconds(datetime(2026, 12, 12, 12, 0), now=now)


# --------------------------------------------------------------------------- #
# One window, one meaning (H-1) — the displayed instant
# --------------------------------------------------------------------------- #


def test_resolvable_until_is_none_while_pending() -> None:
    record = approval_record(state="pending")

    assert approval_resolvable_until(record, replay_window_s=REPLAY_WINDOW_S) is None
    assert question_resolvable_until(question_record(state="pending"), replay_window_s=300) is None


@pytest.mark.parametrize("state", ["approved", "denied", "expired"])
def test_resolvable_until_is_anchored_on_terminal_at(state: str) -> None:
    terminal = int(START.timestamp()) + 60
    record = approval_record(state=state, terminal_at=terminal, expires_at=terminal)

    assert approval_resolvable_until(
        record, replay_window_s=REPLAY_WINDOW_S
    ) == datetime.fromtimestamp(terminal + REPLAY_WINDOW_S, UTC)


def test_question_resolvable_until_uses_the_same_window() -> None:
    terminal = int(START.timestamp()) + 30
    record = question_record(state="answered", terminal_at=terminal)

    assert question_resolvable_until(record, replay_window_s=REPLAY_WINDOW_S) == (
        datetime.fromtimestamp(terminal + REPLAY_WINDOW_S, UTC)
    )


# --------------------------------------------------------------------------- #
# The audit row builder (ids, digests and enums only — never a body)
# --------------------------------------------------------------------------- #


class FakeAuditDatabase:
    """The three ``Database`` members :class:`AuditTrail` actually uses."""

    schema_version = 7

    def __init__(self, clock: ManualClock) -> None:
        self.clock = clock
        self._ids = SequenceIdGenerator()

    def new_id(self, kind: IdKind) -> str:
        """Mint a deterministic id of ``kind``."""
        return self._ids.new(kind)


class RecordingSink:
    """An ``AuditWriter`` that keeps the rows it was given."""

    def __init__(self, *, fail: bool = False) -> None:
        self.rows: list[AuditRecord] = []
        self.fail = fail

    async def append(self, record: AuditRecord) -> None:
        """Record the row, or raise the audit failure the services must not swallow."""
        if self.fail:
            from unsloth_remote.errors import AuditAppendError

            raise AuditAppendError("sink down")
        self.rows.append(record)


@pytest.fixture
def audit_setup() -> tuple[AuditTrail, RecordingSink]:
    """A trail over the fake database and a recording sink."""
    clock = ManualClock(START)
    sink = RecordingSink()
    return AuditTrail(database=FakeAuditDatabase(clock), sink=sink), sink  # type: ignore[arg-type]


async def test_audit_trail_maps_ids_enums_and_digests_only(
    audit_setup: tuple[AuditTrail, RecordingSink],
) -> None:
    trail, sink = audit_setup

    await trail.write(
        event="gateway.approval.requested",
        origin=make_origin(),
        tool="request_approval",
        outcome=Outcome.ok,
        approval_id="apr_00000000000000a1",
        sha256="c" * 64,
        size_bytes=1234,
    )

    assert len(sink.rows) == 1
    row = sink.rows[0]
    assert row.event == "gateway.approval.requested"
    assert row.approval_id == "apr_00000000000000a1"
    assert row.tool == "request_approval"
    assert row.outcome is Outcome.ok
    assert row.sha256 == "c" * 64
    assert row.size_bytes == 1234
    assert row.token_id == "tok_0123456789ab"
    assert row.corr_id == "corr_0123456789abcdef"
    assert row.schema_version == 7
    assert row.audit_id.startswith("aud_")
    assert row.ts_ms == int(START.timestamp() * 1000)


async def test_audit_row_has_no_body_field_and_carries_no_marker(
    audit_setup: tuple[AuditTrail, RecordingSink],
) -> None:
    trail, sink = audit_setup

    await trail.write(
        event="gateway.approval.decided",
        origin=make_origin(module="telegram"),
        outcome=Outcome.ok,
        decision="approved",
        decided_by=111,
        approval_id="apr_00000000000000a1",
    )

    row = sink.rows[0]
    assert BODY_MARKER not in repr(row)
    assert not hasattr(row, "body")
    assert not hasattr(row, "card_text")
    assert row.decided_by == 111
    assert row.decision == "approved"


async def test_audit_trail_rejects_an_unknown_severity(
    audit_setup: tuple[AuditTrail, RecordingSink],
) -> None:
    trail, _sink = audit_setup

    with pytest.raises(ValueError):
        await trail.write(event="gateway.approval.requested", origin=make_origin(), severity="loud")


async def test_audit_append_failure_propagates() -> None:
    """An unaudited decision is not allowed (§3.16): the sink error must not be swallowed."""
    from unsloth_remote.errors import AuditAppendError

    clock = ManualClock(START)
    trail = AuditTrail(database=FakeAuditDatabase(clock), sink=RecordingSink(fail=True))  # type: ignore[arg-type]

    with pytest.raises(AuditAppendError):
        await trail.write(event="gateway.approval.decided", origin=make_origin())


# --------------------------------------------------------------------------- #
# Service construction and the frozen port shape
# --------------------------------------------------------------------------- #


def test_service_requires_the_owner_and_the_settings() -> None:
    """A missing collaborator is a construction error, never a late AttributeError."""
    with pytest.raises(TypeError):
        ApprovalService()  # type: ignore[call-arg]


def test_approval_text_is_the_binding_text_carrier() -> None:
    text = ApprovalText(action="Delete 3 old checkpoints", summary="They are unused.")

    assert text.action.startswith("Delete")
    assert text.details is None
    assert "card_text" not in ApprovalText.__slots__


def test_fake_sender_matches_the_card_sender_contract() -> None:
    """The fake used by the suite implements both methods the protocol requires."""
    from approval_support import FakeCardSender

    fake: Any = FakeCardSender()
    assert callable(fake.present)
    assert callable(fake.cancel)
    assert fake.sent_ids == ()
