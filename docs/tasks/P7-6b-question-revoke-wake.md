# Task P7-6b — QuestionService.revoke must wake blocked ask_user

- ID: P7-6b
- Phase: 7
- Owner: `security-engineer`
- Depends on: P7-6 (defect D-2)
- Status: in_progress
- Output: latch wake on question revocation + regression tests.

## Defect D-2

`QuestionService.revoke()` expires pending rows and audits them, but it does not
resolve the resolution latch. A blocked `ask_user` therefore waits out its full budget
instead of receiving `expired`; `ApprovalService.revoke()` already wakes its waiters.

Sentinel: `tests/e2e/journey/test_journey_closure.py::test_revoke_pending_wakes_a_blocked_question_with_expired`
(strict xfail; QA owns it — do not edit).

## Owned paths

- `src/unsloth_remote/security/questions.py`
- `tests/unit/security/**`
- `tests/integration/security/**`

Do not edit lifecycle/mcp/storage, QA-owned tests, other modules, docs, pyproject or
`.opencode`.

## Required change

1. In `QuestionService.revoke`, for every pending question expired with
   `token_rotated`, wake the resolution latch so a blocked `wait`/`ask_user` returns
   promptly with `expired` (mirror `ApprovalService.revoke`; the frozen
   `Answer | None` port may use a `None`/expired-safe wake — inspect the latch and
   `wait` path and keep the frozen semantics).
2. Row state, `expired_reason='token_rotated'`, audit exactly once, and stale answers
   still discarded; no duplicate expiry audit.
3. Add regression tests: blocked wait before revoke wakes with expired; stale
   `answer()` after revoke changes nothing; repeat revoke is idempotent.
4. Run the strict-xfail sentinel and report whether it passes (QA removes the xfail).

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/security tests/integration/security -q
.\.venv\Scripts\python.exe -m pytest tests/e2e/journey/test_journey_closure.py -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/security tests/unit/security tests/integration/security
.\.venv\Scripts\python.exe -m ruff format --check <same>
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/security
```

## Acceptance criteria

- [ ] Blocked ask_user wakes on revoke and reports expired.
- [ ] Exactly one expiry audit; stale answer ignored; no secret output.
- [ ] Security tests green; sentinel result reported.
