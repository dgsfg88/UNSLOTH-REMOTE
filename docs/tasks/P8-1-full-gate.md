# Task P8-1 — Full test suite, coverage, reconnection and concurrency

- ID: P8-1
- Phase: 8
- Owner: `qa-engineer`
- Depends on: all Phase 7 fixes, P8-2a, P8-4
- Status: in_progress
- Output: full gate evidence, coverage, missing regression tests.

## Goal

Run and record the full repository quality gate, close remaining reconnection and
concurrency gaps, and leave the suite green from a clean checkout (with and without a
local `secrets/secrets.env`).

## Owned paths

- `tests/**`
- `docs/TESTING.md`, `docs/TEST_REPORT.md`, `docs/progress/P8-1_FULL_GATE.md` (new)

Do not edit `src/**`, other docs, pyproject or `.opencode`. Report source bugs.

## Required work

1. Run the full gate exactly and record raw results:
   - `pytest` (all unit/integration/e2e)
   - `pytest --cov=unsloth_remote --cov-report=term-missing` (record the total and the
     weakest modules; no invented threshold)
   - `ruff check .`
   - `ruff format --check .`
   - `mypy src`
   - a git working-tree secret scan (sk-unsloth-, urg_, bot-token shape, private keys)
2. Prove the suite is independent of the developer's local files: run once with
   `secrets/secrets.env` present and once from a clean temp cwd/checkout if feasible.
3. Reconnection/concurrency coverage: confirm existing Studio health/reconnect,
   Telegram poller retry, gateway restart, concurrent waits/joiners and approval
   double-tap tests; add only missing regression tests under `tests/**`.
4. Fix flaky tests (small timeouts/races) within `tests/**`; if a source defect is
   found, report it with reproduction instead of editing `src`.
5. Record evidence and any residual limitation in `docs/progress/P8-1_FULL_GATE.md`,
   `docs/TEST_REPORT.md`, `docs/TESTING.md`.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m pytest --cov=unsloth_remote --cov-report=term-missing -q
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
.\.venv\Scripts\python.exe -m mypy src
```

## Acceptance criteria

- [ ] Full pytest/ruff/format/mypy results recorded exactly.
- [ ] Coverage total and weak modules recorded (or tool unavailable stated).
- [ ] Reconnection/concurrency gaps covered or explicitly cited.
- [ ] Suite independent of local secrets/config; no flaky failures left unexplained.
- [ ] Evidence file written; no secret/credential in repo.
- [ ] No file outside owned paths changed.

## Out of scope

- Live Telegram/Studio owner-run test.
- Security sign-off (P8-2).
- Release report (P8-5).
