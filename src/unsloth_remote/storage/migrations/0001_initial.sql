-- 0001_initial.sql — frozen schema of docs/INTERFACES.md §4.6.2 (FROZEN-2.0).
--
-- Forward-only. The runner applies one migration per transaction
-- (BEGIN IMMEDIATE ... COMMIT) and records version, name, checksum, applied_at and
-- duration_ms in schema_migrations. The runner creates schema_migrations itself
-- (CREATE TABLE IF NOT EXISTS) before the first migration, so this file does not.
--
-- No BLOB column exists anywhere (§4.6.1): media bytes live on the filesystem and
-- only ids, digests, sizes, MIME strings and timestamps are stored here.
-- Timestamps are INTEGER epoch seconds (UTC). Booleans are INTEGER 0/1 with CHECK.
-- Column order, nullability and every name are frozen; do not reorder.

CREATE TABLE personas (
    persona_id TEXT PRIMARY KEY,
    slug TEXT NOT NULL,
    display_name TEXT NOT NULL,
    system_prompt TEXT NOT NULL,
    params_json TEXT NOT NULL,
    model_id TEXT,
    enabled INTEGER NOT NULL CHECK (enabled IN (0,1)),
    is_default INTEGER NOT NULL CHECK (is_default IN (0,1)),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    schema_version INTEGER NOT NULL
);

CREATE UNIQUE INDEX ux_personas_slug ON personas (slug);

CREATE UNIQUE INDEX ux_personas_default ON personas (is_default) WHERE is_default = 1;

CREATE TABLE users (
    user_id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('owner','allowlisted')),
    first_seen_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    is_blocked INTEGER NOT NULL DEFAULT 0 CHECK (is_blocked IN (0,1)),
    schema_version INTEGER NOT NULL
);

CREATE INDEX ix_users_chat ON users (chat_id);

CREATE TABLE sessions (
    session_id TEXT PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    thread_id INTEGER NOT NULL DEFAULT 0,
    persona_id TEXT REFERENCES personas (persona_id),
    studio_thread_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('active','archived')),
    message_count INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    last_used_at INTEGER NOT NULL
);

CREATE UNIQUE INDEX ux_sessions_key ON sessions (chat_id, thread_id);

CREATE INDEX ix_sessions_active ON sessions (state, last_used_at);

CREATE TABLE messages (
    message_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions (session_id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user','assistant','system','tool')),
    content TEXT NOT NULL,
    content_chars INTEGER NOT NULL,
    artifact_ids_json TEXT,
    model_id TEXT,
    studio_monitor_id TEXT,
    tokens_in INTEGER,
    tokens_out INTEGER,
    telegram_message_id INTEGER,
    created_at INTEGER NOT NULL
);

CREATE INDEX ix_messages_session ON messages (session_id, created_at);

CREATE INDEX ix_messages_created ON messages (created_at);

CREATE TABLE gateway_approvals (
    approval_id TEXT PRIMARY KEY,
    action_fingerprint TEXT NOT NULL,
    action TEXT NOT NULL,
    summary TEXT NOT NULL,
    details TEXT,
    risk TEXT NOT NULL CHECK (risk IN ('low','medium','high')),
    task_id TEXT,
    mcp_session_id TEXT,
    owner_chat_id INTEGER NOT NULL,
    card_sha256 TEXT NOT NULL,
    card_chars INTEGER NOT NULL,
    card_state TEXT NOT NULL CHECK (card_state IN ('sent','failed')),
    telegram_message_id INTEGER,
    state TEXT NOT NULL CHECK (state IN ('pending','approved','denied','expired','closed')),
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    terminal_at INTEGER,
    decided_at INTEGER,
    decided_by INTEGER,
    reason TEXT,
    expired_reason TEXT CHECK (
        expired_reason IS NULL OR expired_reason IN ('timeout','undeliverable','token_rotated')
    ),
    delivered_at INTEGER,
    delivery_count INTEGER NOT NULL DEFAULT 0,
    join_count INTEGER NOT NULL DEFAULT 0,
    closed_at INTEGER,
    schema_version INTEGER NOT NULL
);

CREATE UNIQUE INDEX ux_approvals_pending_fp ON gateway_approvals (action_fingerprint)
    WHERE state = 'pending';

CREATE INDEX ix_approvals_state_expires ON gateway_approvals (state, expires_at);

CREATE INDEX ix_approvals_terminal ON gateway_approvals (terminal_at);

CREATE INDEX ix_approvals_fp_created ON gateway_approvals (action_fingerprint, created_at);

CREATE TABLE gateway_questions (
    question_id TEXT PRIMARY KEY,
    question TEXT NOT NULL,
    question_sha256 TEXT NOT NULL,
    question_chars INTEGER NOT NULL,
    options_json TEXT,
    allow_free_text INTEGER NOT NULL CHECK (allow_free_text IN (0,1)),
    owner_chat_id INTEGER NOT NULL,
    mcp_session_id TEXT,
    task_id TEXT,
    card_sha256 TEXT NOT NULL,
    card_chars INTEGER NOT NULL,
    card_state TEXT NOT NULL CHECK (card_state IN ('sent','failed')),
    telegram_message_id INTEGER,
    state TEXT NOT NULL CHECK (state IN ('pending','answered','expired','closed')),
    answer_text TEXT,
    answer_choice_index INTEGER,
    answer_choice_text TEXT,
    answered_at INTEGER,
    expires_at INTEGER,
    terminal_at INTEGER,
    closed_at INTEGER,
    decided_by INTEGER,
    expired_reason TEXT CHECK (
        expired_reason IS NULL OR expired_reason IN ('timeout','undeliverable','token_rotated')
    ),
    delivered_at INTEGER,
    delivery_count INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    schema_version INTEGER NOT NULL
);

CREATE INDEX ix_questions_state_expires ON gateway_questions (state, expires_at);

CREATE INDEX ix_questions_answered ON gateway_questions (answered_at);

CREATE INDEX ix_questions_created ON gateway_questions (created_at);

CREATE TABLE notifications (
    notification_id TEXT PRIMARY KEY,
    dedupe_key TEXT,
    owner_chat_id INTEGER NOT NULL,
    level TEXT NOT NULL CHECK (level IN ('info','progress','warning','error')),
    task_id TEXT,
    body_sha256 TEXT NOT NULL,
    body_chars INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('delivered','queued','failed')),
    telegram_message_id INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error_code TEXT,
    created_at INTEGER,
    delivered_at INTEGER,
    expires_at INTEGER
);

