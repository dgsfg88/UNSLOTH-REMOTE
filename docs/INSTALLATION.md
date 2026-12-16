# Installation — Unsloth Remote

Unsloth Remote is a **local addon** for a PC that already runs Unsloth Studio and
Telegram. It does not modify Studio, does not open an inbound port and does not
need a public IP, DNS name or TLS certificate. Telegram is reached by **outbound
HTTPS long polling** from this machine.

```
Telegram  <-- outbound long polling --  unsloth-remote (this repo)
                                             |  loopback REST/OpenAI  ->  Unsloth Studio :8888
                                             |  loopback MCP gateway  <-  Studio agents (upstream)
```

## 0. What is ready today

Release `0.1.0a0` (2026-12-15, local pre-release). Verification, known limits and
the requirement-by-requirement status are in
[`ACCEPTANCE_REPORT.md`](ACCEPTANCE_REPORT.md) and
[`RELEASE_NOTES.md`](RELEASE_NOTES.md).

| Component | State |
| --- | --- |
| Config, storage, events, logging, lifecycle, secret provider | implemented (Phase 2, accepted) |
| Telegram transport: bootstrap, long polling, `/start`, `/help`, `/status`, `/settings`, `/chat`, approval/question cards, chunking, rate limits | implemented (P3-1, P3-1b, P3-2, P3-4, P3-5, P7-3) |
| Studio REST client, upstream MCP gateway (7 tools including `send_workspace_file`), storage-backed approvals/questions, media storage/egress, workspace ingress | implemented (Phases 4, 5 and 7, P7-7..P7-9); Telegram inbound media download and document/audio/video extraction remain deferred (P5-2, P5-4..P5-7, P5-9) |
| Audit | tier-1 append-only SQLite `audit_logs` and tier-2 daily JSONL export/rotation/retention/health wired across gateway, Telegram, media, approvals and questions (P8-2) |
| Studio gateway registration | helper script and this page (§6); verified live by the owner on the reference installation with all 7 tools after refresh ([`ACCEPTANCE_REPORT.md`](ACCEPTANCE_REPORT.md) §2) |
| Console entry point (`unsloth-remote`) | implemented (P8-3b); `--version` prints only the package version |
| Install/update/backup/autostart scripts | install scripts in §3; update, health check, backup/restore, gateway-token, autostart and uninstall scripts in [`OPERATIONS.md`](OPERATIONS.md) (P8-4) |

So an install today gives you: a working virtual environment, a validated
configuration, a running process, a Telegram bot that connects and answers the
commands above, and a loopback MCP gateway with seven tools that can be registered
in Studio with the helper in §6. Day-2 operations (update, health check,
backup/restore, gateway token rotation, Windows/Linux autostart and uninstall) are
documented in [`OPERATIONS.md`](OPERATIONS.md). Live owner-run evidence exists for
the gateway tools; real service registration, restore against live data and the
Telegram `/chat` conversation remain owner-run verification steps (§9 and
[`ACCEPTANCE_REPORT.md`](ACCEPTANCE_REPORT.md)).

## 1. Prerequisites

