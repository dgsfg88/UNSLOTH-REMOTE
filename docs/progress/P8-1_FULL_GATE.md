# P8-1 — Full repository quality gate, coverage and reconnection/concurrency closure

- Date: 2026-12-14, updated 2026-12-15
- Task: P8-1 (`docs/tasks/P8-1-full-gate.md`)
- Owner: `qa-engineer`
- Base commit at task start: `history-redacted` (`docs(registry): close P7-6 and start P8-1 full gate`)
- Earlier P8-1 runs: HEAD `history-redacted` (includes P8-2 commit `history-redacted` which introduced R-1;
  see Defects)
- **Final repository gate: HEAD `history-redacted` (2026-12-15) — PASS; this supersedes the
  2608-test HEAD `history-redacted` baseline below.**
- Environment: Windows (`win32`), CPython 3.13.12, pytest 8.4.2, ruff 0.17.7, project venv
  `.venv`, MCP SDK 2.3.0. No real Telegram/Studio/GPU/network. Local `secrets/secrets.env`
  and `config.yaml` exist in the working copy (both git-ignored) and were deliberately
  present for the "with local secrets" run.
- Raw output files (external temp, not committed):
  `%LOCALAPPDATA%\Temp\opencode\p81_cov.txt`, `p81_final_pytest3.txt`,
  `p81_final_cov3.txt`, `p81_clean_pytest3.txt`.

## Verdict

**Final repository gate on HEAD `history-redacted` (2026-12-15): PASS — supersedes the earlier
`history-redacted` 2608-test baseline.** After workspace ingress and audit closure landed:

```text
.\.venv\Scripts\python.exe -m pytest -q
2836 passed, 3 skipped in 204.63s

.\.venv\Scripts\python.exe -m ruff check .
All checks passed!

.\.venv\Scripts\python.exe -m ruff format --check .
367 files already formatted

.\.venv\Scripts\python.exe -m mypy src
Success: no issues found in 94 source files
```

The 2608-passed result on HEAD `history-redacted` recorded in §1 is **superseded** by this final
gate. The `--cov` figure (91 % on `history-redacted`) was the last recorded coverage measurement;
the final `history-redacted` gate above did not re-run `--cov`, so no new coverage total is claimed.

**Baseline full gate on `history-redacted`: PASS.** At task start (before the P8-2 commit landed),
`pytest`, `--cov`, `ruff check .`,
`ruff format --check .` and `mypy src` were all green: **2600 passed, 3 skipped**,
**90 %** coverage, 332 files formatted, 91 source files typed.

**Earlier HEAD `history-redacted` after P8-1 test additions + R-1 fixture fix: PASS (superseded by
the final `history-redacted` gate above).** The P8-2 security
commit `history-redacted` (`fix(security): fail closed on unsent cards and harden revocation audit`,
landed while P8-1 was running) changed
`src/unsloth_remote/security/approvals.py` / `questions.py` so that `rehydrate()` expires
every pending row with `telegram_message_id is None` as `undeliverable`. That broke the
pre-existing core test `test_a_grace_window_does_not_write_startup_revocation_audit`; R-1
was resolved in the test fixture by attaching real `telegram_message_id` values to the
seeded already-delivered cards (TM-87; no `src/**` edit). Full suite now passes:
**2608 passed, 3 skipped**, **91 %** coverage, ruff and mypy clean. Details under
**Defects**.

**Independence from local files: PROVEN.** The same final suite was copied to a clean temp
checkout with no `.venv`, `.git`, `secrets/`, `config.yaml`, `data/` or `logs/` and run
via `PYTHONPATH=<temp>\src`; every test passed except the same R-1 failure. The E-1 test
from P7-6c passes in both environments.

**Flaky test found and fixed (F-1).** The first full coverage run after the P8-1 additions
also exposed `tests/unit/monitoring/test_monitoring_third_party_logging.py::test_guarded_records_are_valid_json_on_both_sinks`
failing on a 1 ms timestamp difference between the console and file sinks. Both
sink-equality tests now inject `monitoring_support.FixedClock` so the comparison is
deterministic (see §5).

