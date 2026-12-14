"""Pure policy tests for the tier-2 audit export (task P8-2-B2).

Filesystem and lifecycle behaviour lives in the integration suite; here the rules that
must hold on every platform are pinned with plain values:

* the only filename shape retention understands is ``audit-YYYY-MM-DD.jsonl`` and it
  never selects today, future dates, malformed names or unrelated files;
* the retention floor of 30 days (SR-33) cannot be lowered;
* one row serialises to one deterministic JSON object with the frozen §4.8.4 fields in
  order, through the bounded redactor so a secret-shaped value is masked.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest
from audit_support import (
    BODY_MARKER,
    SYNTHETIC_GATEWAY_TOKEN,
    SYNTHETIC_TELEGRAM_TOKEN,
    make_audit_record,
)

from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import Outcome
from unsloth_remote.security.audit import (
    MIN_AUDIT_RETENTION_DAYS,
    audit_file_name,
    expired_audit_file_names,
    parse_audit_file_date,
    serialize_audit_record,
)

pytestmark = pytest.mark.unit

AUDIT_FIELDS = [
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


def _record() -> Any:
    return make_audit_record(
        SequenceIdGenerator(),
        ManualClock(),
        audit_id="aud_00000000000000a1",
        ts_offset_ms=123,
    )


# --------------------------------------------------------------------------- #
# Filename shape and retention selection
# --------------------------------------------------------------------------- #


def test_audit_file_name_is_the_frozen_shape() -> None:
    assert audit_file_name(date(2026, 12, 12)) == "audit-2026-12-12.jsonl"


@pytest.mark.parametrize(
    "name",
    [
        "audit-2026-12-12.jsonl",
        "audit-2024-02-29.jsonl",
    ],
)
def test_parse_accepts_canonical_audit_names(name: str) -> None:
    assert parse_audit_file_date(name) == date.fromisoformat(name[6:16])


@pytest.mark.parametrize(
    "name",
    [
        "audit-2026-1-1.jsonl",
        "audit-2026-02-30.jsonl",
        "audit-2026-13-01.jsonl",
        "audit-2026-12-12.jsonl.bak",
        "audit-2026-12-12.log",
        "audit-2026-12-12.txt",
        "xaudit-2026-12-12.jsonl",
        "audit-2026-12-12.jsonl.tmp",
        "audit-2026-12-12",
        "audit-.jsonl",
        "../audit-2026-12-12.jsonl",
        "audit-2026-12-12.jsonl/extra",
    ],
)
def test_parse_rejects_non_canonical_names(name: str) -> None:
    assert parse_audit_file_date(name) is None


def test_retention_selects_only_whole_old_canonical_files() -> None:
    today = date(2026, 2, 1)
    names = [
        "audit-2025-12-31.jsonl",  # 32 days old -> expired
        "audit-2026-01-01.jsonl",  # 31 days old -> expired
        "audit-2026-01-02.jsonl",  # exactly 30 days old -> kept
        "audit-2026-02-01.jsonl",  # current -> never selected
        "audit-2026-02-02.jsonl",  # future -> never selected
        "audit-notes.jsonl",
        "other.log",
        "audit-2026-1-1.jsonl",
        "audit-2026-01-01.jsonl.bak",
    ]

    selected = expired_audit_file_names(names, today=today, retention_days=30)

    assert selected == ("audit-2025-12-31.jsonl", "audit-2026-01-01.jsonl")


def test_retention_is_sorted_and_deduplicated() -> None:
    today = date(2026, 12, 12)
    names = [
        "audit-2026-10-02.jsonl",
        "audit-2026-10-01.jsonl",
        "audit-2026-10-02.jsonl",
    ]
    assert expired_audit_file_names(names, today=today, retention_days=30) == (
        "audit-2026-10-01.jsonl",
        "audit-2026-10-02.jsonl",
    )


def test_retention_below_the_sr33_floor_is_refused() -> None:
    with pytest.raises(ValueError):
        expired_audit_file_names(
            ["audit-2026-01-01.jsonl"],
            today=date(2026, 12, 12),
            retention_days=MIN_AUDIT_RETENTION_DAYS - 1,
        )


# --------------------------------------------------------------------------- #
# Deterministic JSONL row and redaction
# --------------------------------------------------------------------------- #


def test_serialize_emits_one_deterministic_json_object_with_frozen_fields() -> None:
    record = _record()

    first = serialize_audit_record(record)
    second = serialize_audit_record(record)

    assert first == second
    assert "\n" not in first
    assert "\r" not in first
    parsed = json.loads(first)
    assert list(parsed) == AUDIT_FIELDS
    assert parsed["audit_id"] == record.audit_id
    assert parsed["ts_ms"] == record.ts_ms
    assert parsed["outcome"] == Outcome.ok.value
    assert parsed["token_id"] == "tok_0123456789ab"


def test_serialize_redacts_secret_shaped_values_but_keeps_ids() -> None:
    record = _record()
    record = make_audit_record(
        SequenceIdGenerator(),
        ManualClock(),
        audit_id=record.audit_id,
        ts_ms=record.ts_ms,
        task_id=SYNTHETIC_GATEWAY_TOKEN,
        send_id=SYNTHETIC_TELEGRAM_TOKEN,
        error_code="invalid_argument",
        tool="notify_user",
    )

    line = serialize_audit_record(record)

    assert SYNTHETIC_GATEWAY_TOKEN not in line
    assert SYNTHETIC_TELEGRAM_TOKEN not in line
    assert BODY_MARKER not in line
    assert "***" in line
    parsed = json.loads(line)
    assert parsed["token_id"] == "tok_0123456789ab"
    assert parsed["task_id"] == "***"
    assert parsed["send_id"] == "***"
    assert parsed["tool"] == "notify_user"
    assert parsed["error_code"] == "invalid_argument"
    assert parsed["args_digest"] == "9" * 64
    assert "body" not in parsed
