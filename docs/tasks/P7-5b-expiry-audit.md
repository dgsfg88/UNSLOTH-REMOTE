# Task P7-5b — Audit lazily expired approval on first delivery claim

- ID: P7-5b
- Phase: 7
- Owner: `security-engineer`
- Depends on: P7-4f (question expiry fix), P7-5 (defect D-1)
- Status: in_progress
- Output: `security/approvals.py` fix + security tests.

## Defect D-1 (P7-5)

An approval that expires lazily (`expired_reason='timeout'`) and is first observed
through `wait_for_approval` (gateway calls `service.get` then
`service.claim_delivery`) produces only `gateway.approval.requested` in the audit;
`gateway.approval.expired` is missing. The blocking `ApprovalService.wait` path does
write it (via `_decision`), so the two report paths disagree.

## Owned paths

- `src/unsloth_remote/security/approvals.py`
- `tests/unit/security/**`
- `tests/integration/security/**`

Do not edit `mcp/**`, `storage/**`, `lifecycle.py`, other modules, docs, pyproject or
`.opencode`.

## Required change

1. Mirror the P7-4f question fix in `ApprovalService`:
   - move the lazy-timeout `APPROVAL_EXPIRED` audit into `claim_delivery` when the
     mark flips `first` and the stored row is `state='expired'` with
     `expired_reason='timeout'`;
   - remove the now-duplicate audit from `_decision` (keep the delivery mark and
     `Decision` shape unchanged);
   - `undeliverable` and `token_rotated` remain audited only by their own paths
     (failed present / revoke), never double-audited here;
   - repeats (`repeat`) write no audit; the `Decision.delivery` mark still reflects
     first/repeat.
2. Verify both paths produce exactly one `gateway.approval.expired` row:
   - expiry observed by a blocking `wait` (request_approval then wait budget);
   - expiry observed by `get` + `claim_delivery` (wait_for_approval resume path);
   - repeat reports produce no second audit;
   - decided (`approved`/`denied`) audit behavior is unchanged.
3. Add regression tests in `tests/integration/security` (and/or unit) using real
   services/SQLite; no real Telegram. Note the P7-5 journey test can be left as is.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/security -q
.\.venv\Scripts\python.exe -m pytest tests/integration/security -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/security tests/unit/security tests/integration/security
.\.venv\Scripts\python.exe -m ruff format --check src/unsloth_remote/security tests/unit/security tests/integration/security
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/security
```

## Acceptance criteria

- [ ] First expiry report through either path writes exactly one `approval.expired`.
- [ ] No double audit; repeats do not audit; decision audits unchanged.
- [ ] Security tests/ruff/format/mypy green; no file outside owned paths changed.
- [ ] No secrets.
