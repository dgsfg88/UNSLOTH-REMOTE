# Operations — Unsloth Remote

Day-2 operations for a personal Windows or Linux installation: update, health
check, backup/restore, gateway token rotation, autostart and uninstall.

Release `0.1.0a0` (2026-12-15): see
[`RELEASE_NOTES.md`](RELEASE_NOTES.md) and
[`ACCEPTANCE_REPORT.md`](ACCEPTANCE_REPORT.md) for the current capability state,
live verification and known limits.

Run every command **from the repository root** (`config.yaml`, `secrets/`,
`data/`, `logs/` are resolved relative to the working directory). The scripts
never print a secret value, never open an inbound port and never require
administrator/root privileges.

On Linux/macOS make the shell scripts executable once after checkout:
`chmod +x scripts/*.sh` (or invoke them as `bash scripts/<name>.sh`).

> **Verification status (tasks P8-1/P8-2/P8-4).**
> The final repository gate on commit `history-redacted` (2026-12-15) is green:
> **2836 passed, 3 skipped**, ruff check/format and mypy clean; coverage is 91 %
> from the P8-1 baseline (no new coverage run at the final gate). See
> [`ACCEPTANCE_REPORT.md`](ACCEPTANCE_REPORT.md) §4.
>
> The scripts in `scripts/` were checked on Windows with:
> - the PowerShell parser (`[System.Management.Automation.Language.Parser]`) on
>   every `.ps1` file,
> - `bash -n` and `--help` on every `.sh` file (Git Bash 5.2),
> - offline unit tests for `scripts/ops_helper.py` in `tests/unit/devops/`
>   (temporary directories only: SQLite snapshot/restore, checksums, manifest,
>   token generation/permissions, log error counting, loopback probes),
> - dry-run/help invocations of the wrappers.
>
> **Not executed during P8-4** (requires the owner on the target host with a real
> installation): registering the Task Scheduler task, enabling/starting the
> systemd user unit, restarting a real service, restoring a live database and
> the live Telegram `/chat` Studio round trip. The live gateway MCP tool round
> trip was verified by the owner on the reference installation (see
> [`ACCEPTANCE_REPORT.md`](ACCEPTANCE_REPORT.md) §2). Follow the verification
> step under each section after installing.

## 0. Files and defaults

| Item | Default | Notes |
| --- | --- | --- |
| Repository | current checkout | Always run commands from here |
| Virtual environment | `.venv` (`Scripts\python.exe` / `bin/python`) | Created by `scripts/install.ps1` / `install.sh`; override with `-VenvDir`/`--venv` |
| Configuration | `config.yaml` | Git-ignored; created from `config.example.yaml` |
| Secrets | `secrets/secrets.env` | Git-ignored, owner-only ACL (`chmod 600` / `icacls`) |
| Database | `data/unsloth_remote.db` | SQLite in WAL mode |
| Media | `data/media` | Binary files referenced by the database |
| Logs | `logs/app.jsonl` | Structured JSON, rotated in-process |
| Tier-2 audit | `logs/audit-YYYY-MM-DD.jsonl` | Daily JSONL export, owner-only ACL, retention `security.audit_retention_days` |
| Ops backups | `data/backups/ops/ops-YYYYMMDD-HHMMSS/` | Under `data/` (git-ignored) |
| Gateway listener | `127.0.0.1:8790/mcp` | Loopback only; port in `config.yaml` (`gateway.port`); exposes 7 tools |
| Studio endpoint | `http://127.0.0.1:8888/api/health` | Public Studio health route |

> **Workspace ingress warning — keep roots narrow.** `send_workspace_file` can
> send any regular file under `media.workspace_roots` to your Telegram without a
> per-file approval (accepted residual AR-10). The default is the narrow
> `~/.unsloth/studio/sandbox`; configure only dedicated directories, never your
> home folder, a drive root, or a project directory containing `.env`/`.git`.
> Changes require a restart. Setting `workspace_roots: []` or removing a root is
> the kill switch. Full rules and validation: [`CONFIGURATION.md`](CONFIGURATION.md)
> §5; acceptance details: [`ACCEPTANCE_REPORT.md`](ACCEPTANCE_REPORT.md) §3.