## 1. Exact quality-gate commands and results

### Final repository gate — HEAD `history-redacted` (2026-12-15; supersedes the baselines below)

```text
.\.venv\Scripts\python.exe -m pytest -q
2836 passed, 3 skipped in 204.63s

.\.venv\Scripts\python.exe -m ruff check .
All checks passed!

.\.venv\Scripts\python.exe -m ruff format --check .
367 files already formatted

.\.venv\Scripts\python.exe -m mypy src
Success: no issues found in 94 source files
```

### Baseline on `history-redacted` (clean working tree, local `secrets/secrets.env` present)

```text
.\.venv\Scripts\python.exe -m pytest -q
2600 passed, 3 skipped in 105.46s (0:01:45)

.\.venv\Scripts\python.exe -m pytest --cov=unsloth_remote --cov-report=term-missing -q
2600 passed, 3 skipped in 152.21s (0:02:32)
TOTAL  13106 statements, 1077 missed, 3202 branches, 425 partial, 90 %

.\.venv\Scripts\python.exe -m ruff check .
All checks passed!

.\.venv\Scripts\python.exe -m ruff format --check .
332 files already formatted

.\.venv\Scripts\python.exe -m mypy src
Success: no issues found in 91 source files
```

The three skips are the pre-existing POSIX-only ACL tests in
`tests/unit/security/test_secrets_acl.py` (lines 123, 135, 273); no xfail/skip was added or
hidden by P8-1.

### Earlier snapshot HEAD `history-redacted` with P8-1 tests (after F-1 and R-1 fixes; superseded by `history-redacted`)

```text
.\.venv\Scripts\python.exe -m pytest -q
2608 passed, 3 skipped in 105.97s (0:01:45)

.\.venv\Scripts\python.exe -m pytest --cov=unsloth_remote --cov-report=term-missing -q
2608 passed, 3 skipped in 114.83s (0:01:54)
TOTAL  13114 statements, 1056 missed, 3214 branches, 426 partial, 91 %

.\.venv\Scripts\python.exe -m ruff check .
All checks passed!

.\.venv\Scripts\python.exe -m ruff format --check .
336 files already formatted

.\.venv\Scripts\python.exe -m mypy src
Success: no issues found in 91 source files
```

Intermediate runs recorded the two issues before their fixes: an intermediate coverage run
reported `2 failed, 2606 passed, 3 skipped in 154.96s` (R-1 plus flaky F-1, `{'ts':
'...20:15:53.251Z'} != {'ts': '...20:15:53.252Z'}`), and before the R-1 fixture fix the
suite reported `1 failed, 2607 passed, 3 skipped in 125.24s`. Both are fixed; the final
runs above are green.

### Secret scan (working tree)

Exact pattern from `docs/GIT_WORKFLOW.md` §8 (`git grep` over all tracked files):

```powershell
git grep -nE 'sk-unsloth-[A-Za-z0-9_-]{20,}|urg_[A-Za-z0-9_-]{20,}|\d{8,10}:[A-Za-z0-9_-]{30,}|BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY' -- .
```

Result after P8-1 test hygiene edits (including this new untracked evidence file via
`git grep --untracked`):

```text
SECRET_SCAN_CLEAN (0 matches, including untracked)
```

`secrets/`, `config.yaml`, `data/`, `logs/`, `.venv/` are git-ignored and were excluded
from the temp copy. No private-key block and no full Telegram bot-token shape exist in
tracked files. The six synthetic test strings that a naive `sk-unsloth-` scan could flag
(prefix plus a 20-character suffix) were rewritten to fragment assembly (per
`docs/TESTING.md` rule 3) without changing their values or the assertions; see
**Files changed**.

## 2. Coverage summary

Baseline `--cov=unsloth_remote` total: **90 %** (13106 statements, 1077 missed, 3202
branches, 425 partial). Working-tree total after the new tests: **91 %** (13114
statements, 1056 missed, 3214 branches, 426 partial). No coverage threshold exists or was
invented (`docs/tasks/P8-1-full-gate.md`).

