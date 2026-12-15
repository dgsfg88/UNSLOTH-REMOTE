"""Contract-presence tests for ADR-004 and the workspace ingress interface (task P7-7).

These do not implement the resolver or tool; they assert that the frozen-via-change-note
documents carry the agreed tool schema, config key and complete error table.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
INTERFACES = REPO_ROOT / "docs" / "INTERFACES.md"
ADR_004 = REPO_ROOT / "docs" / "decisions" / "ADR-004-workspace-file-ingress.md"

WORKSPACE_ERROR_CODES = (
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
    "storage_busy",
    "telegram_unavailable",
    "telegram_rejected",
    "telegram_too_large",
)


def test_adr_004_exists_and_is_accepted() -> None:
    assert ADR_004.is_file()
    adr = ADR_004.read_text(encoding="utf-8")
    interfaces = INTERFACES.read_text(encoding="utf-8")

    assert "- Status: **Accepted** (2026-12-14)" in adr
    assert "Version: **v1.1 — ACCEPTED**" in interfaces
    assert "send_workspace_file" in adr
    assert "workspace_roots" in adr
    assert "base64" in adr.lower()


def test_interfaces_declares_seventh_tool_schema_and_config() -> None:
    text = INTERFACES.read_text(encoding="utf-8")

    assert "send_workspace_file" in text
    assert "#### 3.7.7 `send_workspace_file`" in text
    assert "media.workspace_roots" in text
    assert '"required": ["path"]' in text
    assert "workspace_path_ambiguous" in text


def test_interfaces_error_table_contains_every_required_code_and_field() -> None:
    text = INTERFACES.read_text(encoding="utf-8")

    for code in WORKSPACE_ERROR_CODES:
        assert f"`{code}`" in text, f"missing error code {code}"

    for field in ("retryable", "retry_after_s", "artifact_id", "next_action"):
        assert field in text, f"missing error field {field}"


def test_interfaces_and_adr_record_accepted_v1_1() -> None:
    interfaces = INTERFACES.read_text(encoding="utf-8")
    adr = ADR_004.read_text(encoding="utf-8")

    assert "Version: **v1.1 — ACCEPTED**" in interfaces
    assert "ACCEPTED 2026-12-14" in interfaces
    assert "P7-7" in interfaces

    assert "- Status: **Accepted** (2026-12-14)" in adr
    for condition in ("C1 (High) — CLOSED", "C2 (High) — CLOSED", "C5 (Medium) — CLOSED"):
        assert condition in adr
    for condition in (
        "C3 (High) — OPEN",
        "C4 (High) — OPEN",
        "C6 (Medium) — OPEN",
        "C7 (Low) — OPEN",
    ):
        assert condition in adr
    for commit in ("68a4bc9", "2fad6fb", "76ff8fb"):
        assert commit in adr


def test_docs_record_p7_7b_guardrails() -> None:
    interfaces = INTERFACES.read_text(encoding="utf-8")
    adr = ADR_004.read_text(encoding="utf-8")

    assert "at most 16" in interfaces
    assert "home directory itself" in interfaces
    assert "overlap" in interfaces
    assert "Proposed" in adr
    assert "P7-7b" in adr
    assert "at most 16" in adr
    assert "home directory itself" in adr
    assert "Protected-path overlap" in adr