`scripts/ops_helper.py` is a standard-library-only Python 3.11+ helper called by
both the PowerShell and POSIX wrappers. The wrappers prefer the project's venv
interpreter and fall back to a system `python3`/`python` (or `py -3` on Windows)
when the venv is unavailable (for example during backup after an uninstall).

If you changed `database.path`, `media.root`, `app.data_dir` or
`security.secret_file` in `config.yaml`, pass the matching path options to
`backup`/`restore` (and `--secret-file`/`-SecretFile` to `gateway-token`). The
scripts default to the documented paths above and do not parse YAML.

## 1. Update

Updates an **existing** checkout/venv. It does not run `git` and does not create
a new environment.

```powershell
# Windows
.\scripts\update.ps1 -DryRun           # preview
.\scripts\update.ps1                   # reinstalls -e ".[dev]" and runs pip check
.\scripts\update.ps1 -RuntimeOnly      # runtime deps only (no pytest/ruff/mypy)
```

```bash
# Linux / macOS
./scripts/update.sh --dry-run
./scripts/update.sh
./scripts/update.sh --runtime-only
```

Typical upgrade sequence:

```powershell
# Windows
git pull --ff-only
.\scripts\update.ps1
Stop-ScheduledTask -TaskName UnslothRemote
Start-ScheduledTask -TaskName UnslothRemote
.\scripts\healthcheck.ps1
```

```bash
# Linux / macOS
git pull --ff-only
./scripts/update.sh
systemctl --user restart unsloth-remote.service
./scripts/healthcheck.sh
```

What it does and guarantees:

- fails clearly if `pyproject.toml`, `src/unsloth_remote`, the venv or its
  interpreter is missing; it never creates or deletes an environment;
- preserves `config.yaml`, `secrets/`, `data/` and `logs/` untouched;
- reinstalls the package in editable mode from the current checkout and runs
  `pip check`; a failure stops with a non-zero exit and nothing is deleted;
- prints the installed package version;
- option `--runtime-only`/`-RuntimeOnly` matches the installer option if you
  installed without the dev group.

**Rollback:** the update only changes the installed package in `.venv`; data and
configuration are untouched. To revert application code, check out the previous
commit/tag in git and run the update script again:

```powershell
git checkout <previous-tag-or-commit>
.\scripts\update.ps1
```

```bash
git checkout <previous-tag-or-commit>
./scripts/update.sh
```

If a dependency download fails, fix network/PyPI access and rerun; the script is
safe to repeat.

**Limitations:** needs PyPI (or a local wheel cache) for dependency installation;
there is no offline/air-gapped path in the script. The editable install points at
this checkout, so do not delete or move the checkout while the service runs.

## 2. Health check

```powershell
# Windows
.\scripts\healthcheck.ps1
.\scripts\healthcheck.ps1 -GatewayPort 8790 -WindowMinutes 120
```

```bash
# Linux / macOS
./scripts/healthcheck.sh
./scripts/healthcheck.sh --gateway-port 8790 --window-minutes 120
```

Checks performed (no secret values are printed):

| Check | Healthy when | Degraded when |
| --- | --- | --- |
| Installation | `.venv` interpreter present | venv missing |
| Process/service | Scheduled task `UnslothRemote` running, systemd user unit `unsloth-remote.service` active, or a matching process is found | none running |
| Gateway port | TCP connect to `127.0.0.1:<gateway-port>` succeeds | port unreachable |
| Studio | `GET http://127.0.0.1:8888/api/health` answers 2xx (status only, body never printed) | unreachable or non-2xx |
| Database | `data/unsloth_remote.db` exists and is non-empty | missing/empty |
| Logs | `logs/app.jsonl` has 0 `ERROR`/`CRITICAL` records in the last 60 minutes (configurable) | log file missing, or one or more recent errors |

Exit codes:

| Code | Meaning |
| --- | --- |
| `0` | healthy — all checks passed |
| `1` | degraded — at least one check above did not pass |
| `2` | check failed — bad arguments or no Python 3.11+ interpreter/helper available |

