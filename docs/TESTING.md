# Testing — Unsloth Remote

Owner: `qa-engineer` (see `docs/TEAM.md`). This document is the durable test
strategy; milestone results and gate evidence live in `docs/TEST_REPORT.md` and
`docs/progress/`.

## Rules

1. **A component is not done without executable tests** (`AGENTS.md` rule 6). A bug
   fix ships with a regression test that fails before the fix.
2. **Deterministic, headless, offline.** No real Telegram token, no real Studio, no
   GPU, no network. HTTP is mocked (`respx`/`httpx.MockTransport`), time comes from
   an injected `Clock` (`ManualClock`), ids from `SequenceIdGenerator`.
3. **No real secret in a test.** Fake values are assembled from fragments and are
   only ever used to prove redaction; they must never be usable credentials.
4. **Test behaviour, not implementation.** Assert observable contracts: rows,
   `rowcount` outcomes, JSON log records, health snapshots, lifecycle traces.
   Private helpers may be exercised through a public entry point, not asserted by name.
5. **Never weaken or skip a test to make the suite pass.** Report the defect to the
   owning agent with a minimal reproduction.
6. **Stay inside test ownership.** QA owns `tests/conftest.py`, `tests/e2e/**`,
   this file, `docs/TEST_REPORT.md` and `docs/progress/**`. Area engineers may add
   tests under `tests/unit/<area>/` and `tests/integration/<area>/`.

## Layout and markers

```
tests/
  conftest.py                 shared, cross-area fixtures only (clock, ids)
  unit/<area>/                fast, single-module, fully mocked          @pytest.mark.unit
  integration/<area>/         two or more real modules wired together    @pytest.mark.integration
  e2e/                        full composition root, mocked Telegram/Studio  @pytest.mark.e2e
```

Markers are declared (and enforced by `--strict-markers`) in `pyproject.toml`.
`asyncio_mode = "auto"`, so every `async def test_*` runs without a decorator.
Area directories are plain directories (no `__init__.py`); pytest puts each test
directory on `sys.path`, which is how `tests/unit/storage/support.py` and
`tests/integration/core/core_support.py` are imported.

## How to run

From the repository root, in the project venv:

```powershell
# everything
.\.venv\Scripts\python.exe -m pytest -q

# one area
.\.venv\Scripts\python.exe -m pytest tests/integration/core -q

# coverage evidence (terminal-missing, as recorded in TEST_REPORT)
.\.venv\Scripts\python.exe -m pytest --cov=unsloth_remote --cov-report=term-missing

# quality gates
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
.\.venv\Scripts\python.exe -m mypy src
```

`ruff` **0.17.x formats Python code blocks inside Markdown files**, so
`ruff format --check .` covers `docs/*.md` too. A snippet that is not formatted
fails the gate even though no Python module changed; see
`docs/TEST_REPORT.md` D-1 for the current owner split.

## Test doubles and derives

| Need | Use | Never |
| --- | --- | --- |
| Time | `monitoring.clock.ManualClock` (`advance`, `set_now`) | `time.time`, `sleep` for correctness |
| Ids | `monitoring.ids.SequenceIdGenerator` | hand-written ids, `random` |
| Filesystem | `tmp_path` | repository `data/`, `logs/`, real home paths |
| Database | real `Database.open` under `tmp_path` (`backup_on_start=False`) | a separate fake SQL schema |
| Telegram | mocked `Bot`/update objects (P3) | `python-telegram-bot` network client |
| Studio | `respx`/`httpx.MockTransport` with recorded payloads | a live `127.0.0.1:8888` |
| MCP | in-process MCP test client over the ASGI app | a public port |
| Secret values | `"urg_" + "c" * 40`, `"sk-unsloth-" + "s" * 32`, fake bot token | any real token, even expired |
| FFmpeg | `pytest.importorskip`/skip with a reason | silently skipping logic |

A test may import a fake helper from its area `support.py`; shared fakes that more
than one area needs belong in `tests/conftest.py` (fixtures only).

## Integration suite (core platform)

`tests/integration/core/` is the Phase 2 evidence suite. It wires the real config
snapshot, logging pipeline, SQLite database, migrations, event bus/journal and health
registry together; only the clock, the id generator and the directory are injected.

- `test_lifecycle_flow.py` — start → ready → publish → stop, trace order, WAL
  checkpoint, no orphan task, idempotent stop, revocation at startup, journal prune,
  `main()` exit codes, shutdown-signal handling.
