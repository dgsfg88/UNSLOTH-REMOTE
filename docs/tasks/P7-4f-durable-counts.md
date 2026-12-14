# Task P7-4f — Durable pending/card counts and question expiry delivery

- ID: P7-4f
- Phase: 7
- Owner: `security-engineer`
- Depends on: P7-2, P7-4c
- Status: in_progress
- Output: service count methods + question expiry delivery/audit fix; tests.

## Context (gaps reported by P7-4c)

1. `GatewayState` pending counters/card budget are process-local; the repositories
   already expose durable `count_pending()` and `count_created_since(since)`, but the
   services expose no wrapper. Pending caps and the M-2 card budget must be checkable
   from durable state (a restart/crash loop must not reset them).
2. For a lazily expired question (`expired_reason='timeout'`),
   `QuestionService.wait` calls `_observe_expiry`, which claims the at-most-once
   delivery mark and audits, then returns `None`; the gateway tool then calls
   `claim_delivery` and wrongly reports `delivery: repeat` on the first expiry
   report.

## Owned paths

- `src/unsloth_remote/security/**`
- `tests/unit/security/**`
- `tests/integration/security/**`
- `docs/SECURITY.md` (only if an audit/delivery rule needs clarification)

Do not edit `storage/**`, `mcp/**`, `lifecycle.py`, other modules, other docs,
pyproject or `.opencode`.

## Requirements

1. **Durable counts** — add async methods on `ApprovalService` and `QuestionService`
   (e.g. `pending_count() -> int` and `created_since(since_epoch: int) -> int`) that
   delegate to the existing repository methods. No caching; cheap metadata queries
   only; no secrets. Keep them compatible with future gateway/status use; document
   that `since_epoch` is wall-clock epoch seconds.
2. **Question expiry delivery** — make the first report of a lazily expired timeout
   question carry `delivery=first` and audit `question.expired` exactly once, without
   `wait()` consuming the mark before the tool's `claim_delivery`.
   Suggested: remove the claim/audit from `_observe_expiry`/`wait`, and in
   `claim_delivery` when the stored record is `expired` with `expired_reason='timeout'`
   and the mark flips `first`, write the `QUESTION_EXPIRED` audit. Keep repeat calls
   idempotent (no second audit). Verify no double audit and that `wait` still returns
   `None` for expired/unanswered.
3. **Compatibility** — `ApprovalService`/`QuestionService` must still structurally
   satisfy `mcp.services.ApprovalBackend`/`QuestionBackend` (`open`, `get`,
   `claim_delivery`, `revoke`, frozen `present`/`wait`/`cancel`). No signature break.
4. **Tests** — counts for pending/created windows, restart-visible counts (fresh
   service over same DB); question expiry wait → claim returns first, audit once,
   second claim repeat and no new audit; existing security tests green.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/security -q
.\.venv\Scripts\python.exe -m pytest tests/integration/security -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/security tests/unit/security tests/integration/security
.\.venv\Scripts\python.exe -m ruff format --check src/unsloth_remote/security tests/unit/security tests/integration/security
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/security
```

## Acceptance criteria

- [ ] Durable `pending_count` and `created_since` on both services.
- [ ] First timeout-expired question report is `first` with exactly one audit row.
- [ ] Existing approval/question state machine and audit tests green.
- [ ] ruff/format/mypy green; no file outside owned paths changed.
- [ ] No secrets.
