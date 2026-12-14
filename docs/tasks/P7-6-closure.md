# Task P7-6 — Timeout, pending, restart and token-rotation closure

- ID: P7-6
- Phase: 7
- Owner: `qa-engineer` (security cross-review afterwards)
- Depends on: P7-2..P7-5b
- Status: in_progress
- Output: missing integration/e2e tests + evidence in `docs/TEST_REPORT.md`.

## Goal

Close the remaining Phase 7 failure-path obligations at the **lifecycle/server**
level, not just unit level: pending fallback, expiry window, restart/rehydration,
token rotation/revocation and no double execution. Reuse existing coverage and add
only the missing cases.

## Owned paths

- `tests/e2e/**`, `tests/integration/**` (new P7-6 tests only)
- `docs/TEST_REPORT.md`, `docs/TESTING.md` (evidence sections only)

Do not edit `src/**`, other docs, pyproject or `.opencode`. Report a production bug
instead of fixing it.

## Required cases (skip only if already proven and cite the test)

1. **Pending fallback** — `request_approval`/`ask_user` budget ends → normal
   `pending` + id (not an error); `wait_for_approval`/`ask_user(question_id=...)`
   resumes the same record; no second card; final decision/answer delivered once.
2. **Expiry window** — lazy timeout expiry via wait and via resume (`get` +
   `claim_delivery`) writes exactly one `gateway.approval.expired` / question
   equivalent (P7-5b); after `terminal_at + approval_replay_window_s` the id answers
   `unknown_*`; an identical request after expiry creates a new id/card (P7-4e).
3. **Restart/rehydration** — a pending approval survives a gateway/runtime restart
   over the same SQLite; no card is re-sent; a decision made before/while the new
   runtime waits is delivered; due rows are expired and unsent cards fail closed
   (`rehydrate`); service counters remain durable (P7-4f/P7-4g).
4. **Token rotation** —
   - `gateway.token_previous` is accepted inside `rotation_grace_s` and rejected
     after it (server-level, not only `GatewayTokenAuthority` unit tests);
   - `rotation_grace_s = 0` (emergency revocation) expires every pending approval
     and question with `token_rotated` at startup, wakes blocked callers with
     `expired`, and audits once; no card remains answerable;
   - a second runtime over a rotated secret file sees the new token while the first
     runtime keeps its snapshot (secrets never hot-reload, §4.5.5);
   - audit rows carry token ids, never token values; logs/output never contain a
     token; old token gets the byte-identical `401 {"error":"unauthorized"}`.
5. **No double execution** — second tap/decision is acknowledged without changing
   the decision; exactly one audit row per transition; repeated tool calls do not
   resend cards or duplicate notifications.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/e2e -q
.\.venv\Scripts\python.exe -m pytest tests/integration/core tests/integration/security -q
.\.venv\Scripts\python.exe -m ruff check tests/e2e tests/integration
.\.venv\Scripts\python.exe -m ruff format --check tests/e2e tests/integration
```

## Acceptance criteria

- [ ] Pending fallback, expiry window, restart/rehydration and rotation/revocation
      proven at lifecycle/server level (or explicitly cited as already covered).
- [ ] `rotation_grace_s=0` revokes pending records with `token_rotated` and wakes waiters.
- [ ] No token/body in logs or results; old token gets the uniform 401.
- [ ] Evidence recorded in `docs/TEST_REPORT.md`; no real Telegram/Studio.
- [ ] ruff/format green; no file outside owned paths changed.

## Out of scope

- Live Studio/Telegram owner-run verification.
- Changing source code (report defects).
- Full repository coverage/reconnection suite (P8-1).
