"""The seventh tool ``send_workspace_file``: schema, C3 envelope, C4 audit, C6 bound.

Every test drives the real :class:`GatewayRuntime` against the in-memory fakes, so
nothing touches a real filesystem, Telegram or Studio. The exact frozen table of
``docs/INTERFACES.md`` §3.7.7 is asserted code by code, including the error object
shape (``structuredContent.error`` carries ``next_action`` and, after ingestion,
``artifact_id``/``sha256``/``size_bytes`` — never top-level extras).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import pytest
from mcp_support import (
    FAKE_NOW,
    OWNER_CHAT_ID,
    FakeApprovalPort,
    FakeArtifactPort,
    FakeNotificationPort,
    FakeQuestionPort,
    FakeStatusPort,
    FakeWorkspaceIngress,
    RecordingAudit,
    captured_logs,
    make_runtime,
    make_services,
    make_settings,
    valid_artifact_id,
)

from unsloth_remote.config import GatewayRateLimits
from unsloth_remote.mcp.gateway_tools import GatewayRuntime, ToolResult
from unsloth_remote.mcp.services import GatewayServices
from unsloth_remote.ports import ArtifactState, MediaKind, MediaRecord

SESSION = "urms_" + "a" * 32
TOKEN_ID = "tok_000000000000"
PATH_CANARY = "C:\\Users\\owner\\private-workspace\\report.png"
FILENAME_CANARY = "report.png"
SECRET_CAPTION = "sk-unsloth-" + "e" * 32


async def call(
    runtime: GatewayRuntime, name: str, arguments: Mapping[str, Any] | None = None
) -> ToolResult:
    """Invoke one tool with the audit correlation ids the ASGI layer would supply."""
    return await runtime.call_tool(
        name, arguments if arguments is not None else {}, session_id=SESSION, token_id=TOKEN_ID
    )


@dataclass(frozen=True, slots=True)
class ErrorRow:
    retryable: bool
    retry_after_s: int | None
    message: str
    next_action: str


#: Frozen §3.7.7 table, verbatim.
EXPECTED_ERRORS: dict[str, ErrorRow] = {
    "workspace_root_not_configured": ErrorRow(
        False,
        None,
        "Error: no workspace root is configured or usable. Ask the owner to set "
        "media.workspace_roots; do not retry.",
        "Ask the owner to create a workspace root or configure `media.workspace_roots`.",
    ),
    "workspace_path_not_found": ErrorRow(
        False,
        None,
        "Error: the workspace file was not found. Check the path inside the configured "
        "root; do not retry.",
        "Check the path inside the configured workspace; do not guess.",
    ),
    "workspace_path_outside_root": ErrorRow(
        False,
        None,
        "Error: the path is outside the configured workspace roots. Use only files inside "
        "them; do not retry.",
        "Use only a regular file inside a configured workspace root; do not retry.",
    ),
    "workspace_path_ambiguous": ErrorRow(
        False,
        None,
        "Error: a relative path is ambiguous with multiple workspace roots. Pass an "
        "absolute path; do not retry.",
        "Pass an absolute path, or configure exactly one workspace root.",
    ),
    "workspace_path_not_regular": ErrorRow(
        False,
        None,
        "Error: the workspace path is not a regular file. Pass a file, not a directory or device.",
        "Pass a regular file path, not a directory or device.",
    ),
    "workspace_path_symlink": ErrorRow(
        False,
        None,
        "Error: the workspace path is a link or reparse point. Pass the real file path; "
        "do not retry.",
        "Pass the real file path; links, junctions and reparse points are refused.",
    ),
    "media_too_large": ErrorRow(
        False,
        None,
        "Error: the file is too large for media ingress. Use a smaller file; do not retry.",
        "Use a smaller file within `media.max_upload_bytes`.",
    ),
    "media_type_rejected": ErrorRow(
        False,
        None,
        "Error: that file type is not accepted. Use a supported media type.",
        "Use a supported media type detected by content.",
    ),
    "media_quota_exceeded": ErrorRow(
        True,
        60,
        "Error: the media store quota is full. Retry after 60s or free space.",
        "Wait for cleanup or free media quota, then retry once.",
    ),
    "media_disk_full": ErrorRow(
        True,
        60,
        "Error: not enough disk space; nothing was stored. Retry after 60s.",
        "Free disk space, then retry once.",
    ),
    "storage_busy": ErrorRow(
        True,
        5,
        "Error: storage is busy. Retry after 5s.",
        "Retry after 5s; if `artifact_id` is present call `send_file` instead.",
    ),
    "telegram_unavailable": ErrorRow(
        True,
        5,
        "Error: Telegram is not reachable; nothing was delivered. Retry after 5s.",
        "Retry `send_file` with the returned `artifact_id` after 5s; do not re-ingest.",
    ),
    "telegram_rejected": ErrorRow(
        False,
        None,
        "Error: Telegram rejected the upload; the owner must restart the bot. Do not retry.",
        "Do not retry; tell the owner to restart the bot; the `artifact_id` may be sent "
        "later via `send_file`.",
    ),
    "telegram_too_large": ErrorRow(
        False,
        None,
        "Error: the file exceeds Telegram's upload limit. Do not retry; tell the owner.",
        "Do not retry this file; tell the owner it exceeds the upload limit.",
    ),
}

INGEST_ONLY_CODES = (
    "workspace_root_not_configured",
    "workspace_path_not_found",
    "workspace_path_outside_root",
    "workspace_path_ambiguous",
    "workspace_path_not_regular",
    "workspace_path_symlink",
    "media_too_large",
    "media_type_rejected",
    "media_quota_exceeded",
    "media_disk_full",
)

EGRESS_CODES = (
    "storage_busy",
    "telegram_unavailable",
    "telegram_rejected",
    "telegram_too_large",
)


def _assert_workspace_error(
    result: ToolResult,
    code: str,
    *,
    artifact_id: str | None = None,
    sha256: str | None = None,
    size_bytes: int | None = None,
) -> None:
    """Assert the full C3 envelope for one table row."""
    row = EXPECTED_ERRORS[code]
    assert result.is_error is True
    assert result.text == row.message
    assert len(result.text) <= 300
    assert set(result.structured) == {"error"}
    error = result.structured["error"]
    assert isinstance(error, dict)
    assert error["code"] == code
    assert error["message"] == row.message
    assert error["retryable"] is row.retryable
    assert "retry_after_s" in error
    assert error["retry_after_s"] == row.retry_after_s
    assert error["next_action"] == row.next_action
    assert len(row.next_action) <= 300
    assert (
        "artifact_id" not in error if artifact_id is None else error["artifact_id"] == artifact_id
    )
    if artifact_id is not None:
        assert error["sha256"] == sha256
        assert error["size_bytes"] == size_bytes
    else:
        assert "sha256" not in error
        assert "size_bytes" not in error
    assert PATH_CANARY not in result.text
    assert FILENAME_CANARY not in result.text
    assert PATH_CANARY not in repr(result.structured)


# --------------------------------------------------------------------------- #
# Success path
# --------------------------------------------------------------------------- #


async def test_send_workspace_file_ingests_then_sends_and_returns_the_frozen_shape() -> None:
    workspace = FakeWorkspaceIngress(sha256="c" * 64, size_bytes=4_096, kind=MediaKind.image)
    artifact = FakeArtifactPort(status="delivered")
    services = make_services(workspace=workspace, artifact=artifact)
    runtime = make_runtime(services=services)
    result = await call(
        runtime,
        "send_workspace_file",
        {
            "path": PATH_CANARY,
            "caption": "  Chart\x00 __MCP_UI__:ready  ",
            "kind": "document",  # advisory hint only; stored image wins
        },
    )
    assert result.is_error is False
    assert result.text.startswith("Delivered. send_id snd_")
    structured = result.structured
    assert set(structured) == {
        "status",
        "send_id",
        "artifact_id",
        "size_bytes",
        "sha256",
        "kind",
        "caption",
        "server_time",
    }
    assert structured["status"] == "delivered"
    assert structured["send_id"].startswith("snd_")
    assert structured["artifact_id"] == workspace._artifact_id
    assert structured["sha256"] == "c" * 64
    assert structured["size_bytes"] == 4_096
    assert structured["kind"] == "image"
    assert structured["caption"] == "Chart ready"
    assert structured["server_time"].endswith("Z")
    assert PATH_CANARY not in result.text and PATH_CANARY not in repr(structured)
    assert FILENAME_CANARY not in result.text and FILENAME_CANARY not in repr(structured)

    assert workspace.calls == [PATH_CANARY]
    assert artifact.calls == [
        (workspace._artifact_id, OWNER_CHAT_ID, "Chart ready", 60.0),
    ]
    assert (
        runtime.state.send_dedupe.get(
            (workspace._artifact_id, str(OWNER_CHAT_ID)), runtime.state.clock.monotonic()
        )
        is not None
    )


async def test_send_workspace_file_reports_queued() -> None:
    services = make_services(artifact=FakeArtifactPort(status="queued"))
    result = await call(
        make_runtime(services=services), "send_workspace_file", {"path": PATH_CANARY}
    )
    assert result.is_error is False
    assert result.text.startswith("Queued. send_id snd_")
    assert result.structured["status"] == "queued"


# --------------------------------------------------------------------------- #
# Schema validation: zero filesystem access
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("arguments", "field"),
    [
        ({}, "path"),
        ({"path": ""}, "path"),
        ({"path": "x" * 4097}, "path"),
        ({"path": 5}, "path"),
        ({"path": PATH_CANARY, "caption": "x" * 1001}, "caption"),
        ({"path": PATH_CANARY, "caption": 5}, "caption"),
        ({"path": PATH_CANARY, "kind": "spreadsheet"}, "kind"),
        ({"path": PATH_CANARY, "unknown": True}, "unknown"),
    ],
)
async def test_schema_failures_use_zero_filesystem_access(
    arguments: Mapping[str, Any], field: str
) -> None:
    workspace = FakeWorkspaceIngress()
    artifact = FakeArtifactPort()
    runtime = make_runtime(services=make_services(workspace=workspace, artifact=artifact))
    result = await call(runtime, "send_workspace_file", arguments)
    assert result.is_error is True
    assert result.text.startswith(f"Error: invalid argument '{field}'")
    assert len(result.text) <= 300
    assert set(result.structured) == {"error"}
    error = result.structured["error"]
    assert error["code"] == "invalid_argument"
    assert error["retryable"] is False
    assert error["retry_after_s"] is None
    assert isinstance(error["next_action"], str) and len(error["next_action"]) <= 300
    assert workspace.calls == []
    assert artifact.calls == []
    assert PATH_CANARY not in result.text
    assert PATH_CANARY not in repr(result.structured)


async def test_secret_shaped_caption_refuses_before_ingest_and_leaks_nothing() -> None:
    workspace = FakeWorkspaceIngress()
    artifact = FakeArtifactPort()
    audit = RecordingAudit()
    runtime = make_runtime(
        services=make_services(workspace=workspace, artifact=artifact), audit=audit
    )
    with captured_logs() as logs:
        result = await call(
            runtime,
            "send_workspace_file",
            {"path": PATH_CANARY, "caption": f"token {SECRET_CAPTION}"},
        )
    assert result.is_error is True
    assert result.text.startswith("Error: invalid argument 'caption'")
    error = result.structured["error"]
    assert error["code"] == "invalid_argument"
    assert error["retryable"] is False
    assert error["retry_after_s"] is None
    assert isinstance(error["next_action"], str)
    assert SECRET_CAPTION not in result.text
    assert SECRET_CAPTION not in repr(result.structured)
    assert SECRET_CAPTION not in "\n".join(logs)
    assert SECRET_CAPTION not in repr(audit.events)
    assert PATH_CANARY not in "\n".join(logs)
    assert PATH_CANARY not in repr(audit.events)
    assert workspace.calls == []
    assert artifact.calls == []
    assert "gateway.secret_shaped_content" in audit.names()


async def test_caption_that_empties_after_sanitising_is_refused_before_ingest() -> None:
    workspace = FakeWorkspaceIngress()
    result = await call(
        make_runtime(services=make_services(workspace=workspace)),
        "send_workspace_file",
        {"path": PATH_CANARY, "caption": "\x00__MCP_UI__:   "},
    )
    assert result.is_error is True
    assert result.structured["error"]["code"] == "invalid_argument"
    assert workspace.calls == []


# --------------------------------------------------------------------------- #
# Error table: ingest codes, egress codes, envelopes
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("code", INGEST_ONLY_CODES)
async def test_ingest_errors_map_the_frozen_envelope(code: str) -> None:
    workspace = FakeWorkspaceIngress(error_code=code)
    artifact = FakeArtifactPort()
    audit = RecordingAudit()
    runtime = make_runtime(
        services=make_services(workspace=workspace, artifact=artifact), audit=audit
    )
    result = await call(runtime, "send_workspace_file", {"path": PATH_CANARY})
    _assert_workspace_error(result, code)
    assert workspace.calls == [PATH_CANARY]
    assert artifact.calls == []
    row = audit.rows("gateway.call.audited")[-1]
    assert row["outcome"] == "rejected"
    assert row["error_code"] == code
    assert "artifact_id" not in row


async def test_ingest_storage_busy_maps_the_frozen_envelope() -> None:
    workspace = FakeWorkspaceIngress(error_code="storage_busy")
    artifact = FakeArtifactPort()
    runtime = make_runtime(services=make_services(workspace=workspace, artifact=artifact))
    result = await call(runtime, "send_workspace_file", {"path": PATH_CANARY})
    _assert_workspace_error(result, "storage_busy")
    assert artifact.calls == []


@pytest.mark.parametrize("code", EGRESS_CODES)
async def test_egress_errors_return_artifact_id_sha_and_size_without_reingest(code: str) -> None:
    workspace = FakeWorkspaceIngress(sha256="d" * 64, size_bytes=3_210)
    artifact = FakeArtifactPort(ok=False, status="failed", error_code=code)
    audit = RecordingAudit()
    runtime = make_runtime(
        services=make_services(workspace=workspace, artifact=artifact), audit=audit
    )
    result = await call(runtime, "send_workspace_file", {"path": PATH_CANARY, "caption": "Report"})
    _assert_workspace_error(
        result,
        code,
        artifact_id=workspace._artifact_id,
        sha256="d" * 64,
        size_bytes=3_210,
    )
    # Exactly one ingest and one send attempt: the tool never re-ingests on failure.
    assert workspace.calls == [PATH_CANARY]
    assert len(artifact.calls) == 1
    assert artifact.calls[0][0] == workspace._artifact_id
    row = audit.rows("gateway.call.audited")[-1]
    assert row["outcome"] == "rejected"
    assert row["error_code"] == code
    assert row["artifact_id"] == workspace._artifact_id
    assert row["sha256"] == "d" * 64
    assert row["size_bytes"] == 3_210
    assert PATH_CANARY not in repr(row)
    assert FILENAME_CANARY not in repr(row)


async def test_egress_exception_maps_to_internal_with_artifact_id_and_no_reingest() -> None:
    workspace = FakeWorkspaceIngress()
    artifact = FakeArtifactPort(raises=True)
    runtime = make_runtime(services=make_services(workspace=workspace, artifact=artifact))
    result = await call(runtime, "send_workspace_file", {"path": PATH_CANARY})
    assert result.is_error is True
    error = result.structured["error"]
    assert error["code"] == "internal"
    assert error["retryable"] is True
    assert error["retry_after_s"] is None
    assert error["artifact_id"] == workspace._artifact_id
    assert error["sha256"] == workspace._sha256
    assert error["size_bytes"] == workspace._size_bytes
    assert "exploded" not in result.text
    assert len(workspace.calls) == 1


async def test_workspace_resolver_exception_maps_to_internal_without_path_or_body() -> None:
    workspace = FakeWorkspaceIngress(raises=True)
    artifact = FakeArtifactPort()
    audit = RecordingAudit()
    runtime = make_runtime(
        services=make_services(workspace=workspace, artifact=artifact), audit=audit
    )
    with captured_logs() as logs:
        result = await call(runtime, "send_workspace_file", {"path": PATH_CANARY})
    assert result.is_error is True
    assert result.structured["error"]["code"] == "internal"
    assert result.structured["error"]["retry_after_s"] is None
    assert result.structured["error"]["next_action"]
    assert "exploded" not in result.text
    assert PATH_CANARY not in result.text and PATH_CANARY not in repr(result.structured)
    assert PATH_CANARY not in "\n".join(logs)
    assert PATH_CANARY not in repr(audit.events)
    assert artifact.calls == []


async def test_unready_record_from_resolver_fails_closed_as_storage_busy() -> None:
    workspace = FakeWorkspaceIngress(state=ArtifactState.ingesting)
    artifact = FakeArtifactPort()
    runtime = make_runtime(services=make_services(workspace=workspace, artifact=artifact))
    result = await call(runtime, "send_workspace_file", {"path": PATH_CANARY})
    _assert_workspace_error(result, "storage_busy")
    assert artifact.calls == []


def test_error_messages_and_next_actions_fit_the_budget() -> None:
    for code, row in EXPECTED_ERRORS.items():
        assert len(row.message) <= 300, code
        assert len(row.next_action) <= 300, code
        assert "\n" not in row.message and "\n" not in row.next_action


# --------------------------------------------------------------------------- #
# Shared rate limit, C6 memory bound, default fail-closed seam
# --------------------------------------------------------------------------- #


async def test_workspace_file_shares_the_send_file_rate_limit_in_both_directions() -> None:
    settings = make_settings(
        rate_limits=GatewayRateLimits(global_=20, send_file=1, get_status=5, notify_user=5)
    )
    services = make_services(workspace=FakeWorkspaceIngress(), artifact=FakeArtifactPort())
    runtime = make_runtime(settings=settings, services=services)
    assert (
        await call(runtime, "send_file", {"artifact_id": valid_artifact_id()})
    ).is_error is False
    refused = await call(runtime, "send_workspace_file", {"path": PATH_CANARY})
    assert refused.is_error is True
    error = refused.structured["error"]
    assert error["code"] == "rate_limited"
    assert error["retry_after_s"] >= 1
    assert error["next_action"] == "Wait for retry_after_s, then call again once."
    assert services.workspace.calls == []  # type: ignore[attr-defined]

    services2 = make_services(workspace=FakeWorkspaceIngress(), artifact=FakeArtifactPort())
    runtime2 = make_runtime(settings=settings, services=services2)
    assert (await call(runtime2, "send_workspace_file", {"path": PATH_CANARY})).is_error is False
    refused2 = await call(runtime2, "send_file", {"artifact_id": valid_artifact_id()})
    assert refused2.structured["error"]["code"] == "rate_limited"


class _BlockingWorkspaceIngress(FakeWorkspaceIngress):
    """A fake resolver that holds the ingest open until the test releases it."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def ingest(self, path: str) -> MediaRecord:
        self.calls.append(path)
        self.entered.set()
        await self.release.wait()
        return MediaRecord(
            artifact_id=self._artifact_id,
            sha256=self._sha256,
            size_bytes=self._size_bytes,
            detected_mime="image/png",
            declared_mime=None,
            kind=self._kind,
            state=self._state,
            display_name=None,
            created_at=FAKE_NOW,
            expires_at=None,
        )


