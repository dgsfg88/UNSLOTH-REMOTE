# Task P7-7 — Workspace file ingress: ADR-004, config and interfaces

- ID: P7-7
- Phase: 7 (new capability)
- Owner: `architecture-engineer`
- Depends on: P7-5 live gap; user direction 2026-12-14
- Status: in_progress
- Output: ADR-004, INTERFACES change note, `media.workspace_roots`, tests.

## Decision (user-approved direction)

Add a **seventh** gateway tool `send_workspace_file(path, caption?, kind?)` that ingests
a locally generated file and sends it. The agent passes a full path; the server accepts
it only if it resolves inside an owner-configured root. No user-specific path is
committed.

## Owned paths

- `docs/decisions/ADR-004-workspace-file-ingress.md` (new)
- `docs/INTERFACES.md` (change note: §3.5 tool set 6→7, new §3.7.x/§3.14 error rows,
  `media.workspace_roots` §4.5.3)
- `src/unsloth_remote/config.py`
- `tests/unit/config/**`

Do not edit `mcp/**`, `media/**`, `lifecycle.py`, other docs, pyproject or `.opencode`.

## Requirements

1. **ADR-004** records: the live gap, why base64 is rejected (model-generated JSON,
   body caps, no binary stream), the path-containment model, multiple roots, default
   generic sandbox, error contract, security review, and the 6→7 tool impact. Status
   `Proposed` until orchestrator review.
2. **Config** `media.workspace_roots: list[Path]`:
   - default generic `Path.home() / ".unsloth" / "studio" / "sandbox"` (no username in
     source/example), expanduser for strings, absolute after expansion;
   - allow multiple entries; reject `..`, empty, NUL, UNC/device forms; allow a
     missing directory (checked at tool time);
   - optional env override (JSON list) via the existing precedence;
   - no secret/path logged.
3. **INTERFACES**: tool schema/description, `path` full/relative rules (relative only
   with exactly one root), success result, and the error table:
   `workspace_root_not_configured`, `workspace_path_not_found`,
   `workspace_path_outside_root`, `workspace_path_ambiguous`,
   `workspace_path_not_regular`, `workspace_path_symlink`, `media_too_large`,
   `media_type_rejected`, `media_quota_exceeded`, `media_disk_full`, `storage_busy`,
   `telegram_unavailable`, `telegram_rejected`, `telegram_too_large`.
   Every error has `retryable`, `retry_after_s`, optional `artifact_id`, no path/token.
4. Tests for config defaults/expansion/multiple roots/invalid values and error mapping
   contract presence. Do not implement the tool/resolver.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/config -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/config.py tests/unit/config
.\.venv\Scripts\python.exe -m ruff format --check src/unsloth_remote/config.py tests/unit/config
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/config.py
```

## Acceptance criteria

- [ ] ADR-004 + INTERFACES note accepted/proposed with exact contract.
- [ ] `workspace_roots` default generic sandbox, multiple, safe validation.
- [ ] No user path added to tracked files; tests/ruff/format/mypy green.
