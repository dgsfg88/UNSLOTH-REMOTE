# Test Report — P2-6 Core platform verification

- Date: 2026-12-12
- Task: P2-6 (QA independent verification of the Phase 2 core platform)
- Owner: `qa-engineer`
- Scope: config → logging → SQLite/migrations → events → health → lifecycle, plus the
  approval and audit state machines underneath them.
- Raw command output: `docs/progress/P2-6_CORE_VERIFICATION.md`
- Environment: Windows (`win32`), CPython 3.13.12, `ruff` 0.17.7, `pytest` 8.4.2,
  project venv `.venv`. No real Telegram/Studio credential, no network, no GPU.

## Verdict

**Phase 2 functional exit gate: PASS.** A temporary data directory starts to a ready
health snapshot, serves real event/journal traffic and stops with a WAL checkpoint and
no orphan task; persistence survives restart; approvals, audit and the journal enforce
their frozen invariants against real SQLite; configured secrets do not reach a JSON log
record or an exception sentence; config precedence and fail-closed rules are exercised
by the real lifecycle.

**Repository quality gate: CONDITIONAL.** `pytest`, `ruff check .` and `mypy src` pass.
`ruff format --check .` fails on two pre-existing Markdown documents owned by other
agents (defect **D-1** below). No production code or owned document is at fault, and QA
must not edit those files. Phase 2 can be accepted on the functional gate with D-1
tracked; the formatting gate cannot be claimed green until D-1 is fixed by its owners
(or waived by the orchestrator).

## Tests added (69 integration tests, `tests/integration/core/`)

| File | Tests | What it proves |
| --- | --- | --- |
| `test_lifecycle_flow.py` | 10 | start → ready → publish → stop; frozen trace; WAL checkpoint; no orphan task; idempotent stop; refused restart; revocation at startup; journal prune at startup; `main()` 0/1/2 exit codes; SIGINT shutdown handler restore |
| `test_restart_persistence.py` | 6 | one row of every core kind survives close/reopen; schema version; migration idempotence; full 14-table/29-index/3-trigger schema; restart reconciliation repairs only what it must; settings refuses secret-shaped keys; send FK; notification dedupe |
| `test_approval_atomicity.py` | 16 | create/join/refuse with joiner cap; one record/one card; first decision wins; reject; missing owner rejected; lazy monotonic expiry; replay in window; expired fail-closed; token-rotation expiry; retention closes; question first-answer-wins and late answer |
| `test_audit_integrity.py` | 6 | append-only triggers reject UPDATE/DELETE; every content column immutable; export marker one-way and re-mark no-op; duplicate append raises `AuditAppendError`; no secret/body column and no BLOB; no table stores bytes, a token value or a notification body |
| `test_events_integration.py` | 7 | two subscribers get every event; durable body-free journal rows; overflow drops only the slow subscriber; journal failure never fails delivery; latch storage-first single resolution; pre-resolved wait; deadline returns `None`; forget keeps a blocked waiter |
| `test_monitoring_pipeline.py` | 4 | configured secrets absent from JSON logs and exceptions; INFO never carries a body, DEBUG does only when enabled and capped; health snapshot has no path/secret; readiness drops before storage closes |
| `test_concurrency_cancellation.py` | 7 | three concurrent starts run the sequence once; concurrent stops shut down once; 20 concurrent publishes + writes all land; cancelled waiter consumes nothing; all waiters get one decision; cancelled start rolls back with no leaked task; repeated start/stop cycles |
| `test_config_lifecycle.py` | 13 | YAML/env precedence used by the real runtime; safe loopback defaults; masked secret dump; six fail-closed cases (missing tokens, public gateway/Studio host, unknown env key, chat id 0); secret-like YAML key refused without echo; malformed YAML without echo; runtime refuses non-loopback before storage; failing loader creates no state |
| `tests/conftest.py` | fixtures | shared deterministic `core_clock`/`core_ids` for any area |

`tests/integration/core/core_support.py` and `conftest.py` hold the factories and
inspection helpers; they contain no assertion logic.

Baseline before this task: **1029 passed**, 91 % total coverage. After: **1098 passed**.

## Criterion → test mapping