Weakest modules in the working-tree report (lowest coverage first; reasons recorded, not
hidden):

| Module | Cover | Remaining gap / relevance |
| --- | --- | --- |
| `mcp/services.py` | 69 % | protocol default-method bodies; real services tested in integration |
| `storage/faults.py` | 71 % | rare DB-API branches (`disk I/O`, `readonly`, corrupt messages) |
| `storage/timeutil.py` | 73 % | defensive naive/invalid timestamp helpers |
| `telegram/callbacks.py` | 74 % | unused callback/error branches; router and wiring paths covered |
| `telegram/approval_ports.py` | 75 % | thin port adapters partially exercised through wiring tests |
| `media/storage.py` | 78 % | retention/cleanup error branches |
| `telegram/cards.py` | 78 % | card edit/cancel failure branches |
| `media/egress.py` | 79 % | defensive egress failure branches |
| `media/store.py` | 80 % | cleanup/quota error branches |
| `media/validators.py` | 81 % | per-format magic/edge branches |
| `storage/backup.py` | 81 % | `VACUUM INTO` failure + retention prune errors |
| `studio/health.py` | 82 % | background loop/backoff branch edges |
| `storage/database.py` | 84 % | improved from 80 % (real lock retry now covered); remaining `storage_busy` read retry/corrupt branches |
| `lifecycle.py` | 85 % | component shutdown error handlers and re-entrancy guards |

Improved by the new P8-1 tests: `mcp/gateway_server.py` 94 % → **95 %** (session-limit
`429` path), `mcp/gateway_tools.py` 93 % → **94 %** (cancellation audit/permit release),
`storage/database.py` 80 % → **84 %** (real SQLite lock retry and `storage_busy` paths),
`storage/faults.py` 66 % → **71 %** (real locked error mapping).

Critical paths remain covered: lifecycle order/rollback, approval transitions/expiry,
audit append-only, journal durability, redaction, config fail-closed, gateway
auth/tools/restart/rotation; see `docs/TEST_REPORT.md` for the cumulative mapping.

## 3. Independence from local files

| Condition | Command | Result |
| --- | --- | --- |
| Working copy with repo-root `secrets/secrets.env` and `config.yaml` present (baseline on `history-redacted`; final HEAD on `history-redacted` also has both) | `.\.venv\Scripts\python.exe -m pytest -q` from repo root | baseline: 2600 passed, 3 skipped in 105.46s; final: 1 failed (R-1), 2607 passed, 3 skipped in 122.70s |
| Clean temp copy: `robocopy` excluding `.venv .git secrets data logs __pycache__ .pytest_cache .mypy_cache .ruff_cache build`, `config.yaml` removed, run from `%LOCALAPPDATA%\Temp\opencode\p81-clean2` with `PYTHONPATH=<temp>\src`; import check printed `<temp>\src\unsloth_remote\__init__.py` | `.\.venv\Scripts\python.exe -m pytest -q` (cwd = clean temp; checked `secrets=False`, `config=False`, `data=False`) | 1 failed (R-1 only), 2607 passed, 3 skipped in 106.63s |

`secrets/secrets.env` and `config.yaml` were absent in the clean copy; the clean-copy run
above was taken before the R-1 fixture fix and showed the same single R-1 failure as the
working copy at that time (no local-file dependency). After R-1 was fixed, the full suite
passed locally (`2608 passed, 3 skipped`). The P7-6c E-1 isolation test
(`test_main_maps_a_real_startup_failure_to_exit_one`) passed in both runs.

## 4. Reconnection / concurrency confirmation and new tests

Confirmed existing coverage (all passing in the final run except the unrelated R-1):

