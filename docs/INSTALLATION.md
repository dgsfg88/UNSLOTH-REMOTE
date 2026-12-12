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

| Component | State |
| --- | --- |
| Config, storage, events, logging, lifecycle, secret provider | implemented (Phase 2, accepted) |
| Telegram transport: bootstrap, long polling, `/start`, `/help`, `/status`, `/settings` | implemented (P3-1, P3-1b, P3-2) |
| Studio REST client, upstream MCP gateway, approvals, media | **not yet** (Phase 4/5/7) |
| Install/update/backup/autostart scripts | this page covers the install skeleton; update, backups and autostart are P8-4 |

So an install today gives you: a working virtual environment, a validated
configuration, a running process and a Telegram bot that connects and answers the
commands above. The gateway registration in §6 is **preparatory**: it becomes
functional when P4-8 lands. Nothing here is a release claim.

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
git clone <repository-url> unsloth-remote
cd unsloth-remote
```

```bash
# Linux / macOS
git clone <repository-url> unsloth-remote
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
autostart (that is P8-4 and is always an explicit, documented OS mechanism).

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

```powershell
# Windows: write it straight into the secret file; never echo it into a terminal,
# a chat, an issue or a screenshot.
python -c "import secrets,pathlib; p=pathlib.Path('secrets/gateway_token'); p.write_text('urg_'+secrets.token_urlsafe(32), encoding='utf-8'); print('written')"
icacls secrets\gateway_token /inheritance:r /grant:r "$env:USERNAME:(R,W)"
```

```bash
# Linux / macOS: umask first, then write, then chmod.
( umask 077; python -c "import secrets;open('secrets/gateway_token','w').write('urg_'+secrets.token_urlsafe(32))" )
chmod 600 secrets/gateway_token
```

Add the value to `secrets/secrets.env` as
`UNSLOTH_REMOTE_GATEWAY_TOKEN=…` and delete the temporary file. The same value is
typed into Studio's MCP server form once (§6). Rotation and revocation follow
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

## 6. Register the gateway in Studio (preparatory)

Studio agents notify, ask and request approval through **our** loopback MCP
server. Studio registers it as an external MCP server; it never gets a public
address.

| Field | Value |
| --- | --- |
| UI path | Studio chat **MCP menu** or **Settings → Agents → add custom server** |
| Display name | `Unsloth Remote` |
| URL | `http://127.0.0.1:8790/mcp` |
| Transport | streamable HTTP — chosen by Studio from the `/mcp` path; never use an `/sse` path |
| Header | `Authorization: Bearer <UNSLOTH_REMOTE_GATEWAY_TOKEN>` |
| Enabled | yes |

Notes, from the verified Studio build (`docs/MCP_TOOLS.md` §2):

- Registration is also possible over the API (`POST /api/mcp/servers/` with
  `display_name`, `url`, `headers`, `is_enabled`) with your owner API key, but the
  UI is the place where you can see and revoke it.
- Studio does not probe the server at creation time; a dead URL is accepted
  silently and the failure appears at the first chat send or on *Refresh*.
- `GET /api/mcp/servers/` returns stored headers to any caller holding the Studio
  API key, so the gateway token is only as protected as that key. Use a dedicated,
  revocable token (it is), and rotate it if the Studio key leaks.
- Do **not** enable Studio's own server ("Allow agent connections" /
  `UNSLOTH_STUDIO_ENABLE_MCP`): it is unrelated to us.

The gateway itself is implemented in **P4-8** and its end-to-end use in Studio is
verified in **P7-4/P7-7**. Until then the registration is a no-op and Studio will
fail to refresh that server — expected, not a bug in your install.

## 7. First start

```powershell
# Windows, from the repository root
.\.venv\Scripts\python.exe -m unsloth_remote.main
```

```bash
# Linux / macOS, from the repository root
./.venv/bin/python -m unsloth_remote.main
```

Expected: JSON log lines in `logs/app.jsonl` (and mirrored to the console), the
Telegram bot starts long polling, and the process runs until `Ctrl+C`.

Exit codes: `0` clean shutdown after a signal, `1` a startup step failed (the log
names the step), `2` the configuration was invalid before logging existed (a
one-line, value-free message on stderr, e.g. `config_secret_missing`).

From Telegram, as the owner: `/start`, `/help`, `/status`, `/settings`. Any other
sender is rejected by the allowlist before routing.

There is no console entry point yet (`unsloth-remote` as a command is P8-3b), so
always start it with `python -m unsloth_remote.main`.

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

- No Windows service, systemd unit, Task Scheduler task or autostart: P8-4.
- No update/uninstall script, no database backup/restore, no log-rotation helper:
  P8-4 (`logs/app.jsonl` is rotated in-process by `logging.rotate_max_bytes`).
- No health-check command, no gateway token rotation helper: P8-4.
- No public port, no webhook, no cloud deployment — by design, permanently.

## 10. Uninstall (manual, today)

```powershell
# Windows — stop the process (Ctrl+C), then remove local state you no longer need.
Remove-Item -Recurse -Force .venv, data, logs, secrets, config.yaml
```

```bash
# Linux / macOS
rm -rf .venv data logs secrets config.yaml
```

`data/` holds the SQLite database and media; `secrets/` holds your secrets. Both
are git-ignored. Deleting them removes all local state; Studio itself is
untouched.
