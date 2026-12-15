# Task P8-5 — Final docs, release notes and acceptance report

- ID: P8-5
- Phase: 8
- Owner: `devops-engineer` + orchestrator
- Depends on: P8-1/P8-2/P8-4, P7-7/P7-8/P7-9, B1c
- Status: in_progress
- Output: final README/install/config/operations consistency, release notes, acceptance report.

## Scope

Docs only: `README.md`, `docs/INSTALLATION.md`, `docs/CONFIGURATION.md`,
`docs/OPERATIONS.md`, new `docs/RELEASE_NOTES.md` and `docs/ACCEPTANCE_REPORT.md` (or
equivalent). Do not edit source/tests/SECURITY/THREAT_MODEL/TEST_REPORT/WORKPLAN/registry.

## Required content

1 **Current capability state**: 7 MCP tools (including `send_workspace_file` with
   owner-configured roots), approvals/questions, notifications, media egress, audit
   tier-1/tier-2, Studio health, Telegram commands, install/update/autostart/backup.
2 **Live verification**: Studio registration id, notify/approve/ask/send_file and
   send_workspace_file evidence (use public ids from TEST_REPORT), error envelope
   outside-root; state what remains owner-run.
3 **Final gate**: 2836 passed / 3 skipped, ruff/format/mypy green, coverage 91% from
   P8-1 baseline; state exact commit/date. Do not invent coverage if not rerun.
4 **Limitations/deferred**: P5-2 inbound downloader and P5-4..P5-7 extraction/P5-9;
   P6 personas; P4-2b load/unload, P4-4 jobs read, P4-5 downstream MCP optional,
   P4-7 bridge tests; config hot-reload not implemented (no config.reloaded producer);
   real Telegram uploads use send_document; no public exposure; no push.
5 **Acceptance mapping** to `docs/REQUIREMENTS_REVISED.md`: demonstrated, limited or
   deferred per criterion, with evidence pointers. Mark deferred honestly.
6 **Operations links** for install/update/health/backup/restore/token rotation/
   autostart and workspace-root narrow policy warning.
7 Release notes: version, date, highlights, fixes (token logging leak, expiry audit,
   revocation wake, startup revocation audit), known limits.

## Checks

```powershell
.\.venv\Scripts\python.exe -m ruff format --check README.md docs/INSTALLATION.md docs/CONFIGURATION.md docs/OPERATIONS.md docs/RELEASE_NOTES.md docs/ACCEPTANCE_REPORT.md
# secret/home-path scan over changed docs
```
