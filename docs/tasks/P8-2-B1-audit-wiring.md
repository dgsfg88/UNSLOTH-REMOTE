# Task P8-2-B1 — Persist gateway, auth, Telegram, media and config audit events

- ID: P8-2-B1
- Phase: 8
- Owner: `architecture-engineer` (lead) with `unsloth-integration-engineer`,
  `telegram-engineer`, `media-engineer`
- Depends on: P8-2 review (B1)
- Status: in_progress
- Output: audit wiring for the events that currently only reach logs.

## Defect B1 (High, SR-32/TM-92)

`Runtime._start_gateway` constructs `GatewayServer` without `audit=`, so
`GatewayRuntime._audit` is `None`; `gateway.call.audited` reaches nothing, and
`gateway.auth_failed`/`gateway.token_rotated` only reach logs. Unknown-user,
notification/artifact send, media ingest/cleanup and config-change events are also not
persisted to `audit_logs`. Approval/question lifecycle and startup revocation rows are
persisted.

## Scope split (one writer per path)

1. **P8-2-B1a — gateway event sink** (`unsloth-integration-engineer`):
   `mcp/**`, `tests/unit/mcp/**`, `tests/integration/mcp/**`. Make the existing
   `GatewayRuntime`/`GatewayServer` audit hook lossless for the events it already
   emits (`gateway.call.audited`, `gateway.auth_failed`, `gateway.token_rotated`,
   `gateway.token_revoked`), with a recording-audit test. Do not construct the
   DB-backed sink here.
2. **P8-2-B1b — runtime adapter** (`architecture-engineer`): `lifecycle.py`,
   `tests/unit/core/test_lifecycle.py`. Build the `AuditTrail`-backed sink (async
   append, bounded, failure policy) and pass it to `GatewayServer`; map fields to
   `AuditRecord` (`event`, `origin`, `tool`, `outcome`, `error_code`, ids/digests,
   no token/body/path). Gateway must not fail a tool call when audit append fails
   unless the contract says tier-1 append is mandatory (document the choice).
3. **P8-2-B1c — remaining producers** (`telegram-engineer` + `media-engineer`,
   coordinated): unknown-user Telegram events, notification/artifact send outcomes,
   media ingest/cleanup, config-change events. Add `AuditTrail` calls through an
   injected sink/port; no direct SQLite from Telegram/media.

## Required evidence

- `gateway.auth_failed`, `gateway.token_rotated`/`revoked`, unknown-user, a
  `notify_user`/`send_file` outcome, a media ingest/cleanup and a config-change event
  each produce one `audit_logs` row with ids/enums only.
- No token/body/path in audit rows or logs.
- Audit append failure: tool behavior documented and tested; no silent loss.
- Existing audit append-only triggers and retention unchanged.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/mcp tests/integration/mcp -q
.\.venv\Scripts\python.exe -m pytest tests/unit/core/test_lifecycle.py -q
.\.venv\Scripts\python.exe -m pytest tests/unit/telegram tests/integration/telegram -q
.\.venv\Scripts\python.exe -m pytest tests/unit/media tests/integration/media -q
.\.venv\Scripts\python.exe -m ruff check src tests
.\.venv\Scripts\python.exe -m ruff format --check src tests
.\.venv\Scripts\python.exe -m mypy src
```

## Acceptance criteria

- [ ] Gateway auth/call/rotation events persisted with ids only.
- [ ] Unknown-user, notification/artifact send, media ingest/cleanup, config-change
      events persisted.
- [ ] Audit failure behavior documented/tested; no secret in audit.
- [ ] Tests/ruff/format/mypy green; no file outside the assigned split changed.