| P2-6 acceptance criterion | Evidence |
| --- | --- |
| Core integration tests pass from a clean temp environment | 69/69 in `tests/integration/core`, five consecutive runs, all rows written under `tmp_path` |
| Restart persistence and migration idempotence proven | `test_every_core_row_survives_a_close_and_reopen`, `test_migrations_are_idempotent_and_the_frozen_schema_is_complete`, `test_runtime_restart_keeps_rows_and_reconciles_only_what_it_must` |
| Approval single-use / double-click / joiner behavior with real storage | `test_joiners_share_one_pending_record_and_the_cap_refuses`, `test_the_first_decision_wins_and_a_double_click_changes_nothing`, `test_expiry_is_monotonic_and_a_late_tap_is_refused`, `test_replay_reports_the_terminal_record_once_and_only_inside_the_window`, `test_an_expired_record_is_replayed_inside_its_window` |
| Audit append-only and event journal behavior proven | `test_the_audit_is_append_only_and_the_triggers_are_installed`, `test_every_content_column_is_immutable`, `test_the_export_marker_moves_once_and_never_back`, `test_delivery_and_journal_persistence_are_independent`, `test_a_full_queue_drops_only_that_subscriber` |
| No secret in logs/exceptions/fixtures; no body at INFO | `test_configured_secrets_never_reach_the_json_log`, `test_a_body_is_logged_only_at_debug_when_explicitly_enabled`, `test_safe_defaults_are_loopback_and_secrets_are_masked` |
| Coverage report and gaps recorded | this document and the raw table in `docs/progress/P2-6_CORE_VERIFICATION.md` |
| Defects reported with minimal reproduction and owner; no `src` edits | D-1 below; `git status` shows only `tests/conftest.py` and `tests/integration/` added by this task |
| Phase 2 exit-gate evidence recorded | this document + `docs/progress/P2-6_CORE_VERIFICATION.md` |

## Commands and results (exact)

```text
.\.venv\Scripts\python.exe -m pytest -q
1098 passed in 23.46s

.\.venv\Scripts\python.exe -m pytest tests/integration/core -q
69 passed in 5.86s          (five consecutive runs: 69 passed each time)

.\.venv\Scripts\python.exe -m pytest --cov=unsloth_remote --cov-report=term-missing
1098 passed in 28.75s
TOTAL  5123 statements, 345 missed, 960 branches, 132 partial, 92 %

.\.venv\Scripts\python.exe -m ruff check .
All checks passed!

.\.venv\Scripts\python.exe -m ruff format --check .
2 files would be reformatted, 135 files already formatted   (exit 1; see D-1)

.\.venv\Scripts\python.exe -m mypy src
Success: no issues found in 45 source files
```

Pre-task baseline (same commands, before adding tests):

```text
pytest -q                                     1029 passed in 13.86s
pytest --cov …                                91 % (392 missed, 135 partial)
ruff check .                                  All checks passed!
ruff format --check .                         2 files would be reformatted (exit 1)
mypy src                                      Success: no issues found in 45 source files
```

The formatting failure therefore pre-dates P2-6 and is unrelated to the new tests.

## Coverage (total 92 %; selected modules)

| Module | Before | After |
| --- | --- | --- |
| `main.py` | 45 % | **87 %** |
| `lifecycle.py` | 87 % | **88 %** |
| `storage/repositories/approvals.py` | 92 % | **94 %** |
| `storage/repositories/notifications.py` | 64 % | **90 %** |
| `events/bus.py` | 94 % | **95 %** |
| `storage/repositories/audit.py` | 91 % | **91 %** |
| `monitoring/logging.py` | 87 % | 87 % |
| **TOTAL** | **91 %** (392 missed) | **92 %** (345 missed) |

Not chased to 100 % by design. Remaining gaps, with relevance:

- `storage/database.py` (80 %): real `storage_busy` retry, corrupt-file mapping and
  closed-engine branches. They need a second connection/process to produce a genuine
  lock or a deliberately corrupted file; currently covered by unit fakes, not by an
  integration reproduction.
