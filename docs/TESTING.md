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

## Recording results

After each milestone, update `docs/TEST_REPORT.md` with: tests added, criterion →
test mapping, exact commands and output, coverage table, defects with a minimal
reproduction and owner, gaps/risks, and the gate verdict. Put raw command output in
`docs/progress/<TASK>_*.md`. Never claim a gate passed without its output.
