"""Unit tests for the frozen protocol/carrier layer (task P2-1c, ``docs/INTERFACES.md`` §4.2).

Hermetic: importing the module, inspecting the declared shapes and constructing a few
carriers. No network, no credentials, no I/O.
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import typing
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path

import pytest

import unsloth_remote.ports as ports_module
from unsloth_remote.ports import (
    Answer,
    ApprovalState,
    ArtifactState,
    AuditRecord,
    CatalogSnapshot,
    ChatMessage,
    ChatRequest,
    Decision,
    DeliveryStatus,
    Event,
    GatewayStatus,
    GatewayStatusGateway,
    GatewayStatusStudio,
    GatewayStatusTelegram,
    IdKind,
    MediaIngestRequest,
    MediaKind,
    MediaRecord,
    MessageRecord,
    NotifyLevel,
    NotifyRequest,
    Origin,
    Outcome,
    Persona,
    QuestionState,
    RiskLevel,
    SessionRecord,
    Subscription,
    TelegramHealth,
    TokenUsage,
)

pytestmark = pytest.mark.unit

ENUM_NAMES = (
    "NotifyLevel",
    "RiskLevel",
    "ApprovalState",
    "QuestionState",
    "DeliveryStatus",
    "ArtifactState",
    "MediaKind",
    "Outcome",
    "IdKind",
)

PROTOCOL_NAMES = (
    "NotificationPort",
    "ApprovalPort",
    "QuestionPort",
    "ArtifactEgressPort",
    "StatusPort",
    "StudioHealth",
    "StudioChatClient",
    "StudioCatalog",
    "MediaStore",
    "EgressHandle",
    "TelegramFileUploader",
    "TelegramSender",
    "EventBus",
    "AuditSink",
    "Clock",
    "IdGenerator",
    "SessionStore",
    "PersonaRegistry",
    "ResolutionLatch",
    "EventHandler",
)

DATACLASS_NAMES = (
    "Origin",
    "Event",
    "NotifyRequest",
    "NotifyReceipt",
    "ApprovalRequest",
    "QuestionRequest",
    "CardReceipt",
    "Decision",
    "Answer",
    "SendReceipt",
    "GatewayStatusGateway",
    "GatewayStatusTelegram",
    "GatewayStatusStudio",
    "GatewayStatus",
    "TokenUsage",
    "LoadedModel",
    "StudioSnapshot",
    "CatalogSnapshot",
    "ChatMessage",
    "ChatRequest",
    "ChatResult",
    "ChatChunk",
    "MediaRecord",
    "MediaIngestRequest",
    "CleanupReport",
    "UploadReceipt",
    "TelegramHealth",
    "Subscription",
    "AuditRecord",
    "AuditHealth",
    "SessionKey",
    "SessionRecord",
    "MessageRecord",
    "Persona",
)

#: Frozen method names from §3.18/§4.2.4–§4.2.7. A rename is a contract change.
FROZEN_METHODS: dict[str, tuple[str, ...]] = {
    "NotificationPort": ("submit",),
    "ApprovalPort": ("present", "wait", "cancel"),
    "QuestionPort": ("present", "wait", "cancel"),
    "ArtifactEgressPort": ("send",),
    "StatusPort": ("snapshot",),
    "StudioHealth": ("snapshot", "probe"),
    "StudioChatClient": ("complete", "stream", "cancel", "loaded_models"),
    "StudioCatalog": ("snapshot", "refresh"),
    "MediaStore": ("ingest", "get", "open_for_egress", "quarantine", "sweep"),
    "TelegramFileUploader": ("upload",),
    "TelegramSender": (
        "send_text",
        "edit_text",
        "answer_callback",
        "delete_message",
        "reachability",
    ),
    "EventBus": ("subscribe", "publish", "drain"),
    "AuditSink": ("append", "health"),
    "Clock": ("now", "monotonic", "sleep_until"),
    "IdGenerator": ("new",),
    "SessionStore": ("get_or_create", "bind_persona", "append_message", "history", "reset"),
    "PersonaRegistry": ("list", "get", "default"),
    "ResolutionLatch": ("wait", "resolve", "forget"),
    "EventHandler": ("__call__",),
    "EgressHandle": ("fileno", "__enter__", "__exit__"),
}

#: Ports whose methods are coroutines (§4.2.1: ``async`` where the contract awaits).
ASYNC_METHODS = (
    ("NotificationPort", "submit"),
    ("ApprovalPort", "present"),
    ("ApprovalPort", "wait"),
    ("ApprovalPort", "cancel"),
    ("QuestionPort", "present"),
    ("QuestionPort", "wait"),
    ("QuestionPort", "cancel"),
    ("ArtifactEgressPort", "send"),
    ("StudioHealth", "probe"),
    ("StudioChatClient", "complete"),
    ("StudioChatClient", "cancel"),
    ("StudioChatClient", "loaded_models"),
    ("StudioCatalog", "refresh"),
    ("MediaStore", "ingest"),
    ("MediaStore", "get"),
    ("MediaStore", "quarantine"),
    ("MediaStore", "sweep"),
    ("TelegramFileUploader", "upload"),
    ("TelegramSender", "send_text"),
    ("TelegramSender", "edit_text"),
    ("TelegramSender", "answer_callback"),
    ("TelegramSender", "delete_message"),
    ("AuditSink", "append"),
    ("EventBus", "drain"),
    ("SessionStore", "get_or_create"),
    ("SessionStore", "bind_persona"),
    ("SessionStore", "append_message"),
    ("SessionStore", "history"),
    ("SessionStore", "reset"),
)

#: Methods that are deliberately synchronous (§3.18/§4.2.7 sketches declare ``def``).
SYNC_METHODS = (
    ("StatusPort", "snapshot"),
    ("StudioHealth", "snapshot"),
    ("StudioCatalog", "snapshot"),
    ("StudioChatClient", "stream"),
    ("MediaStore", "open_for_egress"),
    ("TelegramSender", "reachability"),
    ("EventBus", "subscribe"),
    ("EventBus", "publish"),
    ("AuditSink", "health"),
    ("Clock", "now"),
    ("Clock", "monotonic"),
    ("Clock", "sleep_until"),
    ("IdGenerator", "new"),
    ("PersonaRegistry", "list"),
    ("PersonaRegistry", "get"),
    ("PersonaRegistry", "default"),
    ("ResolutionLatch", "wait"),
    ("ResolutionLatch", "resolve"),
    ("ResolutionLatch", "forget"),
)


# --------------------------------------------------------------------------- #
# Module surface
# --------------------------------------------------------------------------- #


def test_every_exported_name_exists_and_is_unique() -> None:
    assert len(ports_module.__all__) == len(set(ports_module.__all__))
    for name in ports_module.__all__:
        assert hasattr(ports_module, name), name


def test_the_expected_carriers_ports_and_enums_are_exported() -> None:
    exported = set(ports_module.__all__)

    assert set(ENUM_NAMES) <= exported
    assert set(PROTOCOL_NAMES) <= exported
    assert set(DATACLASS_NAMES) <= exported
    assert {"Event", "InlineKeyboard", "GatewayStatus"} <= exported


def test_imports_nothing_from_the_package() -> None:
    tree = ast.parse(Path(ports_module.__file__).read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            roots.add((node.module or "").split(".")[0])
            if node.level:
                raise AssertionError(f"relative import at line {node.lineno}")

    assert "unsloth_remote" not in roots
    assert roots <= {
        "__future__",
        "collections",
        "dataclasses",
        "datetime",
        "enum",
        "typing",
    }, roots


# --------------------------------------------------------------------------- #
# Closed enums (§4.2.2)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", ENUM_NAMES)
def test_enum_is_a_closed_str_enum(name: str) -> None:
    enum = getattr(ports_module, name)

    assert issubclass(enum, Enum)
    assert issubclass(enum, str)
    members = list(enum)
    assert members, name
    for member in members:
        assert member.name and member.value == member.value.strip()
        assert member is enum(member.value)


def test_enum_members_match_the_frozen_sets() -> None:
    assert [member.name for member in NotifyLevel] == ["info", "progress", "warning", "error"]
    assert [member.name for member in RiskLevel] == ["low", "medium", "high"]
    assert [member.name for member in ApprovalState] == [
        "pending",
        "approved",
        "denied",
        "expired",
        "closed",
    ]
    assert [member.name for member in QuestionState] == [
        "pending",
        "answered",
        "expired",
        "closed",
    ]
    assert [member.name for member in DeliveryStatus] == ["first", "repeat"]
    assert [member.name for member in ArtifactState] == [
        "ingesting",
        "ready",
        "quarantined",
        "deleted",
    ]
    assert [member.name for member in MediaKind] == [
        "image",
        "document",
        "audio",
        "video",
        "other",
    ]
    assert [member.name for member in Outcome] == ["ok", "rejected", "failed", "dropped"]


def test_id_kind_is_the_complete_mintable_set() -> None:
    assert [member.name for member in IdKind] == [
        "TOKEN",
        "APPROVAL",
        "QUESTION",
        "NOTIFICATION",
        "SEND",
        "ARTIFACT",
        "MCP_SESSION",
        "CORRELATION",
        "EVENT",
        "AUDIT",
        "SESSION",
        "MESSAGE",
        "PERSONA",
    ]
    assert len(IdKind) == 13
    assert IdKind.TOKEN.value == "token"
    assert IdKind.MCP_SESSION.value == "mcp_session"


@pytest.mark.parametrize("name", ENUM_NAMES)
def test_unknown_enum_value_is_a_validation_error_not_a_fallback(name: str) -> None:
    enum = getattr(ports_module, name)
    with pytest.raises(ValueError):
        enum("not-a-member")


# --------------------------------------------------------------------------- #
# Dataclasses are frozen, slotted carrier types
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", DATACLASS_NAMES)
def test_carrier_is_a_frozen_slots_dataclass(name: str) -> None:
    cls = getattr(ports_module, name)

    assert dataclasses.is_dataclass(cls)
    assert cls.__dataclass_params__.frozen is True
    assert cls.__slots__ is not None


@pytest.mark.parametrize("name", DATACLASS_NAMES)
def test_carrier_has_no_path_token_or_body_field(name: str) -> None:
    cls = getattr(ports_module, name)
    field_names = {field.name for field in dataclasses.fields(cls)}

    assert "path" not in field_names, name
    assert "token" not in field_names, name
    assert "password" not in field_names, name
    assert "secret" not in field_names, name
    for field in dataclasses.fields(cls):
        annotation = str(field.type)
        assert "Path" not in annotation, (name, field.name, annotation)


def test_dataclasses_reject_mutation() -> None:
    origin = Origin(module="mcp", corr_id="corr_0123456789abcdef", received_at=datetime.now(UTC))

    with pytest.raises(FrozenInstanceError):
        origin.module = "telegram"  # type: ignore[misc]


def test_origin_fields_and_defaults_match_the_freeze() -> None:
    received = datetime(2026, 12, 12, 10, 30, tzinfo=UTC)
    origin = Origin(module="mcp", corr_id="corr_0123456789abcdef", received_at=received)

    assert origin.module == "mcp"
    assert origin.corr_id == "corr_0123456789abcdef"
    assert origin.received_at is received
    assert origin.mcp_session_id is None
    assert origin.token_id is None
    assert origin.task_id is None
    assert origin.chat_id is None
    assert origin.update_id is None


def test_event_envelope_defaults_schema_version_to_one() -> None:
    event = Event(
        event_id="evt_0123456789abcdef",
        name="gateway.notify.requested",
        occurred_at=datetime.now(UTC),
        seq=1,
        corr_id="corr_0123456789abcdef",
        causation_id=None,
        origin_module="mcp",
        payload=object(),
    )

    assert event.schema_version == 1


def test_chat_request_defaults_are_the_frozen_ones() -> None:
    request = ChatRequest(messages=(), model_id="unsloth/Qwen3-4B")

    assert request.thread_id is None
    assert request.max_tokens is None
    assert request.temperature is None
    assert request.top_p is None
    assert request.stop == ()
    assert request.stream is False
    assert request.include_usage is False
    assert request.mcp_enabled is False
    assert request.permission_mode is None


def test_chat_message_defaults_keep_vision_off() -> None:
    message = ChatMessage(role="user", content="hello")

    assert message.artifact_ids == ()
    assert message.image_base64 is None


def test_gateway_status_groups_are_nested_carriers() -> None:
    status = GatewayStatus(
        gateway=GatewayStatusGateway(
            version="0.1.0",
            uptime_s=42,
            pending_approvals=1,
            pending_questions=0,
            sessions=2,
        ),
        telegram=GatewayStatusTelegram(reachable=True, last_ok_at=None, outbox=0),
        studio=GatewayStatusStudio(
            reachable=None, model_loaded=None, load_in_flight=None, observed_at=None
        ),
        updated_at=datetime.now(UTC),
    )

    assert status.gateway.pending_approvals == 1
    assert status.telegram.outbox == 0
    assert status.studio.reachable is None


def test_subscription_counts_are_exposed_and_close_fails_loudly() -> None:
    subscription = Subscription(names=("gateway.notify.requested",), dropped=2, errors=1)

    assert subscription.names == ("gateway.notify.requested",)
    assert subscription.dropped == 2
    assert subscription.errors == 1
    with pytest.raises(NotImplementedError):
        subscription.close()


def test_audit_record_has_no_body_field_and_carries_the_frozen_columns() -> None:
    field_names = [field.name for field in dataclasses.fields(AuditRecord)]

    assert field_names == [
        "audit_id",
        "ts_ms",
        "event",
        "severity",
        "origin_module",
        "corr_id",
        "tool",
        "token_id",
        "mcp_session_id",
        "task_id",
        "approval_id",
        "question_id",
        "notification_id",
        "artifact_id",
        "send_id",
        "decision",
        "decided_by",
        "outcome",
        "error_code",
        "latency_ms",
        "args_digest",
        "sha256",
        "size_bytes",
        "schema_version",
    ]
    assert "content" not in field_names
    assert "body" not in field_names


def test_only_the_documented_exception_fields_carry_text() -> None:
    text_fields = {
        "text": {"NotifyRequest", "Answer"},
        "caption": set(),
        "content": {"MessageRecord", "ChatMessage", "ChatResult"},
        "card_text": {"ApprovalRequest", "QuestionRequest"},
    }
    for field_name, allowed in text_fields.items():
        found = {
            name
            for name in DATACLASS_NAMES
            if field_name
            in {field.name for field in dataclasses.fields(getattr(ports_module, name))}
        }
        assert found == allowed, (field_name, found)


def test_carriers_construct_with_the_frozen_field_order() -> None:
    now = datetime(2026, 12, 12, 10, 30, tzinfo=UTC)
    origin = Origin(module="mcp", corr_id="corr_0123456789abcdef", received_at=now)
    notify = NotifyRequest(
        notification_id="ntf_0123456789abcdef",
        owner_chat_id=222,
        level=NotifyLevel.progress,
        task_id="train-run-7",
        text="epoch 3/10",
        dedupe_key="train-run-7:epoch3",
        origin=origin,
    )

    assert notify.level is NotifyLevel.progress
    assert notify.text == "epoch 3/10"
    assert notify.origin is origin

    decision = Decision(
        state=ApprovalState.approved,
        decided_at=now,
        decided_by=111,
        reason=None,
        delivery=DeliveryStatus.first,
    )
    assert decision.state is ApprovalState.approved

    answer = Answer(
        text="yes",
        choice_index=1,
        choice_text=None,
        answered_at=now,
        delivery=DeliveryStatus.repeat,
    )
    assert answer.delivery is DeliveryStatus.repeat


def test_media_and_session_carriers_construct_with_the_frozen_field_order() -> None:
    now = datetime(2026, 12, 12, 10, 30, tzinfo=UTC)
    origin = Origin(module="telegram", corr_id="corr_0123456789abcdef", received_at=now)

    record = MediaRecord(
        artifact_id="art_" + "A" * 22,
        sha256="0" * 64,
        size_bytes=1024,
        detected_mime="image/png",
        declared_mime=None,
        kind=MediaKind.image,
        state=ArtifactState.ready,
        display_name="chart.png",
        created_at=now,
        expires_at=None,
    )
    assert record.kind is MediaKind.image

    ingest = MediaIngestRequest(
        owner_chat_id=222,
        declared_name="chart.png",
        declared_mime="image/png",
        declared_size_bytes=1024,
        source_update_id=555,
        stream=object(),
        origin=origin,
    )
    assert ingest.origin is origin

    session = SessionRecord(
        session_id="ses_0123456789abcdef",
        chat_id=222,
        thread_id=0,
        persona_id=None,
        studio_thread_id=None,
        state="active",
        message_count=0,
        created_at=now,
        last_used_at=now,
    )
    assert session.thread_id == 0

    message = MessageRecord(
        message_id="msg_0123456789abcdef",
        session_id=session.session_id,
        role="user",
        content="hello",
        content_chars=5,
        artifact_ids=(),
        model_id=None,
        studio_monitor_id=None,
        tokens_in=None,
        tokens_out=None,
        telegram_message_id=777,
        created_at=now,
    )
    assert message.content_chars == 5

    persona = Persona(
        persona_id="per_0123456789abcdef",
        slug="assistant",
        display_name="Assistant",
        system_prompt="You are helpful.",
        temperature=0.7,
        top_p=None,
        max_tokens=None,
        model_id=None,
        enabled=True,
        is_default=True,
    )
    assert persona.model_id is None

    health = TelegramHealth(reachable=True, last_ok_at=now, outbox=0, poller="running")
    assert health.poller == "running"

    usage = TokenUsage(prompt=10, completion=20, total=30)
    catalog = CatalogSnapshot(
        model_ids=(), models=(), stale=True, reason="offline", observed_at=None
    )

    assert usage.total == 30
    assert catalog.stale is True


# --------------------------------------------------------------------------- #
# Protocols: names, async-ness and no implementations
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", PROTOCOL_NAMES)
def test_port_is_a_typing_protocol(name: str) -> None:
    protocol = getattr(ports_module, name)
    assert getattr(protocol, "_is_protocol", False), name
    assert isinstance(protocol, type)


@pytest.mark.parametrize(("name", "methods"), sorted(FROZEN_METHODS.items()))
def test_port_declares_its_frozen_methods(name: str, methods: tuple[str, ...]) -> None:
    protocol = getattr(ports_module, name)

    for method in methods:
        assert callable(getattr(protocol, method)), (name, method)


@pytest.mark.parametrize(("name", "method"), ASYNC_METHODS)
def test_frozen_async_methods_are_coroutine_functions(name: str, method: str) -> None:
    target = getattr(getattr(ports_module, name), method)
    assert inspect.iscoroutinefunction(target), (name, method)


@pytest.mark.parametrize(("name", "method"), SYNC_METHODS)
def test_frozen_sync_methods_are_not_coroutines(name: str, method: str) -> None:
    target = getattr(getattr(ports_module, name), method)
    assert not inspect.iscoroutinefunction(target), (name, method)


def test_protocols_declare_only_ellipsis_bodies() -> None:
    tree = ast.parse(Path(ports_module.__file__).read_text(encoding="utf-8"))
    checked = 0
    protocol_classes = 0

    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        bases = {ast.unparse(base) for base in node.bases}
        if "Protocol" not in bases:
            continue
        protocol_classes += 1
        for item in node.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            body = [
                statement
                for statement in item.body
                if not (
                    isinstance(statement, ast.Expr)
                    and isinstance(statement.value, ast.Constant)
                    and isinstance(statement.value.value, str)
                )
            ]
            assert len(body) == 1, (node.name, item.name)
            statement = body[0]
            assert isinstance(statement, ast.Expr), (node.name, item.name)
            assert isinstance(statement.value, ast.Constant), (node.name, item.name)
            assert statement.value.value is Ellipsis, (node.name, item.name)
            checked += 1

    assert protocol_classes == len(PROTOCOL_NAMES)
    assert checked >= 40


def test_every_declared_class_is_a_protocol_a_dataclass_or_an_enum() -> None:
    tree = ast.parse(Path(ports_module.__file__).read_text(encoding="utf-8"))
    classes = {node.name for node in tree.body if isinstance(node, ast.ClassDef)}

    for name in classes:
        cls = getattr(ports_module, name)
        assert (
            getattr(cls, "_is_protocol", False)
            or dataclasses.is_dataclass(cls)
            or issubclass(cls, Enum)
        ), name


def test_inline_keyboard_is_the_frozen_tuple_alias() -> None:
    assert typing.get_origin(ports_module.InlineKeyboard) is tuple
    keyboard: ports_module.InlineKeyboard = (
        (("Approve", "approval:apr_0123456789abcdef:approve"),),
    )
    assert keyboard[0][0][1].startswith("approval:")