| Area | Existing evidence |
| --- | --- |
| Studio health/reconnect/backoff | `tests/unit/studio/test_health.py`: `test_backoff_grows_on_failures_and_resets_on_recovery`, `test_unreachable_transport_marks_unreachable_and_does_not_call_bearer_routes`, `test_timeout_marks_unreachable_with_timeout_reason`, `test_auth_rejection_is_terminal_and_stops_the_loop`, `test_start_stop_loop_cancels_cleanly_without_orphan_task`, `test_catalog_success_then_stale_keeps_last_good`; `tests/integration/studio/test_health_fake_studio.py`: `test_unreachable_then_recovery_emits_two_changes_and_logs_no_secret`; `tests/unit/studio/test_api_client.py`: retry policy on 429/502/503/504, retry budget, timeouts, 401/403/404/500, malformed body; `tests/integration/studio/test_client_fake_studio.py`: `test_a_client_reused_across_errors_keeps_working` |
| Telegram poller retry/backoff | `tests/unit/telegram/test_polling_backoff.py` (PTB `network_retry_loop` offline: indefinite network retry, 30 s exponential cap, `RetryAfter`, `TimedOut`, `InvalidToken` abort; our health `backoff` → `running` recovery, callback never raises); `tests/unit/telegram/test_bot_errors.py`; `tests/unit/telegram/test_messages.py`/`test_files.py` retry-after budgets; `tests/unit/telegram/test_bot_lifecycle.py` |
| Gateway restart/rehydration | `tests/unit/mcp/test_gateway_restart.py` (session-table reset, `SystemExit(3)` → typed error, retry after failed start); `tests/integration/mcp/test_gateway_server.py`: `test_a_restart_rebinds_the_same_configured_port`, `test_a_restarted_gateway_blocks_again_on_a_new_approval`; `tests/e2e/mcp/test_gateway_lifecycle.py::test_a_pending_approval_survives_a_gateway_restart_and_resumes`; `tests/e2e/journey/test_journey_approvals.py` scenario 7; `tests/e2e/journey/test_journey_closure.py::test_restart_rehydration_fails_closed_due_and_unsent_cards_without_resend`; `tests/integration/mcp/test_storage_backed_tools.py` restart caps/card budget |
| Concurrent waits / joiners / caps | `tests/unit/mcp/test_tools.py` joiners share one card/decision, joiner cap, blocking-wait cap, pending caps; `tests/unit/mcp/test_state.py`; `tests/integration/core/test_approval_atomicity.py`; `tests/integration/mcp/test_gateway_app.py::test_concurrent_calls_all_succeed_without_leaking_tasks`; `tests/e2e/mcp/test_gateway_approvals.py` joiners/caps; `tests/e2e/journey` scenarios; `tests/integration/mcp/test_storage_backed_tools.py`; latch/concurrency core tests |
| Approval double-tap / replay / single use | `tests/unit/telegram/test_callbacks.py` double click + second option tap; `tests/unit/storage/test_approvals.py` double click/concurrent decisions; `tests/integration/core/test_approval_atomicity.py` first decision wins/late tap; `tests/integration/security/test_approval_service.py` second decision ignored; `tests/integration/mcp/test_storage_backed_tools.py` open/joined/replayed one record; `tests/e2e/mcp/test_gateway_approvals.py` double click/stale answer; `tests/e2e/journey/test_journey_closure.py::test_second_tap_and_repeated_calls_change_nothing_and_audit_once` |

New regression tests added (5, all outside security-owned paths):

| Test | Proves |
| --- | --- |
| `tests/unit/mcp/test_tools.py::test_cancelling_a_blocked_approval_leaves_it_pending_and_frees_the_slot` | §3.11 cancellation: audit row `gateway.call.audited` with `failed`/`cancelled`, record stays `pending`, blocking-wait permit is released and the next approval can be admitted and decided |
| `tests/unit/mcp/test_tools.py::test_cancelling_a_blocked_question_leaves_it_pending_and_frees_the_slot` | Same cancellation contract for blocked `ask_user`; pending row survives, waiting counter returns to 0 |
| `tests/integration/mcp/test_gateway_app.py::test_the_session_limit_answers_429_when_every_slot_is_busy` | §3.2.4 concurrency cap on the real ASGI app: `max_sessions=1` with the sole session blocked returns `429 {"error":"session_limit"}` + `Retry-After: 5`; the existing session call still resolves and session count stays 1 |
| `tests/integration/core/test_concurrency_cancellation.py::test_a_brief_external_write_lock_is_retried_once_and_the_write_lands` | Real external SQLite `BEGIN IMMEDIATE` lock held past 500 ms `busy_timeout`; first attempt fails busy, the single jittered retry runs after the lock is released and the write lands (deterministic event-gated retry sleep, no wall-clock race) |
| `tests/integration/core/test_concurrency_cancellation.py::test_a_lock_held_through_the_retry_surfaces_storage_busy_and_recovers` | Lock held through both attempts surfaces typed retryable `storage_busy` after exactly one retry sleep; after release the same database writes successfully |

