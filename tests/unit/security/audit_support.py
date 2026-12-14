"""Shared helpers for the P8-2-B2 audit-export tests (no real credentials).

All records here use synthetic ids and secret-shaped fixtures (repeated characters),
never a real token. The integration tests drive the real temporary SQLite stack and
the real exporter/ACL path; only time is frozen.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from unsloth_remote.config import (
    AppSettings,
    DatabaseSettings,
    SecuritySettings,
    Settings,
)
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import AuditRecord, IdKind, Outcome

#: Fixed instant every audit-export test starts from (2026-12-12 12:00:00 UTC).
AUDIT_START: datetime = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

#: Synthetic secret shapes that must never appear in an exported file or health value.
SYNTHETIC_GATEWAY_TOKEN: str = "urg_" + "z" * 43
SYNTHETIC_TELEGRAM_TOKEN: str = "123456789:" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
BODY_MARKER: str = "BODY-MARKER-not-in-audit-77c1"


def audit_settings(
    tmp_path: Path,
    *,
    audit_dir: Path | None = None,
    batch: int = 200,
    retention_days: int = 30,
    fsync_on_rotate: bool = True,
) -> Settings:
    """Build a validated immutable settings tree rooted at ``tmp_path``."""
    data_dir = tmp_path / "data"
    return Settings(
        app=AppSettings(
            data_dir=data_dir,
            log_dir=tmp_path / "logs",
            secrets_dir=tmp_path / "secrets",
        ),
        database=DatabaseSettings(
            path=data_dir / "unsloth_remote.db",
            backup_on_start=False,
            integrity_check="quick",
        ),
        security=SecuritySettings(
            audit_dir=tmp_path / "audit" if audit_dir is None else audit_dir,
            audit_retention_days=retention_days,
            audit_export_batch=batch,
            audit_fsync_on_rotate=fsync_on_rotate,
        ),
    )


def make_audit_record(
    ids: SequenceIdGenerator,
    clock: ManualClock,
    *,
    audit_id: str | None = None,
    ts_offset_ms: int = 0,
    **overrides: object,
) -> AuditRecord:
    """Build one valid audit record with deterministic ids and timestamps."""
    values: dict[str, object] = {
        "audit_id": audit_id if audit_id is not None else ids.new(IdKind.AUDIT),
        "ts_ms": clock.epoch() * 1000 + ts_offset_ms,
        "event": "gateway.approval.requested",
        "severity": "info",
        "origin_module": "mcp",
        "corr_id": "corr_0123456789abcdef",
        "tool": "request_approval",
        "token_id": "tok_0123456789ab",
        "mcp_session_id": "urms_" + "0" * 32,
        "task_id": "task-1",
        "approval_id": "apr_" + "0" * 16,
        "question_id": None,
        "notification_id": None,
        "artifact_id": None,
        "send_id": None,
        "decision": "approved",
        "decided_by": 555,
        "outcome": Outcome.ok,
        "error_code": None,
        "latency_ms": 12,
        "args_digest": "9" * 64,
        "sha256": None,
        "size_bytes": None,
        "schema_version": 1,
    }
    values.update(overrides)
    return AuditRecord(**values)  # type: ignore[arg-type]


def read_jsonl(path: Path) -> list[dict[str, object]]:
    """Parse one exported JSONL file, asserting every line is a JSON object."""
    rows: list[dict[str, object]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            assert line.endswith("\n")
            parsed = json.loads(line)
            assert isinstance(parsed, dict)
            rows.append(parsed)
    return rows


__all__ = [
    "AUDIT_START",
    "BODY_MARKER",
    "SYNTHETIC_GATEWAY_TOKEN",
    "SYNTHETIC_TELEGRAM_TOKEN",
    "audit_settings",
    "make_audit_record",
    "read_jsonl",
]