Options (`--venv`, `--gateway-port`, `--studio-url`, `--db`, `--log`,
`--window-minutes`, `--timeout`; PowerShell equivalents are the capitalized
parameters) exist for custom setups.

**Limitations:** the check covers the listed items only. It does not validate
Telegram credentials or send a Telegram message, does not probe outbound network
access, does not call the MCP protocol, and only reads the current
`logs/app.jsonl` (rotated siblings are not scanned). Configuration and secrets
errors are still reported by startup validation (exit code `1`/`2`, log line /
stderr). Process detection matches `-m unsloth_remote.main` or the console
script inside the configured venv path; a process restarted through the systemd
user unit is reported through `systemctl --user is-active` even if cmdline
matching misses it.

## 3. Backup and restore

### 3.1 Backup

```powershell
# Windows
.\scripts\backup.ps1
.\scripts\backup.ps1 -DryRun
.\scripts\backup.ps1 -OutputDir data\backups\ops
```

```bash
# Linux / macOS
./scripts/backup.sh
./scripts/backup.sh --dry-run
./scripts/backup.sh --output data/backups/ops
```

Each backup creates `data/backups/ops/ops-YYYYMMDD-HHMMSS/` (timestamp UTC,
collision suffix if needed) containing:

```
manifest.json                  format, created_at, sha256/size per file, DB integrity result
db/unsloth_remote.db           consistent SQLite snapshot
config.yaml                    copy of config.yaml when present
media/...                      copy of data/media files when present
```

- The database snapshot uses `sqlite3.Connection.backup`, not a raw file copy,
  so a WAL-mode database is captured consistently (also while the application is
  running). `PRAGMA quick_check` is run on the snapshot and must answer `ok`.
- Media files are copied file by file (sorted); symlinks are skipped and counted
  in the output/manifest.
- `secrets/` is **never** backed up. Keep your three secret values in your own
  password manager; they are required to start after a disaster recovery.
- The manifest records `sha256`, size and timestamps; `config.yaml` and the
  database also record their source paths. Git-ignored: the default location is
  inside `data/`, which `.gitignore` excludes.
- On failure the half-written backup directory from that run is removed; the
  live database is never modified.
- `--dry-run`/`-DryRun` prints the plan and changes nothing.

**Limitations:** this is a local copy on the same disk unless you copy the
backup directory elsewhere yourself. There is no automatic retention/pruning
for `data/backups/ops/`; delete old `ops-*` directories yourself. The backup is
not a transactional snapshot of media files (copy while the bot is idle for a
consistent point-in-time set). The application's own startup/daily SQLite
backups live in `data/backups/unsloth_remote-YYYYMMDD-HHMM.db` and are pruned by
`database.backup_keep`; `ops-*` directories and `pre-restore-*.db` files are
separate and not pruned by the application.

### 3.2 Restore

Restore stops nothing for you: it **refuses to run while the application is
active** (systemd user unit active, Task Scheduler task `UnslothRemote` running,
or a matching process found).

```powershell
# Windows: stop the task first
Stop-ScheduledTask -TaskName UnslothRemote
.\scripts\restore.ps1 -BackupDir data\backups\ops\ops-20261214-120000 -DryRun
.\scripts\restore.ps1 -BackupDir data\backups\ops\ops-20261214-120000
Start-ScheduledTask -TaskName UnslothRemote
.\scripts\healthcheck.ps1
```

```bash
# Linux / macOS: stop the user unit first
systemctl --user stop unsloth-remote.service
./scripts/restore.sh data/backups/ops/ops-20261214-120000 --dry-run
./scripts/restore.sh data/backups/ops/ops-20261214-120000
systemctl --user start unsloth-remote.service
./scripts/healthcheck.sh
```

Safety behavior:

- verifies the manifest, every listed file's size and sha256, and the SQLite
  integrity of the backup before touching any target file; a mismatch aborts
  with nothing changed;
- requires typed confirmation `RESTORE` unless `-Yes`/`--yes` is passed (for
  automation) and the helper independently refuses without `--yes`;
