# Task P7-6a — Startup emergency revocation must audit every expired record

- ID: P7-6a
- Phase: 7
- Owner: `architecture-engineer` (with `security-engineer` review)
- Depends on: P7-6 (defect D-1)
- Status: in_progress
- Output: startup revoke audit + `gateway.token_revoked` evidence; sentinel green.

## Defect D-1

With `gateway.rotation_grace_s = 0`, `storage/reconcile` expires pending approvals and
questions with `token_rotated` **before** the approval/question services and their
`AuditTrail` exist. The later `revoke()` sees no pending rows and audits nothing; no
startup `gateway.token_revoked` event/audit is written either. A security-relevant
transition therefore has no audit trail.

Sentinel: `tests/integration/core/test_rotation_closure.py::test_startup_emergency_revocation_audits_each_expired_record_once`
(strict xfail; QA owns it — do not edit).

## Owned paths

- `src/unsloth_remote/lifecycle.py`
- `src/unsloth_remote/storage/reconcile.py`
- `tests/unit/core/test_lifecycle.py`
- `tests/unit/storage/**` (reconcile tests)

Do not edit `security/**`, `mcp/**`, QA-owned integration/e2e tests, other modules,
docs beyond your own progress note, pyproject or `.opencode`.

## Required change

1. At startup with `rotation_grace_s == 0`, every pending approval and question expired
   with `token_rotated` must produce exactly one per-record expiry audit row
   (`gateway.approval.expired` / `gateway.question.expired`, `decision="expired"`,
   outcome ok, ids only) and one startup `gateway.token_revoked` audit/event with
   token ids (never token values).
2. No double audit: the later service `revoke()` (or rehydrate) must not write a second
   expiry row for the same record. Decide and document the single owner of the audit
   (reconcile returns the expired ids and lifecycle audits them after the trail exists,
   or equivalent).
3. Preserve fail-closed ordering: no listener can answer before the records are
   expired; startup rollback still closes everything.
4. Add unit tests for the counts/order/no-double-audit. Run the strict-xfail sentinel
   and report whether it now passes (QA removes the xfail).
5. No token/body/path in logs or audit.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/core/test_lifecycle.py tests/unit/storage -q
.\.venv\Scripts\python.exe -m pytest tests/integration/core/test_rotation_closure.py -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/lifecycle.py src/unsloth_remote/storage/reconcile.py tests/unit/core/test_lifecycle.py tests/unit/storage
.\.venv\Scripts\python.exe -m ruff format --check <same>
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/lifecycle.py src/unsloth_remote/storage/reconcile.py
```

## Acceptance criteria

- [ ] Startup `rotation_grace_s=0` writes one per-record expiry audit + one token_revoked.
- [ ] No double audit; ordering/fail-closed preserved.
- [ ] Unit tests green; sentinel result reported; no secrets.
