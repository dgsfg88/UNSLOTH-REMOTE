# OpenCode Team — Unsloth Remote

Project-local team, defined in `.opencode/agents/` and `.opencode/opencode.json`.
It is intentionally **not** global: these agents exist only for this repository.

> **Revision 2 — MCP-first (2026-12-12).** Studio is the primary agent runtime.
> Unsloth Remote exposes an upstream MCP gateway for notifications, questions and
> approvals. The internal autonomous/multi-agent engine is reduced to persona and
> session routing. See ADR-002 and `docs/REQUIREMENTS_REVISED.md`.

Verified runtime: **OpenCode V2.4.3** (desktop bundled CLI). The configuration uses
only documented V2 fields (`default_agent`, `agents/*.md`, `permissions` rule
lists with `action`/`resource`/`effect`, `instructions`, `experimental.todo`).

## Team

| Agent | Mode | Primary responsibility | Owns (write scope) |
| --- | --- | --- | --- |
| `project-orchestrator` | primary | planning, delegation, integration, reviews, milestones | `docs/` (coordination docs), `.opencode/` |
| `architecture-engineer` | subagent | Studio/MCP analysis, architecture, ADRs, shared interfaces, core platform | `docs/ARCHITECTURE.md`, `docs/INTEGRATION.md`, `docs/INTERFACES.md`, `docs/CAPABILITIES.md`, `docs/decisions/**`, core modules/tests |
| `unsloth-integration-engineer` | subagent | verified REST client, optional downstream MCP client, **upstream MCP gateway server** | `src/unsloth_remote/studio/**`, `src/unsloth_remote/mcp/**`, related tests, `docs/STUDIO_API.md`, `docs/MCP_TOOLS.md` |
| `telegram-engineer` | subagent | long polling, commands, inline keyboards, callbacks, sessions, formatting, file transport | `src/unsloth_remote/telegram/**`, related tests, `docs/TELEGRAM.md` |
| `multi-agent-engineer` | subagent | Studio persona configs, Telegram session mapping, context persistence; no duplicate autonomous engine | `src/unsloth_remote/agents/**`, related tests, `docs/AGENT_SYSTEM.md` |
| `media-engineer` | subagent | bidirectional media, validation, conversion, storage, cleanup | `src/unsloth_remote/media/**`, related tests/fixtures, `docs/MEDIA_PIPELINE.md` |
| `security-engineer` | subagent | allowlist, secrets, approvals, file safety, rate limits, audit, MCP security review | `src/unsloth_remote/security/**`, related tests, `docs/SECURITY.md`, `docs/THREAT_MODEL.md` |
| `qa-engineer` | subagent | test strategy and suite, mocks, regression evidence | `tests/**`, `docs/TESTING.md`, `docs/TEST_REPORT.md`, `docs/progress/**` |
| `devops-engineer` | subagent | packaging, bootstrap package, install/update scripts, config templates, logging, health, backups | `pyproject.toml`, `src/unsloth_remote/cli.py`, `src/unsloth_remote/__init__.py`, `src/unsloth_remote/py.typed`, `scripts/**`, `tests/unit/devops/**`, install/ops docs, `config.example.yaml`, `.env.example`, `README.md` |

## Shared file ownership

These modules are cross-cutting. They are owned by **one** agent and changed only
through the orchestrator:

| Shared foundation | Owner | Consumers |
| --- | --- | --- |
| `src/unsloth_remote/config.py` | architecture | all |
| `src/unsloth_remote/storage/**` | architecture | all |
| `src/unsloth_remote/events/**` | architecture | telegram, media, gateway, monitoring |
| `src/unsloth_remote/monitoring/**` | architecture | all |
| `src/unsloth_remote/main.py` | architecture | composition root |
| `src/unsloth_remote/mcp/**` (gateway + optional client) | integration | telegram, security, media, agents |
| `tests/conftest.py`, `tests/e2e/**` | QA | all |
| `.opencode/**` | orchestrator | none |

