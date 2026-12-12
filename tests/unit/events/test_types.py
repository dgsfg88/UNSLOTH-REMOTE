"""The 38 frozen payloads of §4.3.2: shape, types and the no-body invariant."""

from __future__ import annotations

import dataclasses
from datetime import datetime
from enum import StrEnum
from typing import Any, get_type_hints

import pytest
from event_support import all_event_names, leaf_annotations, sample_payload

from unsloth_remote import events as events_pkg
from unsloth_remote.events import types as event_types
from unsloth_remote.events.types import (
    EVENT_NAMES,
    EVENT_PAYLOAD_TYPES,
    FORBIDDEN_PAYLOAD_KEYS,
    payload_field_names,
    payload_type,
    validate_payload,
)
from unsloth_remote.ports import (
    ApprovalState,
    DeliveryStatus,
    Event,
    MediaKind,
    NotifyLevel,
    Outcome,
    RiskLevel,
)

pytestmark = pytest.mark.unit

#: The frozen field list of every §4.3.2 row, in table order. A change here is a §4.3.2
#: change and needs a change note, so the expectation is written out in full.
FROZEN_FIELDS: dict[str, tuple[str, ...]] = {
    "gateway.notify.requested": (
        "notification_id",
        "level",
        "task_id",
        "body_sha256",
        "body_chars",
        "dedupe_hit",
        "delivery",
    ),
    "gateway.approval.requested": (
        "approval_id",
        "action_fingerprint",
        "risk",
        "card_sha256",
        "card_chars",
        "task_id",
        "replay",
        "join_count",
    ),
    "gateway.approval.decided": (
        "approval_id",
        "state",
        "decided_by",
        "decided_at",
        "delivery",
        "join_count",
        "latency_ms",
    ),
    "gateway.approval.expired": ("approval_id", "expired_reason", "terminal_at"),
    "gateway.question.requested": (
        "question_id",
        "question_sha256",
        "question_chars",
        "option_count",
        "task_id",
    ),
    "gateway.question.answered": (
        "question_id",
        "has_text",
        "choice_index",
        "answered_at",
        "delivery",
    ),
    "gateway.question.expired": ("question_id", "expired_reason", "terminal_at"),
    "gateway.artifact.send_requested": (
        "send_id",
        "artifact_id",
        "sha256",
        "size_bytes",
        "kind",
        "status",
    ),
    "gateway.record.revoked": ("record_kind", "record_id", "expired_reason"),
    "gateway.token.rotated": ("old_token_id", "new_token_id", "grace_s"),
    "gateway.token.revoked": ("old_token_id", "expired_records"),
    "gateway.call.audited": ("tool", "outcome", "error_code", "latency_ms", "args_digest"),
    "gateway.health.changed": ("healthy", "reason_code"),
    "delivery.sent": ("kind", "record_id", "telegram_message_id", "attempts"),
    "delivery.failed": ("kind", "record_id", "error_code", "attempts", "terminal"),
    "media.ingested": ("artifact_id", "sha256", "size_bytes", "kind", "detected_mime"),
    "media.rejected": ("reason_code", "declared_size", "detected_mime"),
    "media.egress.completed": ("artifact_id", "send_id", "sha256", "size_bytes"),
    "media.egress.failed": ("artifact_id", "send_id", "error_code"),
    "media.cleanup.deleted": ("artifact_id", "reason_code", "size_bytes"),
    "studio.health.changed": (
        "reachable",
        "auth_ok",
        "model_loaded",
        "load_in_flight",
        "studio_version",
        "degraded_reason",
    ),
    "studio.catalog.refreshed": ("model_count", "stale", "latency_ms"),
    "chat.requested": ("session_id", "persona_id", "message_count", "corr_id"),
    "chat.completed": (
        "session_id",
        "finish_reason",
        "latency_ms",
        "tokens_in",
        "tokens_out",
    ),
    "chat.failed": ("session_id", "error_code", "retryable"),
    "chat.cancelled": ("session_id", "after_chunks"),
    "session.bound": ("session_id", "chat_id", "persona_id"),
    "persona.changed": ("persona_id", "slug", "enabled"),
    "telegram.unknown_user": ("user_id",),
    "telegram.callback.rejected": ("reason_code", "record_id"),
    "security.rate_limited": ("scope", "identity", "retry_after_s"),
    "security.secret_scan.hit": ("field", "pattern_class"),
    "security.audit.append_failed": ("corr_id", "reason_class"),
    "storage.degraded": ("reason_code", "busy_ms"),
    "app.started": ("version", "tool_count", "studio_version", "studio_reachable"),
    "app.stopping": ("version", "tool_count", "studio_version", "studio_reachable"),
    "app.health.changed": ("healthy", "degraded_reasons"),
    "config.reloaded": ("changed_sections", "rejected_keys"),
}

#: Fields whose type is a frozen §4.2.2 enum — the bus must reuse the port type, not a
#: local look-alike, so a consumer can compare with the same members.
FROZEN_ENUM_FIELDS: dict[str, dict[str, type]] = {
    "gateway.notify.requested": {"level": NotifyLevel, "delivery": DeliveryStatus},
    "gateway.approval.requested": {"risk": RiskLevel},
    "gateway.approval.decided": {"state": ApprovalState, "delivery": DeliveryStatus},
    "gateway.question.answered": {"delivery": DeliveryStatus},
    "gateway.artifact.send_requested": {"kind": MediaKind},
    "media.ingested": {"kind": MediaKind},
    "gateway.call.audited": {"outcome": Outcome},
}

