# Task P7-8 — Seventh tool `send_workspace_file`

- ID: P7-8
- Phase: 7 (workspace ingress)
- Owner: `unsloth-integration-engineer`
- Depends on: P7-7d C1/C2/C5, P5-10, P8-2-B1b (audit sink), ADR-004 accepted
- Status: in_progress
- Output: `mcp` tool/catalog/services + tests + `docs/MCP_TOOLS.md`.

## Contract

`send_workspace_file(path, caption?, kind?)` — see `INTERFACES.md` §3.7.7/ADR-004.
Agent passes a full path (absolute, or relative with exactly one usable root); server
ingests under configured roots and sends the artifact. 7th tool, sharing
`gateway.rate_limits.send_file` and `gateway.send_file_budget_s`.

## Owned paths

- `src/unsloth_remote/mcp/**`
- `tests/unit/mcp/**`, `tests/integration/mcp/**`, `tests/e2e/mcp/**`
- `docs/MCP_TOOLS.md`

Do not edit config/media/lifecycle/security/other docs/pyproject/.opencode.

## Requirements (including conditions)

1 Add `WorkspaceIngressPort` structural in `mcp/services.py` (`async ingest(path,...)
   -> MediaRecord`) and a `workspace` field in `GatewayServices`.
2 Catalog: 7th tool name/schema/description; get_status/healthz/discovery count 7;
   update all six→seven expectations; `send_file` description points to
   `send_workspace_file` for local files.
3 Handler:
   - validate args before any FS (`path` 1..4096, caption ≤1000, kind enum);
   - caption sanitise/sentinel/secret-scan **before** ingest; no path in errors/logs;
   - call `workspace.ingest(path)` then `services.artifact.send(record.artifact_id,
     owner, caption, deadline)`;
   - share the `send_file` 10/min bucket; add a bounded workspace-ingest semaphore
     (C6) or document/test an equivalent memory bound;
   - on ingest failure map the 12 codes with exact model message, `retryable`,
     `retry_after_s`, `next_action`, `structuredContent.error` (not top-level extras);
   - on egress failure include `artifact_id` + sha/size and tell the agent to retry
     `send_file(artifact_id=...)` once; never re-ingest in the tool;
   - audit fields: tool, args_digest, artifact_id, sha256, size_bytes, outcome/error;
     never path/filename/bytes (C4).
4 Tests: every error code and envelope shape, zero FS on schema failure, caption
   secret scan, rate-limit share, artifact_id on egress failure, no path/log leak,
   audit fields, discovery 7 tools, e2e send of a real PNG via real store/egress.
5 `docs/MCP_TOOLS.md`: 7-tool catalogue, path/roots rules, error table, artifact_id
   retry, no arbitrary path, shared limits.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/mcp tests/integration/mcp -q
.\.venv\Scripts\python.exe -m pytest tests/e2e/mcp -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/mcp tests/unit/mcp tests/integration/mcp tests/e2e/mcp
.\.venv\Scripts\python.exe -m ruff format --check <same>
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/mcp
```
