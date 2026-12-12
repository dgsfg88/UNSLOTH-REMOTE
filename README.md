# Unsloth Remote

Telegram gateway and MCP communication bridge for **Unsloth Studio**.

Unsloth Remote is an independent addon: it does not modify Unsloth Studio and
integrates only through verified local interfaces (REST/OpenAI-compatible API and
MCP). It runs on a personal Windows or Linux PC and uses Telegram long polling, so
no inbound public port is required. In the MCP-first design, Studio agents call our
loopback MCP gateway to notify, ask and request approval on Telegram.

> **Status: Phase 2 complete — Phase 3 (Telegram) in progress.** The OpenCode team
> is configured and verified; the architecture, security model and interface
> contracts are frozen (`docs/INTERFACES.md` §3 FROZEN-1.2a, §4 FROZEN-2.0), and
> the core platform (config, storage, events, monitoring, lifecycle, secret
> provider) is implemented and tested. Product direction: Studio agents notify,
> ask and request approval on Telegram through a loopback MCP gateway. See
> `docs/REQUIREMENTS_REVISED.md`, ADR-002 and
> `docs/progress/PHASE2_ACCEPTANCE.md`.

## Capabilities (target)

- Studio agents can notify the owner on Telegram (`notify_user`).
- Studio agents can ask questions and request approvals, pausing until answered.
- Studio agents can send generated artifacts to Telegram (`send_file`).
- Telegram chat can create/continue a Studio chat through the REST API.
- Named Studio personas (Assistant, Developer, Researcher, Monitor, Media) with
  independent sessions.
- Bidirectional media transport with validation, size limits and cleanup.
- Telegram user allowlist, isolated gateway token, audit log, no public ports.
- Clear degradation when Studio or MCP is unavailable.

## Development team

The project uses nine project-local OpenCode agents. See `docs/TEAM.md` for roles,
file ownership and the delegation protocol, and `docs/WORKPLAN.md` for the phased
plan. The orchestrator is the default agent.

## Documentation

| Document | Content |
| --- | --- |
| `AGENTS.md` | Binding project rules |
| `docs/REQUIREMENTS_REVISED.md` | MCP-first scope and acceptance criteria |
| `docs/TEAM.md` | Agent team, ownership, orchestration mechanics |
| `docs/WORKPLAN.md` | Phases, tasks, dependencies, gates |
| `docs/TASK_REGISTRY.md` | Live task state |
| `docs/decisions/` | Accepted ADRs (HTTP integration, MCP-first gateway) |
| `docs/progress/` | Verification and milestone evidence |

## Quick start (development)

```powershell
# Open this folder with OpenCode; the project team loads automatically.
# Check the current state, then continue Phase 1:
/team-status
```

Application installation, configuration and operation are documented in later
phases (`docs/INSTALLATION.md`, `docs/CONFIGURATION.md`, `docs/OPERATIONS.md`).
Never commit secrets: tokens and API keys belong in environment variables or a
local, git-ignored secret file.