async def test_workspace_ingest_gate_bounds_concurrency_and_refuses_as_storage_busy() -> None:
    workspace = _BlockingWorkspaceIngress()
    artifact = FakeArtifactPort()
    runtime = make_runtime(services=make_services(workspace=workspace, artifact=artifact))
    first = asyncio.create_task(call(runtime, "send_workspace_file", {"path": "C:\\ws\\first.png"}))
    await asyncio.wait_for(workspace.entered.wait(), timeout=2.0)
    second = await call(runtime, "send_workspace_file", {"path": "C:\\ws\\second.png"})
    _assert_workspace_error(second, "storage_busy")
    assert workspace.calls == ["C:\\ws\\first.png"]
    assert artifact.calls == []
    workspace.release.set()
    finished = await first
    assert finished.is_error is False
    assert runtime.state.workspace_ingest.active == 0
    third = await call(runtime, "send_workspace_file", {"path": "C:\\ws\\third.png"})
    assert third.is_error is False
    assert len(workspace.calls) == 2


async def test_default_gateway_services_without_workspace_fails_closed() -> None:
    services = GatewayServices(
        owner_chat_id=OWNER_CHAT_ID,
        notification=FakeNotificationPort(),
        approval=FakeApprovalPort(),
        question=FakeQuestionPort(),
        artifact=FakeArtifactPort(),
        status=FakeStatusPort(),
    )
    result = await call(
        make_runtime(services=services), "send_workspace_file", {"path": PATH_CANARY}
    )
    _assert_workspace_error(result, "workspace_root_not_configured")


