# Unsloth Remote

Telegram gateway and MCP communication bridge for **Unsloth Studio**.

Unsloth Remote is an independent addon: it does not modify Unsloth Studio and
integrates only through verified local interfaces (REST/OpenAI-compatible API and
MCP). It runs on a personal Windows or Linux PC and uses Telegram long polling, so
no inbound public port is required. In the MCP-first design, Studio agents call our
loopback MCP gateway to notify, ask and request approval on Telegram.

> **Status — `0.1.0a0` (2026-12-15, local pre-release).** The upstream loopback
> MCP gateway exposes seven tools (`notify_user`, `request_approval`,
> `wait_for_approval`, `ask_user`, `send_file`, `get_status`,
> `send_workspace_file`), wired with storage-backed approvals/questions,
> notifications, media egress, tier-1/tier-2 audit, Studio health and Telegram
> commands including `/chat`. Windows/Linux install, update, health, backup/
> restore, gateway-token rotation, autostart and uninstall scripts are in
> `scripts/` and [`docs/OPERATIONS.md`](docs/OPERATIONS.md). The final full gate
> on commit `history-redacted` (2026-12-15) is green: **2836 passed, 3 skipped**, ruff,
> format and mypy clean; coverage is **91 %** from the P8-1 baseline (no new
> coverage run at the final gate). See
> [`docs/RELEASE_NOTES.md`](docs/RELEASE_NOTES.md) and
> [`docs/ACCEPTANCE_REPORT.md`](docs/ACCEPTANCE_REPORT.md) for live evidence,
> limitations and the acceptance mapping. Everything is local; no push to a
> remote has been made.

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
- **Seven gateway tools.** `notify_user`, `request_approval`, `wait_for_approval`,
  `ask_user`, `send_file`, `get_status` and `send_workspace_file` (bounded to
  owner-configured `media.workspace_roots`).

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

Then message the bot from your account: `/start`, `/help`, `/status`, `/settings`
and `/chat <text>` (when a Studio model is available; the phone chat path is
tool-free). Approval and question cards arrive as inline Telegram buttons. Everyone
else is rejected by the allowlist before routing. `.\.venv\Scripts\unsloth-remote.exe --version`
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

## Capabilities (current)

- Studio agents can notify the owner on Telegram (`notify_user`), with dedupe,
  rate limits and secret-shape refusal.
- Studio agents can ask questions (`ask_user`) and request exact-action approvals
  (`request_approval` / `wait_for_approval`), pausing or returning `pending` with
  an id; expiry, replay and double-tap are rejected; pending records survive
  restarts.
- Studio agents can send stored artifacts (`send_file`) and bounded workspace files
  (`send_workspace_file`) to Telegram; media is validated, SHA-256 recorded and
  audited without paths or bodies.
- Studio agents can read a cached read-only `get_status` snapshot.
- Telegram `/chat` creates/continues a Studio chat through the REST chat API
  (offline tested; live owner-run not recorded). `/start`, `/help`, `/status` and
  `/settings` are available; unauthorized users are rejected.
- Append-only tier-1 audit in SQLite plus tier-2 daily JSONL export, rotation,
  retention and health.
- Clear degradation when Studio or MCP is unavailable; reconnect/backoff for the
  Studio health loop and Telegram poller.
- **Not implemented / deferred:** Telegram inbound file download and document/
  audio/video extraction (P5-2, P5-4..P5-7, P5-9), named Studio personas (Phase 6),
  model load/unload and jobs read (`P4-2b`, `P4-4`), optional downstream Studio MCP
  client (`P4-5`), bridge tests (`P4-7`) and runtime config hot-reload (no
  `config.reloaded` producer — restart required). See
  [`docs/ACCEPTANCE_REPORT.md`](docs/ACCEPTANCE_REPORT.md) §5.

## Documentation

| Document | Content |
| --- | --- |
| `AGENTS.md` | Binding project rules |
| `docs/INSTALLATION.md` | Windows/Linux install, secrets, first start, troubleshooting |
| `docs/OPERATIONS.md` | Update, health check, backup/restore, token rotation, autostart, uninstall |
| `docs/CONFIGURATION.md` | Key reference, precedence, loopback rules, workspace roots, restart policy |
| `docs/RELEASE_NOTES.md` | Version, highlights, fixes, known limits |
| `docs/ACCEPTANCE_REPORT.md` | Current capability state, live evidence, final gate, acceptance mapping |
| `docs/REQUIREMENTS_REVISED.md` | MCP-first scope and acceptance criteria |
| `docs/ARCHITECTURE.md` | Component boundaries and lifecycle |
| `docs/INTERFACES.md` | Frozen contracts (config §4.5, gateway §3) |
| `docs/SECURITY.md` | Secrets, approvals, allowlist, incident runbook |
| `docs/STUDIO_API.md` | Verified Studio REST/OpenAPI surface |
| `docs/MCP_TOOLS.md` | Studio MCP client and gateway tool contract |
| `docs/TEAM.md` | Agent team, ownership, delegation protocol |
| `docs/WORKPLAN.md` | Phases, tasks, dependencies, gates |
| `docs/TASK_REGISTRY.md` | Live task state |
| `docs/decisions/` | Accepted ADRs (HTTP integration, MCP-first gateway, approval wait, workspace ingress) |
| `docs/progress/` | Verification and milestone evidence |

## License

Unsloth Remote is released under the **MIT License**. See [`LICENSE`](LICENSE)
for the full text and Copyright notice.

## Acknowledgements and citation

Unsloth Remote is an **independent addon** and is not part of, or endorsed by,
the Unsloth project. It integrates with a locally installed **Unsloth Studio**
through documented loopback interfaces only and does not modify Studio.

If you use Unsloth, please cite the upstream project:

```bibtex
@software{unsloth,
  author = {Daniel Han, Michael Han and Unsloth team},
  title = {Unsloth},
  url = {https://github.com/unslothai/unsloth},
  year = {2023}
}
```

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
