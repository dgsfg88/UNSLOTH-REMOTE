# Task P8-2-B1c-M — Media ingest and cleanup audit hooks

- ID: P8-2-B1c-M
- Phase: 8 (audit completion)
- Owner: `media-engineer`
- Depends on: P8-2-B1b (audit sink)
- Status: in_progress
- Output: injected audit hook for media ingest/cleanup/egress outcomes; tests; lifecycle seam.

## Owned paths

- `src/unsloth_remote/media/**`
- `tests/unit/media/**`, `tests/integration/media/**`
- `docs/MEDIA_PIPELINE.md`

Do not edit lifecycle/mcp/security/telegram/other docs/pyproject/.opencode.

## Requirements

1 Add optional audit hook (`Callable[[str, Mapping[str, Any]], None]`, sync, failure
   swallowed) to `FileMediaStore` (and egress if useful).
2 Emit ids/enums/digests only, never path/filename/body/bytes:
   - `media.ingested`: artifact_id, sha256, size_bytes, detected_mime, direction,
     outcome ok;
   - `media.cleaned` / `media.swept`: deleted/expired/skipped/failed counts, outcome;
   - `media.egress.delivered` / `queued` / `failed`: send_id/artifact_id/status/
     error_code/size_bytes (if egress has the data; otherwise report seam).
3 Hook failure never breaks ingest/sweep/send; CancelledError propagates.
4 Tests: success/failure/rejected ingest audit (no path/body), sweep counts,
   egress outcome, failing hook ignored.
5 Report exact lifecycle constructor/property seam for wiring.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/media tests/integration/media -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/media tests/unit/media tests/integration/media
.\.venv\Scripts\python.exe -m ruff format --check <same>
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/media
```
