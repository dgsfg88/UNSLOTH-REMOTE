"""SQLAlchemy mirror of the frozen SQLite schema (``docs/INTERFACES.md`` §4.6.2).

The **authoritative** schema is the forward-only migration SQL in
``storage/migrations/0001_initial.sql``; this module is a typed mirror used by the
repositories and by the schema tests that compare metadata against the live
database (a drift guard, not a second source of truth). Nothing here creates or
drops a table at import time: :func:`create_all` exists only for tests that want
the metadata path and is never called by production code.

Frozen facts enforced here:

* 14 tables — ``users``, ``sessions``, ``messages``, ``gateway_approvals``,
  ``gateway_questions``, ``notifications``, ``media_files``, ``media_sends``,
  ``audit_logs``, ``settings``, ``events``, ``personas``, ``gateway_tokens``,
  ``schema_migrations``.
* 29 named indexes, including the three partial unique indexes
  (``ux_approvals_pending_fp``, ``ux_personas_default``, ``ux_tokens_current``)
  and the partial index ``ix_audit_pending_export``.
* 3 append-only triggers on ``audit_logs`` (defined in the migration SQL, not in
  metadata: SQLite stores triggers as standalone objects).
* **No BLOB column exists anywhere** (§4.6.1) and no column holds a secret value,
  a rendered card, a Telegram body or a file path chosen by a caller.
* Timestamps are ``INTEGER`` epoch seconds (UTC); booleans are ``INTEGER`` 0/1
  with a ``CHECK`` constraint.

``SCHEMA_VERSION`` is the version stamped into every row's ``schema_version``
column. It is bumped with each new migration by the same commit that adds it; the
``Database`` exposes the *applied* version so writers never guess.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

import sqlalchemy as sa

#: Version stamped into every row's ``schema_version`` column. Must equal the
#: highest migration version (``MIGRATION_VERSIONS``); a test asserts it.
SCHEMA_VERSION: Final[int] = 1

#: The 14 frozen table names, in dependency order (parents before children).
TABLE_NAMES: Final[tuple[str, ...]] = (
    "schema_migrations",
    "personas",
    "users",
    "sessions",
    "messages",
    "gateway_approvals",
    "gateway_questions",
    "notifications",
    "media_files",
    "media_sends",
    "audit_logs",
    "settings",
    "events",
    "gateway_tokens",
)

#: The 29 frozen index names (§4.6.2). A test asserts each exists in SQLite.
INDEX_NAMES: Final[tuple[str, ...]] = (
    "ix_users_chat",
    "ux_sessions_key",
    "ix_sessions_active",
    "ix_messages_session",
    "ix_messages_created",
    "ux_approvals_pending_fp",
    "ix_approvals_state_expires",
    "ix_approvals_terminal",
    "ix_approvals_fp_created",
    "ix_questions_state_expires",
    "ix_questions_answered",
    "ix_questions_created",
    "ix_notifications_dedupe",
    "ix_notifications_expires",
    "ix_media_sha",
    "ix_media_expires",
    "ix_media_owner",
    "ix_sends_dedupe",
    "ix_sends_expires",
    "ix_audit_ts",
    "ix_audit_approval",
    "ix_audit_corr",
    "ix_audit_token",
    "ix_audit_pending_export",
    "ix_events_name_time",
    "ix_events_created",
    "ux_personas_slug",
    "ux_personas_default",
    "ux_tokens_current",
)

#: The three append-only triggers on ``audit_logs`` (§4.6.2, defect D-1).
TRIGGER_NAMES: Final[tuple[str, ...]] = (
    "trg_audit_no_delete",
    "trg_audit_no_update",
    "trg_audit_export_once",
)

#: Content columns of ``audit_logs`` that may never change after insert. Exactly
#: ``trg_audit_no_update``'s column list; ``exported_at`` is deliberately absent.
AUDIT_IMMUTABLE_COLUMNS: Final[tuple[str, ...]] = (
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
)

metadata = sa.MetaData()

# --------------------------------------------------------------------------- #
# personas — configuration, not an agent runtime (Q-4.10)
# --------------------------------------------------------------------------- #
personas = sa.Table(
    "personas",
    metadata,
    sa.Column("persona_id", sa.Text, primary_key=True),
    sa.Column("slug", sa.Text, nullable=False),
    sa.Column("display_name", sa.Text, nullable=False),
    sa.Column("system_prompt", sa.Text, nullable=False),
    sa.Column("params_json", sa.Text, nullable=False),
    sa.Column("model_id", sa.Text, nullable=True),
    sa.Column("enabled", sa.Integer, nullable=False),
    sa.Column("is_default", sa.Integer, nullable=False),
    sa.Column("created_at", sa.Integer, nullable=False),
    sa.Column("updated_at", sa.Integer, nullable=False),
    sa.Column("schema_version", sa.Integer, nullable=False),
    sa.CheckConstraint("enabled IN (0,1)", name="ck_personas_enabled"),
    sa.CheckConstraint("is_default IN (0,1)", name="ck_personas_default"),
    sa.Index("ux_personas_slug", "slug", unique=True),
    sa.Index(
        "ux_personas_default",
        "is_default",
        unique=True,
        sqlite_where=sa.text("is_default = 1"),
    ),
)

# --------------------------------------------------------------------------- #
# users — a mirror of the configured allowlist (SR-10)
# --------------------------------------------------------------------------- #
users = sa.Table(
    "users",
    metadata,
    sa.Column("user_id", sa.Integer, primary_key=True),
    sa.Column("chat_id", sa.Integer, nullable=False),
    sa.Column("role", sa.Text, nullable=False),
    sa.Column("first_seen_at", sa.Integer, nullable=False),
    sa.Column("last_seen_at", sa.Integer, nullable=False),
    sa.Column("is_blocked", sa.Integer, nullable=False, server_default=sa.text("0")),
    sa.Column("schema_version", sa.Integer, nullable=False),
    sa.CheckConstraint("role IN ('owner','allowlisted')", name="ck_users_role"),
    sa.CheckConstraint("is_blocked IN (0,1)", name="ck_users_blocked"),
    sa.Index("ix_users_chat", "chat_id"),
)

# --------------------------------------------------------------------------- #
# sessions — Telegram conversation <-> persona binding (P6-2)
# --------------------------------------------------------------------------- #
sessions = sa.Table(
    "sessions",
    metadata,
    sa.Column("session_id", sa.Text, primary_key=True),
    sa.Column("chat_id", sa.Integer, nullable=False),
    sa.Column("thread_id", sa.Integer, nullable=False, server_default=sa.text("0")),
    sa.Column("persona_id", sa.Text, sa.ForeignKey("personas.persona_id"), nullable=True),
    sa.Column("studio_thread_id", sa.Text, nullable=True),
    sa.Column("state", sa.Text, nullable=False),
    sa.Column("message_count", sa.Integer, nullable=False, server_default=sa.text("0")),
    sa.Column("created_at", sa.Integer, nullable=False),
    sa.Column("last_used_at", sa.Integer, nullable=False),
    sa.CheckConstraint("state IN ('active','archived')", name="ck_sessions_state"),
    sa.Index("ux_sessions_key", "chat_id", "thread_id", unique=True),
    sa.Index("ix_sessions_active", "state", "last_used_at"),
)

# --------------------------------------------------------------------------- #
# messages — transport history; the only place a chat body may be persisted
# (Q-4.7)
# --------------------------------------------------------------------------- #
messages = sa.Table(
    "messages",
    metadata,
    sa.Column("message_id", sa.Text, primary_key=True),
    sa.Column(
        "session_id",
        sa.Text,
        sa.ForeignKey("sessions.session_id", ondelete="CASCADE"),
        nullable=False,
    ),
    sa.Column("role", sa.Text, nullable=False),
    sa.Column("content", sa.Text, nullable=False),
    sa.Column("content_chars", sa.Integer, nullable=False),
    sa.Column("artifact_ids_json", sa.Text, nullable=True),
    sa.Column("model_id", sa.Text, nullable=True),
    sa.Column("studio_monitor_id", sa.Text, nullable=True),
    sa.Column("tokens_in", sa.Integer, nullable=True),
    sa.Column("tokens_out", sa.Integer, nullable=True),
    sa.Column("telegram_message_id", sa.Integer, nullable=True),
    sa.Column("created_at", sa.Integer, nullable=False),
    sa.CheckConstraint("role IN ('user','assistant','system','tool')", name="ck_messages_role"),
    sa.Index("ix_messages_session", "session_id", "created_at"),
    sa.Index("ix_messages_created", "created_at"),
)

# --------------------------------------------------------------------------- #
# gateway_approvals — §3.9, one row per record, changed only by a guarded update
# --------------------------------------------------------------------------- #
gateway_approvals = sa.Table(
    "gateway_approvals",
    metadata,
    sa.Column("approval_id", sa.Text, primary_key=True),
    sa.Column("action_fingerprint", sa.Text, nullable=False),
    sa.Column("action", sa.Text, nullable=False),
    sa.Column("summary", sa.Text, nullable=False),
    sa.Column("details", sa.Text, nullable=True),
    sa.Column("risk", sa.Text, nullable=False),
    sa.Column("task_id", sa.Text, nullable=True),
    sa.Column("mcp_session_id", sa.Text, nullable=True),
    sa.Column("owner_chat_id", sa.Integer, nullable=False),
    sa.Column("card_sha256", sa.Text, nullable=False),
    sa.Column("card_chars", sa.Integer, nullable=False),
    sa.Column("card_state", sa.Text, nullable=False),
    sa.Column("telegram_message_id", sa.Integer, nullable=True),
    sa.Column("state", sa.Text, nullable=False),
    sa.Column("created_at", sa.Integer, nullable=False),
    sa.Column("expires_at", sa.Integer, nullable=False),
    sa.Column("terminal_at", sa.Integer, nullable=True),
    sa.Column("decided_at", sa.Integer, nullable=True),
    sa.Column("decided_by", sa.Integer, nullable=True),
    sa.Column("reason", sa.Text, nullable=True),
    sa.Column("expired_reason", sa.Text, nullable=True),
    sa.Column("delivered_at", sa.Integer, nullable=True),
    sa.Column("delivery_count", sa.Integer, nullable=False, server_default=sa.text("0")),
    sa.Column("join_count", sa.Integer, nullable=False, server_default=sa.text("0")),
    sa.Column("closed_at", sa.Integer, nullable=True),
    sa.Column("schema_version", sa.Integer, nullable=False),
    sa.CheckConstraint("risk IN ('low','medium','high')", name="ck_approvals_risk"),
    sa.CheckConstraint("card_state IN ('sent','failed')", name="ck_approvals_card_state"),
    sa.CheckConstraint(
        "state IN ('pending','approved','denied','expired','closed')",
        name="ck_approvals_state",
    ),
    sa.CheckConstraint(
        "expired_reason IS NULL OR expired_reason IN ('timeout','undeliverable','token_rotated')",
        name="ck_approvals_expired_reason",
    ),
    sa.Index(
        "ux_approvals_pending_fp",
        "action_fingerprint",
        unique=True,
        sqlite_where=sa.text("state = 'pending'"),
    ),
    sa.Index("ix_approvals_state_expires", "state", "expires_at"),
    sa.Index("ix_approvals_terminal", "terminal_at"),
    sa.Index("ix_approvals_fp_created", "action_fingerprint", "created_at"),
)

# --------------------------------------------------------------------------- #
# gateway_questions — §3.10
# --------------------------------------------------------------------------- #
gateway_questions = sa.Table(
    "gateway_questions",
    metadata,
    sa.Column("question_id", sa.Text, primary_key=True),
    sa.Column("question", sa.Text, nullable=False),
    sa.Column("question_sha256", sa.Text, nullable=False),
    sa.Column("question_chars", sa.Integer, nullable=False),
    sa.Column("options_json", sa.Text, nullable=True),
    sa.Column("allow_free_text", sa.Integer, nullable=False),
    sa.Column("owner_chat_id", sa.Integer, nullable=False),
    sa.Column("mcp_session_id", sa.Text, nullable=True),
    sa.Column("task_id", sa.Text, nullable=True),
    sa.Column("card_sha256", sa.Text, nullable=False),
    sa.Column("card_chars", sa.Integer, nullable=False),
    sa.Column("card_state", sa.Text, nullable=False),
    sa.Column("telegram_message_id", sa.Integer, nullable=True),
    sa.Column("state", sa.Text, nullable=False),
    sa.Column("answer_text", sa.Text, nullable=True),
    sa.Column("answer_choice_index", sa.Integer, nullable=True),
    sa.Column("answer_choice_text", sa.Text, nullable=True),
    sa.Column("answered_at", sa.Integer, nullable=True),
    sa.Column("expires_at", sa.Integer, nullable=True),
    sa.Column("terminal_at", sa.Integer, nullable=True),
    sa.Column("closed_at", sa.Integer, nullable=True),
    sa.Column("decided_by", sa.Integer, nullable=True),
    sa.Column("expired_reason", sa.Text, nullable=True),
    sa.Column("delivered_at", sa.Integer, nullable=True),
    sa.Column("delivery_count", sa.Integer, nullable=False, server_default=sa.text("0")),
    sa.Column("created_at", sa.Integer, nullable=False),
    sa.Column("schema_version", sa.Integer, nullable=False),
    sa.CheckConstraint("allow_free_text IN (0,1)", name="ck_questions_allow_free_text"),
    sa.CheckConstraint("card_state IN ('sent','failed')", name="ck_questions_card_state"),
    sa.CheckConstraint(
        "state IN ('pending','answered','expired','closed')", name="ck_questions_state"
    ),
    sa.CheckConstraint(
        "expired_reason IS NULL OR expired_reason IN ('timeout','undeliverable','token_rotated')",
        name="ck_questions_expired_reason",
    ),
    sa.Index("ix_questions_state_expires", "state", "expires_at"),
    sa.Index("ix_questions_answered", "answered_at"),
    sa.Index("ix_questions_created", "created_at"),
)

# --------------------------------------------------------------------------- #
# notifications — dedupe and outcome only, no body (Q-4.6)
# --------------------------------------------------------------------------- #
notifications = sa.Table(
    "notifications",
    metadata,
    sa.Column("notification_id", sa.Text, primary_key=True),
    sa.Column("dedupe_key", sa.Text, nullable=True),
    sa.Column("owner_chat_id", sa.Integer, nullable=False),
    sa.Column("level", sa.Text, nullable=False),
    sa.Column("task_id", sa.Text, nullable=True),
    sa.Column("body_sha256", sa.Text, nullable=False),
    sa.Column("body_chars", sa.Integer, nullable=False),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("telegram_message_id", sa.Integer, nullable=True),
    sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
    sa.Column("last_error_code", sa.Text, nullable=True),
    sa.Column("created_at", sa.Integer, nullable=True),
    sa.Column("delivered_at", sa.Integer, nullable=True),
    sa.Column("expires_at", sa.Integer, nullable=True),
    sa.CheckConstraint(
        "level IN ('info','progress','warning','error')", name="ck_notifications_level"
    ),
    sa.CheckConstraint("status IN ('delivered','queued','failed')", name="ck_notifications_status"),
    sa.Index("ix_notifications_dedupe", "dedupe_key", "owner_chat_id", "created_at"),
    sa.Index("ix_notifications_expires", "expires_at"),
)

# --------------------------------------------------------------------------- #
# media_files — metadata only, never bytes
# --------------------------------------------------------------------------- #
media_files = sa.Table(
    "media_files",
    metadata,
    sa.Column("artifact_id", sa.Text, primary_key=True),
    sa.Column("sha256", sa.Text, nullable=False),
    sa.Column("size_bytes", sa.Integer, nullable=False),
    sa.Column("declared_mime", sa.Text, nullable=True),
    sa.Column("detected_mime", sa.Text, nullable=False),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("display_name", sa.Text, nullable=True),
    sa.Column("rel_path", sa.Text, nullable=False),
    sa.Column("state", sa.Text, nullable=False),
    sa.Column("direction", sa.Text, nullable=False),
    sa.Column("owner_chat_id", sa.Integer, nullable=False),
    sa.Column("source_update_id", sa.Integer, nullable=True),
    sa.Column("ref_count", sa.Integer, nullable=False, server_default=sa.text("0")),
    sa.Column("failure_code", sa.Text, nullable=True),
    sa.Column("created_at", sa.Integer, nullable=True),
    sa.Column("expires_at", sa.Integer, nullable=True),
    sa.Column("last_sent_at", sa.Integer, nullable=True),
    sa.CheckConstraint(
        "kind IN ('image','document','audio','video','other')", name="ck_media_kind"
    ),
    sa.CheckConstraint(
        "state IN ('ingesting','ready','quarantined','deleted')", name="ck_media_state"
    ),
    sa.CheckConstraint("direction IN ('ingress','egress')", name="ck_media_direction"),
    sa.Index("ix_media_sha", "sha256", "size_bytes"),
    sa.Index("ix_media_expires", "state", "expires_at"),
    sa.Index("ix_media_owner", "owner_chat_id", "created_at"),
)

# --------------------------------------------------------------------------- #
# media_sends — one row per send_file record, restart-surviving dedupe (D-9)
# --------------------------------------------------------------------------- #
media_sends = sa.Table(
    "media_sends",
    metadata,
    sa.Column("send_id", sa.Text, primary_key=True),
    sa.Column(
        "artifact_id",
        sa.Text,
        sa.ForeignKey("media_files.artifact_id", ondelete="RESTRICT"),
        nullable=False,
    ),
    sa.Column("owner_chat_id", sa.Integer, nullable=False),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("telegram_message_id", sa.Integer, nullable=True),
    sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
    sa.Column("last_error_code", sa.Text, nullable=True),
    sa.Column("caption_sha256", sa.Text, nullable=True),
    sa.Column("caption_chars", sa.Integer, nullable=True),
    sa.Column("created_at", sa.Integer, nullable=True),
    sa.Column("delivered_at", sa.Integer, nullable=True),
    sa.Column("expires_at", sa.Integer, nullable=True),
    sa.Column("schema_version", sa.Integer, nullable=False),
    sa.CheckConstraint("status IN ('queued','delivered','failed')", name="ck_sends_status"),
    sa.Index("ix_sends_dedupe", "artifact_id", "owner_chat_id", "created_at"),
    sa.Index("ix_sends_expires", "status", "expires_at"),
)

# --------------------------------------------------------------------------- #
# audit_logs — append-only; three triggers enforce it at the database
# --------------------------------------------------------------------------- #
audit_logs = sa.Table(
    "audit_logs",
    metadata,
    sa.Column("audit_id", sa.Text, primary_key=True),
    sa.Column("ts_ms", sa.Integer, nullable=False),
    sa.Column("event", sa.Text, nullable=False),
    sa.Column("severity", sa.Text, nullable=False),
    sa.Column("origin_module", sa.Text, nullable=False),
    sa.Column("corr_id", sa.Text, nullable=True),
    sa.Column("tool", sa.Text, nullable=True),
    sa.Column("token_id", sa.Text, nullable=True),
    sa.Column("mcp_session_id", sa.Text, nullable=True),
    sa.Column("task_id", sa.Text, nullable=True),
    sa.Column("approval_id", sa.Text, nullable=True),
    sa.Column("question_id", sa.Text, nullable=True),
    sa.Column("notification_id", sa.Text, nullable=True),
    sa.Column("artifact_id", sa.Text, nullable=True),
    sa.Column("send_id", sa.Text, nullable=True),
    sa.Column("decision", sa.Text, nullable=True),
    sa.Column("decided_by", sa.Integer, nullable=True),
    sa.Column("outcome", sa.Text, nullable=False),
    sa.Column("error_code", sa.Text, nullable=True),
    sa.Column("latency_ms", sa.Integer, nullable=True),
    sa.Column("args_digest", sa.Text, nullable=True),
    sa.Column("sha256", sa.Text, nullable=True),
    sa.Column("size_bytes", sa.Integer, nullable=True),
    sa.Column("exported_at", sa.Integer, nullable=True),
    sa.Column("schema_version", sa.Integer, nullable=False),
    sa.CheckConstraint("severity IN ('info','warning','error')", name="ck_audit_severity"),
    sa.CheckConstraint("outcome IN ('ok','rejected','failed','dropped')", name="ck_audit_outcome"),
    sa.Index("ix_audit_ts", "ts_ms"),
    sa.Index("ix_audit_approval", "approval_id"),
    sa.Index("ix_audit_corr", "corr_id"),
    sa.Index("ix_audit_token", "token_id"),
    sa.Index("ix_audit_pending_export", "exported_at", sqlite_where=sa.text("exported_at IS NULL")),
)

# --------------------------------------------------------------------------- #
# settings — non-secret runtime state; a secret-shaped key is refused on write
# --------------------------------------------------------------------------- #
settings = sa.Table(
    "settings",
    metadata,
    sa.Column("key", sa.Text, primary_key=True),
    sa.Column("value_json", sa.Text, nullable=False),
    sa.Column("updated_at", sa.Integer, nullable=False),
    sa.Column("schema_version", sa.Integer, nullable=False),
)

# --------------------------------------------------------------------------- #
# events — bounded journal for diagnostics and consumer idempotency only
# --------------------------------------------------------------------------- #
events = sa.Table(
    "events",
    metadata,
    sa.Column("event_id", sa.Text, primary_key=True),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("seq", sa.Integer, nullable=False),
    sa.Column("occurred_at", sa.Integer, nullable=False),
    sa.Column("corr_id", sa.Text, nullable=True),
    sa.Column("causation_id", sa.Text, nullable=True),
    sa.Column("origin_module", sa.Text, nullable=False),
    sa.Column("payload_json", sa.Text, nullable=False),
    sa.Column("created_at", sa.Integer, nullable=False),
    sa.Index("ix_events_name_time", "name", "occurred_at"),
    sa.Index("ix_events_created", "created_at"),
)

# --------------------------------------------------------------------------- #
# gateway_tokens — metadata only; there is no value column and must never be one
# --------------------------------------------------------------------------- #
gateway_tokens = sa.Table(
    "gateway_tokens",
    metadata,
    sa.Column("token_id", sa.Text, primary_key=True),
    sa.Column("generation", sa.Integer, nullable=False),
    sa.Column("state", sa.Text, nullable=False),
    sa.Column("source", sa.Text, nullable=False),
    sa.Column("issued_at", sa.Integer, nullable=False),
    sa.Column("retired_at", sa.Integer, nullable=True),
    sa.Column("note", sa.Text, nullable=True),
    sa.CheckConstraint("state IN ('current','previous','retired')", name="ck_tokens_state"),
    sa.CheckConstraint("source IN ('env','secret_file')", name="ck_tokens_source"),
    sa.Index("ux_tokens_current", "state", unique=True, sqlite_where=sa.text("state = 'current'")),
)

# --------------------------------------------------------------------------- #
# schema_migrations — created by the runner before the first migration
# --------------------------------------------------------------------------- #
schema_migrations = sa.Table(
    "schema_migrations",
    metadata,
    sa.Column("version", sa.Integer, primary_key=True),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("checksum", sa.Text, nullable=False),
    sa.Column("applied_at", sa.Integer, nullable=False),
    sa.Column("duration_ms", sa.Integer, nullable=False),
)

#: Frozen table name -> :class:`sqlalchemy.Table`, for schema tests and helpers.
#: Wrapped in a read-only mapping: it is schema declaration, never mutable state.
TABLES: Final[Mapping[str, sa.Table]] = MappingProxyType(
    {name: metadata.tables[name] for name in TABLE_NAMES}
)

__all__ = [
    "AUDIT_IMMUTABLE_COLUMNS",
    "INDEX_NAMES",
    "SCHEMA_VERSION",
    "TABLES",
    "TABLE_NAMES",
    "TRIGGER_NAMES",
    "audit_logs",
    "events",
    "gateway_approvals",
    "gateway_questions",
    "gateway_tokens",
    "media_files",
    "media_sends",
    "messages",
    "metadata",
    "notifications",
    "personas",
    "schema_migrations",
    "sessions",
    "settings",
    "users",
]
