# Task P7-4b — Gateway registration helper for Studio

- ID: P7-4b
- Phase: 7
- Owner: `devops-engineer`
- Depends on: P4-8 (gateway), P7-4a/P7-4c (runtime), P1-3 (Studio MCP client behaviour)
- Status: in_progress
- Output: `scripts/register_studio_gateway.py`, tests, installation docs.

## Goal

Provide a safe, documented way to register/update/remove the loopback gateway in
Studio as an external MCP server using the owner API key, without ever printing or
logging a secret. Live verification against a real Studio remains an owner-run step
when credentials are available; this task delivers the tool, offline tests and docs.

## Owned paths

- `scripts/register_studio_gateway.py` (new)
- `tests/unit/devops/**` (new test directory)
- `docs/INSTALLATION.md` (§6 registration; and readiness wording only where stale)
- `docs/CONFIGURATION.md` (only if a registration command note is needed)

Do not edit `src/**`, other docs, pyproject or `.opencode`.

## Verified Studio contract (docs/MCP_TOOLS.md §2, docs/STUDIO_API.md)

- `GET /api/mcp/servers/` — list (bearer owner API key; returns headers, never print).
- `POST /api/mcp/servers/` — create `201`, payload `{display_name, url, headers,
  is_enabled}`; no probe at creation.
- `PUT /api/mcp/servers/{server_id}` — edit; header update rotates credentials and
  evicts Studio's tool cache/sessions.
- `DELETE /api/mcp/servers/{server_id}` — remove.
- Optional `POST /api/mcp/servers/{server_id}/refresh` — probes/discovery, **8 s**
  budget; failure has a 60 s cool-off.
- URL to register: `http://127.0.0.1:{gateway.port}/mcp` (literal `127.0.0.1`, no
  trailing slash, no `/sse`); header `Authorization: Bearer <gateway token>`;
  `display_name` `Unsloth Remote`; `is_enabled: true`.

## Requirements

1. **Script** `scripts/register_studio_gateway.py` (run with the project venv):
   - Load settings through the existing config/secret-provider path (same as
     `main`/`Runtime`), so `studio.base_url`, `gateway.port`, `studio.api_key` and
     `gateway.token` come from the validated settings and secret file/env. If config
     or secrets are missing/invalid, print only the error code/field (never a value)
     and exit 2.
   - Subcommands/flags: default/`--register` (idempotent: find an existing server by
     display_name + URL; POST when absent, PUT when present and headers/enabled
     differ; print only server id/outcome), `--status` (list matching server id/url/
     enabled; never headers), `--remove`, optional `--refresh` after register (8 s
     timeout; print tool count/names only, failure is a warning not a crash).
   - `httpx` with explicit timeouts and bounded retries (no retry storm); bearer API
     key only in the request header; loopback Studio enforced by config; URL built
     from `127.0.0.1` + configured gateway port + `/mcp`.
   - Output/errors never contain the API key, gateway token, Authorization header or
     response bodies. Exit codes: 0 success, 1 Studio/network/HTTP failure, 2 config.
   - No shell execution beyond Python itself; no subprocess.
2. **Tests** `tests/unit/devops/` using `httpx.MockTransport` fake Studio: create when
   missing; idempotent no-op when matching; update when header/enabled differs;
   remove; status; `--refresh` success and failure; HTTP 401/409/500 mapping; timeout;
   config/secret failure exits 2 with no secret in output; assert tokens never appear
   in stdout/stderr/caplogs. No live Studio or real credentials.
3. **Docs** `docs/INSTALLATION.md` §6: replace the "preparatory/not yet" wording with
   the actual state (gateway implemented; register via the script or the Studio UI),
   include exact commands for Windows/Linux, the UI fields, the 8 s refresh/cool-off
   note, and state clearly that a real Studio chat call is verified in P7-5/owner run.
   Do not promise capabilities not implemented.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/devops -q
.\.venv\Scripts\python.exe -m ruff check scripts/register_studio_gateway.py tests/unit/devops
.\.venv\Scripts\python.exe -m ruff format --check scripts/register_studio_gateway.py tests/unit/devops
.\.venv\Scripts\python.exe scripts/register_studio_gateway.py --help
```

## Acceptance criteria

- [ ] Idempotent register/status/remove script using validated config + secrets.
- [ ] No secret ever printed or logged; bounded timeouts/retries.
- [ ] Offline tests green with fake Studio transport.
- [ ] INSTALLATION §6 matches reality and documents manual UI path and script.
- [ ] ruff/format green; no file outside owned paths changed.