Area owners may add tests only under `tests/unit/<area>/**` and
`tests/integration/<area>/**`. This prevents concurrent edits to the same files.

## How orchestration actually works in OpenCode V2

OpenCode does not provide a separate message bus between agents. The supported
mechanism is:

1. The orchestrator (a primary agent) calls the `subagent` tool with an agent name
   and a complete task prompt.
2. Each child runs in its **own session with fresh context**, in the background.
   The parent receives a report when the child goes idle and after later rounds.
3. The parent can send follow-ups to the same child session.
4. Permissions are enforced per agent. The orchestrator's `subagent` permission
   controls which children it may launch; the child uses its own permissions.
5. Subagents cannot launch further subagents by default (`subagent_depth = 1`), so
   the orchestrator is the single delegation point.
6. Agents coordinate through versioned documents in `docs/` and the task registry,
   not through hidden conversation state.

Consequences respected by this team:

- **No direct agent-to-agent chat.** All handoffs go through the orchestrator and
  are written down.
- **No shared memory.** A subagent only knows what its prompt and the repository
  contain; task prompts must be self-contained.
- **No parallel writers on the same path.** Parallel delegation is allowed only for
  disjoint file scopes after the interface contract is frozen.
- **No self-escalation.** Only `.opencode` configuration (owned by the
  orchestrator/user) changes permissions. Agents cannot grant themselves tools.
- **Cross-review is sequential.** QA and security review the integrated result;
  they do not edit the reviewed code.

## Delegation protocol

The orchestrator always includes in the child prompt:

1. Task ID, goal and phase.
2. Exact owned paths and files that must not be touched.
3. The relevant section of `docs/INTERFACES.md` (or "interface not frozen → stop").
4. Acceptance criteria and required tests.
5. Exact commands to run.
6. Report format and where to record results.

The child returns a report; the orchestrator inspects the diff, runs the gates,
requests QA/security review when applicable, updates `docs/TASK_REGISTRY.md`, and
approves or reopens the task. **Subagents never commit.** The orchestrator commits
each accepted task atomically after review (`docs/GIT_WORKFLOW.md`).

Use the **task gate** for each task and the **full milestone gate** only at phase
acceptance or for a shared-foundation change (`docs/GIT_WORKFLOW.md` §8). Batch
small related tasks into one subagent run; do not pay a full-suite + repo-wide
format cycle for a cosmetic fix.

## Commands

| Command | Purpose |
| --- | --- |
| `/phase <n>` | Plan and start a phase with dependency and ownership checks |
| `/team-status` | Summarize registry, blockers and next actions |
| `/handoff <task-id> <agent>` | Prepare a complete delegation prompt for a task |
| `/gate` | Run the quality gates and record evidence |

## Verification

Configuration is verified with the V2 CLI:

```powershell
& "$env:LOCALAPPDATA\Programs\@opencode-aidesktop\resources\opencode-cli.exe" debug agents
& "$env:LOCALAPPDATA\Programs\@opencode-aidesktop\resources\opencode-cli.exe" debug config
```

Expected: all nine agents listed, `project-orchestrator` as default, no schema or
frontmatter errors. See `docs/progress/PHASE0_VERIFICATION.md` for the recorded
output.

## Last configuration audit (2026-12-12)

- All nine agents parse and load; default resolves.
- Subagents cannot launch subagents (`subagent` deny) and cannot ask interactive
  questions (`question` deny); the orchestrator is the only delegation point.
- Subagents cannot run `git push`, `git reset --hard`, `git clean`, `rm -rf` or
  recursive removal.
- Architecture write scope narrowed: it no longer owns all of `docs/**`; it owns
  its architecture/interface/ADR files and its own `docs/progress/P1-*` evidence.
- DevOps no longer writes `docs/progress/**`; QA owns it.
- `docs/`, `.opencode/` and the repository contain no live credential pattern.
