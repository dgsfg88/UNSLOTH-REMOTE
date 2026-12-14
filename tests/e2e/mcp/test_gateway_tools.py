"""The non-blocking tools, the result envelope and the error vocabulary (§3.6, §3.14).

Every call goes through a real MCP client over a real loopback listener with in-memory
port fakes, so what is asserted is the payload Studio's model would receive. The
blocking approval/question matrix lives in ``test_approvals.py``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from gateway_support import (
    TOKEN,
    FakeApprovalPort,
    FakeArtifactPort,
    FakeNotificationPort,
    FakeQuestionPort,
    FakeStatusPort,
    call_body,
    json_headers,
    make_services,
    mcp_session,
    open_http,
    running_gateway,
    valid_artifact_id,
)
from mcp.shared.exceptions import MCPError

from unsloth_remote.mcp import catalog

pytestmark = pytest.mark.e2e

#: Minimal valid approval arguments for the seven-tool acceptance probe.
APPROVAL_ARGS = {"action": "Delete 3 old checkpoints", "summary": "Frees 12 GB."}

#: The frozen first words of a model-facing text block (§3.6.1 rule 3).
FROZEN_PREFIXES = frozenset(
    {
        "Approved.",
        "Denied.",
        "Expired.",
        "Pending.",
        "Delivered.",
        "Queued.",
        "Answered.",
        "Status.",
        "Error:",
    }
)

#: The Studio result sentinels that must never survive into a result (§3.6.1 rule 6).
SENTINELS = ("__MCP_UI__:", "__MCP_IMAGES__:")


def envelope(result: Any) -> tuple[str, dict[str, Any]]:
    """Assert the frozen result envelope and return ``(text, structuredContent)``."""
    assert len(result.content) == 1, "one text block per result (§3.6.1 rule 5)"
    block = result.content[0]
    assert block.type == "text"
    text = block.text
    assert len(text.encode("utf-8")) < 2 * 1024, "text block must stay under 2 KiB"
    assert text.split(" ", 1)[0] in FROZEN_PREFIXES, text
    for sentinel in SENTINELS:
        assert sentinel not in text
    assert "Traceback" not in text
    assert "unsloth_remote/" not in text
    assert result.structured_content is not None
    return text, dict(result.structured_content)


def error_of(structured: dict[str, Any]) -> dict[str, Any]:
    """Return ``structuredContent.error`` and assert it is the mapped shape."""
    error = structured.get("error")
    assert isinstance(error, dict), structured
    assert set(error) <= {"code", "message", "retryable", "retry_after_s"}
    assert isinstance(error["code"], str)
    assert isinstance(error["retryable"], bool)
    return error


# --------------------------------------------------------------------------- #
# notify_user (§3.7.1)
# --------------------------------------------------------------------------- #


async def test_notify_user_delivers_one_message_and_returns_the_id() -> None:
    async with running_gateway() as gateway:
        async with mcp_session(gateway) as session:
            result = await session.call_tool(
                "notify_user",
                {
                    "message": "Training run 7 reached epoch 3.",
                    "level": "progress",
                    "task_id": "train-run-7",
                    "dedupe_key": "epoch-3",
                },
            )
        text, structured = envelope(result)
        assert result.is_error is False
        assert text.startswith("Delivered.")
        assert structured["status"] == "delivered"
        assert structured["notification_id"].startswith("ntf_")
        assert structured["dedupe_key"] == "epoch-3"

        requests = gateway.services.notification.requests
        assert len(requests) == 1
        request = requests[0]
        assert request.text == "Training run 7 reached epoch 3."
        assert request.level.value == "progress"
        assert request.task_id == "train-run-7"
        assert request.owner_chat_id == 4_242_424_242
        assert request.origin.mcp_session_id is not None
        assert request.origin.mcp_session_id.startswith("urms_")
        assert request.origin.token_id is not None
        assert request.origin.token_id.startswith("tok_")
        # §3.5: notify is a bounded send, not a wait.
        assert gateway.services.notification.deadlines == [2.0]


async def test_notify_user_dedupe_key_sends_once_and_repeats_the_first_id() -> None:
    async with running_gateway() as gateway:
        async with mcp_session(gateway) as session:
            first = await session.call_tool(
                "notify_user", {"message": "Still running.", "dedupe_key": "progress-1"}
            )
            second = await session.call_tool(
                "notify_user", {"message": "Still running.", "dedupe_key": "progress-1"}
            )
            other = await session.call_tool(
                "notify_user", {"message": "Still running.", "dedupe_key": "progress-2"}
            )
        first_text, first_structured = envelope(first)
        second_text, second_structured = envelope(second)
        _other_text, other_structured = envelope(other)

        assert len(gateway.services.notification.requests) == 2
        assert first_structured["notification_id"] == second_structured["notification_id"]
        assert second_structured["dedupe_key"] == "progress-1"
        assert other_structured["notification_id"] != first_structured["notification_id"]
        assert first_text.startswith("Delivered.")
        assert second_text.startswith("Delivered.")


async def test_notify_user_reports_queued_when_the_transport_queues() -> None:
    services = make_services(notification=FakeNotificationPort(status="queued"))
    async with running_gateway(services=services) as gateway:
        async with mcp_session(gateway) as session:
            result = await session.call_tool("notify_user", {"message": "Queued please."})
    text, structured = envelope(result)
    assert text.startswith("Queued.")
    assert structured["status"] == "queued"


async def test_notify_user_is_rate_limited_after_thirty_calls_in_a_minute() -> None:
    async with running_gateway() as gateway:
        async with mcp_session(gateway) as session:
            admitted = [
                await session.call_tool("notify_user", {"message": f"update {index}"})
                for index in range(30)
            ]
            refused = await session.call_tool("notify_user", {"message": "one too many"})

    assert all(result.is_error is False for result in admitted)
    text, structured = envelope(refused)
    assert refused.is_error is True
    assert text.startswith("Error: rate limited")
    error = error_of(structured)
    assert error["code"] == "rate_limited"
    assert error["retryable"] is True
    assert error["retry_after_s"] == 60
    assert len(gateway.services.notification.requests) == 30


async def test_notify_user_refuses_secret_shaped_content_and_sends_nothing() -> None:
    telegram_shaped = "123456789:" + "A" * 35
    async with running_gateway() as gateway:
        async with mcp_session(gateway) as session:
            with_token = await session.call_tool("notify_user", {"message": f"the key is {TOKEN}"})
            with_telegram_shape = await session.call_tool(
                "notify_user", {"message": f"bot token {telegram_shaped}"}
            )
        assert gateway.services.notification.requests == []

    for result, expected_pattern in (
        (with_token, "gateway_token"),
        (with_telegram_shape, "telegram_bot_token"),
    ):
        text, structured = envelope(result)
        assert result.is_error is True
        assert text.startswith("Error: invalid argument 'message'")
        error = error_of(structured)
        assert error["code"] == "invalid_argument"
        assert error["retryable"] is False
        # No oracle: neither the value nor the matched run is echoed.
        assert TOKEN not in text
        assert telegram_shaped not in text
        assert expected_pattern not in text


async def test_notify_user_transport_failures_map_to_the_frozen_codes() -> None:
    raising = FakeNotificationPort(raises=True)
    rejecting = FakeNotificationPort(ok=False, error_code="telegram_rejected")
    async with running_gateway(services=make_services(notification=raising)) as gateway:
        async with mcp_session(gateway) as session:
            unavailable = await session.call_tool("notify_user", {"message": "hello"})
    async with running_gateway(services=make_services(notification=rejecting)) as gateway:
        async with mcp_session(gateway) as session:
            rejected = await session.call_tool("notify_user", {"message": "hello"})

    unavailable_text, unavailable_structured = envelope(unavailable)
    assert unavailable.is_error is True
    assert unavailable_text.startswith("Error: Telegram is not reachable")
    unavailable_error = error_of(unavailable_structured)
    assert unavailable_error["code"] == "telegram_unavailable"
    assert unavailable_error["retryable"] is True
    assert unavailable_error["retry_after_s"] == 2

    rejected_text, rejected_structured = envelope(rejected)
    assert rejected_text.startswith("Error: Telegram rejected the message")
    rejected_error = error_of(rejected_structured)
    assert rejected_error["code"] == "telegram_rejected"
    assert rejected_error["retryable"] is False


# --------------------------------------------------------------------------- #
# get_status (§3.7.6)
# --------------------------------------------------------------------------- #


async def test_get_status_returns_a_read_only_snapshot() -> None:
    async with running_gateway() as gateway:
        async with mcp_session(gateway) as session:
            first = await session.call_tool("get_status", {})
            second = await session.call_tool("get_status", {})
        text, structured = envelope(first)
        envelope(second)

        assert first.is_error is False
        assert text.startswith("Status.")
        assert set(structured) == {"gateway", "telegram", "studio", "updated_at"}
        assert structured["gateway"]["version"] == gateway.server.version
        assert structured["telegram"]["reachable"] is True
        assert structured["studio"]["model_loaded"] is True
        # Purely a read: no record was created and only the status port was consulted.
        assert gateway.services.approval.records == ()
        assert gateway.services.question.records == ()
        assert gateway.services.notification.requests == []
        assert gateway.services.approval.presented == []
        assert gateway.services.status.calls == 2


async def test_get_status_degrades_to_a_mapped_error_instead_of_crashing() -> None:
    services = make_services(status=FakeStatusPort(raises=True))
    async with running_gateway(services=services) as gateway:
        async with mcp_session(gateway) as session:
            result = await session.call_tool("get_status", {})
    text, structured = envelope(result)
    assert result.is_error is True
    assert text.startswith("Error: internal gateway error")
    assert error_of(structured)["code"] == "internal"
    assert "status unavailable" not in text


# --------------------------------------------------------------------------- #
# send_file (§3.7.5)
# --------------------------------------------------------------------------- #


async def test_send_file_delivers_a_stored_artifact_and_returns_only_a_send_id() -> None:
    artifact_id = valid_artifact_id()
    async with running_gateway() as gateway:
        async with mcp_session(gateway) as session:
            result = await session.call_tool(
                "send_file",
                {"artifact_id": artifact_id, "caption": "Your report", "kind": "document"},
            )
        text, structured = envelope(result)
        assert result.is_error is False
        assert text.startswith("Delivered.")
        assert structured["status"] == "delivered"
        assert structured["send_id"].startswith("snd_")
        assert structured["size_bytes"] == 1_234
        assert structured["sha256"] == "a" * 64
        assert structured["caption"] == "Your report"
        # A Telegram file_id is never returned to the model (§3.6.2).
        assert artifact_id not in text
        assert "artifact_id" not in structured and "file_id" not in structured

        calls = gateway.services.artifact.calls
        assert len(calls) == 1
        assert calls[0][0] == artifact_id
        assert calls[0][1] == 4_242_424_242
        assert calls[0][2] == "Your report"
        assert calls[0][3] == 60.0


async def test_send_file_rejects_a_path_or_a_malformed_id_without_touching_egress() -> None:
    async with running_gateway() as gateway:
        async with mcp_session(gateway) as session:
            path = await session.call_tool(
                "send_file", {"artifact_id": "C:\\Users\\owner\\report.txt"}
            )
            traversal = await session.call_tool("send_file", {"artifact_id": "../../etc/passwd"})
            too_short = await session.call_tool("send_file", {"artifact_id": "art_short"})
        assert gateway.services.artifact.calls == []

    for result, expected in (
        (path, "artifact_id"),
        (traversal, "artifact_id"),
        (too_short, "artifact_id"),
    ):
        text, structured = envelope(result)
        assert result.is_error is True
        assert f"invalid argument '{expected}'" in text
        assert error_of(structured)["code"] == "invalid_argument"


async def test_send_file_maps_missing_and_oversized_artifacts() -> None:
    missing = FakeArtifactPort(ok=False, error_code="artifact_missing")
    oversized = FakeArtifactPort(ok=False, error_code="artifact_too_large")
    async with running_gateway(services=make_services(artifact=missing)) as gateway:
        async with mcp_session(gateway) as session:
            missing_result = await session.call_tool(
                "send_file", {"artifact_id": valid_artifact_id()}
            )
    async with running_gateway(services=make_services(artifact=oversized)) as gateway:
        async with mcp_session(gateway) as session:
            oversized_result = await session.call_tool(
                "send_file", {"artifact_id": valid_artifact_id("ZYXWVUTSRQPONMLKJIHGFe")}
            )

    missing_text, missing_structured = envelope(missing_result)
    assert missing_text.startswith("Error: artifact not found")
    assert error_of(missing_structured)["code"] == "artifact_missing"
    assert error_of(missing_structured)["retryable"] is False

    oversized_text, oversized_structured = envelope(oversized_result)
    assert oversized_text.startswith("Error: artifact is larger than the egress limit")
    assert error_of(oversized_structured)["code"] == "artifact_too_large"


async def test_send_file_dedupes_the_same_artifact_and_maps_a_raising_egress() -> None:
    artifact_id = valid_artifact_id("qwertyuiopasdfghjklzxcvb")
    async with running_gateway() as gateway:
        async with mcp_session(gateway) as session:
            first = await session.call_tool("send_file", {"artifact_id": artifact_id})
            second = await session.call_tool("send_file", {"artifact_id": artifact_id})
        assert len(gateway.services.artifact.calls) == 1
        _, first_structured = envelope(first)
        _, second_structured = envelope(second)
        assert first_structured["send_id"] == second_structured["send_id"]

    raising = FakeArtifactPort(raises=True)
    async with running_gateway(services=make_services(artifact=raising)) as gateway:
        async with mcp_session(gateway) as session:
            failed = await session.call_tool("send_file", {"artifact_id": artifact_id})
    failed_text, failed_structured = envelope(failed)
    assert failed_text.startswith("Error: internal gateway error")
    assert error_of(failed_structured)["code"] == "internal"


# --------------------------------------------------------------------------- #
# Argument validation and the tool allowlist (§3.7, §3.14, §3.16)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("tool", "arguments", "field"),
    [
        ("notify_user", {}, "message"),
        ("notify_user", {"message": "x", "extra": 1}, "extra"),
        ("notify_user", {"message": 5}, "message"),
        ("notify_user", {"message": "x" * 4001}, "message"),
        ("notify_user", {"message": "x", "level": "shout"}, "level"),
        ("request_approval", {"action": "ab", "summary": "s"}, "action"),
        ("request_approval", {"action": "abc", "summary": "s", "risk": "extreme"}, "risk"),
        ("request_approval", {"action": "abc", "summary": "s", "timeout_s": "60"}, "timeout_s"),
        ("request_approval", {"action": "abc", "summary": "s", "timeout_s": 4}, "timeout_s"),
        ("wait_for_approval", {"approval_id": "nope"}, "approval_id"),
        ("ask_user", {"question": "q", "options": ["only-one"]}, "options"),
        ("ask_user", {"question": "q", "options": [str(index) for index in range(11)]}, "options"),
        ("ask_user", {"question": "q", "allow_free_text": 1}, "allow_free_text"),
        (
            "ask_user",
            {"question": "q", "options": ["a", "b", "c", "d", "e", "f", "g", "h", "i", "j", "k"]},
            "options",
        ),
        ("ask_user", {"question": "q", "timeout_s": 4}, "timeout_s"),
        ("send_file", {"artifact_id": "../etc/passwd"}, "artifact_id"),
        ("get_status", {"unexpected": True}, "unexpected"),
    ],
)
async def test_invalid_arguments_name_the_offending_field(
    tool: str, arguments: dict[str, Any], field: str
) -> None:
    async with running_gateway() as gateway:
        async with mcp_session(gateway) as session:
            result = await session.call_tool(tool, arguments)

    text, structured = envelope(result)
    assert result.is_error is True, tool
    assert text.startswith(f"Error: invalid argument '{field}'"), text
    error = error_of(structured)
    assert error["code"] == "invalid_argument"
    assert error["retryable"] is False
    # Nothing reached a port: validation happens before any delivery.
    assert gateway.services.notification.requests == []
    assert gateway.services.approval.presented == []
    assert gateway.services.question.presented == []
    assert gateway.services.artifact.calls == []
    assert gateway.services.approval.records == ()
    assert gateway.services.question.records == ()


async def test_all_seven_frozen_tools_are_callable_through_a_real_client() -> None:
    """The acceptance sentence: a real MCP client discovers *and calls* the seven tools."""
    approval = FakeApprovalPort(block=False)
    question = FakeQuestionPort(block=False)
    services = make_services(approval=approval, question=question)
    async with running_gateway(services=services) as gateway:
        async with mcp_session(gateway) as session:
            notified = await session.call_tool("notify_user", {"message": "Seven-tool probe."})
            requested = await session.call_tool("request_approval", dict(APPROVAL_ARGS))
            requested_structured = dict(requested.structured_content or {})
            waited = await session.call_tool(
                "wait_for_approval", {"approval_id": requested_structured["approval_id"]}
            )
            asked = await session.call_tool("ask_user", {"question": "Seven-tool probe?"})
            sent = await session.call_tool("send_file", {"artifact_id": valid_artifact_id()})
            status = await session.call_tool("get_status", {})
            workspace_sent = await session.call_tool(
                "send_workspace_file", {"path": "C:\\workspace\\probe.png"}
            )

    results = {
        "notify_user": notified,
        "request_approval": requested,
        "wait_for_approval": waited,
        "ask_user": asked,
        "send_file": sent,
        "get_status": status,
        "send_workspace_file": workspace_sent,
    }
    assert set(results) == set(catalog.TOOL_NAMES)
    for name, result in results.items():
        text, structured = envelope(result)
        assert result.is_error is False, (name, text)
        assert structured, name


async def test_an_unknown_tool_is_a_jsonrpc_error_not_a_probeable_result() -> None:
    async with running_gateway() as gateway:
        async with mcp_session(gateway) as session:
            with pytest.raises(MCPError) as raised:
                await session.call_tool("run_shell", {"command": "whoami"})
        async with open_http(gateway) as client:
            raw = await client.post(
                "/mcp",
                content=json.dumps(call_body("approve_everything", {})),
                headers=json_headers(),
            )

    assert raised.value.code == -32602
    assert "Unknown tool" in raised.value.message
    assert raw.status_code == 200
    assert raw.json()["error"]["code"] == -32602
    assert gateway.services.approval.records == ()
    assert gateway.services.notification.requests == []