- `test_restart_persistence.py` — every core row survives close/reopen, schema
  version, migration idempotence, startup reconciliation, settings-key refusal,
  media FK, notification dedupe.
- `test_approval_atomicity.py` — create/join/refuse, first decision wins, reject,
  lazy expiry, replay window, expiry fail-closed, retention, question answering.
- `test_audit_integrity.py` — append-only triggers, immutable columns, one-way export
  marker, duplicate-append failure, no secret/body column.
- `test_events_integration.py` — per-subscriber delivery, drop accounting, journal
  durability and body-free payloads, journal failure isolation, latch semantics.
- `test_monitoring_pipeline.py` — configured-secret redaction in JSON records and
  exception sentences, body policy (INFO vs DEBUG), health snapshot hygiene,
  readiness during/after shutdown.
- `test_concurrency_cancellation.py` — concurrent start/stop/publish/write,
  cancelled waiter, cancelled start rollback, repeated cycles.
- `test_config_lifecycle.py` — YAML/env precedence, safe loopback defaults, masked
  secrets, fail-closed cases, runtime refusal of non-loopback settings.

`core_support.py` holds the shared settings factory, event factory, recording
handler and inspection helpers (`count_rows`, `table_columns`, `schema_objects`,
`read_jsonl`).

## Primary journey suite (P7-5)

`tests/e2e/journey/` proves the primary Studio-agent journey with the real pieces
wired together: a temporary SQLite database (`Database.open`), the real
`ApprovalService`/`QuestionService`/`AuditTrail`, the real `FileMediaStore` +
`MediaArtifactEgress`, a real `GatewayServer` on an ephemeral `127.0.0.1` port and
a real official MCP `ClientSession` over `streamable_http_client`. Only the three
Telegram seams are recording fakes (`RecordingCardSender`, `FakeNotificationPort`,
`RecordingUploader`), so tests can assert exactly what would leave the machine and
can prove refusal paths leave every port empty.

- `journey_support.py` — `open_journey` (settings tree, database, services, media
  store/egress, gateway, fake seams) and `journey_session` (real MCP client).
- `test_journey_messaging.py` — scenarios 1, 4, 5 and 8: notify + dedupe + log
  hygiene, `send_file` with seeded real PNG/PDF and unknown/foreign ids,
  `ask_user` free text/options + no-second-card resume, secret-shaped refusal with
  empty ports and logs.
- `test_journey_approvals.py` — scenarios 2, 3, 6 and 7: blocking approval +
  concurrent `decide` + first/repeat delivery + one audit row each, exact-action
  denial and fingerprint binding, short-timeout pending → expiry → fresh card,
  restart over the same SQLite without a re-sent card.

Run it with `.\.venv\Scripts\python.exe -m pytest tests/e2e/journey -q`. Scenario 6
is marked `slow` because it naturally waits out the real 2 s minimum wait budget.
Live Studio registration/chat remains an owner-run step (P7-4b); results are
recorded in `docs/TEST_REPORT.md` (P7-5 section).

## Closure suites (P7-6)

`tests/e2e/journey/test_journey_closure.py` drives the real loopback gateway/storage
services for pending fallback + resume, expiry-window audits (both wait and resume
paths), restart/rehydration, live revocation and double-tap safety.
`tests/e2e/mcp/test_gateway_rotation.py` proves the previous token's grace window and
the `401` at/after it, `rotation_grace_s = 0`, audit ids and snapshot isolation on the
real listener. `tests/integration/core/test_rotation_closure.py` starts the real
`Runtime` over SQLite with only the Telegram transport faked for startup emergency
revocation. Two strict-xfail sentinels record production defects **P7-6 D-1**
(startup revocation writes no per-record expiry audit rows) and **D-2**
(`QuestionService.revoke` does not wake a blocked `ask_user` latch); remove the
markers when the owners fix them. New slow tests (`pending_fallback`,
`expiry_observed_by_blocking_wait`) wait out the real 2 s minimum budget and carry
`@pytest.mark.slow`.

## Workspace ingress journey suite (P7-9)

