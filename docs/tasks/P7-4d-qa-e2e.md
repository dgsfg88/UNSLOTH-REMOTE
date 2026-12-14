# Task P7-4d — Update e2e MCP fakes/tests for storage-backed gateway tools

- ID: P7-4d
- Phase: 7
- Owner: `qa-engineer`
- Depends on: P7-4c
- Status: in_progress
- Output: `tests/e2e/mcp/**` updated and green.

## Context

P7-4c changed the gateway tool layer to use `ApprovalBackend`/`QuestionBackend`
(structural protocols in `unsloth_remote.mcp.services`) backed by storage rows.
The e2e fakes in `tests/e2e/mcp/gateway_support.py` still implement the old
`ApprovalPort`/`QuestionPort` only and tests inspect `gateway.runtime.state.approvals`
/ `.questions`, which no longer exist.

## Owned paths

- `tests/e2e/**`
- `tests/integration/core/**` (only if a trace/health expectation needs updating after
  P7-4a; gateway-disabled traces are unchanged)

Do not edit `src/**`, `tests/unit/**`, `tests/integration/mcp/**`, docs, pyproject or
`.opencode`.

## Required changes (from the P7-4c report)

1. In `tests/e2e/mcp/gateway_support.py`:
   - base fakes on `ApprovalBackend`/`QuestionBackend` from `unsloth_remote.mcp.services`;
     import storage `ApprovalRecord`/`QuestionRecord`, `ApprovalDraft`/`QuestionDraft`,
     `ApprovalOpened`/`QuestionOpened`, `UnslothRemoteError`;
   - add `async open(draft)`, `async get(id)`, `async claim_delivery(id)`,
     `async revoke(*, reason="token_rotated")`; keep `present`/`wait`/`cancel`,
     `presented`, `decide`, `answer`, `wait_calls`, `cancelled`, `presented_event`;
   - model expiry/replay window/joiner cap/card failure like
     `tests/unit/mcp/mcp_support.py`; `present_raises=True` must surface as a
     fail-closed receipt (`ok=False`, `telegram_unavailable`) from `open`;
   - bind the same `ManualClock` and `GatewaySettings` used by the runtime in
     `make_services`/`running_gateway` so `advance()` and joiner/replay settings
     match;
   - storage row fields used by tools: `state`, `expires_at`, `decided_at`,
     `terminal_at`, `reason`, `join_count`, `delivery_count`, `answer_text`,
     `answer_choice_index`, `answer_choice_text`, `answered_at`.
2. Update e2e tests that read `runtime.state.approvals/.questions` to read the fake
   service rows (`await gateway.services.approval.get(id)` or helper); await
   `revoke_pending()` if used.
3. Keep all e2e behavior assertions; add at least one restart-safe e2e case if cheap
   (new runtime over same fake/db resolves pending wait).
4. If any `tests/integration/core` expectation is stale after P7-4a
   (`LifecycleStep.GATEWAY`, required `gateway` health when gateway enabled), update
   it; gateway-disabled traces must stay unchanged.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/e2e/mcp -q
.\.venv\Scripts\python.exe -m pytest tests/integration/core -q
.\.venv\Scripts\python.exe -m ruff check tests/e2e tests/integration/core
.\.venv\Scripts\python.exe -m ruff format --check tests/e2e tests/integration/core
```

## Acceptance criteria

- [ ] E2E MCP tests green with storage-backed fakes; no `runtime.state` row access.
- [ ] Restart-safe pending wait covered at e2e if feasible.
- [ ] Integration core tests green; gateway-disabled traces unchanged.
- [ ] ruff/format green; no file outside owned paths changed.
- [ ] No secrets; no real Telegram/Studio.

## Out of scope

- Live Studio registration/E2E (P7-4b/P7-5).
- Changing `src/**`.