| Requirement | Detail |
| --- | --- |
| Operating system | Windows 10/11, Linux or macOS (personal machine) |
| Python | **3.11 or newer**, 64-bit. The installer creates an isolated `.venv`; a global install is neither needed nor used. |
| Unsloth Studio | Installed and **running** on this machine. The verified build binds `127.0.0.1:8888` and is started with `unsloth studio -p 8888` (check your own version's command). |
| Studio API key | Create it in Studio: **Settings → API**. Format `sk-unsloth-…`. It is a full-access key for your local Studio; treat it as a secret. |
| Telegram bot | Create one with [@BotFather](https://t.me/BotFather); you get a token of the form `<bot_id>:<secret>`. |
| Telegram user id | Your **numeric** id (for a private chat the chat id equals it). Send the bot a message first, then read it with the official Bot API `getUpdates` (§3.3). |
| Disk | A few hundred MB for the environment, plus room for `data/` (media, SQLite) and `logs/`. |
| Network | Outbound HTTPS to `api.telegram.org` and to PyPI during installation. **No inbound rule is needed.** |

Never expose Studio, the gateway or the bot on a public interface. The gateway
binds `127.0.0.1` only and configuration validation refuses anything else.

## 2. Get the code

```powershell
# Windows (PowerShell)
git clone https://github.com/dgsfg88/UNSLOTH-REMOTE.git unsloth-remote
cd unsloth-remote
```

```bash
# Linux / macOS
git clone https://github.com/dgsfg88/UNSLOTH-REMOTE.git unsloth-remote
cd unsloth-remote
```

Run every command **from the repository root**: configured paths (`data/`,
`logs/`, `secrets/`, `config.yaml`) are resolved against the working directory.

## 3. Guided install

### 3.1 Windows

```powershell
# From the repository root. If PowerShell blocks the script:
#   powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1
.\scripts\install.ps1
```

The script:

1. finds a Python ≥ 3.11 (`py -3`, `py -3.11`, `python`, `python3`, in that order)
   and reports the exact interpreter it will use;
2. creates `.venv` if it does not exist (an existing environment is reused, never
   deleted);
3. installs the project in editable mode, `pip install -e ".[dev]"`;
4. copies `config.example.yaml` to `config.yaml` **only if `config.yaml` is
   absent** — an existing configuration is never overwritten;
5. creates `data/`, `logs/`, `secrets/` when missing;
6. reports which secret environment variables are set (**names only**, never
   values) and prints the next steps.

Options: `-PythonPath C:\Python311\python.exe`, `-VenvDir .venv`,
`-RuntimeOnly` (skip pytest/ruff/mypy), `-NonInteractive` (automation, no
prompts), `-DryRun` (print the actions, change nothing), `-NoEditor`.

### 3.2 Linux / macOS

```bash
chmod +x scripts/install.sh      # once
./scripts/install.sh
```

Same steps and the same guarantees, no `sudo`, no service, no secrets.

Options: `--python PATH`, `--venv DIR`, `--runtime-only`, `--non-interactive`,
`--dry-run`, `--no-editor`, `--help`.

### 3.3 Non-interactive (automation)

```powershell
.\scripts\install.ps1 -NonInteractive -RuntimeOnly -DryRun   # preview
.\scripts\install.ps1 -NonInteractive -RuntimeOnly           # apply
```

```bash
./scripts/install.sh --non-interactive --runtime-only --dry-run
./scripts/install.sh --non-interactive --runtime-only
```

Both scripts are idempotent: running them again performs no new action. They never
create, print or store a secret, and they never install a service or register
autostart. Autostart is a separate, explicit, documented OS mechanism (Task
Scheduler / systemd user unit) in [`OPERATIONS.md`](OPERATIONS.md) §5.

## 4. Configure `config.yaml`

`config.example.yaml` documents every non-secret setting with its allowed range.
Only these values normally need editing:

```yaml
telegram:
  owner_user_id: 123456789      # your numeric Telegram user id
  owner_chat_id: 123456789      # your private chat id (same value for a DM)
  allowed_user_ids: [123456789] # must contain owner_user_id

studio:
  base_url: "http://127.0.0.1:8888"   # your Studio port, loopback only
```

Rules enforced at startup (a violation is a startup error naming the field, not a
warning):

- `telegram.webhook_url` must stay `null` — long polling only.
- `studio.base_url` must be loopback and include an explicit port.
- `gateway.host` must be `127.0.0.1` and `gateway.path` must be `/mcp`.
- Unknown keys are rejected, so a typo cannot silently disable a control.
- **No secret may appear in this file.** A key whose name looks like a secret is a
  startup error.

The full key reference, precedence rules and the safe override mechanism are in
[`CONFIGURATION.md`](CONFIGURATION.md).

## 5. Provide the three secrets

Secrets are read from the environment **or** from `secrets/secrets.env`. They are
never read from `config.yaml`, never defaulted and never printed. The three values
must all be different (startup refuses a collision).

| Name | What it is | Where it comes from |
| --- | --- | --- |
| `UNSLOTH_REMOTE_STUDIO_API_KEY` | Studio API key (`sk-unsloth-…`) | Studio → Settings → API |
| `UNSLOTH_REMOTE_GATEWAY_TOKEN` | Gateway bearer token (`urg_` + 43 URL-safe chars, 47 total) | you generate it (§5.2) |
| `UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN` | Telegram bot token (`<bot_id>:<secret>`) | @BotFather |

Optional: `UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS`, valid only during a planned
rotation whose grace window is open.

### 5.1 Secret file (recommended)

```powershell
# Windows: create, edit, then restrict to your account only.
Copy-Item .env.example secrets\secrets.env
notepad secrets\secrets.env
icacls secrets\secrets.env /inheritance:r /grant:r "$env:USERNAME:(R,W)"
```

```bash
# Linux / macOS
cp .env.example secrets/secrets.env
chmod 600 secrets/secrets.env
$EDITOR secrets/secrets.env
```

Startup verifies the ACL **before** reading any content and refuses to start with
`config_secret_file_permissions` if the file is group/world readable (POSIX mode
must be `0600` or stricter; on Windows only `SYSTEM`, `Administrators` and the
owner may appear). The file grammar is `KEY=VALUE` lines with `#` comment lines —
no `export`, no expansion, no inline comments.

### 5.2 Generate the gateway token

Use the helper script; it generates `urg_` + 43 URL-safe characters, writes
`UNSLOTH_REMOTE_GATEWAY_TOKEN` into `secrets/secrets.env` without printing the
value, and applies owner-only permissions (`icacls` / `chmod 600`). It refuses to
overwrite an existing token unless `-Force`/`--force` is passed.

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

If `secrets/secrets.env` did not exist it is created with the gateway token line
only; add the Studio API key and Telegram bot token from `.env.example`. The same
value is registered in Studio once (§6). Rotation and emergency revocation use
the same helper and are documented in [`OPERATIONS.md`](OPERATIONS.md) §4 and
`docs/SECURITY.md` §3.

### 5.3 Environment instead of a file

```powershell
$env:UNSLOTH_REMOTE_STUDIO_API_KEY = "..."
$env:UNSLOTH_REMOTE_GATEWAY_TOKEN  = "urg_..."
$env:UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN = "..."
```

```bash
export UNSLOTH_REMOTE_STUDIO_API_KEY="..."
export UNSLOTH_REMOTE_GATEWAY_TOKEN="urg_..."
export UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN="..."
```

An environment value wins over the secret file. Environment variables set this way
live only in that shell, and are visible to processes you start from it — prefer
the secret file for a long-lived installation. `.env` is **not** loaded
automatically (there is no dotenv dependency); it is a template for
`secrets/secrets.env`.

## 6. Register the gateway in Studio

Studio agents notify, ask and request approval through **our** loopback MCP
server. Studio registers it as an external MCP server; it never gets a public
address. The gateway is implemented (P4-8/P4-9, wired in P7-4a/P7-4c). Register it
with the helper script below or through the Studio UI; both create the same row.

### 6.1 Register with the helper script (recommended)

Run from the repository root with the project venv:

```powershell
# Windows
.\.venv\Scripts\python.exe scripts\register_studio_gateway.py --register
.\.venv\Scripts\python.exe scripts\register_studio_gateway.py --status
.\.venv\Scripts\python.exe scripts\register_studio_gateway.py --register --refresh
.\.venv\Scripts\python.exe scripts\register_studio_gateway.py --remove
```

```bash
# Linux / macOS
./.venv/bin/python scripts/register_studio_gateway.py --register
./.venv/bin/python scripts/register_studio_gateway.py --status
./.venv/bin/python scripts/register_studio_gateway.py --register --refresh
./.venv/bin/python scripts/register_studio_gateway.py --remove
```

The script:

- loads the same validated configuration and secrets as the application
  (`config.yaml`, environment overrides, `secrets/secrets.env`), uses
  `studio.base_url` for Studio and builds the gateway URL as
  `http://127.0.0.1:<gateway.port>/mcp` (default port `8790`);
- `--register` (default) lists `GET /api/mcp/servers/`, matches the server with
  display name `Unsloth Remote` **and** that exact URL, creates it with
  `POST /api/mcp/servers/` when absent, updates only the changed `headers` or
  `is_enabled` with `PUT /api/mcp/servers/{id}` when present, and does nothing
  when it already matches;
- prints only the server id, outcome (`created` / `updated` / `unchanged` /
  `removed`) and enabled state — never headers, the API key, the gateway token or
  a response body;
- `--status` prints matching `server_id`, `url` and `enabled` only;
  `--remove` deletes matching entries; both are idempotent;
- `--refresh` (only valid with register mode) calls
  `POST /api/mcp/servers/{id}/refresh` with Studio's **8 s** discovery budget and
  prints only the tool count and tool names from the cached list. A refresh
  failure is a warning, not a crash: registration stays in place, and Studio
  applies a **60 s cool-off** after a failed probe during which the gateway tools
  are absent from its chat catalogue. Start the bot/gateway before `--refresh`
  (registration itself does not probe, so `--register` works with the bot
  stopped);
- exits `0` on success, `1` on a Studio/network/HTTP failure and `2` on a
  configuration or secret error (the message names only the error code and field).

### 6.2 Register through the Studio UI

| Field | Value |
| --- | --- |
| UI path | Studio chat **MCP menu** or **Settings → Agents → add custom server** |
| Display name | `Unsloth Remote` |
| URL | `http://127.0.0.1:8790/mcp` (use your `gateway.port`; literal `127.0.0.1`, no trailing slash) |
| Transport | streamable HTTP — chosen by Studio from the `/mcp` path; never use an `/sse` path, `/mcp/decisions` or `/mcp/studio-tools` |
| Header | `Authorization` = `Bearer <UNSLOTH_REMOTE_GATEWAY_TOKEN>` (paste the value from `secrets/secrets.env`) |
| Enabled | yes |

Notes, from the verified Studio build (`docs/MCP_TOOLS.md` §2):

- The API path used by the script accepts the owner API key directly; the UI is
  the place where you can also see and revoke the server row.
- Studio does not probe the server at creation time; a dead URL is accepted
  silently and the failure appears at the first chat send or on *Refresh*.
- `GET /api/mcp/servers/` returns stored headers to any caller holding the Studio
  API key, so the gateway token is only as protected as that key. Use a dedicated,
  revocable token (it is), and rotate it if the Studio key leaks.
- Do **not** enable Studio's own server ("Allow agent connections" /
  `UNSLOTH_STUDIO_ENABLE_MCP`): it is unrelated to us.

### 6.3 Token rotation

1. Generate a new token with `scripts/gateway-token.ps1 -Force -KeepPrevious`
   (Linux/macOS: `./scripts/gateway-token.sh --force --keep-previous`). It writes
   the new `UNSLOTH_REMOTE_GATEWAY_TOKEN` and keeps the old value in
   `UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS` for the configured grace window,
   without printing either value. Restart the bot.
2. Re-run `scripts/register_studio_gateway.py --register`. It sees the stored
   `Authorization` header differs, issues `PUT /api/mcp/servers/{id}` (Studio
   evicts its tool cache and closes open MCP sessions), and prints `updated`.
3. `--status` shows the same server id still enabled; `--remove` deletes the row.
   After the grace window remove the previous token line from
   `secrets/secrets.env` and restart again. The exact commands, rollback and
   emergency revocation are in [`OPERATIONS.md`](OPERATIONS.md) §4 and
   `docs/SECURITY.md` §3.

On the reference owner installation the gateway was registered as external MCP
server id `ce28143deb6644c2` at `http://127.0.0.1:8790/mcp` and discovery reported
all **7 tools** after refresh (including `send_workspace_file`); the live owner-run
evidence is in [`ACCEPTANCE_REPORT.md`](ACCEPTANCE_REPORT.md) §2. Verify on your
own installation with `--status` against your server id and confirm the tool list
shows seven tools after `--refresh` or the Studio Refresh action. If a Studio chat
has the old six-tool catalogue cached, reopen the chat or refresh the server tools.
The registration and `--refresh` helper are covered by offline tests with a fake
Studio transport (`tests/unit/devops/`).

`send_workspace_file` can read any regular file under the configured
`media.workspace_roots` (default `~/.unsloth/studio/sandbox`) without a per-file
approval. Keep roots narrow and dedicated; the full warning and validation rules
are in [`CONFIGURATION.md`](CONFIGURATION.md) §5 and
[`OPERATIONS.md`](OPERATIONS.md) §0.

## 7. First start

```powershell
# Windows, from the repository root
.\.venv\Scripts\unsloth-remote.exe
# optional: confirm the installed version only (no config or secrets are loaded)
.\.venv\Scripts\unsloth-remote.exe --version
```

```bash
# Linux / macOS, from the repository root
./.venv/bin/unsloth-remote
# optional: confirm the installed version only (no config or secrets are loaded)
./.venv/bin/unsloth-remote --version
```

`unsloth-remote` is the primary start command: the editable/local install creates
it as a console entry point (`unsloth_remote.cli:main`), which runs the same async
runtime as the module entry point. The development fallback is unchanged:

```powershell
# Windows
.\.venv\Scripts\python.exe -m unsloth_remote.main
```

```bash
# Linux / macOS
./.venv/bin/python -m unsloth_remote.main
```

Expected: JSON log lines in `logs/app.jsonl` (and mirrored to the console), the
Telegram bot starts long polling, and the process runs until `Ctrl+C`.

Exit codes: `0` clean shutdown after a signal, `1` a startup step failed (the log
names the step), `2` the configuration was invalid before logging existed (a
one-line, value-free message on stderr, e.g. `config_secret_missing`), `64` an
unrecognized command-line argument (usage is printed; only `--version` is
accepted), `130` interrupted with `Ctrl+C` before a clean shutdown. The wrapper
never prints secrets or configuration.

From Telegram, as the owner: `/start`, `/help`, `/status`, `/settings` and
`/chat <text>` (the phone chat path is tool-free and needs a running Studio model).
Any other sender is rejected by the allowlist before routing.

Day-2 operations are in [`OPERATIONS.md`](OPERATIONS.md): autostart (Windows Task
Scheduler / Linux systemd user unit, no admin/root), update, health check,
backup/restore, gateway token rotation and uninstall. Quick reference from the
repository root:

```powershell
# Windows
.\scripts\healthcheck.ps1
.\scripts\autostart-install.ps1 -DryRun
.\scripts\update.ps1 -DryRun
.\scripts\backup.ps1
```

```bash
# Linux / macOS
./scripts/healthcheck.sh
./scripts/autostart-install.sh --dry-run
./scripts/update.sh --dry-run
./scripts/backup.sh
```

The install scripts themselves still do **not** install a service or register
autostart; that remains a separate explicit command.

## 8. Verify and troubleshoot

| Symptom | Meaning / fix |
| --- | --- |
| `config_secret_missing` | One of the three secrets is not set. Put it in `secrets/secrets.env` or the environment; the message names the variable, never the value. |
| `config_secret_file_permissions` | `secrets/secrets.env` is readable by other users. Run the `icacls`/`chmod` command in §5.1. |
| `config_secret_collision` | Two secrets are identical. Generate a fresh gateway token. |
| `config_loopback_refused` | `studio.base_url` is not loopback (or `gateway.host` was edited). Restore `127.0.0.1`; remote Studio needs a hand edit and is not supported. |
| `config_invalid: <field>` | A value is out of range or unknown. The message names the field; ranges are in `CONFIGURATION.md`. |
| `gateway.port` must not be 8888 | Studio owns 8888. The gateway default is 8790. |
| Bot silent, no errors | Token wrong/replaced (`401`), or another process is polling the same bot. Only one long-poll consumer per token. |
| `pip install` fails | Proxy/firewall to PyPI. Rerun the installer; it is safe to repeat. |
| Studio unreachable | Studio must be running on `127.0.0.1:8888`. The addon never starts or binds Studio. |

Useful checks:

```powershell
# Windows: is Studio answering? (public endpoint, no key required)
Invoke-RestMethod http://127.0.0.1:8888/api/health
# Which interpreter does the environment use?
.\.venv\Scripts\python.exe --version
```

```bash
curl -fsS http://127.0.0.1:8888/api/health
./.venv/bin/python --version
```

`GET /api/health` is one of the four public Studio routes verified in
`docs/INTEGRATION.md`; every other route needs the bearer key.

## 9. What this install does **not** do

- The install scripts (`install.ps1` / `install.sh`) do not install a service or
  register autostart. Autostart is an explicit separate step documented in
  [`OPERATIONS.md`](OPERATIONS.md) §5 (Task Scheduler for the current user /
  systemd user unit, no admin/root).
- The installer does not run updates, backups, health checks or token rotation;
  those scripts are in `scripts/` and documented in
  [`OPERATIONS.md`](OPERATIONS.md) §1–§4.
- There is no external log-rotation helper: `logs/app.jsonl` is rotated
  in-process by `logging.rotate_max_bytes` / `logging.rotate_keep`; tier-2 audit
  files `logs/audit-YYYY-MM-DD.jsonl` are rotated/retained by the application.
- Runtime configuration hot-reload is not implemented (no `config.reloaded`
  producer); restart the process after changing `config.yaml` (see
  [`CONFIGURATION.md`](CONFIGURATION.md) §7).
- No public port, no webhook, no cloud deployment — by design, permanently.

## 10. Uninstall

Use the uninstall script (it prints exactly what changes, stops the service and
keeps `data/`, `secrets/`, `config.yaml` and `logs/` unless purge is explicitly
requested and confirmed):

```powershell
# Windows: preview, then uninstall (keeps data/secrets/config/logs)
.\scripts\uninstall.ps1 -DryRun
.\scripts\uninstall.ps1
# Remove data/logs/secrets/config too (requires typing PURGE or -Yes):
.\scripts\uninstall.ps1 -Purge
```

```bash
# Linux / macOS
./scripts/uninstall.sh --dry-run
./scripts/uninstall.sh
./scripts/uninstall.sh --purge
```

See [`OPERATIONS.md`](OPERATIONS.md) §6 for the full behavior, rollback and
manual cleanup notes. `data/` holds the SQLite database and media; `secrets/`
holds your secrets; both are git-ignored and remain on disk without purge.
Studio itself is untouched — optionally delete the gateway row first with
`scripts/register_studio_gateway.py --remove` while the venv still exists.