- `-DryRun`/`--dry-run` verifies and prints the plan without writing;
- saves the current database as `data/backups/pre-restore-YYYYMMDD-HHMMSS.db`
  (consistent SQLite snapshot) before replacing it;
- restores the database through a temporary file, removes stale
  `unsloth_remote.db-wal` / `unsloth_remote.db-shm` sidecars, then atomically
  replaces the database;
- restores `config.yaml` when the backup contains it, saving the current file
  as `config.pre-restore-YYYYMMDD-HHMMSS.yaml` first;
- copies media files from the backup over matching paths; extra current media
  files are left in place (nothing is deleted);
- prints paths and counts only; no secret value is ever printed.

**Rollback of a restore:** stop the service again and put the pre-restore copies
back:

```powershell
# Windows
Copy-Item data\backups\pre-restore-<stamp>.db data\unsloth_remote.db -Force
Remove-Item data\unsloth_remote.db-wal, data\unsloth_remote.db-shm -ErrorAction SilentlyContinue
Copy-Item config.pre-restore-<stamp>.yaml config.yaml -Force
Start-ScheduledTask -TaskName UnslothRemote
```

```bash
# Linux / macOS
cp data/backups/pre-restore-<stamp>.db data/unsloth_remote.db
rm -f data/unsloth_remote.db-wal data/unsloth_remote.db-shm
cp config.pre-restore-<stamp>.yaml config.yaml
systemctl --user start unsloth-remote.service
```

**Limitations:** `secrets/` is not restored (it is not in the backup); restore
requires the correct backup directory; manifests from a different backup format
are rejected; active-process detection relies on the service state and process
command line — always stop the documented service first.

## 4. Gateway token generation and rotation

The gateway token is `urg_` + 43 URL-safe characters (47 total), stored as
`UNSLOTH_REMOTE_GATEWAY_TOKEN` in `secrets/secrets.env` and registered in
Studio as the MCP server `Authorization: Bearer <token>` header. The value is
never printed by the helper.

### 4.1 Generate (first install or rotation)

```powershell
# Windows
.\scripts\gateway-token.ps1 -DryRun
.\scripts\gateway-token.ps1
```

```bash
# Linux / macOS
./scripts/gateway-token.sh --dry-run
./scripts/gateway-token.sh
```

Behavior:

- updates `UNSLOTH_REMOTE_GATEWAY_TOKEN=` in `secrets/secrets.env` (or creates
  a minimal file containing it when absent — add the Studio API key and Telegram
  bot token from `.env.example` as needed);
- preserves other lines/comments; writes atomically with owner-only permissions
  (`chmod 600` on POSIX, `icacls /inheritance:r /grant:r "<user>:(R,W)"` on
  Windows) and never echoes the token;
- replaces a template placeholder (`urg_REPLACE_ME`) without `-Force`/`--force`;
- **refuses to overwrite an existing token** without `-Force`/`--force`
  (exit code `2`);
- `--keep-previous`/`-KeepPrevious` stores the old token as
  `UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS`; `--drop-previous`/`-DropPrevious`
  comments that line out; they are mutually exclusive.

### 4.2 Planned rotation (SECURITY.md §3.2)

1. Confirm nothing is blocked (`get_status` reports `pending_approvals = 0`,
   `pending_questions = 0`).
2. Generate a new token and keep the old one in the grace window:

   ```powershell
   .\scripts\gateway-token.ps1 -Force -KeepPrevious
   Stop-ScheduledTask -TaskName UnslothRemote; Start-ScheduledTask -TaskName UnslothRemote
   .\.venv\Scripts\python.exe scripts\register_studio_gateway.py --register
   .\.venv\Scripts\python.exe scripts\register_studio_gateway.py --status
   ```

   ```bash
   ./scripts/gateway-token.sh --force --keep-previous
   systemctl --user restart unsloth-remote.service
   ./.venv/bin/python scripts/register_studio_gateway.py --register
   ./.venv/bin/python scripts/register_studio_gateway.py --status
   ```

   Restarting the gateway makes both the new token and the previous token valid
   for `gateway.rotation_grace_s` (default 600 s). `register_studio_gateway.py
   --register` sends `PUT /api/mcp/servers/{id}` with the new `Authorization`
   header and prints only `updated`/`unchanged` and the server id.
