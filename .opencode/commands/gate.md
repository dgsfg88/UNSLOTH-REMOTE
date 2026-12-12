---
description: Run quality gates and record evidence
agent: project-orchestrator
---

Run the quality gates for the current milestone and record the evidence.

1. Inspect `pyproject.toml` and the docs to determine which gates are configured.
   Do not run or report a gate that is not configured as if it passed.
2. Run, in order, stopping at the first failure to report clearly:

```powershell
python -m pytest
ruff check .
ruff format --check .
python -m mypy src
```

3. For each command, record the exact command, exit code, pass/fail/skip counts
   and the first actionable error.
4. If a gate fails, assign the defect to the owning agent (see `docs/TEAM.md`);
   do not fix code owned by another agent in this session.
5. Append the result to `docs/TEST_REPORT.md` via `qa-engineer` or update the
   registry with a link to the recorded evidence.
