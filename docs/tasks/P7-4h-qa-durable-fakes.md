# Task P7-4h — E2E fakes for durable count methods

- ID: P7-4h
- Phase: 7
- Owner: `qa-engineer`
- Depends on: P7-4g
- Status: in_progress
- Output: `tests/e2e/mcp/**` updated for `pending_count`/`created_since`.

## Required changes

1. In `tests/e2e/mcp/gateway_support.py`, add to both `FakeApprovalPort` and
   `FakeQuestionPort`:
   - `async def pending_count(self) -> int`: count stored rows with
     `state == "pending"` directly (no lazy expiry, mirroring SQLite
     `count_pending`).
   - `async def created_since(self, since_epoch: int) -> int`: count stored rows with
     `created_at >= since_epoch` (rows already carry epoch `created_at`; `bind_runtime`
     aligns the fake clock with the gateway clock).
2. Update `tests/e2e/mcp/test_gateway_approvals.py::test_the_hourly_card_budget_refuses_the_third_card`
   to expect the new documented retry estimate `retry_after_s == 60` (was 3_600).
3. Run the full e2e MCP suite; report any other stale expectation.

## Owned paths

- `tests/e2e/**`

Do not edit `src/**`, other tests, docs, pyproject or `.opencode`.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/e2e/mcp -q
.\.venv\Scripts\python.exe -m ruff check tests/e2e
.\.venv\Scripts\python.exe -m ruff format --check tests/e2e
```

## Acceptance criteria

- [ ] Fakes implement durable counts; all e2e MCP tests green.
- [ ] ruff/format green; no file outside owned paths changed.
- [ ] No secrets; no real Telegram/Studio.
