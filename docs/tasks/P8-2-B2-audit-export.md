# Task P8-2-B2 — Tier-2 audit export, rotation, retention and health

- ID: P8-2-B2
- Phase: 8
- Owner: `security-engineer` (exporter/health) + `architecture-engineer` (wiring)
- Depends on: P8-2 review (B2)
- Status: in_progress
- Output: `logs/audit-YYYY-MM-DD.jsonl` exporter, rotation/fsync/retention/ACL and
  `AuditHealth`.

## Defect B2 (Medium-High, SR-33/TM-92)

`security.audit_retention_days` and `audit_export_batch` are unused;
`logs/audit-YYYY-MM-DD.jsonl` daily rotation, fsync, ≥30 d retention, owner-only ACL,
startup writable check and `AuditHealth` are not implemented. DB tier-1 `audit_logs`
is append-only and permanent.

## Owned paths

- `src/unsloth_remote/security/audit.py`
- `tests/unit/security/**`, `tests/integration/security/**`
- `docs/SECURITY.md` (export/retention rule only)

Do not edit lifecycle/mcp/telegram/media, other docs, pyproject or `.opencode`.
Report the lifecycle wiring seam needed.

## Requirements

1. Export pending `audit_logs` rows to `security.audit_dir/audit-YYYY-MM-DD.jsonl`
   in bounded batches (`security.audit_export_batch`), append-only, one JSON object
   per row, `fsync` on rotate/close, deterministic ordering, no duplicate export.
2. Daily rotation by UTC date; retention `security.audit_retention_days` (≥30) deletes
   only whole expired files, never the current one; owner-only ACL on created files
   (POSIX mode/Windows ACL helper already used for secrets); startup writable/ACL
   check fails closed or degrades with a clear health state.
3. `AuditHealth` snapshot: dir path-free status, writable, last export, backlog,
   last error code (no body/secret). No blocking on the hot path; exporter can be a
   background task with bounded queue/retry.
4. Exported rows preserve the frozen audit fields and append-only semantics; no
   secret/token/body/path. DB `exported_at` (or equivalent) must not violate the
   append-only trigger design; use the documented export-once mechanism if present.
5. Tests: batch export, daily rotation, retention, ACL, unwritable dir, backlog,
   idempotent rerun/no duplicate, failure recovery, no secret in file. No real
   credentials.
6. Report the exact `Runtime`/lifecycle start/stop seam needed for wiring.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/security tests/integration/security -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/security tests/unit/security tests/integration/security
.\.venv\Scripts\python.exe -m ruff format --check <same>
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/security
```

## Acceptance criteria

- [ ] Bounded daily JSONL export with fsync/rotation/retention/ACL.
- [ ] `AuditHealth` and startup writable check; no hot-path blocking.
- [ ] Idempotent/no duplicates; failure recovery; no secret in export.
- [ ] Tests/ruff/format/mypy green; lifecycle seam reported.
