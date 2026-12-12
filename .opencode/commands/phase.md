---
description: Plan and start a phase with dependency, ownership and gate checks
agent: project-orchestrator
---

Plan and start Phase $ARGUMENTS for Unsloth Remote.

Before doing anything:

1. Read `AGENTS.md`, `docs/TEAM.md`, `docs/WORKPLAN.md` and
   `docs/TASK_REGISTRY.md`.
2. Check that the previous phase's exit gate is accepted with evidence. If it is
   not, stop and report exactly what is missing.
3. List the tasks of this phase, their owners, dependencies and write scopes.
4. Check for file-scope conflicts between tasks that could run in parallel.
5. Confirm that the interface contract in `docs/INTERFACES.md` covers every task;
   if not, create the interface task first and do not delegate implementation.

If the phase starts Phase 1, begin with read-only analysis and evidence gathering.
Never invent endpoints or capabilities.

Then delegate the first unblocked task(s) using the task template in
`docs/TEAM.md`, with complete self-contained prompts. Update
`docs/TASK_REGISTRY.md` to `in_progress`. Do not implement application code in this
session.