3. Verify for Studio discovery (bot running): add `--refresh` to `--register`
   (8 s discovery budget; failure is only a warning with a 60 s cooler).
4. After the grace window, remove the previous token line from
   `secrets/secrets.env` (delete/comment `UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS`)
   and restart the service so the old token is no longer accepted.

**Rollback within the grace window:** both tokens are valid; re-run
`register_studio_gateway.py --register` after restoring the desired token as
`UNSLOTH_REMOTE_GATEWAY_TOKEN`, or keep the old header until the grace expires.

### 4.3 Emergency revocation (SECURITY.md §3.3)

1. Set `gateway.rotation_grace_s: 0` in `config.yaml` (restart required).
2. `.\scripts\gateway-token.ps1 -Force -DropPrevious` (Linux:
   `./scripts/gateway-token.sh --force --drop-previous`) — new token, no previous
   token line.
3. Restart the service immediately; every request with the old token now gets
   `401` and pending approvals/questions expire per the application.
4. Update Studio (`register_studio_gateway.py --register`) or delete the row
   (`--remove`) if the leak source is unclear. If you uninstall the package, run
   `--remove` **before** removing the venv.

The Studio API key is a separate secret: rotate it in Studio → Settings → API,
update `UNSLOTH_REMOTE_STUDIO_API_KEY` in `secrets/secrets.env`, restart, and
re-run `register_studio_gateway.py --register` (it loads the new key). Rotating
the Studio API key does not change the gateway token.

**Limitations:** the token helper does not call Studio; you must run
`register_studio_gateway.py --register` (or update the Studio UI) after every
rotation. Do not paste the token into chats/issues/logs; Studio stores it in its
own MCP server row. Full procedure and incident runbooks are in
[`SECURITY.md`](SECURITY.md) §3.

## 5. Autostart (no admin/root)

Both mechanisms run the application from this repository and its venv with
`-m unsloth_remote.main`, a restart-on-failure policy and the repository as
working directory so `config.yaml`, `data/`, `logs/` resolve correctly.

### 5.1 Windows Task Scheduler (current user)

```powershell
# Preview, then register (start at logon, least privilege, restart 5x/1min)
.\scripts\autostart-install.ps1 -DryRun
.\scripts\autostart-install.ps1
.\scripts\autostart-install.ps1 -NoStart          # register only
# Verify
Get-ScheduledTask -TaskName UnslothRemote
Get-ScheduledTaskInfo -TaskName UnslothRemote
# Start / stop / restart
Start-ScheduledTask -TaskName UnslothRemote
Stop-ScheduledTask -TaskName UnslothRemote
# Remove the task only (stops it first; idempotent)
.\scripts\autostart-uninstall.ps1
```

Task properties: trigger At logon for the current user, principal
`InteractiveToken` with `Limited` run level (never SYSTEM/Highest), command
`<venv>\Scripts\python.exe -m unsloth_remote.main`, WorkingDirectory = repository
root, restart on failure 5 times every minute, no execution time limit,
`IgnoreNew` multiple-instance policy.

If your Task Scheduler policy refuses non-elevated registration, the script fails
with a clear message. As a fallback, adapt
`scripts/autostart/unsloth-remote-task.xml.in` (replace `__TASK_NAME__`,
`__USER_ID__` from `whoami`, `__REPO_ROOT__`, `__VENV_PYTHON__`) and import it
for the current user, or use a shortcut in your Startup folder:

```powershell
schtasks /Create /TN "UnslothRemote" /XML "task.xml" /F
schtasks /Delete /TN "UnslothRemote" /F
```

Logs: `logs\app.jsonl` (JSON, rotated in-process by `logging.rotate_max_bytes` /
`rotate_keep`). Task Scheduler does not capture console stdout; enable Task
Scheduler history in the GUI only if you need scheduler-level events.

