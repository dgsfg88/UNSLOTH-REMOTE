# Task P8-2-B1c-W — Wire Telegram/media audit hooks into Runtime

- ID: P8-2-B1c-W
- Phase: 8
- Owner: `architecture-engineer`
- Depends on: B1c-T (`history-redacted`), B1c-M (`history-redacted`), B1b/B2b (`history-redacted`)
- Status: in_progress
- Output: lifecycle wiring + audit-sink mapping for Telegram/media events; tests.

## Owned paths

- `src/unsloth_remote/lifecycle.py`
- `tests/unit/core/test_lifecycle.py`

Do not edit telegram/media/security/mcp/other modules/docs/pyproject/.opencode.

## Requirements

1 Pass the existing audit sink/hook to `TelegramBot` and
   `TelegramNotificationPort` (B1c-T seam) so unknown-user and notification
   delivered/queued/failed events reach `audit_logs`.
2 Set `FileMediaStore.audit_hook` after `_start_audit()` (store is opened earlier),
   and pass `audit=` to `MediaArtifactEgress` (B1c-M seam), so `media.ingested`,
   `media.ingest_failed`, `media.swept`, `media.egress.*` reach `audit_logs`.
3 Extend the lifecycle audit sink to map those event names/fields to `AuditRecord`
   (`origin_module` telegram/media, outcome, error_code, notification_id,
   artifact_id, send_id, sha256, size_bytes; sweep counts may be mapped to a
   documented safe representation or omitted with a note). Never map path,
   filename, caption, body, user id or bytes; hook failure never breaks the caller.
4 Tests with temp audit dir: unknown-user row, notification row, media ingest row,
   sweep row, egress row; no path/filename/body/token; hook failure ignored;
   stop/rollback clean.
5 Confirm config-change audit: no runtime config hot-reload path exists; document
   that no `config.reloaded` producer exists (or report if one is found) for the
   security review, do not invent an event.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/core/test_lifecycle.py -q
.\.venv\Scripts\python.exe -m pytest tests/integration/core -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/lifecycle.py tests/unit/core/test_lifecycle.py
.\.venv\Scripts\python.exe -m ruff format --check <same>
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/lifecycle.py
```
