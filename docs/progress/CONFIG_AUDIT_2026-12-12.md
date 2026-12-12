# Configuration and File Audit — 2026-12-12

Scope: every file created for Unsloth Remote so far, including `.opencode`
configuration, agents, commands, project instructions and docs.

## Result

**All checks passed after fixes.**

| Check | Result |
| --- | --- |
| `.opencode/opencode.json` JSON syntax | PASS |
| `default_agent` resolves | PASS — `project-orchestrator` |
| Instruction files exist | PASS — `AGENTS.md`, `docs/TEAM.md`, `docs/WORKPLAN.md`, `docs/REQUIREMENTS_REVISED.md`, ADR-001, ADR-002 |
| Agent files discovered | PASS — 9 custom agents |
| Agent frontmatter (`description`, `mode`, `permissions`) | PASS |
| Subagents cannot launch subagents | PASS — `subagent` deny on all 8 |
| Subagents cannot ask interactive questions | PASS — `question` deny on all 8 |
| Dangerous shell commands denied for subagents | PASS |
| Path-scoped write permissions | PASS — no `docs/**` or `*` edit allow on subagents |
| Local Markdown links resolve | PASS |
| Live secret patterns in repository | PASS — none found |
| Application code before interface freeze | PASS — `src/` and `tests/` absent |
| MCP-first requirements/ADR present | PASS |
| Registry reflects P1-2 done and P1-8 present | PASS |

## Issues found and fixed

### 1. Architecture agent could edit all docs

`architecture-engineer` had `edit docs/** allow`, which overlapped with docs owned
by integration, security, media, QA and DevOps. Fixed: it now owns only
`docs/ARCHITECTURE.md`, `docs/INTEGRATION.md`, `docs/INTERFACES.md`,
`docs/CAPABILITIES.md`, `docs/decisions/**`, `docs/progress/P1-*` and
`docs/progress/ARCH_*`.

### 2. Subagents could launch subagents and ask questions

Every subagent inherited `* allow` with no explicit denial. Added `subagent deny`
and `question deny` so the orchestrator is the only delegation point and background
children cannot block on user input.

### 3. Destructive shell commands allowed for subagents

Added `deny` rules for `git push`, `git reset --hard`, `git clean`, `rm -rf` and
recursive `Remove-Item` to every subagent. The orchestrator keeps `ask` semantics.

### 4. DevOps wrote `docs/progress/**`

Removed that allow. QA owns `tests/**` and `docs/progress/**`; DevOps reports
through the orchestrator.

### 5. Agent prompts still described the old architecture

`multi-agent-engineer` was rewritten from "Agent Manager / autonomy / delegation"
to "Studio personas and session routing". `project-orchestrator`,
`architecture-engineer`, `unsloth-integration-engineer`, `security-engineer`,
`qa-engineer`, `telegram-engineer`, `media-engineer` and `devops-engineer` were
updated for ADR-002 (upstream gateway, optional downstream MCP, gateway token,
approval blocking, Studio persona sessions).

### 6. Stale status text

Updated `README.md`, `AGENTS.md`, `docs/TEAM.md`, `docs/WORKPLAN.md`,
`docs/TASK_REGISTRY.md`, `docs/progress/PHASE1_KICKOFF.md`, `docs/INTEGRATION.md`,
`docs/tasks/P1-1.md`, `docs/tasks/P1-2.md`, `docs/tasks/P1-3.md` and ADR-001 to the
MCP-first revision.

### 7. Handoff command argument order

`docs/TEAM.md` advertised `/handoff <agent> <task-id>` while the command parsed
`$1` as task and `$2` as agent. Fixed to `/handoff <task-id> <agent>`.

### 8. MCP-first decision not loaded by sessions

Added `docs/REQUIREMENTS_REVISED.md`, ADR-001 and ADR-002 to
`.opencode/opencode.json` `instructions`.

## Remaining planned files (not defects)

These are intentionally created in later phases and are referenced as planned:
`docs/ARCHITECTURE.md`, `docs/INTERFACES.md`, `docs/CAPABILITIES.md`,
`docs/TELEGRAM.md`, `docs/AGENT_SYSTEM.md`, `docs/MEDIA_PIPELINE.md`,
`docs/SECURITY.md`, `docs/THREAT_MODEL.md`, `docs/TESTING.md`,
`docs/TEST_REPORT.md`, `docs/INSTALLATION.md`, `docs/CONFIGURATION.md`,
`docs/OPERATIONS.md`, `pyproject.toml`, `scripts/`, `src/`, `tests/`.

## Operational notes

- P1-2's controlled chat verification left
  `HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive` (Q4_K_M) resident on the
  GPU. Unload it from Studio when convenient; it was not unloaded because the
  task's mutation budget was one load.
- Studio's own MCP server `/mcp/` remains off. Under ADR-002 this is optional; the
  primary direction is the upstream gateway.
- No live credential exists in the repository. The API key was used only in
  PowerShell variables for one-off verification.
