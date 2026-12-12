# Git Workflow — Atomic Commits

Unsloth Remote uses atomic commits. A commit is the review unit and the revert
unit; a milestone is a sequence of small, coherent commits, not one large drop.

## 1. Who commits

- **Only the `project-orchestrator` commits.** Subagents implement, test and
  report; they never run `git add` or `git commit`.
- The orchestrator inspects the diff, runs the agreed gates, updates the task
  registry, and commits the accepted change.
- A child may be asked for a follow-up fix; it still does not commit.

## 2. One logical change per commit

A commit contains one coherent change and the files needed to review it:

- code + its tests + the interface/doc update for the same task;
- or a documentation/analysis deliverable with its evidence;
- or a process/build change with no application behavior.

Do not mix unrelated areas. Do not commit a half-finished task. If a change
touches a frozen contract, the contract change note and the code change may be
separate commits, in that order.

## 3. Staging rules

- **Never** use `git add -A` or `git add .`; stage explicit paths.
- Before committing, inspect:
  - `git status --short`
  - `git diff --cached --stat`
  - `git diff --cached`
- Ensure no `.venv/`, `data/`, `logs/`, `secrets/`, database, cache, generated
  media or secret is staged.
- The repository must never contain a live token, API key, bot token or user ID.

## 4. Commit messages

Use Conventional Commits with an imperative summary:

```
<type>(<scope>): <summary>
```

Types: `feat`, `fix`, `docs`, `test`, `refactor`, `chore`, `build`, `security`,
`perf`, `ci`.

Examples:

```
docs(analysis): record Studio REST and MCP findings
feat(config): add validated Pydantic settings
test(storage): cover approval single-use transitions
security(gateway): reject non-loopback peers
```

The body (optional) explains *why*, not *what*. Reference the task ID
(`P2-1`, `P1-8`) in the body or footer.

## 5. Task sequence

For every task:

1. implement in the owned paths;
2. run the task tests and the quality gates;
3. update the task registry and affected docs;
4. orchestrator review (and QA/security cross-review when applicable);
5. stage explicit paths, inspect the staged diff, commit;
6. record the commit hash in the task registry when useful.

## 6. Milestones and tags

- A phase gate is accepted only after its evidence is committed.
- Tag accepted milestones with a lightweight tag, e.g. `phase-1`, after the
  acceptance commit.
- Do not rewrite published history. No force-push to `trunk`.
- Do not amend a commit that has been pushed; add a follow-up commit instead.

## 7. Before every commit

```powershell
git status --short
git diff --cached --stat
# secret scan on staged content
git diff --cached | Select-String -Pattern 'sk-unsloth-[A-Za-z0-9_-]{20,}|urg_[A-Za-z0-9_-]{20,}|\d{8,10}:[A-Za-z0-9_-]{30,}|BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY'
```

If the scan returns a live value, unstage and remove it; never commit it and
never rewrite it into a later commit.

Synthetic test credentials must be obvious and must not appear as a complete
credential-shaped literal. Build them by concatenation (e.g.
`"123456789:" + "AbCd..."`) and mark them `# synthetic test fixture; not a credential`,
so a secret scanner does not flag the test suite.

## 8. Tiered gates (fast path vs milestone)

Do not run the whole repository gate for every small task. Use two levels.

### Task gate (every accepted task)

- tests for the changed area only, e.g. `pytest tests/unit/telegram -q` or
  `pytest tests/unit/studio/test_chat.py -q`;
- the integration test for the same area when the task has one;
- `ruff check <changed paths>` and `ruff format --check <changed paths>`;
- `mypy src` (it is fast and catches cross-module breakage);
- secret scan on the **staged diff**, not the whole repository;
- no coverage run unless the task is a test task.

### Milestone gate (phase acceptance / shared-foundation change)

- full `pytest -q`;
- full `ruff check .` and `ruff format --check .`;
- `mypy src`;
- repo-wide secret scan;
- coverage report when the phase requires it;
- QA/security cross-review where applicable.

A change to `config.py`, `errors.py`, `ports.py`, `storage/**`, `events/**`,
`monitoring/**`, `lifecycle.py` or a frozen contract is a shared-foundation
change: run the full suite even if the task is small.

### Batching

Prefer one subagent run for several small, related tasks (e.g. health + bridge
tests, chunking + Telegram tests, packaging + install docs) while keeping one
atomic commit per logical change. Do not spawn a separate review cycle for a
cosmetic documentation fix; batch it with the next task in that area.

## 9. Recovery

Because commits are atomic:

- revert one change with `git revert <sha>`;
- inspect a single decision with `git show <sha>`;
- bisect a regression without untangling unrelated work.
