# Task P7-6c — Isolate core startup-failure test from repo secrets (E-1)

- ID: P7-6c
- Phase: 7
- Owner: `qa-engineer`
- Depends on: P7-6 (E-1)
- Status: in_progress
- Output: E-1 test isolation; xfail removal after D fixes.

## Defect E-1

`tests/integration/core/test_lifecycle_flow.py::test_main_maps_a_real_startup_failure_to_exit_one`
fails when the git-ignored local `secrets/secrets.env` exists in the repo root: the
default relative `security.secret_file` resolves to it and raises `config_invalid`
instead of reaching `storage_unavailable`. The test must be independent of the
developer's local files and portable to a clean checkout.

## Owned paths

- `tests/integration/core/**`

Do not edit `src/**`, other tests, docs, pyproject or `.opencode`.

## Required change

1. Make the test set an isolated working directory or inject a temp settings/secret
   provider so no repo-root `secrets/`, `config.yaml`, `data/` or `logs/` is read. It
   must pass with and without a local `secrets/secrets.env` present.
2. Keep the assertion that a real startup failure maps to exit code 1 and that no
   secret is printed.
3. Run the test both from the repo root (with local secrets present) and from a clean
   temp cwd if practical.
4. After P7-6a/P7-6b fix commits, remove the two strict xfails
   (`test_startup_emergency_revocation_audits_each_expired_record_once`,
   `test_revoke_pending_wakes_a_blocked_question_with_expired`) in a follow-up; if the
   fixes are not yet present, report that and leave them.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/integration/core/test_lifecycle_flow.py -q
.\.venv\Scripts\python.exe -m ruff check tests/integration/core
.\.venv\Scripts\python.exe -m ruff format --check tests/integration/core
```

## Acceptance criteria

- [ ] E-1 test passes with and without repo-root `secrets/secrets.env`.
- [ ] No secret/config dependency on the developer's local files.
- [ ] xfails removed when D fixes land, or reported as pending.