Support helper change: `tests/integration/core/core_support.py::build_settings` gained
`busy_timeout_ms` (default 5000, unchanged for existing callers) so the lock tests can use
the schema floor of 500 ms.

Stability: the new/affected selection
(`tests/integration/core/test_concurrency_cancellation.py tests/unit/mcp/test_tools.py tests/integration/mcp/test_gateway_app.py -q -k "lock or cancelling or session_limit"`)
was run **3 consecutive times: 9 passed each time** (2.2–2.5 s). The broad reconnection/
concurrency selection (`test_polling_backoff`, `test_health`, `test_health_fake_studio`,
`test_api_client`, `test_client_fake_studio`, `test_gateway_restart`, `test_gateway_server`,
`test_gateway_lifecycle`, `test_gateway_approvals`, `test_journey_closure`,
`test_approval_atomicity`, `test_callbacks`) passed **220 passed in 18.47 s**.
Repeated runs showed one pre-existing timing flake (F-1 below), which was fixed; the two
sink-equality tests then passed **10 consecutive runs** (`2 passed` each). No test was
weakened or skipped.

## 5. Defects

### R-1 — grace-window test seed lacked a delivered-card message id (RESOLVED in tests)

- **Owner:** `qa-engineer` (test fixture fix); root cause was the P8-2 security commit
  `history-redacted` correctly enforcing TM-87.
- **Severity:** was a gate blocker on HEAD `history-redacted`; not present on `history-redacted`.
- **Observed:** `tests/unit/core/test_lifecycle.py::test_a_grace_window_does_not_write_startup_revocation_audit`
  failed with `approval_row.state == "expired"` (`expired_reason='undeliverable'`) instead
  of `"pending"` during `Runtime.start()` with `rotation_grace_s=600`.
- **Cause:** commit `history-redacted` makes `ApprovalService.rehydrate()` /
  `QuestionService.rehydrate()` expire every pending row with
  `telegram_message_id is None` as `undeliverable`. The test helper
  `_seed_pending_approval_and_question` created pending rows intended to represent
  already-delivered cards but never attached a message id.
- **Resolution (test fixture only; no `src/**` edit):**
  `_seed_pending_approval_and_question` now passes `card_state="sent"` and calls
  `database.approvals.attach_card(approval_id, telegram_message_id=7001)` /
  `database.questions.attach_card(question_id, telegram_message_id=7002)` after creation.
  The P8-2 rehydrate contract is untouched. The unsent-card contract remains covered by
  `tests/integration/security/test_approval_service.py::test_rehydrate_expires_a_pending_row_with_no_committed_card`
  and `tests/integration/security/test_question_service.py::test_rehydrate_expires_a_pending_question_with_no_committed_card`
  (both pass).
- **Verification:**
  `.\.venv\Scripts\python.exe -m pytest tests/unit/core/test_lifecycle.py -q` → `81 passed in 12.27s`;
  `.\.venv\Scripts\python.exe -m pytest -q` → `2608 passed, 3 skipped in 105.97s`;
  coverage → `2608 passed, 3 skipped in 114.83s`, `91 %`.

### F-1 — flaky monitoring test compared timestamps across two sinks (fixed in tests)

- **Owner:** `qa-engineer` (test-only fix; file was originally authored by
  `architecture-engineer` for P8-2a).