- `storage/faults.py` (66 %): DB-API error mapping branches (`disk I/O`, `readonly`).
- `storage/backup.py` (81 %): `VACUUM INTO` failure and retention-prune error paths.
- `events/journal.py` (87 %) and `monitoring/logging.py` (87 %): defensive serialiser
  and formatter branches (unsupported payload type, hostile `__str__`, text format).
- `lifecycle.py` (88 %): shutdown-failure handlers (`_close_bus`/`_close_storage`
  error branches) and `start` re-entrancy branch. The happy and rollback paths are
  covered; the failure handlers would need fault injection into a closing component.
- `config.py` (92 %): platform-dependent TZ database absence, full-integrity warning,
  reload paths.

These are recorded rather than hidden; none is on a user-facing happy path.

## Defects

### D-1 — `ruff format --check .` fails on two Markdown documents (pre-existing)

- **Owner:** `architecture-engineer` (`docs/INTERFACES.md`) and
  `unsloth-integration-engineer` (`docs/MCP_TOOLS.md`); QA must not edit these files.
- **Severity:** gate blocker for the repository, no runtime impact.
- **Minimal reproduction:**

  ```powershell
  .\.venv\Scripts\python.exe -m ruff format --check . --diff
  # exit 1; headers: --- docs\INTERFACES.md   --- docs\MCP_TOOLS.md
  ```

  `ruff` 0.17.7 formats Python code fences inside Markdown; several snippets in those
  two documents are not in ruff's canonical form (e.g. a long conditional expression
  in `docs/INTERFACES.md` around the SSE/Streamable HTTP transport example).
- **Impact:** the format gate is red on trunk independently of P2-6. It was red before
  the task's changes.
- **Suggested fix (owner):** run `ruff format docs/INTERFACES.md docs/MCP_TOOLS.md`,
  review the diff for semantic drift in examples, and commit; or have the
  orchestrator approve an explicit `extend-exclude`/format policy change in
  `pyproject.toml` (a DevOps decision, not QA's).

No functional defect was found in the core platform during this task.

## Risks and gaps

1. **Real lock/corruption paths are not integration-tested** (see coverage gaps). The
   single-writer executor's retry is unit-tested with fakes; a genuine concurrent
   writer is a future integration option (second process or a raw `sqlite3`
   connection holding `BEGIN IMMEDIATE`).
2. **P2-1b is not implemented yet** (`security/secrets.py` absent). Secret-file
   precedence, ACL rejection and pairwise distinctness cannot be integration-tested;
   config intentionally fails closed when a secret file exists without a provider
   (unit-covered). Revisit in P2-1b.
3. **`sessions.reset` open contract.** The repository documents that the frozen
   unique index allows one row per `(chat_id, thread_id)`, so a reset archives and
   `get_or_create` returns the archived row. P6-2 must choose "reuse with cleared
   history" or request a schema change; the current test suite locks in the
   documented behaviour, not a guessed one.
4. **Time-sensitive shutdown test.** `test_readiness_is_false_as_soon_as_shutdown_begins` deliberately blocks a subscriber and uses `shutdown_grace_s=1`; it is
   bounded by `wait_for` and was stable over five runs, but it is the slowest test in
   the area (≈1 s) and is the first candidate if CI timing ever tightens.
5. **Signal test platform dependence.** `test_the_shutdown_signal_returns_control_and_restores_handlers`
   skips with a reason if the platform installs no handler; on this Windows host it
   exercised the real `signal.signal` fallback and restored the previous handler.
6. **Markdown formatting gate (D-1)** remains red until the two owning agents fix
   their documents.
7. Later phases (Telegram, Studio, MCP gateway, media) are out of scope here; their
   required coverage is tracked in `docs/tasks/P3-*.md` … `P7-*`.

## Recommended next steps

1. Orchestrator: accept P2-6 on the functional gate, open a fix task for **D-1** with
   the two owners, then re-run `/gate` before tagging `phase-2`.
2. P2-1b: add the secret-file provider and its integration tests (precedence, ACL,
   collision) on top of the config matrix already in place.
3. P3-1 onward: reuse `tests/conftest.py` (`core_clock`, `core_ids`) and the
   `core_support` factories; add mocked Telegram update fixtures under
   `tests/integration/telegram/`.
