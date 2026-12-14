# Task P8-3b — Console entry point, dependency audit and packaging

- ID: P8-3b
- Phase: 8
- Owner: `devops-engineer`
- Depends on: P2-5 (composition root), P8-3a (install skeleton)
- Status: in_progress
- Output: console entry point, packaging/dependency audit, docs.

## Goal

Ship a real `unsloth-remote` console command and verify the package builds and its
dependencies are coherent, without changing any feature module.

## Owned paths

- `pyproject.toml`
- `src/unsloth_remote/cli.py` (new bootstrap module)
- `tests/unit/devops/**`
- `docs/INSTALLATION.md`, `README.md` (command usage)
- `docs/CONFIGURATION.md` only if a command note is needed

Do not edit `src/unsloth_remote/main.py`, other modules, other docs, `tests/**`
outside `tests/unit/devops/**`, or `.opencode`. If `main.py` genuinely needs a change,
report it instead of editing.

## Requirements

1. **Entry point** — add `[project.scripts] unsloth-remote =
   "unsloth_remote.cli:main"` and `src/unsloth_remote/cli.py`:
   - sync `main() -> None` that runs `asyncio.run(unsloth_remote.main.main())` and
     raises `SystemExit` with the returned code;
   - handles `KeyboardInterrupt` cleanly (exit 130 or documented code), never
     prints secrets or settings;
   - optional `--version` (package version) is fine; no other CLI surface.
   - package-data/migrations already configured; keep `pip install .`/editable
     working.
2. **Dependency audit** — verify `requires-python`, runtime deps are actually
   imported/needed (no obviously unused dependency), and `pip check` is clean in the
   venv. If `python -m build` / `twine check` is available, run it and record the
   result; if not installed, record that instead of inventing a green result.
   Confirm `unsloth-remote` resolves after an editable install or `pip install .` in
   a throwaway location if feasible; do not modify the user's environment beyond the
   existing `.venv`.
3. **Tests** — `tests/unit/devops/test_cli.py`: wrapper delegates to
   `unsloth_remote.main.main` (monkeypatched), propagates exit code, handles
   `KeyboardInterrupt`, `--version` prints only the version, no secret/settings dump.
4. **Docs** — README/INSTALLATION: use `unsloth-remote` as the primary start command
   and keep `python -m unsloth_remote.main` as the development fallback; note P8-4
   still owns service/autostart/update.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/devops -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/cli.py tests/unit/devops
.\.venv\Scripts\python.exe -m ruff format --check src/unsloth_remote/cli.py tests/unit/devops
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/cli.py
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m build --wheel   # only if the build module is installed
```

## Acceptance criteria

- [ ] `unsloth-remote` console entry point works and exits with `main()`'s code.
- [ ] Packaging metadata/package data build correctly or limitations recorded.
- [ ] Dependency audit evidence recorded; no unused obvious dependency.
- [ ] Tests/ruff/format/mypy green; no file outside owned paths changed.
- [ ] No secrets.