`tests/e2e/journey/test_journey_workspace.py` proves the seventh tool
`send_workspace_file` end-to-end through the real MCP client, real loopback
`GatewayServer`, real `WorkspaceFileIngress`, real `FileMediaStore` +
`MediaArtifactEgress` and a real SQLite database, with a **temporary workspace
root** and the fake Telegram uploader. It covers success (`artifact_id`/`sha256`/
`size_bytes` + verified uploaded bytes), outside-root refusal, missing and empty
root fail-closed (`workspace_root_not_configured`, no upload), egress failure then
`send_file(artifact_id)` retry without re-reading/re-ingesting the deleted
workspace file, and persisted tier-1 audit rows carrying `artifact_id`/`sha256`/
`size_bytes` with no path, filename or bytes. The production gateway audit sink
writes to the real `audit` repository when `open_journey(..., record_gateway_audit=True)`
is passed; `open_journey(..., workspace_roots=[...])` wires the real resolver and
defaults to `[]` so journey tests never resolve a machine-local home sandbox.
`RecordingUploader` accepts optional scripted receipts for the egress-failure test.
Run with `.\.venv\Scripts\python.exe -m pytest tests/e2e/journey/test_journey_workspace.py -q`.
The existing P7-8 e2e file `tests/e2e/mcp/test_gateway_workspace.py` remains the
gateway-realism suite for the same tool. Live Test 1-4 evidence, the live P7-9
verification and the owner restart/refresh step for the seven-tool catalogue are
recorded in `docs/TEST_REPORT.md`.

Live P7-9 verification (owner-run): a direct real MCP `send_workspace_file` call on
the workspace-relative ComfyUI image `moss_still_life_00001_.png` (`735730` bytes)
returned `Delivered.` with `send_id` `snd_020cc46df41f3a1e`, `artifact_id`
`art_jDgDu9VGaYKYSDuJLk9U4g` and `sha256`
`943963277a28bdb40b62a357bb5cd6d8306d8c3af080ed60043a122e352bba79`; the stored
artifact was `image/png`, `ready`, `egress`, and the `media_sends` row was
`delivered` (attempts `1`, `telegram_message_id` `10`). The
`gateway.call.audited` row had tool `send_workspace_file`, outcome `ok`, populated
`artifact_id`/`send_id`/`sha256`/`size_bytes` and no path/filename. Calling with
`C:\Windows\win.ini` returned `workspace_path_outside_root` (`retryable=false`,
`retry_after_s=null`, `next_action` set, no Telegram upload, no path echo). Studio
discovery showed 7 tools including `send_workspace_file` after refresh; the owner can
now invoke it from Studio chat (reopen/refresh the chat if the cached list is stale).

## Coverage policy

- Coverage is evidence, not a goal: do not chase 100 % (`docs/tasks/P2-6.md`).
- Critical paths that must stay covered: lifecycle order and rollback, approval
  transitions and expiry, audit append-only, journal durability, redaction, config
  precedence and fail-closed rules.
- `coverage.run.branch = true`; the current baseline and every gap are recorded in
  `docs/TEST_REPORT.md`. A drop on a critical module is a regression to investigate.
- Unreachable defensive branches are documented as gaps instead of being deleted or
  hidden with `pragma: no cover` by a test author.

## Flaky-test policy

Timeout- and ordering-sensitive tests must use `asyncio.Event` gates and bounded
`asyncio.wait_for`, never a bare `sleep`. A test that passes only sometimes is a
defect: record it in `docs/TEST_REPORT.md` with the owning agent and a reproduction.
The P2-6 integration suite was rerun five times consecutively without a failure
(evidence in `docs/progress/P2-6_CORE_VERIFICATION.md`).

## Dependencies and skips

- `pytest`, `pytest-asyncio`, `pytest-cov` are dev dependencies in `pyproject.toml`.
- A test that needs an optional external binary (FFmpeg) skips with an explicit
  reason and must not hide missing application logic. No such test exists yet.
- A platform-dependent test (signal handling) skips with a reason when the handler
  cannot be installed, and asserts the precondition before acting.

## Full gate and reconnection/concurrency closure (P8-1)

The full repository gate is recorded in `docs/progress/P8-1_FULL_GATE.md` and
`docs/TEST_REPORT.md` (P8-1 section). **Final repository gate on HEAD `history-redacted`
(2026-12-15): PASS — `2836 passed, 3 skipped` in 204.63s, `ruff check .` all checks passed,
`ruff format --check .` 367 files already formatted, `mypy src` no issues in 94 source
files.** This supersedes the earlier 2608-test baseline on HEAD `history-redacted` (which superseded
the 2600-test baseline on `history-redacted`: 2600 passed, 3 skipped, 90 % coverage, ruff
check/format and mypy clean; `history-redacted`: 2608 passed, 3 skipped, 91 % coverage). The
`history-redacted` final gate did not re-run `--cov`; 91 % remains the last recorded coverage
figure. R-1 was a lifecycle test-fixture defect: seeded already-delivered cards had
no `telegram_message_id`, so P8-2 rehydration correctly expired them as `undeliverable`.
The fixture now sets `card_state="sent"` and attaches message ids; unsent-card behavior
remains covered by the security integration tests. A clean temp copy without `.git`,
`.venv`, `secrets/`, `config.yaml`, `data/` or logs reproduced the same working-copy
result at the time, proving independence from local files. The flaky test found (F-1:
console/file sink record comparisons racing on `ts`) was fixed by injecting `FixedClock`
into `configure_logging` in the two monitoring tests.

