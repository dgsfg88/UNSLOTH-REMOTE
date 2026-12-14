"""P7-9 journey: ``send_workspace_file`` over the real gateway, store, egress and audit.

Every test drives the real loopback MCP gateway, the real ``FileMediaStore``,
``MediaArtifactEgress`` and ``WorkspaceFileIngress`` over a temporary workspace root
and a real SQLite database; only the Telegram uploader is a recording fake. The
production gateway audit sink persists ``gateway.call.audited`` rows into the real
``audit`` repository so the artifact id, digest and size can be asserted without a
path, filename or file bytes ever reaching the row.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import fixture_builders as fb
import pytest
from gateway_support import record_text
from journey_support import (
    OWNER_CHAT_ID,
    RecordingUploader,
    audit_rows,
    capture_product_logs,
    journey_session,
    open_journey,
    text_and_structured,
    wait_until,
)

from unsloth_remote.ports import Outcome, UploadReceipt

pytestmark = pytest.mark.e2e

WORKSPACE_ERROR_MESSAGES = {
    "workspace_root_not_configured": (
        "Error: no workspace root is configured or usable. Ask the owner to set "
        "media.workspace_roots; do not retry."
    ),
    "workspace_path_outside_root": (
        "Error: the path is outside the configured workspace roots. Use only files inside "
        "them; do not retry."
    ),
    "workspace_path_not_found": (
        "Error: the workspace file was not found. Check the path inside the configured "
        "root; do not retry."
    ),
    "telegram_unavailable": (
        "Error: Telegram is not reachable; nothing was delivered. Retry after 5s."
    ),
}

WORKSPACE_NEXT_ACTIONS = {
    "workspace_root_not_configured": (
        "Ask the owner to create a workspace root or configure `media.workspace_roots`."
    ),
    "workspace_path_outside_root": (
        "Use only a regular file inside a configured workspace root; do not retry."
    ),
    "workspace_path_not_found": "Check the path inside the configured workspace; do not guess.",
    "telegram_unavailable": (
        "Retry `send_file` with the returned `artifact_id` after 5s; do not re-ingest."
    ),
}


def _workspace_error(result: Any) -> dict[str, Any]:
    """Return ``structuredContent.error`` from a refused workspace tool result."""
    assert result.is_error is True
    assert result.structured_content is not None
    structured = dict(result.structured_content)
    assert set(structured) == {"error"}
    error = structured["error"]
    assert isinstance(error, dict)
    return dict(error)


def _audit_rows_for(rows: tuple[Any, ...], tool: str) -> list[Any]:
    """Return persisted ``gateway.call.audited`` rows for one tool."""
    return [row for row in rows if row.event == "gateway.call.audited" and row.tool == tool]


# --------------------------------------------------------------------------- #
# Success: real temp root -> ingest -> egress -> persisted audit row
# --------------------------------------------------------------------------- #


async def test_journey_workspace_file_success_returns_artifact_and_audits_without_path(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    data = fb.tiny_png()
    digest = hashlib.sha256(data).hexdigest()
    source = root / "chart.png"
    source.write_bytes(data)

    with capture_product_logs() as records:
        async with open_journey(tmp_path, workspace_roots=[root], record_gateway_audit=True) as h:
            async with journey_session(h) as session:
                listed = await session.list_tools()
                result = await session.call_tool(
                    "send_workspace_file",
                    {"path": str(source), "caption": "Chart ready", "kind": "document"},
                )
            record = None
            if result.structured_content is not None:
                record = await h.database.media.get(str(result.structured_content["artifact_id"]))
            rows = await wait_until(
                lambda: audit_rows(h),
                lambda current: bool(_audit_rows_for(current, "send_workspace_file")),
            )

    # Discovery still exposes exactly the seven frozen tools, including the seventh.
    names = [tool.name for tool in listed.tools]
    assert len(names) == 7
    assert "send_workspace_file" in names
    assert "send_file" in names

    text, structured = text_and_structured(result)
    assert result.is_error is False
    assert text.startswith("Delivered. send_id snd_")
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
    assert structured["size_bytes"] == len(data)
    assert structured["sha256"] == digest
    # The stored detected kind wins over the advisory hint.
    assert structured["kind"] == "image"
    assert structured["caption"] == "Chart ready"
    artifact_id = str(structured["artifact_id"])
    assert artifact_id.startswith("art_")

    # The fake Telegram uploader saw the verified bytes, digest and generated filename.
    assert len(h.uploader.calls) == 1
    upload = h.uploader.calls[0]
    assert upload.chat_id == OWNER_CHAT_ID
    assert upload.payload == data
    assert upload.handle_size_bytes == len(data)
    assert upload.handle_sha256 == digest
    assert upload.handle_detected_mime == "image/png"
    assert upload.handle_filename == f"{artifact_id}.png"
    assert upload.handle_has_path is False
    assert upload.caption == "Chart ready"
    assert upload.filename == f"{artifact_id}.png"
    assert upload.mime == "image/png"

    assert record is not None
    assert record.artifact_id == artifact_id
    assert record.direction == "egress"
    assert record.detected_mime == "image/png"
    assert record.sha256 == digest
    assert record.size_bytes == len(data)
    assert record.display_name == "chart.png"

    # The persisted tier-1 audit row carries id/digest/size and never the path or name.
    workspace_rows = _audit_rows_for(rows, "send_workspace_file")
    assert len(workspace_rows) == 1
    row = workspace_rows[0]
    assert row.outcome is Outcome.ok
    assert row.error_code is None
    assert row.artifact_id == artifact_id
    assert row.send_id == structured["send_id"]
    assert row.sha256 == digest
    assert row.size_bytes == len(data)
    assert len(str(row.args_digest)) == 64

    response_text = text + json.dumps(structured)
    for forbidden in (str(source), "chart.png", str(root)):
        assert forbidden not in response_text
        assert forbidden not in repr(rows)

    output = capfd.readouterr()
    product_text = "\n".join(record_text(item) for item in records)
    everything = "\n".join([product_text, output.out, output.err])
    assert "app.workspace_ingested" in everything or "workspace_ingested" in everything
    assert str(source) not in everything
    assert "chart.png" not in everything


# --------------------------------------------------------------------------- #
# Refusals: outside root and missing/empty root
# --------------------------------------------------------------------------- #


async def test_journey_outside_root_is_refused_without_upload_or_artifact(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(fb.tiny_png())

    async with open_journey(tmp_path, workspace_roots=[root]) as h:
        async with journey_session(h) as session:
            result = await session.call_tool("send_workspace_file", {"path": str(outside)})

    error = _workspace_error(result)
    assert error["code"] == "workspace_path_outside_root"
    assert error["message"] == WORKSPACE_ERROR_MESSAGES["workspace_path_outside_root"]
    assert error["next_action"] == WORKSPACE_NEXT_ACTIONS["workspace_path_outside_root"]
    assert error["retryable"] is False
    assert error["retry_after_s"] is None
    assert "artifact_id" not in error
    response_text = str(result.content[0].text)
    assert str(tmp_path) not in response_text
    assert "outside.png" not in response_text
    assert h.uploader.calls == []


@pytest.mark.parametrize("root_mode", ["empty", "missing"])
async def test_journey_missing_or_empty_workspace_root_fails_closed(
    tmp_path: Path, root_mode: str
) -> None:
    candidate = tmp_path / "present.png"
    candidate.write_bytes(fb.tiny_png())
    if root_mode == "empty":
        roots: list[Path] = []
    else:
        roots = [tmp_path / "absent-workspace-root-marker"]

    async with open_journey(tmp_path, workspace_roots=roots) as h:
        async with journey_session(h) as session:
            result = await session.call_tool("send_workspace_file", {"path": str(candidate)})

    error = _workspace_error(result)
    assert error["code"] == "workspace_root_not_configured"
    assert error["message"] == WORKSPACE_ERROR_MESSAGES["workspace_root_not_configured"]
    assert error["next_action"] == WORKSPACE_NEXT_ACTIONS["workspace_root_not_configured"]
    assert error["retryable"] is False
    assert error["retry_after_s"] is None
    assert "artifact_id" not in error
    response_text = str(result.content[0].text)
    assert str(tmp_path) not in response_text
    assert "present.png" not in response_text
    assert h.uploader.calls == []


# --------------------------------------------------------------------------- #
# Egress failure -> send_file(artifact_id) retry without re-ingest
# --------------------------------------------------------------------------- #


async def test_journey_egress_failure_then_send_file_retry_uses_stored_artifact(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    data = fb.tiny_png()
    digest = hashlib.sha256(data).hexdigest()
    source = root / "report.png"
    source.write_bytes(data)
    failed_receipt = UploadReceipt(
        ok=False,
        telegram_message_id=None,
        error_code="telegram_unavailable",
        retry_after_s=30,
    )
    uploader = RecordingUploader([failed_receipt])

    async with open_journey(
        tmp_path,
        uploader=uploader,
        workspace_roots=[root],
        record_gateway_audit=True,
    ) as h:
        async with journey_session(h) as session:
            failed = await session.call_tool(
                "send_workspace_file", {"path": str(source), "caption": "Report"}
            )
            error = _workspace_error(failed)
            assert error["code"] == "telegram_unavailable"
            assert error["message"] == WORKSPACE_ERROR_MESSAGES["telegram_unavailable"]
            assert error["next_action"] == WORKSPACE_NEXT_ACTIONS["telegram_unavailable"]
            assert error["retryable"] is True
            assert error["retry_after_s"] == 5
            artifact_id = str(error["artifact_id"])
            assert artifact_id.startswith("art_")
            assert error["sha256"] == digest
            assert error["size_bytes"] == len(data)
            failed_text = str(failed.content[0].text) + json.dumps(error)
            assert str(source) not in failed_text
            assert "report.png" not in failed_text
            assert len(uploader.calls) == 1
            assert uploader.calls[0].payload == data

            stored = await h.database.media.get(artifact_id)
            assert stored is not None
            assert stored.sha256 == digest
            assert stored.size_bytes == len(data)
            before = await h.database.media.find_by_digest(sha256=digest, size_bytes=len(data))
            assert len(before) == 1

            # Delete the workspace source: the retry must use the stored artifact and
            # must never re-read or re-ingest the workspace file.
            source.unlink()
            retried = await session.call_tool("send_file", {"artifact_id": artifact_id})
            after = await h.database.media.find_by_digest(sha256=digest, size_bytes=len(data))
            assert len(after) == 1

            rows = await wait_until(
                lambda: audit_rows(h),
                lambda current: (
                    len(
                        _audit_rows_for(current, "send_workspace_file")
                        + _audit_rows_for(current, "send_file")
                    )
                    >= 2
                ),
            )

    assert len(uploader.calls) == 2
    assert uploader.calls[1].payload == data
    assert uploader.calls[1].filename == f"{artifact_id}.png"
    assert uploader.calls[1].handle_sha256 == digest
    assert retried.is_error is False
    retried_text, retried_structured = text_and_structured(retried)
    assert retried_text.startswith("Delivered.")
    assert retried_structured["status"] == "delivered"

    workspace_rows = _audit_rows_for(rows, "send_workspace_file")
    send_rows = _audit_rows_for(rows, "send_file")
    assert len(workspace_rows) == 1
    assert workspace_rows[0].outcome is Outcome.rejected
    assert workspace_rows[0].error_code == "telegram_unavailable"
    assert workspace_rows[0].artifact_id == artifact_id
    assert workspace_rows[0].sha256 == digest
    assert workspace_rows[0].size_bytes == len(data)
    assert len(send_rows) == 1
    assert send_rows[0].outcome is Outcome.ok
    assert send_rows[0].error_code is None
    assert send_rows[0].sha256 == digest
    assert send_rows[0].size_bytes == len(data)
    forbidden_repr = repr(rows)
    assert str(source) not in forbidden_repr
    assert "report.png" not in forbidden_repr
