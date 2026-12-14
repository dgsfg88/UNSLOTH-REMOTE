# Task P8-2a — Third-party logging must never leak credentials

- ID: P8-2a
- Phase: 8 (security hardening)
- Owner: `architecture-engineer` (monitoring/logging owner), `security-engineer` review
- Depends on: P2-4, P3-1
- Status: in_progress
- Output: logging guard + redaction regression test.

## Incident

During the first live start (2026-12-14) the app's stderr contained a raw `httpx` request
line with the Telegram bot token in the URL:
`POST https://api.telegram.org/bot<digits>:<secret>/getUpdates`.
The structured logger redacted its own records, but the third-party `httpx` logger
bypassed `unsloth_remote` logging and reached the process stderr. The leaked log file was
deleted and the token is being rotated by the owner; the code defect remains.

## Owned paths

- `src/unsloth_remote/monitoring/logging.py`
- `tests/unit/monitoring/**`
- `docs/SECURITY.md` only if a logging rule needs clarification

Do not edit `telegram/**`, `studio/**`, `mcp/**`, other modules, other docs, pyproject or
`.opencode`. Report if a change is needed outside these paths.

## Required change

1. **Reproduce** with a unit test: after `configure_logging(...)`, emit a record on the
   `httpx` logger at INFO containing a synthetic Telegram-shaped token URL; assert the
   token is absent from the console stream and the log file. Also cover `httpcore` and
   `telegram`/`telegram.ext` logger names if they can carry request URLs.
2. **Fix at the logging boundary** (defense in depth):
   - install a redaction filter/handler for known third-party loggers that can carry
     credentials in URLs/headers (`httpx`, `httpcore`, `telegram`, `telegram.ext`;
     consider `urllib3`), so a record is either dropped below WARNING or rendered only
     after `Redactor.text`;
   - prevent those records from reaching the root logger (`propagate=False` + a
     dedicated redacting handler or NullHandler at WARNING/ERROR as appropriate);
   - keep useful diagnostics: our own structured logs and PTB polling errors remain;
   - never remove the redactor from our own handlers.
3. Do not rely on library log levels alone: also ensure a caller that calls
   `logging.basicConfig()` after our setup cannot re-enable raw `httpx` output (test the
   likely case if practical).
4. Keep `configure_logging` idempotent, and `LoggingSetup.close()` able to restore.
5. Regression test must use a synthetic token only, never a real value; assert no token
   in captured console/file text and no token in exception text.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/monitoring -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/monitoring/logging.py tests/unit/monitoring
.\.venv\Scripts\python.exe -m ruff format --check src/unsloth_remote/monitoring/logging.py tests/unit/monitoring
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/monitoring
```

## Acceptance criteria

- [ ] A synthetic Telegram-shaped token in an httpx/httpcore/telegram log record never
      reaches console or file.
- [ ] Our own structured logs and PTB error reporting still work.
- [ ] Idempotent setup/close; tests/ruff/format/mypy green.
- [ ] No file outside owned paths changed; no real secret in tests.
