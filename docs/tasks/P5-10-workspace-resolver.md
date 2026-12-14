# Task P5-10 — Workspace file resolver and ingest helper

- ID: P5-10
- Phase: 5 (media foundation)
- Owner: `media-engineer`
- Depends on: P5-10 contract P7-7 (config field), P5-8 (store/validators)
- Status: in_progress
- Output: `media/workspace.py` + tests; no MCP tool yet.

## Goal

Safely resolve and ingest a file from an owner-configured workspace root, so a later
`send_workspace_file` tool can read bytes without accepting arbitrary paths.

## Owned paths

- `src/unsloth_remote/media/**`
- `tests/unit/media/**`, `tests/integration/media/**`
- `docs/MEDIA_PIPELINE.md`

Do not edit `config.py`, `mcp/**`, `lifecycle.py`, other modules/docs, pyproject or
`.opencode`.

## Requirements

1. `WorkspaceFileIngress` (or equivalent) over `FileMediaStore`:
   - constructor accepts `roots: Sequence[Path]`, `store`, `settings`, `owner_chat_id`;
   - `ingest(path: str, *, declared_name=None, declared_mime=None) -> MediaRecord`;
   - path may be absolute or relative; relative only when exactly one root; reject
     ambiguity with a typed `workspace_path_ambiguous`;
   - normalize/absolute; containment against every root via `commonpath`/normcase;
   - reject `..`, drive/UNC/ADS/NUL, missing file, directory/device, symlink,
     junction/reparse point, hardlink if feasible (document residual);
   - open one descriptor, verify identity/size, enforce a byte cap (max upload/
     workspace), detect MIME by magic bytes using existing validators, read once, then
     `store.save_artifact(...)`; no path in logs/errors;
   - typed errors/codes: `workspace_root_not_configured`, `workspace_path_not_found`,
     `workspace_path_outside_root`, `workspace_path_ambiguous`,
     `workspace_path_not_regular`, `workspace_path_symlink`, `media_too_large`,
     `media_type_rejected`, `media_quota_exceeded`, `media_disk_full`.
2. No arbitrary path; no path accepted outside roots; no shell.
3. Tests: multiple roots, absolute/relative, containment, traversal, symlink/junction
   (Windows), ADS, directory, missing, too large, MIME magic, single descriptor,
   no path/body in logs, success SHA/size.
4. Document configuration and limits in `MEDIA_PIPELINE.md`; report the exact
   `GatewayServices`/lifecycle seam needed for the tool.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/media tests/integration/media -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/media tests/unit/media tests/integration/media
.\.venv\Scripts\python.exe -m ruff format --check <same>
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/media
```

## Acceptance criteria

- [ ] Safe resolver/ingest with typed errors and no path leakage.
- [ ] Single-descriptor size/MIME/hash path; roots enforced.
- [ ] Tests/ruff/format/mypy green; seam for tool/lifecycle reported.
