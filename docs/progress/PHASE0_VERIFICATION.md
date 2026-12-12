# Phase 0 Verification — OpenCode Team

Date: 2026-12-12
Project: `<repo-root>`
Runtime: **OpenCode V2.4.3** (desktop bundled CLI)
Config: `.opencode/opencode.json` + `.opencode/agents/*.md`

## 1. Runtime identification

The desktop app bundles the current CLI:

```powershell
& "$env:LOCALAPPDATA\Programs\@opencode-aidesktop\resources\opencode-cli.exe" --version
# opencode v2.4.3
```

An older standalone CLI (`1.14.22`) exists at
`%LOCALAPPDATA%\OpenCode\opencode-cli.exe`; it was **not** used for validation.
The V2 CLI exposes `debug agents` and `debug config`, which were used as the
authoritative checks.

Syntax source: official V2 documentation (`https://opencode.ai/docs/agents`,
`/docs/config`, `/docs/commands`). Only documented fields are used.

## 2. Agent discovery

Command:

```powershell
& "$env:LOCALAPPDATA\Programs\@opencode-aidesktop\resources\opencode-cli.exe" debug agents
```

Result (custom agents only):

| ID | Mode | Hidden |
| --- | --- | --- |
| `project-orchestrator` | primary | false |
| `architecture-engineer` | subagent | false |
| `unsloth-integration-engineer` | subagent | false |
| `telegram-engineer` | subagent | false |
| `multi-agent-engineer` | subagent | false |
| `media-engineer` | subagent | false |
| `security-engineer` | subagent | false |
| `qa-engineer` | subagent | false |
| `devops-engineer` | subagent | false |

`CUSTOM_COUNT=9`. All descriptions and system prompts were parsed from Markdown
frontmatter/body without warnings. No `model` override is set, so subagents inherit
the parent session model; this avoids depending on a provider the user may not have.

## 3. Default agent and config sources

Command:

```powershell
& "...\opencode-cli.exe" debug config
```

Observed:

- Config source: `<repo-root>\.opencode\opencode.json`
- `default_agent: "project-orchestrator"`
- `instructions: ["AGENTS.md", "docs/TEAM.md", "docs/WORKPLAN.md"]`

No schema error or invalid-field warning was emitted.

## 4. Permission model check

Resolved permissions confirm path-scoped ownership:

- Every custom agent starts from an allow rule, then:
  - `edit "*"` → `deny`, followed by explicit allow rules for its owned paths
    (engineers), or broad allow + targeted denies (orchestrator).
- Orchestrator: `edit` denied on `src/**`, `tests/**`, `scripts/**`,
  `pyproject.toml`; `shell` asks for `git push*`, `git reset --hard*`,
  `git clean*`, `rm -rf*`, `Remove-Item * -Recurse*`.
- QA: edits allowed only under `tests/**` and its docs.
- Security: edits allowed only under `security/**` and its docs/tests.
- DevOps: edits allowed only for packaging, scripts, config templates and ops docs.
- Architecture: edits allowed only for `docs/**`, core modules and core tests.
- Studio, Telegram, multi-agent and media engineers: edits restricted to their
  module and test subdirectories.

This is enforced by OpenCode itself (last matching rule wins), not by convention.

## 5. Orchestration capabilities actually available

Verified in OpenCode V2.4.3 and reflected in `docs/TEAM.md`:

- Primary → subagent delegation via the `subagent` tool.
- Child sessions with **fresh context**, running in the background; the parent is
  notified when the child goes idle and after later work.
- Follow-ups to the same child session by session ID.
- Per-agent permissions; the child uses its own permissions.
- `subagent_depth` defaults to `1`, so subagents cannot spawn further subagents.
- No native peer-to-peer agent messaging and no shared agent memory.
- No native project task registry; the project uses versioned Markdown
  (`docs/TASK_REGISTRY.md`).
- Commands are Markdown prompt templates; `/phase`, `/team-status`, `/handoff`,
  `/gate` were created.

No functionality outside these mechanisms is assumed or simulated.

## 6. Files created in Phase 0

```
.opencode/opencode.json
.opencode/agents/project-orchestrator.md
.opencode/agents/architecture-engineer.md
.opencode/agents/unsloth-integration-engineer.md
.opencode/agents/telegram-engineer.md
.opencode/agents/multi-agent-engineer.md
.opencode/agents/media-engineer.md
.opencode/agents/security-engineer.md
.opencode/agents/qa-engineer.md
.opencode/agents/devops-engineer.md
.opencode/commands/phase.md
.opencode/commands/team-status.md
.opencode/commands/handoff.md
.opencode/commands/gate.md
AGENTS.md
README.md
.gitignore
docs/TEAM.md
docs/WORKPLAN.md
docs/TASK_REGISTRY.md
docs/progress/PHASE0_VERIFICATION.md
```

## 7. Result

**Phase 0 exit gate: PASSED.**

- Nine agents load and are visible.
- Default agent is the orchestrator.
- Each agent has a distinct role and disjoint write scope.
- Delegation protocol and concurrency rules are documented.
- Work plan and registry exist.
- No application code has been written, as required.
