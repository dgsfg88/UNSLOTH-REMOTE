# Phase 2 Acceptance — Core Platform

Date: 2026-12-12
Gate: **PASSED**
Decision: Phase 3 (Telegram) may start.

## Accepted deliverables

| Task | Deliverable | Evidence |
| --- | --- | --- |
| P2-0 | Package/test bootstrap | editable install, ruff/mypy, pydantic mypy plugin |
| P2-1 | Pydantic configuration | `config.py`, 102 tests |
| P2-1b | Secret file provider + ACL + distinctness | `security/secrets.py`, 148 security tests |
| P2-1c | Shared errors and ports | `errors.py`, `ports.py`, 439 core tests |
| P2-2 | SQLite schema, migrations, repositories | 14 tables, 29 indexes, 3 audit triggers, 143 storage tests |
| P2-3 | Event bus, journal, latch | 38 payloads, 233 event tests |
| P2-4 | Logging, redaction, health | 128 monitoring tests |
| P2-5 | Composition root, lifecycle, Clock/Ids | `main.py`, `lifecycle.py`, 32 lifecycle tests |
| P2-6 | Independent core verification | 69 integration tests, coverage report |

## Gate checks

- [x] `pytest` — **1259 passed, 3 skipped** (POSIX-only ACL tests).
- [x] `ruff check .` — green.
- [x] `ruff format --check .` — green.
- [x] `mypy src` — green (48 files).
- [x] Coverage — 92% at P2-6; security module 93%.
- [x] Restart persistence and migration idempotence proven.
- [x] Approval atomicity, double-click, expiry, replay and joiner cap proven with real storage.
- [x] Audit append-only and export marker proven.
- [x] Event journal, latch, drop accounting and no-body rules proven.
- [x] Secret redaction in logs/exceptions proven; no secret in repo.
- [x] Secret file ACL, distinctness and provider-path comparison fail closed.
- [x] No Telegram/Studio/MCP/media/security-transport wiring leaked into the core root.

## Frozen contracts in force

- `docs/INTERFACES.md` §3 FROZEN-1.2a, §4 FROZEN-2.0 (with documentation notes v1.0b–v1.0e).
- ADR-001 (HTTP-only, owner key, no Studio internals).
- ADR-002 (MCP-first upstream gateway).
- ADR-003 (approval delivery/replay/restart).

## Known carry-overs (not Phase 2 blockers)

- Real SQLite lock/corruption integration paths remain unit-level (fakes).
- `SessionStore.reset` archives/reuses the row; a generation column or partial unique index is a P6-2 decision.
- Periodic health loop belongs to P4-6.
- `app.started` is emitted by the phase that knows gateway tool count and Studio reachability (P4-8/P7-4).
- Directory ACLs (`data/`, `logs/`, `secrets/`) remain P8-4/ops.
- Telegram, Studio, MCP gateway and media are deliberately absent from this phase.

## Next

Phase 3 — Telegram: bot bootstrap, long polling, allowlist, commands, sessions,
inline approvals/questions, notification transport, file transport and reconnection.

## Commit and tag

Phase 2 evidence is committed atomically; the acceptance commit is tagged
`phase-2`.