Reconnection and concurrency behaviour is covered at three levels; add to these rather
than duplicating them:

- **Studio health/reconnect/backoff** — `tests/unit/studio/test_health.py` (unreachable,
  timeout, auth-terminal, backoff grows/resets on recovery, clean cancellation, stale
  catalog), `tests/integration/studio/test_health_fake_studio.py`
  (unreachable → recovery with redaction), `tests/unit/studio/test_api_client.py`
  (429/502/503/504 retry budget, timeouts, 401/403/404/500), and
  `test_client_fake_studio.py` (client reused across errors).
- **Telegram poller retry** — `tests/unit/telegram/test_polling_backoff.py` drives PTB's
  real `network_retry_loop` offline (indefinite network retry, 30 s backoff cap,
  `RetryAfter`, `TimedOut`, `InvalidToken` abort) and our health `backoff`→`running`
  recovery without raising from the error callback; `test_bot_errors.py` and
  `test_bot_lifecycle.py` cover the wiring.
- **Gateway restart/rehydration** — `tests/unit/mcp/test_gateway_restart.py`,
  `tests/integration/mcp/test_gateway_server.py` (same-port rebind, blocking again),
  `tests/e2e/mcp/test_gateway_lifecycle.py` (pending approval survives restart),
  `tests/e2e/journey/test_journey_approvals.py` scenario 7,
  `tests/e2e/journey/test_journey_closure.py` (rehydration fail-closed, no re-sent card),
  `tests/integration/mcp/test_storage_backed_tools.py` (durable caps across restart).
- **Concurrent waits, joiners and caps** — `tests/unit/mcp/test_tools.py`,
  `tests/integration/core/test_approval_atomicity.py`,
  `tests/integration/mcp/test_gateway_app.py` (concurrent calls; session-limit 429 while
  a session is busy), `tests/e2e/mcp/test_gateway_approvals.py` (joiners, pending and
  blocking caps), `tests/e2e/journey` scenarios.
- **Cancellation** — `tests/unit/mcp/test_tools.py` cancels a blocked approval/question
  and asserts the record stays `pending`, the `gateway.call.audited` row is
  `failed`/`cancelled`, and the blocking-wait permit is released.
- **Approval double-tap/replay** — `tests/unit/telegram/test_callbacks.py`,
  `tests/unit/storage/test_approvals.py`, `tests/integration/core/test_approval_atomicity.py`,
  `tests/integration/security/test_approval_service.py`,
  `tests/integration/mcp/test_storage_backed_tools.py`,
  `tests/e2e/mcp/test_gateway_approvals.py`,
  `tests/e2e/journey/test_journey_closure.py::test_second_tap_and_repeated_calls_change_nothing_and_audit_once`.
- **Real SQLite lock retry** — `tests/integration/core/test_concurrency_cancellation.py`
  holds a real external `BEGIN IMMEDIATE` lock and uses an event-gated retry sleep
  (no wall-clock race) to prove the single busy retry lands, and that a persistent lock
  costs exactly one retry then surfaces typed retryable `storage_busy` and recovers.

Secret-scan hygiene: synthetic credential shapes in tests are assembled from fragments
(`"sk-unsloth-" + "s" * 32`) so the `docs/GIT_WORKFLOW.md` §8 working-tree scan has zero
matches. The P8-1 gate command is `--cov=unsloth_remote`; module-scoped
`--cov=unsloth_remote.<module>` hits a SQLAlchemy C-extension `InternalTraversal`
TypeError on this Python 3.13.12 build and is not a supported gate invocation.

## Recording results

After each milestone, update `docs/TEST_REPORT.md` with: tests added, criterion →
test mapping, exact commands and output, coverage table, defects with a minimal
reproduction and owner, gaps/risks, and the gate verdict. Put raw command output in
`docs/progress/<TASK>_*.md`. Never claim a gate passed without its output.