# --------------------------------------------------------------------------- #
# C4 audit fields: ids/digests only, never path/filename/bytes
# --------------------------------------------------------------------------- #


async def test_success_audit_row_carries_artifact_fields_and_no_path() -> None:
    workspace = FakeWorkspaceIngress(sha256="f" * 64, size_bytes=1_234)
    audit = RecordingAudit()
    runtime = make_runtime(
        services=make_services(workspace=workspace, artifact=FakeArtifactPort()), audit=audit
    )
    with captured_logs() as logs:
        result = await call(
            runtime, "send_workspace_file", {"path": PATH_CANARY, "caption": "A file"}
        )
    assert result.is_error is False
    row = audit.rows("gateway.call.audited")[-1]
    assert row["tool"] == "send_workspace_file"
    assert re.fullmatch(r"[0-9a-f]{64}", str(row["args_digest"]))
    assert row["artifact_id"] == workspace._artifact_id
    assert row["sha256"] == "f" * 64
    assert row["size_bytes"] == 1_234
    assert row["outcome"] == "ok"
    assert row["error_code"] is None
    assert str(row["send_id"]).startswith("snd_")
    everything = repr(audit.events) + "\n" + "\n".join(logs)
    assert PATH_CANARY not in everything
    assert FILENAME_CANARY not in everything
    assert "A file" not in everything
    assert "path" not in row or row.get("path") is None
    assert "filename" not in row