CREATE INDEX ix_notifications_dedupe ON notifications (dedupe_key, owner_chat_id, created_at);

CREATE INDEX ix_notifications_expires ON notifications (expires_at);

CREATE TABLE media_files (
    artifact_id TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    declared_mime TEXT,
    detected_mime TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('image','document','audio','video','other')),
    display_name TEXT,
    rel_path TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('ingesting','ready','quarantined','deleted')),
    direction TEXT NOT NULL CHECK (direction IN ('ingress','egress')),
    owner_chat_id INTEGER NOT NULL,
    source_update_id INTEGER,
    ref_count INTEGER NOT NULL DEFAULT 0,
    failure_code TEXT,
    created_at INTEGER,
    expires_at INTEGER,
    last_sent_at INTEGER
);

CREATE INDEX ix_media_sha ON media_files (sha256, size_bytes);

CREATE INDEX ix_media_expires ON media_files (state, expires_at);

CREATE INDEX ix_media_owner ON media_files (owner_chat_id, created_at);

CREATE TABLE media_sends (
    send_id TEXT PRIMARY KEY,
    artifact_id TEXT NOT NULL REFERENCES media_files (artifact_id) ON DELETE RESTRICT,
    owner_chat_id INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued','delivered','failed')),
    telegram_message_id INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error_code TEXT,
    caption_sha256 TEXT,
    caption_chars INTEGER,
    created_at INTEGER,
    delivered_at INTEGER,
    expires_at INTEGER,
    schema_version INTEGER NOT NULL
);

CREATE INDEX ix_sends_dedupe ON media_sends (artifact_id, owner_chat_id, created_at);

CREATE INDEX ix_sends_expires ON media_sends (status, expires_at);

CREATE TABLE audit_logs (
    audit_id TEXT PRIMARY KEY,
    ts_ms INTEGER NOT NULL,
    event TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('info','warning','error')),
    origin_module TEXT NOT NULL,
    corr_id TEXT,
    tool TEXT,
    token_id TEXT,
    mcp_session_id TEXT,
    task_id TEXT,
    approval_id TEXT,
    question_id TEXT,
    notification_id TEXT,
    artifact_id TEXT,
    send_id TEXT,
    decision TEXT,
    decided_by INTEGER,
    outcome TEXT NOT NULL CHECK (outcome IN ('ok','rejected','failed','dropped')),
    error_code TEXT,
    latency_ms INTEGER,
    args_digest TEXT,
    sha256 TEXT,
    size_bytes INTEGER,
    exported_at INTEGER,
    schema_version INTEGER NOT NULL
);

CREATE INDEX ix_audit_ts ON audit_logs (ts_ms);

CREATE INDEX ix_audit_approval ON audit_logs (approval_id);

CREATE INDEX ix_audit_corr ON audit_logs (corr_id);

CREATE INDEX ix_audit_token ON audit_logs (token_id);

CREATE INDEX ix_audit_pending_export ON audit_logs (exported_at) WHERE exported_at IS NULL;

CREATE TRIGGER trg_audit_no_delete
BEFORE DELETE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'append_only');
END;

CREATE TRIGGER trg_audit_no_update
BEFORE UPDATE OF
    audit_id, ts_ms, event, severity, origin_module, corr_id, tool, token_id,
    mcp_session_id, task_id, approval_id, question_id, notification_id, artifact_id,
    send_id, decision, decided_by, outcome, error_code, latency_ms, args_digest,
    sha256, size_bytes, schema_version
ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'append_only');
END;

CREATE TRIGGER trg_audit_export_once
BEFORE UPDATE OF exported_at ON audit_logs
WHEN OLD.exported_at IS NOT NULL OR NEW.exported_at IS NULL
BEGIN
    SELECT RAISE(ABORT, 'export_marker');
END;

CREATE TABLE settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    schema_version INTEGER NOT NULL
);

CREATE TABLE events (
    event_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    seq INTEGER NOT NULL,
    occurred_at INTEGER NOT NULL,
    corr_id TEXT,
    causation_id TEXT,
    origin_module TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE INDEX ix_events_name_time ON events (name, occurred_at);

CREATE INDEX ix_events_created ON events (created_at);

CREATE TABLE gateway_tokens (
    token_id TEXT PRIMARY KEY,
    generation INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('current','previous','retired')),
    source TEXT NOT NULL CHECK (source IN ('env','secret_file')),
    issued_at INTEGER NOT NULL,
    retired_at INTEGER,
    note TEXT
);

CREATE UNIQUE INDEX ux_tokens_current ON gateway_tokens (state) WHERE state = 'current';
