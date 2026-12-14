# Task P8-2-B1c-T — Telegram unknown-user and notification audit hooks

- ID: P8-2-B1c-T
- Phase: 8 (audit completion)
- Owner: `telegram-engineer`
- Depends on: P8-2-B1b (audit sink)
- Status: in_progress
- Output: injected audit hook for Telegram unknown users and notification outcomes; tests; lifecycle seam.

## Owned paths

- `src/unsloth_remote/telegram/**`
- `tests/unit/telegram/**`, `tests/integration/telegram/**`

Do not edit lifecycle/mcp/security/media/other docs/pyproject/.opencode.

## Requirements

1 Add an optional audit hook to `TelegramBot` and the notification port
   (`Callable[[str, Mapping[str, Any]], None]`, synchronous, failure swallowed).
2 Emit audit events (ids/enums only, no text/user id/body):
   - unknown-user rejection: `telegram.unknown_user`, outcome rejected, error_code
     `forbidden_actor` (one row per refusal decision; keep throttle semantics).
   - notification outcomes: `telegram.notification.delivered` /
     `telegram.notification.queued` / `telegram.notification.failed` with
     notification_id/status/error_code/outcome; include outbox final outcomes where
     available; never message text.
3 Hook failure must never break routing or sending; propagate CancelledError only.
4 Tests with a recording hook: unknown user, delivered, queued, failed, no body/id in
   fields, failing hook ignored.
5 Report the exact lifecycle constructor/property seam for wiring.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/telegram tests/integration/telegram -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/telegram tests/unit/telegram tests/integration/telegram
.\.venv\Scripts\python.exe -m ruff format --check <same>
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/telegram
```