**Owner verification required:** the P8-4 checks did not register a real task.
After running the install script, verify with `Get-ScheduledTask` and
`Get-ScheduledTaskInfo`, then run `.\scripts\healthcheck.ps1`.

### 5.2 Linux systemd user unit

```bash
# Preview, then install into ${XDG_CONFIG_HOME:-~/.config}/systemd/user
./scripts/autostart-install.sh --dry-run
./scripts/autostart-install.sh
./scripts/autostart-install.sh --no-start         # enable only
# Verify / control (no sudo)
systemctl --user status unsloth-remote.service
journalctl --user -u unsloth-remote.service -f
systemctl --user restart unsloth-remote.service
systemctl --user stop unsloth-remote.service
# Remove the unit only (stops/disables it first; idempotent)
./scripts/autostart-uninstall.sh
```

The rendered unit (`scripts/autostart/unsloth-remote.service.in`) runs
`<venv>/bin/python -m unsloth_remote.main` with `WorkingDirectory=<repo>`,
`Restart=on-failure`, `RestartSec=5`, `TimeoutStopSec=20`; structured logs go to
`logs/app.jsonl`, stdout/stderr are captured by the user journal. To start at
boot without an interactive login, the owner may optionally run
`loginctl enable-linger "$USER"` (not run by the script).

**Owner verification required:** the P8-4 checks did not start a real user
systemd manager session. After installing, verify with `systemctl --user status`
and `./scripts/healthcheck.sh`. A systemd user manager/dbus session is required;
the script fails clearly when `systemctl` is unavailable.

## 6. Uninstall

```powershell
# Windows
.\scripts\uninstall.ps1 -DryRun           # print the exact plan
.\scripts\uninstall.ps1                   # remove venv + task; keep data/config/secrets/logs
.\scripts\uninstall.ps1 -Purge            # also remove data, logs, secrets, config.yaml (prompts)
.\scripts\uninstall.ps1 -Purge -Yes       # non-interactive purge (automation)
```

```bash
# Linux / macOS
./scripts/uninstall.sh --dry-run
./scripts/uninstall.sh                    # remove venv + user unit; keep data/config/secrets/logs
./scripts/uninstall.sh --purge            # also remove data, logs, secrets, config.yaml (prompts)
./scripts/uninstall.sh --purge --yes      # non-interactive purge (automation)
```

Order of actions: it prints the complete plan first, requires typed `PURGE`
confirmation for `--purge`/`-Purge` (unless `-Yes`/`--yes`), then stops the
documented service/unit/process, removes the systemd user unit or unregisters
the `UnslothRemote` task, removes the virtual environment, and only with purge
removes `data/`, `logs/`, `secrets/` and `config.yaml`.

- Default uninstall **keeps** `config.yaml`, `secrets/`, `data/`, `logs/` and
  the repository checkout, so reinstalling with `scripts/install.ps1`/`install.sh`
  recovers the previous state.
- Purge is irreversible by the script; only your own backups remain.
- The repository checkout itself is never deleted; remove it with git/your file
  manager if desired.
- Before uninstalling, optionally remove the Studio MCP server row while the
  venv still exists:
  `.\.venv\Scripts\python.exe scripts\register_studio_gateway.py --remove`
  (Linux: `./.venv/bin/python scripts/register_studio_gateway.py --remove`).
  Removing the package does not remove the row or its stored token from Studio.
- The venv is only removed when it contains `pyvenv.cfg` and is not the
  repository root; the script refuses other directories.

**Owner verification required:** the P8-4 checks ran only help/dry-run paths;
perform the real uninstall when you intend to remove the installation.

## 7. Logs and log rotation

- `logs/app.jsonl` is the authoritative structured log (JSON lines; redaction is
  applied in-process). Size-based rotation is built into the application:
  `logging.rotate_max_bytes` (default 20 MiB) and `logging.rotate_keep` (default
  10 rotated files) in `config.yaml`. No external logrotate helper is required;
  the health check counts `ERROR`/`CRITICAL` lines in the current file only.
