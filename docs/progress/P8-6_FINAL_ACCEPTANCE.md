# P8-6 — Final acceptance audit

- Date: 2026-12-15
- Version: `0.1.0a0` (local alpha; no remote push)
- Basis: `docs/REQUIREMENTS_REVISED.md`, `docs/ACCEPTANCE_REPORT.md`
- Verdict: **PASS for the Phase 8 exit gate as a local alpha pre-release, with the
  limitations in §3 documented and accepted.** Full product scope is not claimed;
  deferred work is explicit.

## 1. Audit checks

| Check | Result |
| --- | --- |
| Final repository gate (`history-redacted`) | `pytest -q` 2836 passed, 3 skipped; `ruff check .`, `ruff format --check .`, `mypy src` green |
| Post-gate source/test changes | none: `git diff --stat history-redacted..HEAD -- src tests` empty; subsequent commits are docs/registry/openConfig only |
| Security review | P8-2 PASS; B1/B2 and TM-92/SR-32/SR-33 closed (`history-redacted`); no audit blocker |
| Logging incident | P8-2a guard committed (`history-redacted`); token rotated; logs and secrets scans clean |
| Live verification | Studio registration + 7 tools; notify/approve/ask/send_file/send_workspace_file; outside-root envelope; public ids recorded in `TEST_REPORT.md`/`ACCEPTANCE_REPORT.md` |
| Documentation | README, INSTALLATION, CONFIGURATION, OPERATIONS, RELEASE_NOTES, ACCEPTANCE_REPORT committed (`history-redacted`) |
| Deferred/unsupported | listed in `ACCEPTANCE_REPORT.md` §5; no criterion is silently green |

## 2. Acceptance criteria (Revision 2)

| # | Criterion | Status |
| --- | --- | --- |
| 1 | Studio registers the gateway as an external HTTP MCP server | **Demonstrated** (live, 7 tools) |
| 2 | Studio chat can call `notify_user` and the owner receives it | **Demonstrated** (live tool call; model-turn invocation owner-run) |
| 3 | `request_approval` blocks, delivers Approve/Reject, returns decision; expiry/replay rejected | **Demonstrated** |
| 4 | Telegram message creates a Studio chat and returns the answer | **Limited** — implemented/tested offline; live `/chat` not recorded |
| 5 | Telegram rejects unauthorized users | **Demonstrated** |
| 6 | Image/document Telegram → Studio and Studio artifact → Telegram | **Limited** — Studio → Telegram live; Telegram → Studio inbound is deferred (P5-2/P5-4..P5-7/P5-9) |
| 7 | Gateway token loopback-only, revocable, audited, absent from git/logs | **Demonstrated** |
| 8 | Bot survives Telegram/Studio disconnects and restarts with persistence | **Demonstrated offline**; long live soak owner-run |
| 9 | Install/config documented for Windows and Linux | **Demonstrated** (docs/scripts; live service install owner-run) |

Must-have notes: Studio REST health/models/chat/status are implemented; jobs read
(P4-4) is deferred. Media egress/workspace ingress is implemented; inbound media is
deferred. No criterion is marked demonstrated without evidence.

## 3. Explicitly deferred / owner-run

- P5-2 inbound Telegram downloader; P5-4..P5-7 image/audio/video/document extraction;
  P5-9 media tests.
- P6-1..P6-4 personas and Telegram→Studio persona/session mapping.
- P4-2b load/unload mutation; P4-4 jobs/training read; P4-5 optional downstream MCP;
  P4-7 bridge MockTransport task (bridge/chat/health tests exist).
- Config hot-reload (no producer); service/autostart/restore live registration; long
  disconnect soak; live Telegram `/chat`; owner-run `_meta.ui.visibility` check.
- `origin/trunk` not pushed; local alpha only.

## 4. Release action

- Tag the accepted commit as **`alpha-0.1.0a0`** (local).
- Do not push.
- Next product increments: P5 inbound media, P6 personas, P4-2b/P4-4/P4-7.