- **Observed:** under the slower coverage run,
  `tests/unit/monitoring/test_monitoring_third_party_logging.py::test_guarded_records_are_valid_json_on_both_sinks`
  failed with `{'ts': '2026-12-14T20:15:53.251Z'} != {'ts': '2026-12-14T20:15:53.252Z'}`.
  The test compared the full record dict from the console capture and the file sink; each
  formatter reads `datetime.now(UTC)` independently, so a millisecond boundary between the
  two handlers changes only `ts`. `tests/unit/monitoring/test_monitoring_logging.py::test_the_file_sink_writes_the_same_lines`
  had the same latent race.
- **Fix:** both tests now pass `now=FixedClock()` to `configure_logging` (the documented
  injected clock, `logging.py` §configure_logging `now`), keeping the exact full-record
  equality assertion while making `ts` deterministic. Result: 10 consecutive runs of both
  tests `2 passed` each.
- **Reproduction before fix:**
  `.\.venv\Scripts\python.exe -m pytest tests/unit/monitoring/test_monitoring_third_party_logging.py tests/unit/monitoring/test_monitoring_logging.py --cov=unsloth_remote --cov-report= -q`
  (timing-dependent; observed in `p81_final_cov2.txt`).

No other source defect was found; all new tests pass against HEAD (apart from R-1's
unrelated existing test).

## 6. Residual limitations / tooling observation

1. **Live Telegram/Studio owner-run test remains out of scope** (task out of scope); all
   judge/tools are offline mocked/real loopback MCP+SQLite.
2. **Security `P8-2` sign-off and release report are out of scope** (P8-2/P8-5).
3. **Cross-task regression (resolved):** P8-2 commit `history-redacted` landed on trunk while P8-1
   was running; P8-1 did not touch `src/**` or security-owned tests. R-1 was fixed in the
   lifecycle test fixture by attaching delivered-card message ids; full suite is green on
   HEAD `history-redacted`.
4. **Module-scoped coverage tool quirk:** `--cov=unsloth_remote.storage.database` on this
   Python 3.13.12/SQLAlchemy build raises SQLAlchemy's C-extension
   `TypeError: 'InternalTraversal' object is not callable` during statement cache-key
   generation, while the required `--cov=unsloth_remote` command and plain `pytest` pass.
   The gate command in the task is the package-wide `--cov=unsloth_remote` and works.
5. **Coverage gaps listed in §2** remain (media rare branches, Telegram callback edges,
   `storage/faults` rare messages); none is on the critical-path list and none was hidden
   with `pragma: no cover`.

## 7. Files changed by P8-1

- `tests/integration/core/core_support.py` (optional `busy_timeout_ms` parameter for
  `build_settings`)
- `tests/unit/core/test_lifecycle.py` (R-1: seed already-delivered cards with
  `card_state="sent"` and `attach_card` message ids)
- `tests/integration/core/test_concurrency_cancellation.py` (2 real-lock retry tests)
- `tests/integration/mcp/test_gateway_app.py` (session-limit 429 test)
- `tests/unit/mcp/test_tools.py` (2 cancellation tests)
- `tests/unit/monitoring/test_monitoring_logging.py`,
  `tests/unit/monitoring/test_monitoring_third_party_logging.py` (F-1: inject `FixedClock`
  in the two sink-equality tests)
- `tests/unit/studio/test_health.py`, `tests/unit/telegram/test_callbacks.py`,
  `tests/unit/telegram/test_cards.py`, `tests/unit/telegram/test_commands.py`,
  `tests/unit/telegram/test_help_and_unknown.py`, `tests/unit/telegram/test_notifier.py`
  (assemble synthetic secret-shaped test fixtures from fragments; values unchanged)
- `docs/progress/P8-1_FULL_GATE.md` (this file)
- `docs/TEST_REPORT.md`, `docs/TESTING.md` (P8-1 evidence sections)

No file in `src/**`, other docs, `pyproject.toml` or `.opencode/**` was edited by QA. No
commit was made (orchestrator owns commits).
