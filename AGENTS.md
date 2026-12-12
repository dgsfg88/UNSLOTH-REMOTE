# Unsloth Remote — Project Instructions

Binding rules for humans and AI agents working in this repository.

## What this project is

`unsloth-remote` is an independent addon that controls a local **Unsloth Studio**
installation from **Telegram**. It is not part of the Unsloth source tree and must
never modify Unsloth Studio internals. It integrates only through documented,
observable interfaces (REST/OpenAI-compatible endpoints, MCP, filesystem paths
that Studio itself documents).

Primary deployment: a personal Windows or Linux PC with Unsloth Studio already
installed, local models and a local GPU. Telegram is reached through **outbound
HTTPS long polling**; no public inbound port is required or desired.

## Non-negotiable rules

1. **No invented APIs.** Every endpoint, MCP tool, payload field and limit must be
   verified against the installed Unsloth Studio version and recorded with
   evidence in `docs/INTEGRATION.md` / `docs/STUDIO_API.md`. Mark anything not
   verified as `UNVERIFIED` and stop instead of guessing.
2. **No secrets in the repository.** Tokens and API keys live in environment
   variables or a local secret file excluded by `.gitignore`.
3. **No arbitrary command execution from Telegram.** The bot never exposes a
   generic shell. Only explicitly implemented, typed operations are allowed.
4. **No public exposure.** MCP, Studio and internal FastAPI endpoints bind to
   `127.0.0.1` unless a documented, deliberate configuration says otherwise.
5. **Security before convenience.** Telegram user allowlist, MIME/size validation,
   path-traversal protection, approval for sensitive operations, audit log.
6. **A component is not done without executable tests.** Tests must run without
   real Telegram or Unsloth credentials (mocks/fixtures).
7. **Respect file ownership.** Each agent edits only the paths assigned in
   `docs/TEAM.md`. Cross-area changes are requested through the orchestrator.
8. **Do not simulate functionality.** If Unsloth cannot do something, document the
   limitation and propose a safe alternative. Never claim a feature works when it
   is only a stub.
9. **Update the record.** After each task, update `docs/TASK_REGISTRY.md` and the
   relevant docs, and report exact commands and results.
10. **Python 3.11+**, full type hints, `asyncio`, `pytest`, `ruff`. Prefer the
    standard library; add a dependency only with a recorded reason.

## Architecture constraints

- Telegram: `python-telegram-bot` (async), **long polling only**.
- HTTP: `httpx` with explicit timeouts and bounded retries.
- MCP: official Python SDK. **Primary direction is upstream**: our loopback MCP
  gateway is called by Studio agents. Using Studio's own MCP server is optional.
- Persistence: SQLite via SQLModel/SQLAlchemy; binary media on filesystem with
  metadata and SHA-256 in SQLite.
- Schemas/config: Pydantic. Internal API (if any): FastAPI bound to localhost.
- Chat with the model and MCP tool invocation are **separate paths**. MCP is not a
  replacement for the chat completion API.
- Events/notifications go through the internal event bus and notification service;
  gateway tools enqueue Telegram delivery, they never send directly.
- Studio is the agent runtime. Do not duplicate its model loader, training UI,
  agent loop or tool executor.

## Repository layout (target)

```
.opencode/            project agent team and commands
docs/                 architecture, integration, security, testing, operations
scripts/              install/update/health scripts
src/unsloth_remote/   application package
tests/                unit, integration, e2e (mocked)
data/                 runtime media/database (git-ignored)
```

## Workflow

1. Read `docs/WORKPLAN.md` and `docs/TASK_REGISTRY.md`.
2. Confirm dependencies and that the interface contract for the area is accepted.
3. Implement in the owned paths only, with tests.
4. Run the **task gate**: tests for the changed area, `ruff check`/`format --check`
   on changed paths, `mypy src`, and a staged-diff secret scan. Run the full
   repository gate only at a milestone or for a shared-foundation change
   (`docs/GIT_WORKFLOW.md` §8).
5. Report: files changed, commands run, results, known limits, next dependency.
6. The orchestrator reviews, requests cross-review (QA/security), updates the
   registry, and only then closes the milestone.
7. The **orchestrator** commits the accepted task atomically; subagents never
   commit. See `docs/GIT_WORKFLOW.md`.

## Git rules

- One logical change per commit; stage explicit paths, never `git add -A`.
- Inspect `git diff --cached` before committing; no secrets, caches, `.venv/`,
  `data/`, logs or generated media.
- Conventional Commit message, task ID in the body.
- Tag accepted phases (`phase-1`, `phase-2`, …); never force-push `trunk`.
- A subagent's report is not a commit: the orchestrator owns the commit after
  review and gates.

## Current phase

Phase 1 (analysis and interfaces) and Phase 2 (core platform) are **complete and
accepted** (`docs/progress/PHASE1_ACCEPTANCE.md`,
`docs/progress/PHASE2_ACCEPTANCE.md`). Phase 3 (Telegram) is starting. Implement
against the frozen `docs/INTERFACES.md` §3 (FROZEN-1.2a) and §4 (FROZEN-2.0); do
not change a frozen contract without a change note and orchestrator approval.
