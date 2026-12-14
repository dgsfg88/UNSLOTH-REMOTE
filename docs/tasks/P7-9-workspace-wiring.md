# Task P7-9 — Wire WorkspaceFileIngress into Runtime and close workspace ingress

- ID: P7-9
- Phase: 7
- Owner: `architecture-engineer` (wiring) + `qa-engineer` (e2e/evidence)
- Depends on: P7-8, P5-10, P7-7d
- Status: in_progress
- Output: lifecycle builds `WorkspaceFileIngress` and passes `GatewayServices.workspace`;
  e2e proves the seventh tool; tool becomes available.

## Owned paths

- `src/unsloth_remote/lifecycle.py`, `tests/unit/core/test_lifecycle.py`
- `tests/e2e/**`, `docs/TEST_REPORT.md`, `docs/TESTING.md` (QA part)

Do not edit config/media/mcp/security/other docs/pyproject/.opencode.

## Requirements

1 In `_start_gateway`, construct
   `WorkspaceFileIngress(roots=settings.media.workspace_roots, store=self._media_store, settings=settings, owner_chat_id=self._owner_chat_id())`
   and pass `workspace=ingress` to `GatewayServices`. It must be available only while
   the runtime/media store is open; shutdown/rollback clears it. If roots are empty/
   unusable the tool fails closed with `workspace_root_not_configured` (no startup
   abort).
2 Keep the 7-tool count/health/discovery and gateway startup logs consistent.
3 Unit tests: workspace port passed, default disabled behavior, cleanup on stop/rollback,
   no store/root leak in logs.
4 QA e2e: real MCP client calls `send_workspace_file` against a temp workspace root and
   real store/egress with fake Telegram: success with artifact/sha/size, outside-root
   refusal, egress failure + `send_file` retry, audit row has artifact/sha/size and
   no path; update `docs/TEST_REPORT.md` (also record the live Test 1-4 evidence and
   this live gap closure).
5 Report whether the live Studio registration needs a refresh (tool count 7) and the
   exact restart step for the owner.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/core/test_lifecycle.py -q
.\.venv\Scripts\python.exe -m pytest tests/e2e -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/lifecycle.py tests/unit/core/test_lifecycle.py tests/e2e
.\.venv\Scripts\python.exe -m ruff format --check src/unsloth_remote/lifecycle.py tests/unit/core/test_lifecycle.py tests/e2e
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/lifecycle.py
```