- Tier-1 audit rows live in the SQLite `audit_logs` table (append-only). Tier-2
  audit is exported as daily UTC files `logs/audit-YYYY-MM-DD.jsonl` with
  owner-only permissions, `fsync` on rotation and retention
  `security.audit_retention_days` (minimum 30). Export health is exposed in the
  runtime health snapshot; a failing export degrades audit health and never
  changes an already-made decision. These files are not part of `backup.*`
  (copy them separately if you need an off-machine audit copy). See
  [`SECURITY.md`](SECURITY.md) §9 and [`ARCHITECTURE.md`](ARCHITECTURE.md).
- External third-party loggers (`httpx`, `httpcore`, `telegram`, `telegram.ext`,
  `urllib3`) are guarded so they cannot print credentials; the incident and fix
  are recorded in [`SECURITY.md`](SECURITY.md) §9.2 and
  [`RELEASE_NOTES.md`](RELEASE_NOTES.md).
- On Linux the systemd user unit sends console stdout/stderr to the user journal
  (`journalctl --user -u unsloth-remote.service`), which is rotated by journald.
- On Windows the Task Scheduler task does not redirect stdout; use
  `logs\app.jsonl` (and Task Scheduler history if enabled).

## 8. Restart resilience and recovery

- Both autostart templates restart the process on failure (systemd
  `Restart=on-failure`, `RestartSec=5`; Task Scheduler `RestartOnFailure` 5
  attempts, 1 minute apart). SQLite WAL persistence and pending approval records
  survive a restart as described in `docs/ARCHITECTURE.md` / `docs/SECURITY.md`.
- Manual start (fallback): `.\.venv\Scripts\unsloth-remote.exe` on Windows,
  `./.venv/bin/unsloth-remote` on Linux. Stop with `Ctrl+C`; exit codes are in
  `docs/INSTALLATION.md` §7.
- Startup validation fails fast with a value-free message (`config_invalid`,
  `config_secret_missing`, `config_secret_file_permissions`,
  `config_secret_collision`, `config_loopback_refused`). Under an autostart
  service a persistent misconfiguration causes repeated restart attempts; check
  `logs/app.jsonl` / `journalctl` and `./scripts/healthcheck.*`, fix the
  configuration, then restart.
- Database recovery: stop the service, run the health check; if the database is
  corrupt, restore a verified backup with `scripts/restore.*` (see §3.2).

## 9. Limitations and known gaps

- All scripts were syntax-checked and unit-tested offline on Windows; real
  service installation, restart behavior, restore against live data and the
  live Telegram `/chat` Studio round trip are owner-run verification steps. The
  live gateway MCP tools were verified by the owner on the reference host; see
  [`ACCEPTANCE_REPORT.md`](ACCEPTANCE_REPORT.md).
- The health check is intentionally small (process/service, gateway port,
  Studio `/api/health`, database presence, recent log errors). It does not send
  Telegram messages or validate MCP tool discovery.
- Backups exclude `secrets/` by design; they live on the same machine unless
  copied elsewhere; `data/backups/ops/` has no automatic retention. Restoring
  media overwrites matching paths but does not delete extra current files.
- Backup/restore/token/health scripts assume default paths unless you pass
  options; they do not parse `config.yaml`.
- The Windows Task Scheduler fallback XML template needs its placeholders
  replaced and imported; non-admin registration depends on local policy.
- The systemd unit is a user unit only (no root/system service); boot without
  login requires the owner to enable linger.
- The gateway token helper never prints the token and never calls Studio; after
  rotating, update Studio with `scripts/register_studio_gateway.py --register`.
- Runtime configuration hot-reload is not implemented (no `config.reloaded`
  producer); restart after any `config.yaml` change except token rotation, which
  has its own restart procedure in §4.
- Deferred product scope (inbound Telegram media, document/audio/video
  extraction, personas, model load/unload, jobs read, optional downstream MCP
  client, bridge tests) is listed in [`ACCEPTANCE_REPORT.md`](ACCEPTANCE_REPORT.md)
  §5 and [`RELEASE_NOTES.md`](RELEASE_NOTES.md). No public exposure exists or is
  planned; the repository has not been pushed to any remote.
