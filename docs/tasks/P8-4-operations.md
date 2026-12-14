# Task P8-4 — Install/update, autostart, backup and operations scripts

- ID: P8-4
- Phase: 8
- Owner: `devops-engineer`
- Depends on: P8-3a/P8-3b
- Status: in_progress
- Output: operations scripts, service/autostart templates, `docs/OPERATIONS.md`, docs updates.

## Goal

Make a local installation maintainable without hand-editing internals: update,
uninstall, health check, SQLite/media backup+restore, gateway token generation/rotation,
and Windows/Linux autostart, with safe/idempotent scripts and documented commands.

## Owned paths

- `scripts/**`
- `docs/OPERATIONS.md` (new), `docs/INSTALLATION.md`, `docs/CONFIGURATION.md`,
  `README.md`
- `tests/unit/devops/**`
- `pyproject.toml` only if a dev dependency is genuinely required

Do not edit `src/**` (except no source change is expected), other docs, tests outside
`tests/unit/devops/**`, or `.opencode`.

## Required deliverables

1. **Update** — `scripts/update.ps1` / `scripts/update.sh`: idempotent update of an
   existing checkout/venv; preserve `config.yaml`, `secrets/`, `data/`, `logs/`;
   reinstall the package (`pip install -e .` or wheel), run `pip check`; never delete
   data; fail with a clear message if the venv/repo is missing.
2. **Uninstall** — `scripts/uninstall.ps1` / `scripts/uninstall.sh`: stop documented
   service/process first, remove venv/package by default, keep `data/`, `secrets/`,
   `config.yaml`, `logs/` unless explicit `--purge`/`-Purge` is passed; print exactly
   what will be removed before acting; require confirmation for purge.
3. **Health check** — `scripts/healthcheck.ps1` / `.sh`: check the process/service
   state, loopback gateway port, Studio `/api/health`, database file presence and
   recent log error count; exit codes `0` healthy / `1` degraded / `2` check failed;
   no secret output.
4. **Backup/restore** — `scripts/backup.ps1` / `.sh` and `restore` counterparts:
   SQLite consistent snapshot (use `sqlite3.Connection.backup`, not a raw copy of a
   WAL DB), media directory, `config.yaml` and a manifest with sha256/timestamps;
   restore requires explicit confirmation, refuses to run while the app is active,
   and never prints secret values. Backups stay git-ignored.
5. **Gateway token helper** — `scripts/gateway-token.ps1` / `.sh`: generate
   `urg_` + 43 URL-safe chars, write to `secrets/secrets.env` without echoing it,
   owner-only ACL where supported, refuse to overwrite without `--force`/`-Force`;
   document rotation with `scripts/register_studio_gateway.py --register`.
6. **Autostart** — Windows Task Scheduler definition/script and Linux systemd
   **user** unit template for `unsloth-remote`, running from the repo/venv, with
   restart-on-failure and log paths. Do not require admin/root; document install and
   uninstall commands.
7. **Docs** — new `docs/OPERATIONS.md` with update/uninstall/health/backup/restore/
   rotation/autostart/rollback and the exact Windows/Linux commands; update
   INSTALLATION §7/§9 to point at it. State that these scripts were syntax/dry-run
   checked, and which steps require a real service host/owner run.
8. **Checks** — PowerShell parse check (`[System.Management.Automation.Language.Parser]`),
   `sh -n` where a POSIX shell is available, `--help`/dry-run, no secret output, and
   `pytest tests/unit/devops` for any Python helper. Do not execute destructive
   operations against real data in tests.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/devops -q
.\.venv\Scripts\python.exe -m ruff check tests/unit/devops
.\.venv\Scripts\python.exe -m ruff format --check tests/unit/devops
# PowerShell parse check for every .ps1; sh -n for .sh if available
```

## Acceptance criteria

- [ ] Update/uninstall/health/backup/restore/token scripts exist and are safe/idempotent.
- [ ] Autostart templates for Windows and Linux documented and non-admin.
- [ ] OPERATIONS.md has exact commands, rollback, and limitations.
- [ ] No destructive action without explicit confirmation; no secret output.
- [ ] Checks/tests green or unavailable tools recorded honestly.
- [ ] No file outside owned paths changed.
