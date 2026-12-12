---
description: Prepare a complete delegation prompt for a task and agent
agent: project-orchestrator
---

Prepare a delegation for task `$1` to agent `$2`.

1. Read the task in `docs/WORKPLAN.md` / `docs/TASK_REGISTRY.md`.
2. Verify dependencies are `done`. If not, stop and report the blocker.
3. Read the relevant contract in `docs/INTERFACES.md` and the agent's definition
   in `.opencode/agents/$2.md`.
4. Produce a self-contained child prompt containing:
   - task ID, phase, goal and one-paragraph context;
   - exact owned paths and explicit out-of-scope paths;
   - relevant interface contract excerpts;
   - acceptance criteria as a checklist;
   - required tests and exact commands;
   - documentation to update and report format;
   - the rule: stop instead of inventing an API or capability.
5. Check that no other active task writes the same paths. If there is a conflict,
   do not delegate; resolve ownership first.
6. Only after the prompt is complete, launch the subagent and set the registry
   status to `in_progress`.