#: The leaf types a payload field may have (§4.3.2: primitives and closed enums only).
_ALLOWED_LEAVES: frozenset[Any] = frozenset({str, int, bool, float, datetime})


def test_registry_declares_the_frozen_38_names() -> None:
    """§4.3.2 has 38 event names and every one has a payload type."""
    assert len(EVENT_NAMES) == 38
    assert set(EVENT_PAYLOAD_TYPES) == set(FROZEN_FIELDS)
    assert EVENT_NAMES == frozenset(FROZEN_FIELDS)


def test_payload_type_covers_every_table_row() -> None:
    """The registry is total: no frozen name is missing a type."""
    assert set(EVENT_PAYLOAD_TYPES) == set(FROZEN_FIELDS)


@pytest.mark.parametrize("name", sorted(FROZEN_FIELDS))
def test_payload_field_list_is_the_frozen_one(name: str) -> None:
    """Each payload declares the §4.3.2 fields, in table order, with nothing added."""
    payload_cls = payload_type(name)
    assert tuple(field.name for field in dataclasses.fields(payload_cls)) == FROZEN_FIELDS[name]
    assert payload_field_names(sample_payload(name)) == FROZEN_FIELDS[name]


@pytest.mark.parametrize("name", sorted(FROZEN_FIELDS))
def test_payloads_are_frozen_slotted_dataclasses(name: str) -> None:
    """Every payload is immutable, has no ``__dict__`` and refuses assignment."""
    payload_cls = payload_type(name)
    assert dataclasses.is_dataclass(payload_cls)
    assert payload_cls.__dataclass_params__.frozen is True  # type: ignore[attr-defined]
    assert payload_cls.__slots__  # type: ignore[attr-defined]
    instance = sample_payload(name)
    assert not hasattr(instance, "__dict__")
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(instance, dataclasses.fields(payload_cls)[0].name, "changed")


@pytest.mark.parametrize("name", sorted(FROZEN_FIELDS))
def test_payload_carries_no_forbidden_body_key(name: str) -> None:
    """§4.3.3/§4.6.4: no payload may declare ``text``/``content``/``reason`` and friends."""
    payload_cls = payload_type(name)
    declared = {field.name for field in dataclasses.fields(payload_cls)}
    assert declared & FORBIDDEN_PAYLOAD_KEYS == set()


@pytest.mark.parametrize("name", sorted(FROZEN_FIELDS))
def test_payload_fields_are_primitives_or_closed_enums(name: str) -> None:
    """A payload field is a primitive, a ``tuple`` of primitives or a frozen enum."""
    payload_cls = payload_type(name)
    hints = get_type_hints(payload_cls)
    for field in dataclasses.fields(payload_cls):
        for leaf in leaf_annotations(hints[field.name]):
            if leaf in _ALLOWED_LEAVES:
                continue
            assert isinstance(leaf, type) and issubclass(leaf, StrEnum), (
                f"{name}.{field.name} carries {leaf!r}, which is not a primitive or a "
                "closed §4.2.2 enum"
            )


@pytest.mark.parametrize("name", sorted(FROZEN_ENUM_FIELDS))
def test_enum_fields_reuse_the_port_enums(name: str) -> None:
    """Enum fields are the frozen ``ports`` enums, not local copies."""
    hints = get_type_hints(payload_type(name))
    for field_name, expected in FROZEN_ENUM_FIELDS[name].items():
        assert hints[field_name] is expected


def test_payloads_do_not_redeclare_the_envelope() -> None:
    """§4.3.1 clarification: ``Event`` lives in ``ports`` and only there."""
    assert not hasattr(event_types, "Event")
    assert "Event" not in event_types.__all__
    assert events_pkg.EVENT_NAMES == EVENT_NAMES
    envelope = Event(
        event_id="evt_0123456789abcdef",
        name="chat.cancelled",
        occurred_at=datetime.now().astimezone(),
        seq=1,
        corr_id="corr_0123456789abcdef",
        causation_id=None,
        origin_module="test",
        payload=sample_payload("chat.cancelled"),
    )
    validate_payload(envelope.name, envelope.payload)


def test_unknown_event_name_is_a_programming_error() -> None:
    """An unknown name is refused loudly: §4.3.2 is a closed set."""
    with pytest.raises(ValueError, match="4.3.2"):
        payload_type("gateway.notify.unknown")
    with pytest.raises(ValueError, match="4.3.2"):
        validate_payload("gateway.notify.unknown", sample_payload("gateway.notify.requested"))


def test_mismatched_payload_is_refused() -> None:
    """Publishing one name's payload under another name is refused."""
    with pytest.raises(ValueError, match="requires a"):
        validate_payload("chat.cancelled", sample_payload("chat.completed"))


def test_validate_payload_accepts_the_registered_type() -> None:
    """The happy path: a registered payload passes and returns ``None``."""
    for name in all_event_names():
        assert validate_payload(name, sample_payload(name)) is None
