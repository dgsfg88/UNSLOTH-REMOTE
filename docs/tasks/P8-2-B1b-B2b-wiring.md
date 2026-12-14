# Task P8-2-B1b/B2b — Wire AuditExporter and gateway audit into Runtime

- ID: P8-2-B1b/B2b
- Phase: 8
- Owner: `architecture-engineer`
- Depends on: P8-2-B1a, P8-2-B2
- Status: in_progress
- Output: lifecycle construction/wiring/health/shutdown for the audit exporter and gateway sink.

## Owned paths

- `src/unsloth_remote/lifecycle.py`
- `tests/unit/core/test_lifecycle.py`
- `tests/integration/core/**` (only if a wiring test is needed)

Do not edit security/mcp/other modules/docs/pyproject/.opencode.

## Requirements

1. Construct `AuditExporter(database, settings.security, cwd=..., clock=..., redactor=...)`
   after events and before startup revocation/gateway; inject the **configured**
   `Redactor` (four secrets + extra patterns), not the default pattern-only one.
2. Start it before any audit-producing component; degrade (not abort) on unwritable/
   unsafe audit dir; expose `AuditHealth` in Runtime diagnostics/health (`audit`
   component optional/degraded, never required-down).
3. Use the exporter as the tier-1 sink for `AuditTrail` and as the `GatewayServer`
   audit callable (B1a contract `(event, fields) -> None`); map ids/enums/digests only,
   never token/body/path. `gateway.call.audited`/auth/rotation/revocation rows must be
   persisted; failure policy: audit sink failure never breaks auth/tool calls.
4. Shutdown/rollback: stop exporter after bus drain and before storage close; final
   flush/fsync; no orphan task. Idempotent.
5. Tests with temp audit dir: exporter start/stop/health, gateway events persisted,
   rotation/export row, unwritable dir degrades, rollback closes, no secret in logs.
6. Report remaining B1c producers (Telegram unknown-user/notification, media
   ingest/cleanup, config-change) not covered here.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/core/test_lifecycle.py -q
.\.venv\Scripts\python.exe -m pytest tests/integration/core -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/lifecycle.py tests/unit/core/test_lifecycle.py
.\.venv\Scripts\python.exe -m ruff format --check <same>
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/lifecycle.py
```
