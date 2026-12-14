# Task P7-4g — Use durable counts for gateway pending caps and card budget

- ID: P7-4g
- Phase: 7
- Owner: `unsloth-integration-engineer`
- Depends on: P7-4c (storage-backed tools), P7-4f (durable counts)
- Status: in_progress
- Output: `mcp` cap/card-budget checks use service durable counts; tests.

## Goal

Replace the process-local pending-cap counters and rolling-hour card-budget window in
`mcp/gateway_tools.py` as **enforcement** with the durable counts exposed by
`ApprovalService`/`QuestionService` (`pending_count()`, `created_since(since_epoch)`),
so a restart/crash loop or out-of-band Telegram decision cannot reset the caps (M-2,
§3.13, SR-28).

## Owned paths

- `src/unsloth_remote/mcp/**`
- `tests/unit/mcp/**`
- `tests/integration/mcp/**`
- `docs/MCP_TOOLS.md` (only if behavior note needed)

Do not edit `security/**`, `lifecycle.py`, `tests/e2e/**`, other modules, other docs,
pyproject or `.opencode`.

## Requirements

1. Extend `mcp.services.ApprovalBackend`/`QuestionBackend` with the durable methods the
   real services now expose:
   - `async def pending_count(self) -> int`
   - `async def created_since(self, since_epoch: int) -> int` (inclusive wall-clock
     epoch seconds lower bound)
   Keep the protocols structural; `ApprovalService`/`QuestionService` must satisfy them
   unchanged.
2. In `GatewayRuntime` (before opening a new approval/question):
   - pending cap: `await service.pending_count() >= settings.max_pending_*` →
     `pending_limit_reached` with `retry_after_s = 30` (no card, no record);
   - card budget (M-2, approvals + questions share): compute
     `since = int(clock.now().timestamp()) - 3600`; sum
     `await approval.created_since(since) + await question.created_since(since)`;
     at `>= settings.approval_cards_per_hour` → `rate_limited` with a positive
     `retry_after_s` (e.g. a documented constant estimate such as 60 s, because the
     services do not expose the oldest timestamp; document the estimate). No card, no
     record.
   - Run checks before sending/opening; a durable-count query failure maps like other
     internal failures (no raw exception/body).
3. Remove or stop using the process-local `RateWindow`/`PendingCounters` as
   enforcement. Pending counters may remain purely as UI hints for `get_status`/tests,
   clearly documented as non-authoritative; if kept, update them where they are today.
   Do not let them override durable counts.
4. Update `tests/unit/mcp/mcp_support.py` fakes to implement the new methods and any
   tests that relied on local window/counter behavior. Add tests over the real
   storage-backed services with a temp SQLite database (and/or fake backends):
   - pending cap enforced from durable rows (pre-existing pending rows from a previous
     runtime count; at cap refuses with no card);
   - 31st interactive card in a rolling hour across approvals + questions →
     `rate_limited` with `retry_after_s`, no card/record;
   - records older than one hour fall out of the budget;
   - restart/out-of-band decision does not reset caps.
5. Report the exact fake method additions QA must apply to
   `tests/e2e/mcp/gateway_support.py` (`pending_count`, `created_since`, and any
   behavior) so the orchestrator can queue a QA follow-up.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/mcp -q
.\.venv\Scripts\python.exe -m pytest tests/integration/mcp -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/mcp tests/unit/mcp tests/integration/mcp
.\.venv\Scripts\python.exe -m ruff format --check src/unsloth_remote/mcp tests/unit/mcp tests/integration/mcp
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/mcp
```

## Acceptance criteria

- [ ] Pending caps and rolling-hour card budget enforced from durable service counts.
- [ ] No process-local window/counter can override durable counts.
- [ ] Existing MCP tool contract tests green; new durable-cap tests green.
- [ ] ruff/format/mypy green; no file outside owned paths changed.
- [ ] No secrets; no real Telegram/Studio.
