# Unsloth Remote

Telegram gateway and MCP communication bridge for **Unsloth Studio**.

Unsloth Remote is an independent addon: it does not modify Unsloth Studio and
integrates only through verified local interfaces (REST/OpenAI-compatible API and
MCP). It runs on a personal Windows or Linux PC and uses Telegram long polling, so
no inbound public port is required. In the MCP-first design, Studio agents call our
loopback MCP gateway to notify, ask and request approval on Telegram.

> **Status.** Phase 1 (analysis/contracts) and Phase 2 (core platform) are complete
> and accepted. Phase 3 has the Telegram transport, command registry and bot
> lifecycle wired; Phase 4 (Studio bridge + upstream MCP gateway) is in progress.
> The install path documented here is a **skeleton**: configuration, virtual
> environment, secrets and first start work today; the Studio-facing gateway,
> approvals and media are implemented across Phases 4, 5 and 7, and day-2
> operations scripts (update, health check, backup/restore, token rotation,
> autostart, uninstall) are documented in `docs/OPERATIONS.md`. No release claim
> is made.

## How it works

```
Telegram  <-- outbound long polling --  unsloth-remote
                                            |  loopback REST/OpenAI  ->  Unsloth Studio :8888
                                            |  loopback MCP gateway  <-  Studio agents
```

- **Studio drives, we transport.** No duplicate agent runtime, model loader or
  scheduler.
- **Loopback only.** Gateway `127.0.0.1:8790/mcp`; Studio `127.0.0.1:8888`. No
  public bind exists, and configuration validation refuses one.
- **Two separate paths.** Phone-initiated chat uses Studio's REST/OpenAI-compatible
  API; the MCP gateway is for notifications, questions and approvals, never chat.

## Quick start

Prerequisites: **Python 3.11+**, **Unsloth Studio running locally** (default
`127.0.0.1:8888`), a **Studio API key** (Settings → API), a **Telegram bot token**
(@BotFather) and your **numeric Telegram user id**.

```powershell
# Windows (PowerShell, from the repository root)
.\scripts\install.ps1
Copy-Item .env.example secrets\secrets.env
notepad secrets\secrets.env      # fill the three secrets, then:
icacls secrets\secrets.env /inheritance:r /grant:r "$env:USERNAME:(R,W)"
notepad config.yaml              # fill telegram.owner_user_id / owner_chat_id
.\.venv\Scripts\unsloth-remote.exe              # dev fallback: .\.venv\Scripts\python.exe -m unsloth_remote.main
```

```bash
# Linux / macOS (from the repository root)
chmod +x scripts/install.sh
./scripts/install.sh
cp .env.example secrets/secrets.env
chmod 600 secrets/secrets.env
$EDITOR secrets/secrets.env      # fill the three secrets
$EDITOR config.yaml              # fill telegram.owner_user_id / owner_chat_id
./.venv/bin/unsloth-remote                      # dev fallback: ./.venv/bin/python -m unsloth_remote.main
```

Then message the bot from your account: `/start`, `/help`, `/status`, `/settings`.
Everyone else is rejected by the allowlist. `.\.venv\Scripts\unsloth-remote.exe --version`
(Linux/macOS: `./.venv/bin/unsloth-remote --version`) prints only the package
version and does not load config or secrets.

`unsloth-remote` is the primary start command (installed as a console entry point by
`pip install -e ".[dev]"`); `python -m unsloth_remote.main` stays available as a
development fallback. Day-2 scripts (update, health check, backup/restore,
gateway token rotation, autostart, uninstall) are documented in
[`docs/OPERATIONS.md`](docs/OPERATIONS.md); the installer itself does not install
a service or register autostart.

For automation, both installers accept a non-interactive mode and a dry run:

```powershell
.\scripts\install.ps1 -NonInteractive -RuntimeOnly -DryRun
```

```bash
./scripts/install.sh --non-interactive --runtime-only --dry-run
```

Details: [`docs/INSTALLATION.md`](docs/INSTALLATION.md) (prerequisites, guided
install, secrets, Studio MCP registration, first start, troubleshooting),
[`docs/OPERATIONS.md`](docs/OPERATIONS.md) (update, health check, backup/restore,
gateway token rotation, Windows/Linux autostart, uninstall) and
[`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) (every key, precedence, loopback
rules, reload policy).

## Security in one paragraph

Secrets live in the environment or in `secrets/secrets.env` (owner-only ACL,
git-ignored) — never in `config.yaml`, logs, git or a chat, and a secret-like key
in the YAML is a startup error. The Telegram allowlist is checked before routing,
the gateway token is dedicated and rotatable, every service binds `127.0.0.1`, and
there is no shell execution surface. Workspace file ingress (`send_workspace_file`)
is limited to `media.workspace_roots`, which defaults to the narrow
`~/.unsloth/studio/sandbox`; configure dedicated directories only, never a home
or drive root ([`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) §5, ADR-004). See
[`docs/SECURITY.md`](docs/SECURITY.md).

## Capabilities (target)

- Studio agents can notify the owner on Telegram (`notify_user`).
- Studio agents can ask questions and request approvals, pausing until answered.
- Studio agents can send generated artifacts to Telegram (`send_file`).
- Telegram chat can create/continue a Studio chat through the REST API.
- Named Studio personas (Assistant, Developer, Researcher, Monitor, Media) with
  independent sessions.
- Bidirectional media transport with validation, size limits and cleanup.
- Clear degradation when Studio or MCP is unavailable.

## Documentation

| Document | Content |
| --- | --- |
| `AGENTS.md` | Binding project rules |
| `docs/INSTALLATION.md` | Windows/Linux install, secrets, first start, troubleshooting |
| `docs/OPERATIONS.md` | Update, health check, backup/restore, token rotation, autostart, uninstall |
| `docs/CONFIGURATION.md` | Key reference, precedence, loopback rules, reload |
| `docs/REQUIREMENTS_REVISED.md` | MCP-first scope and acceptance criteria |
| `docs/ARCHITECTURE.md` | Component boundaries and lifecycle |
| `docs/INTERFACES.md` | Frozen contracts (config §4.5, gateway §3) |
| `docs/SECURITY.md` | Secrets, approvals, allowlist, incident runbook |
| `docs/STUDIO_API.md` | Verified Studio REST/OpenAPI surface |
| `docs/MCP_TOOLS.md` | Studio MCP client and gateway tool contract |
| `docs/TEAM.md` | Agent team, ownership, delegation protocol |
| `docs/WORKPLAN.md` | Phases, tasks, dependencies, gates |
| `docs/TASK_REGISTRY.md` | Live task state |
| `docs/decisions/` | Accepted ADRs (HTTP integration, MCP-first gateway) |
| `docs/progress/` | Verification and milestone evidence |

## Development

```powershell
# Open this folder with OpenCode; the project team loads automatically.
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check src tests
.\.venv\Scripts\python.exe -m mypy src
```

Never commit secrets: tokens and API keys belong in the environment or a local,
git-ignored secret file. `config.yaml`, `secrets/`, `data/` and `logs/` are
git-ignored; `config.example.yaml` and `.env.example` are templates and stay in
the repository.
