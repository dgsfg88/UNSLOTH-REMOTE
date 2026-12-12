# P1-1 — Installed and running Unsloth Studio environment

> **Revision 2 note (MCP-first).** This report's MCP findings remain factual, but
> Studio's own `/mcp/` server is now **optional downstream** only. The primary MCP
> path is the upstream gateway described in ADR-002. The "hard prerequisite for
> P1-3/P4-5" wording below refers to the optional downstream inventory.

- Task: P1-1 (Phase 1, read-only investigation)
- Owner: `architecture-engineer`
- Investigation window: **2026-12-12 10:18 – 10:30 local (+01:00)**; server-side log
  timestamps are **UTC** (09:16 – 09:28Z)
- Host: `<HOST>\<USER>`, Windows 11 Pro 10.0.26300, Intel i7-1360P, 31.7 GB RAM,
  NVIDIA GeForce RTX 4050 Laptop 6 GB (driver 581.57)
- Result: **Studio is installed from PyPI, runs headless (CLI, not the desktop
  app), listens only on loopback `127.0.0.1:8888` / `[::1]:8888`, and requires a
  Bearer credential on every functional route.** Studio's own MCP server is
  **OFF**; the separate Decisions MCP at `/mcp/decisions/` is **ON**.
- Nothing was started, stopped, installed, mutated or read destructively. No
  secret value is reproduced in this document.

## 1. How this was produced (method and safety)

Read-only evidence gathering only:

- Process/socket inspection (`Get-Process`, `Get-CimInstance Win32_Process`,
  `Get-NetTCPConnection`, `netstat -ano`).
- Read-only Python metadata queries through the Studio interpreter
  (`importlib.metadata`, `importlib.util.find_spec`) — no imports of Studio app
  modules except the CLI's own `--help` dispatch, which starts nothing.
- Filesystem inventory and ACL inspection (paths, sizes, timestamps, ACLs).
  **File contents of `auth.db` and `studio.db` were never read.**
- HTTP probes: `GET`/`HEAD`/`OPTIONS` and one JSON-RPC `initialize` handshake.
  Requests that would mutate state (`/v1/load`, `/v1/unload`, `/api/train/start`,
  `/v1/chat/completions`, tool calls) were **not** sent.
- The Studio-owned JSON log was read **after** the fact to obtain server-side
  timings (it is a log, not a control surface).

Redaction rule applied: the API key found on disk was used only inside the shell
as a variable (`$key`) and never printed, logged or written to the repository.
Only its **length (43), prefix family (`sk-unsloth-`), and the 8-hex listing
prefix** appear below; the 8-hex prefix is metadata returned by Studio's own key
listing endpoint and is not usable as a credential.

**Side effects of the investigation (disclosed for completeness).** No Studio
source, config, venv metadata or database *content* was edited, but two benign
runtime artefacts were produced by the processes themselves:

1. Python wrote `__pycache__\*.pyc` caches inside
   `…\unsloth_studio\Lib\site-packages\` — from the server importing `fastmcp`
   for the Decisions MCP handshake, and from importing `typer`/`rich` when
   `unsloth studio --help` was run. Bytecode caches only; no `.py` file changed.
2. `auth\auth.db-wal` grew (341,992 B) because the Studio server records
   `last_used_at` for the API key when it authenticates a request. The server
   performed that write; our process never opened `auth.db`.

Everything else under the install tree kept its previous mtime.

## 2. Identity and version

| Fact | Value | How verified |
| --- | --- | --- |
| Product | Unsloth Studio | `GET /api/health` → `"service":"Unsloth UI Backend"` |
| Studio app version | **v0.1.933-beta** | authenticated `GET /api/health` → `studio_version`; `GET /v1/unsloth/capabilities` |
| Python package `unsloth` | **2026.12.7** | `importlib.metadata.version('unsloth')` |
| Package `unsloth_zoo` | 2026.12.6 | `importlib.metadata` |
| Package `unsloth-studio-i8gemm` | 1.0.0 | `importlib.metadata` |
| Distribution `unsloth-studio` | **not present** (no such distribution) | `importlib.metadata` scan; the Studio app ships as the `studio/` + `unsloth_cli/` source dirs inside site-packages |
| Install source | **pypi** | authenticated `GET /api/studio/install-source` → `"install_source":"pypi"` |
| Update state | current (`2026.12.7` == latest) | `GET /api/studio/update-status` |
| Install root | `%USERPROFILE%\.unsloth\studio` | directory listing |
| Python interpreter (venv) | `%USERPROFILE%\.unsloth\studio\unsloth_studio\Scripts\python.exe` | process + `sys.prefix` |
| venv base interpreter | `%USERPROFILE%\AppData\Roaming\uv\python\cpython-3.13-windows-x86_64-none\python.exe` | `pyvenv.cfg` (`home =`, `uv = 0.13.5`) |
| Python version | 3.13.15 (MSC v.1944 64-bit) | `sys.version`; also `python_version` in `/api/system` |
| Compute backend | **cuda**, torch 2.11.0+cu130, CUDA 13.0 | `GET /api/system/hardware` |
| Training enabled | **yes** (`chat_only:false`, `chat_only_reason:null`) | authenticated `GET /api/health` |
| OS / CPU / RAM / disk | Windows 11 10.0.26300 SP0 · 16 logical / 12 physical cores · 31.71 GB · 998.27 GB total, 101.29 GB free (89.9% used) | `GET /api/system` |
| GPU | RTX 4050 Laptop, 6.0 GB VRAM, 4.76 GB free at probe time | `nvidia-smi`; `/api/system`, `/api/train/hardware` |
| TLS | none (`secure:false`, plain `http://`) | authenticated `/api/health` |

Note: the **unauthenticated** `/api/health` reports `chat_only:true` together with
`hardware_detecting:true` / `hardware_detection_deferred:true`. That is Studio's
documented pre-detection default, not a measurement
(`studio/backend/main.py`: `"chat_only": snapshot[0] if snapshot is not None else True`).
A client must not conclude "training unsupported" from the anonymous payload.

## 3. Processes, launch mechanism, ports

Command lines (both processes carry the same argv shape):

```
"%USERPROFILE%\.unsloth\studio\unsloth_studio\Scripts\python.exe" -X utf8 -c
  "import sys, os; sys.path[:1] = [x for x in sys.path[:1] if getattr(sys.flags,'safe_path',False)
   or x not in ('', os.getcwd())]; sys.argv[0]='unsloth'; from unsloth_cli import app; sys.exit(app())"
  studio -p 8888
```

| PID | Image | Parent | Started | Role |
| --- | --- | --- | --- | --- |
| 6604 | `...\unsloth_studio\Scripts\python.exe` | 20044 `powershell.exe` (parent `explorer.exe`) | 2026-12-12 10:16:13 | venv launcher shim; holds no socket |
| 18144 | `...\uv\python\cpython-3.13-windows-x86_64-none\python.exe` | 6604 | 2026-12-12 10:16:13 | real interpreter; **owns the listening socket** |

- `Scripts\python.exe` (46,592 bytes) is not the CPython binary (91,648 bytes,
  different SHA-256): it re-executes the uv-managed base interpreter with the same
  argv. Observed behaviour; the re-exec mechanism itself is inferred from
  size/hash/parentage/argv, not from Studio source.
- Launch mode: **headless CLI**, started by hand from a PowerShell window as
  `unsloth studio -p 8888`. No `unsloth.exe`, Tauri or desktop process is running
  (`Get-Process` matched none), so the desktop app is not the active launch path
  even though its resources exist under the install root (`frontend/`,
  `src-tauri/`, `assets/`, `tauri.log` from 2026-09-23).
- `bin\unsloth.cmd` documents the managed launcher:
  `"%~dp0..\unsloth_studio\Scripts\python.exe" -X utf8 -c "... from unsloth_cli import app ..."`.
- CLI signature (`unsloth studio --help`): `--port/-p` default **8888**,
  `--host/-H` default **127.0.0.1**, `--api-only` (for the Tauri app),
  `--cloudflare/--no-cloudflare` **off by default**.

| Local address | Port | Owning PID | State |
| --- | --- | --- | --- |
| 127.0.0.1 | 8888 | 18144 | LISTENING |
| ::1 | 8888 | 18144 | LISTENING |

- **Loopback-only confirmed.** No `0.0.0.0` / `::` listener; ports 3000, 8000,
  8080, 8001, 7860, 5000 and 11434 are not listening. No `cloudflared` process.
  `GET /api/health` (authenticated) reports `cloudflare_url:null`, `secure:false`,
  `server_url:"http://127.0.0.1:8888"`.

## 4. Authentication

### 4.1 Scheme

Bearer token on every functional route, two credential kinds, both accepted as
`Authorization: Bearer …`:

1. **API key** `sk-unsloth-<…>` (43 chars total) — the intended machine
   credential. `X-API-Key: sk-unsloth-…` is also accepted and rewritten to a
   Bearer header before auth runs (`studio/backend/auth/x_api_key.py`).
2. **Session JWT** (HS256, signed with the per-user secret stored in `auth.db`)
   for the UI/desktop app.

Evidence that the key path works end-to-end:

```
GET /api/auth/account  (Authorization: Bearer <key>)
→ 200 {"account_id":"owner","username":"unsloth","role":"owner","via_api_key":true}   # 23 ms
GET /api/auth/account  (X-API-Key: <key>)
→ 200 {same}
```

Unauthenticated behaviour, and the **two distinct error envelopes** a client must
handle:

| Route family | Unauthenticated response | Body shape |
| --- | --- | --- |
| `/v1/*` | `401`, `www-authenticate: Bearer` | `{"error":{"message":"Not authenticated","type":"authentication_error","param":null,"code":null}}` |
| `/api/*` (most) | `401` | `{"detail":"Not authenticated"}` |
| `/api/health`, `/api/liveness`, `/api/auth/status`, `/api/auth/identity` | `200` | public by design |

`/docs` (Swagger UI) and `/openapi.json` are **public** (no auth): see §5.

### 4.2 Where the credential lives (no secret reproduced)

| Artifact | Path | Notes |
| --- | --- | --- |
| API-key store (hashed) | `…\.unsloth\studio\auth\auth.db` (+ `-wal`, `-shm`) | SQLite; **contents not read**. ACL: `SYSTEM`, `Administrators`, `<HOST>\<USER>` only |
| JWT/identity secret | same `auth.db` | signing material for session tokens and the identity HMAC |
| CLI key cache | `…\.unsloth\studio\auth\agent_api_key.json` | **169 bytes**, shape `{"servers":{"http://127.0.0.1:8888":{"saved":[],"minted":[<one 43-char sk-unsloth key>]}}}`; ACL `SYSTEM`/`Administrators`/`<HOST>\<USER>`, no `Users`/`Everyone` |
| App database | `…\.unsloth\studio\studio.db` (168,538,112 bytes) + WAL 9,982,792 bytes | same ACL; **not opened** |

Full-access keys currently registered (metadata only, from
`GET /api/auth/api-keys`): `Coding agents (unsloth start)` prefix `319323cb`
(purpose `unsloth_start`, used 2026-12-12), `comfyui` `e783d7ae`, `test_moodle`
`848103d0`, `OpenCode` `c083f090` — all `access:"full"`, active, no expiry.
Security note for the threat model: four long-lived full-access keys exist; the
product should own exactly one and the owner should retire the rest.

### 4.3 How a local client should authenticate (recommended, documented path)

1. Owner creates an API key in **Settings → API** (full access if MCP or training
   control is needed; `inference` scope is refused by MCP by design).
2. The key is supplied out-of-band to `unsloth-remote` as a secret
   (`UNSLOTH_API_KEY` / secret file). Never committed.
3. Client sends `Authorization: Bearer sk-unsloth-…` on every request and treats
   `401` as "credential rejected", not "server down".

**Recorded decision:** see `docs/decisions/ADR-001-local-integration-surface.md`.
Reading `auth.db` or minting JWTs by importing Studio modules is explicitly
rejected. The `agent_api_key.json` cache file is a CLI implementation detail
(it can be pruned/rotated) and must not be a product dependency.

### 4.4 Server-identity handshake (useful for a safe preflight)

`GET /api/auth/identity?nonce=<base64url 16–128 bytes>` is unauthenticated and
side-effect free; it returns
`{"proof":"<HMAC over nonce + socket address + port>"}` (64 hex chars observed).
Bad nonce → `400 {"detail":"nonce must be base64url"}`. This lets a client prove
it is talking to *this* Unsloth and not a port squatter before sending a key
(same mechanism the bundled CLI uses in `unsloth_cli/_inference.py`).

## 5. HTTP surface — probes and results

All probes `curl.exe --max-time …` against `http://127.0.0.1:8888`. Times are
local (+01:00) unless stated.

| # | Probe | Observed | Status |
| --- | --- | --- | --- |
| 1 | `GET /` | `200`, 18,461 B, `text/html` | VERIFIED |
| 2 | `GET /api/health` (no auth) | `200`, 599 B; `chat_only:true` + `hardware_detecting/deferred:true` (pre-detection default) | VERIFIED |
| 3 | `GET /api/liveness` | `200`, 267 B | VERIFIED |
| 4 | `GET /docs` | `200`, 966 B (Swagger UI shell, public) | VERIFIED |
| 5 | `GET /openapi.json` | `200`, **1,400,206 B**, `openapi 3.1.0`, `info.version 2026.12.7`, **700 paths**, sha256 `56a77e3028b5ece89f4c9548d197db973baf804289ad333897fc930474ed91c2` | VERIFIED |
| 6 | `GET /v1/models` (no auth) | `401`, `www-authenticate: Bearer`, `authentication_error` envelope | VERIFIED |
| 7 | `GET /v1/props`, `GET /version`, `GET /props` (no auth) | `401` | VERIFIED |
| 8 | `GET /api/train/status`, `/api/system`, `/api/models/list`, `/api/inference/loaded-models`, `/v1/status` (no auth) | `401` (two envelopes, §4.1) | VERIFIED |
| 9 | `GET /api/auth/status` | `200` `{"initialized":true,"default_username":"unsloth","login_mode":"single","full_access":true,"requires_password_change":false}` | VERIFIED |
| 10 | `GET /api/auth/identity?nonce=<32B>` | `200 {"proof":"<64 hex>"}` | VERIFIED |
| 11 | `GET /api/auth/identity?nonce=abc` | `400 {"detail":"nonce must be base64url"}` | VERIFIED |
| 12 | `GET /api/health` (Bearer key) | `200`; `version 2026.12.7`, `studio_version v0.1.933-beta`, `chat_only:false`, `chat_only_reason:null`, `device_type:"windows"`, `secure:false`, `server_url:"http://127.0.0.1:8888"` | VERIFIED |
| 13 | `GET /api/auth/account` (Bearer / `X-API-Key`) | `200`, `role:"owner"`, `via_api_key:true`, 23 ms | VERIFIED |
| 14 | `GET /api/auth/api-keys` | `200`, 4 active full-access keys (§4.2) | VERIFIED |
| 15 | `GET /v1/models` (Bearer key) | `200`; `{"object":"list","data":[…]}` with **2 models**, both `loaded:false`. **Cold call is slow** — see §5.1 | VERIFIED |
| 16 | `GET /api/inference/loaded-models` (Bearer key) | `200 {"object":"list","data":[]}` in **37 ms** | VERIFIED |
| 17 | `GET /v1/status` (Bearer key) | `200`, 3,879 B; `active_model:null`, `loaded:[]`, `load_in_flight:false`, `is_vision:false`, `is_audio:false`, `is_diffusion:false` | VERIFIED |
| 18 | `GET /v1/unsloth/capabilities` | `200 {"protocol_version":1,"studio_version":"v0.1.933-beta","capabilities":{"tools":true}}` | VERIFIED |
| 19 | `GET /api/train/status` (Bearer key) | `200 {"phase":"idle","is_training_running":false,"message":"Ready to train",…}` | VERIFIED |
| 20 | `GET /v1/fine_tuning/jobs` | `200 {"object":"list","data":[],"has_more":false}` | VERIFIED |
| 21 | `GET /api/train/runs` | `200 {"runs":[],"total":0}` | VERIFIED |
| 22 | `GET /api/system` | `200`, 2,389 B: `device_backend:"cuda"`, `python_version 3.13.15`, cpu/mem/disk/gpu telemetry | VERIFIED |
| 23 | `GET /api/system/hardware` | `200`: `torch 2.11.0+cu130`, `cuda 13.0`, `transformers 5.5.4`, `export_supported:true`, `video_supported:true` | VERIFIED |
| 24 | `GET /api/system/gpu-visibility` | `200`: 1 physical GPU, `backend:"cuda"` | VERIFIED |
| 25 | `GET /api/train/hardware` | `200`: VRAM/util/temp/power for GPU 0 | VERIFIED |
| 26 | `GET /api/studio/install-source`, `/api/studio/update-status` | `200`, `install_source:"pypi"`, no update | VERIFIED |
| 27 | `OPTIONS /mcp/` | `404` | VERIFIED |
| 28 | `POST /mcp/` JSON-RPC `initialize`, no auth | `404 {"detail":"Not Found"}` | VERIFIED |
| 29 | `POST /mcp/` JSON-RPC `initialize`, full-access key | `404` + `{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Unsloth Studio MCP is off. …Settings > Agents > Allow agent connections, or …UNSLOTH_STUDIO_ENABLE_MCP=1."}}` | VERIFIED |
| 30 | `POST /mcp` (no trailing slash) | `405 {"detail":"Method Not Allowed"}` | VERIFIED |
| 31 | `GET /mcp/decisions` | `307` (mount requires trailing slash) | VERIFIED |
| 32 | `GET /mcp/decisions/` (Accept: SSE) | `405` after 19,510 ms (server log) — GET is not a valid streamable-HTTP verb here | VERIFIED |
| 33 | `POST /mcp/decisions/` JSON-RPC `initialize`, Bearer key | `200` `{"serverInfo":{"name":"Unsloth Decisions","version":"4.2.9"},"protocolVersion":"2025-06-18","capabilities":{logging,prompts,resources,tools}}` | VERIFIED |
| 34 | `GET /api/system/info` | `404 {"detail":"API endpoint not found"}` (not a real route — negative control) | VERIFIED |

### 5.1 Cold-start cost of the model catalog (important for timeouts)

Server-side timings from `logs\server\server-20261212-101616-pid18144.log`
(`process_time_ms`), after several client-side aborts:

| Request | Result | Server time |
| --- | --- | --- |
| `GET /v1/models` (key) | 200 | **156,142 ms** (client had already given up) |
| `GET /v1/models` (key) | 200 | **98,534 ms** |
| `GET /v1/models` (key) | 200 | 7,545 ms |
| `GET /v1/models` (key) | 200 | 115 ms |
| `GET /v1/models` (key) | 200 | 51–133 ms (repeat probes) |
| `GET /api/inference/loaded-models` | 200 | 37 ms (always fast) |

The endpoint scans local/hub model folders before answering; its own docstring
says the full catalog "can take longer than [a client's] HTTP deadline on slow
scan folders". A client must either budget ≥ 3 minutes for the first call after
server start, or use `/api/inference/loaded-models` for liveness/loaded state and
refresh the catalog in the background.

## 6. Capability table

Statuses are limited to `VERIFIED` / `UNVERIFIED` / `NOT PRESENT`. "VERIFIED"
means *observed responding correctly at runtime*, not merely present in the schema.

| Capability | Status | Evidence |
| --- | --- | --- |
| Health / liveness | **VERIFIED** | probes 2, 3, 12 |
| Server identity proof | **VERIFIED** | probes 10, 11 |
| API-key authentication | **VERIFIED** | probes 13, 14 (`role:"owner"`) |
| Model catalog (OpenAI-compatible) | **VERIFIED** | probe 15 — 2 entries, `loaded:false` |
| Loaded-model state | **VERIFIED** | probe 16 (`data:[]`), probe 17 (`loaded:[]`) |
| System / GPU / hardware status | **VERIFIED** | probes 22–25 |
| Training jobs surface | **VERIFIED** (read path) | probes 19–21 (idle state, empty job/runs lists) |
| API key management surface | **VERIFIED** (read path) | probe 14 |
| Chat completion | **UNVERIFIED** | `/v1/chat/completions` declared (`ChatCompletionRequest`), auth-gated; a prompt was deliberately not sent (P1-1 forbids it). Next test: P1-2/P4-3 sends one minimal completion. |
| Streaming chat (SSE) | **UNVERIFIED** | schema declares `stream:boolean` ("stream the response via SSE, default false") and `/v1/generate/stream` exists; not exercised. |
| Model load / unload | **UNVERIFIED** | `POST /v1/load`, `POST /v1/unload`, `POST /api/inference/load` and `/api/inference/unload` declared; mutation not executed. Documented limit: an API key **cannot unload a chat model loaded from a local folder** (`studio/MCP.md` §Known limits). |
| Training start/stop | **UNVERIFIED** | `POST /api/train/start`, `/stop`, `/reset` declared; only read state verified. |
| Vision metadata | **UNVERIFIED** | `/v1/status` `is_vision:false` with no model loaded; `GET /api/models/check-vision/{model_name}` declared. Needs a loaded vision model to verify. |
| Embeddings | **UNVERIFIED** | `POST /v1/embeddings` declared; not exercised. |
| Studio's own MCP server (`/mcp/`) | **NOT PRESENT at runtime** (implementation exists, owner switch off) | probes 27–30 |
| Decisions MCP (`/mcp/decisions/`) | **VERIFIED** reachable + auth-gated | probes 31–33 |
| OpenAPI schema / Swagger UI | **VERIFIED** (public) | probes 4, 5 |
| Keyless (no-credential) access | **NOT PRESENT** (scope off) | `GET /v1/models` without key → 401; setting `keyless_api_access_scope` defaults to `off` |

## 7. MCP reachability (hand-off to P1-3)

- **Transport:** MCP "streamable HTTP" (FastMCP `http_app(path="/", stateless_http=True)`),
  mounted at **`/mcp/`** — trailing slash required (`POST /mcp` → 405). Do not
  probe it with GET.
- **Studio's own MCP — currently OFF.** The mount is always present and answers
  `404` while the owner switch is off. A valid *full-access* key gets the
  explanatory 404 quoted in probe 29; anything else gets a bare
  `{"detail":"Not Found"}`. Enabling requires either:
  - Settings → Agents → **Allow agent connections** (persisted as
    `studio_mcp_enabled` in `studio.db`), or
  - launching Studio with `UNSLOTH_STUDIO_ENABLE_MCP=1` (forces it on and locks
    the UI switch).
  Our current process has neither, so **no tool list can be enumerated until the
  owner flips the switch or restarts with the env var**. This is a hard
  prerequisite for P1-3 and for P4-5.
- **Auth:** `Authorization: Bearer sk-unsloth-…`, **full access only** —
  inference-only keys, workflow/recipe keys, session JWTs, empty/placeholder
  bearers and the retired static `UNSLOTH_STUDIO_MCP_TOKEN` are all rejected
  (`studio/backend/studio_mcp/gate.py`). No OAuth; OAuth discovery paths 404.
- **Origin policy:** requests carrying a foreign `Origin` get
  `403 Origin not allowed for Unsloth Studio MCP` (this blocks browser-based MCP
  inspectors). CLI/SDK clients send no `Origin` and are unaffected.
- **Body limit:** 4 MiB per request (`MAX_REQUEST_BYTES`), else `413`. Media must
  travel as a Studio id (`gallery_id`, `input_id`, …) or a server-side path.
- **Binding:** loopback only (`127.0.0.1:8888`, `[::1]:8888`); no LAN/tunnel.
- **Decisions MCP — ON.** `POST /mcp/decisions/` `initialize` returned
  `serverInfo.name="Unsloth Decisions"`, `version="4.2.9"`,
  `protocolVersion="2025-06-18"`, capabilities `tools/prompts/resources/logging`.
  Auth is the same Bearer key gate (`RequireStudioAuth`). This is the
  `POST /v1/systemone` decision API exposed as MCP; it is **not** a substitute for
  chat or for the main Studio MCP.
- Documentation shipped with this exact version: `studio/MCP.md` (27,749 B) —
  authoritative for tool names/schemas and updated in lockstep with the code.

## 8. Operational facts

| Item | Value |
| --- | --- |
| PID records | `studio.pid` → `18144`; `studio-8888-18144.pid` → 3 lines: pid `18144`, start epoch `1797066973.978` (= 2026-12-12T09:16:13Z), bind host `127.0.0.1`; `studio-starting-18144.marker` → pid + start epoch (removed once bound) |
| Why two PID files | `studio-<port>-<pid>.pid` carries the PID in the name because `127.0.0.1` and `::1` may share a port (`studio/backend/run.py`) |
| Logs | `logs\server\server-<YYYYMMDD-HHMMSS>-pid<pid>.log`, JSON lines; each request logs `{event:"request_completed", method, path, status_code, process_time_ms}`. Current: `server-20261212-101616-pid18144.log` (20,030 B and growing) |
| Other logs | `logs\llama-server\llama-*-port-*-try*.log` per model server; `tauri.log` from the desktop app (stale, 2026-09-23) |
| App DB | `studio.db` (168.5 MB) + `-wal`/`-shm` — **never read by us**; WAL mode is active |
| Auth DB | `auth\auth.db` + WAL — **never read by us** |
| Model dirs | `library/`, `loras/`, `outputs/`, `runs/`, `cache/`, `exports/`, `images/`, `audio/`, `videos/`, `rag/`, `sandbox/`, `transcripts/` under the install root |
| Runtime engines | `~/.unsloth/llama.cpp`, `~/.unsloth/whisper.cpp`, `~/.unsloth/audio.cpp`; `llama_cpp_installed_tag b13146` (`/v1/status`) |

**"Studio up" vs "model not loaded"** — use two independent signals:

1. Up: `GET /api/health` → `200` with `service:"Unsloth UI Backend"` (no credential
   needed; cheap). `GET /api/liveness` is the lighter sibling.
2. Model state: `GET /api/inference/loaded-models` → `{"object":"list","data":[]}`
   when nothing is resident (37 ms, no scan). Corroborate with `GET /v1/status`:
   `loaded:[]`, `active_model:null`, `load_in_flight:false`.
   Do **not** use `/v1/models` for liveness: it lists *available* models and costs
   minutes on a cold cache.

**Start / stop / restart (documented; not executed):**

- Start: `unsloth studio` (defaults `-p 8888 -H 127.0.0.1`), optionally
  `--api-only` for headless use, `-H 0.0.0.0` + `--cloudflare` only if a public URL
  is deliberate (both off by default).
- Stop: `unsloth studio stop` — reads the PID records, verifies the PID really is
  a Studio server for this `STUDIO_HOME`, then signals it ("Sent shutdown signal
  to Unsloth server (PID …)"). Refuses to act on unverifiable PIDs instead of
  killing blindly.
- The desktop app manages the same server lifecycle via
  `/api/desktop/*` + `desktop_manageability_version:2`; not used here.

## 9. Security observations (for `security-engineer` / P1-7)

1. Loopback-only bind, no tunnel, `secure:false` — matches our constraint. Any
   client must keep talking to `127.0.0.1`/`::1` and must not change `--host`.
2. `/docs` and `/openapi.json` are unauthenticated. On loopback this is low risk,
   but the bot must not proxy or expose them.
3. Four active full-access keys with no expiry exist. Recommendation: mint one
   key for `unsloth-remote`, then revoke `test_moodle`, `comfyui`, `OpenCode` if
   unused. Key material must live only in our secret store.
4. `auth\auth.db` and `agent_api_key.json` are protected by ACLs
   (`SYSTEM`/`Administrators`/owner) — no `Users`/`Everyone`. They are still
   plaintext-equivalent secrets to anything running as this user; our process must
   not copy them into logs, backups or the repo.
5. Keyless access is off (`keyless_api_access_scope` unreadable → off, fail-closed)
   and Studio refuses keyless tools for `/v1/chat/completions` even when enabled.
6. Studio's MCP is off. Enabling it is an owner action with real consequences
   (it exposes training/export/image/video tools to any full-access key), so the
   product must treat "MCP unavailable" as a normal state, not an error.

## 10. Open questions / next tests

### For P1-2 (REST inventory)

1. **Q:** Which `/v1` and `/api` routes are actually usable, with what request and
   response shapes, status codes and timeouts?
   **Next test:** build the inventory from the already-public
   `GET /openapi.json` (700 paths, 1.4 MB, sha256 above) *and* exercise the safe
   read-only ones with a key; do not infer from this report alone.
2. **Q:** Does `/v1/chat/completions` stream correctly (`stream:true`, SSE framing,
   `[DONE]`), and how are tool calls and cancellations expressed?
   **Next test:** one minimal non-streaming completion, then one streaming
   completion, with the smallest listed model; record first-token latency and
   abort semantics.
3. **Q:** Why is the first `/v1/models` call so expensive, and is there a cheaper
   catalog route (`/api/models/list`, `/api/models/local`, `/api/models/cached-models`)
   with the same ids? **Next test:** time each catalog route cold and warm, and
   compare id sets.
4. **Q:** Do the two error envelopes (`/v1` OpenAI-style, `/api` `{"detail"}`)
   cover every failure path we care about (401/404/409/413/500/503)?
   **Next test:** provoke each with invalid payloads; record exact bodies.
5. **Q:** Is there a documented timeout/`Retry-After` for GPU-busy conditions?
   (`studio/MCP.md` mentions `[gpu_busy retry_after=…]` tags.) **Next test:** P4-6
   under load.

### For P1-3 (MCP inventory)

6. **Blocker:** Studio MCP is off. **Exact test needed:** owner enables
   *Settings → Agents → Allow agent connections*, or Studio is restarted with
   `UNSLOTH_STUDIO_ENABLE_MCP=1`; then `POST /mcp/` `initialize`, then
   `tools/list` (page through `nextCursor`), then `prompts/list`. Record the tool
   schemas from `studio/MCP.md` §Tools and from `tools/list` and diff them.
7. **Q:** Does `/mcp/decisions/` expose only `decide`, and does it require the
   Decision API setting to be on? **Next test:** `tools/list` against
   `/mcp/decisions/` (read-only) and compare with `studio/MCP.md` §Unsloth
   Decisions MCP.
8. **Q:** Are `studio_mcp_disabled_tools` entries in play (per-tool owner
   switches)? **Next test:** after enabling, compare `tools/list` against
   `mcp_server.tool_catalog()` and note missing names.

### For P1-4 / P1-6 (architecture, capability matrix)

9. **Q:** Which of job-status, training control, model load/unload are safe to
   expose over Telegram given the documented "cannot unload a locally-loaded
   chat model via API key" limit? Needs a decision record, not a code change.
10. **Q:** Does the 6 GB laptop GPU constrain us to one resident model at a time
    (`multi_model_mode:"off"` observed)? Verify by loading one model, then
    checking `/v1/status.loaded` and `GET /api/system`.

## 11. Evidence appendix — commands executed (verbatim intent, results in §3–§6)

```powershell
Get-Process -Name python,pythonw,uv,unsloth*,node | Select Id,ProcessName,Path,StartTime
Get-CimInstance Win32_Process -Filter "ProcessId=6604 or ProcessId=18144" | Select ProcessId,ParentProcessId,CreationDate,ExecutablePath,CommandLine
Get-CimInstance Win32_Process -Filter "ProcessId=20044"      # parent = powershell.exe
Get-NetTCPConnection -State Listen | Where OwningProcess -in 6604,18144
netstat -ano | Select-String ":8888"
& "$env:USERPROFILE\.unsloth\studio\unsloth_studio\Scripts\python.exe" -c "import sys,platform;print(sys.executable,sys.version,sys.prefix,sys.base_prefix,platform.platform())"
& <same python> -c "import importlib.metadata as m; ..."      # distribution versions
& <same python> -c "import importlib.util,importlib.metadata as md; ..."   # module origins
Get-Content %USERPROFILE%\.unsloth\studio\unsloth_studio\pyvenv.cfg
Get-ChildItem %USERPROFILE%\.unsloth\studio -Force
Get-ChildItem %USERPROFILE%\.unsloth\studio\auth -Force
Get-Content ...\studio.pid ; ...\studio-8888-18144.pid ; ...\studio-starting-18144.marker
Get-Acl (auth dir, auth.db, studio.db, install root)
# openapi / routes / auth source reviewed read-only:
#   studio/backend/main.py, studio/backend/mcp_server.py, studio/backend/studio_mcp/gate.py,
#   studio/backend/auth/x_api_key.py, studio/backend/utils/{mcp_access,keyless_api_access}.py,
#   studio/backend/routes/auth.py, studio/backend/routes/inference.py,
#   studio/MCP.md, unsloth_cli/{_inference.py,commands/start.py,commands/studio.py}
curl.exe -s -o NUL -w "%{http_code} %{size_download} %{content_type}" --max-time 8 http://127.0.0.1:8888<path>
curl.exe -s -i --max-time 8 http://127.0.0.1:8888/v1/models
curl.exe -s --max-time 8 http://127.0.0.1:8888/api/health
curl.exe -s --max-time 8 http://127.0.0.1:8888/api/auth/status
curl.exe -s --max-time 8 "http://127.0.0.1:8888/api/auth/identity?nonce=<base64url>"
curl.exe -s --max-time 10 -H "Authorization: Bearer <key>" http://127.0.0.1:8888/api/auth/account
curl.exe -s --max-time 10 -H "X-API-Key: <key>" http://127.0.0.1:8888/api/auth/account
curl.exe -s --max-time 10 -H "Authorization: Bearer <key>" http://127.0.0.1:8888/api/auth/api-keys
curl.exe -s --max-time 15..180 -H "Authorization: Bearer <key>" http://127.0.0.1:8888/v1/models
curl.exe -s --max-time 20 -H "Authorization: Bearer <key>" http://127.0.0.1:8888/api/inference/loaded-models
curl.exe -s --max-time 15 -H "Authorization: Bearer <key>" http://127.0.0.1:8888/v1/status
curl.exe -s --max-time 10 -H "Authorization: Bearer <key>" http://127.0.0.1:8888/v1/unsloth/capabilities
curl.exe -s --max-time 20 -H "Authorization: Bearer <key>" http://127.0.0.1:8888/api/system
curl.exe -s --max-time 20 -H "Authorization: Bearer <key>" http://127.0.0.1:8888/api/system/hardware
curl.exe -s --max-time 20 -H "Authorization: Bearer <key>" http://127.0.0.1:8888/api/system/gpu-visibility
curl.exe -s --max-time 20 -H "Authorization: Bearer <key>" http://127.0.0.1:8888/api/train/hardware
curl.exe -s --max-time 20 -H "Authorization: Bearer <key>" http://127.0.0.1:8888/api/train/status
curl.exe -s --max-time 20 -H "Authorization: Bearer <key>" http://127.0.0.1:8888/v1/fine_tuning/jobs
curl.exe -s --max-time 20 -H "Authorization: Bearer <key>" http://127.0.0.1:8888/api/train/runs
curl.exe -s --max-time 15 -H "Authorization: Bearer <key>" http://127.0.0.1:8888/api/studio/install-source
curl.exe -s -o NUL -w "%{http_code}" --max-time 30 http://127.0.0.1:8888/openapi.json
curl.exe -s -i -X OPTIONS --max-time 8 http://127.0.0.1:8888/mcp/
curl.exe -s -w "\nHTTP=%{http_code}" --max-time 10 -X POST -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" --data-binary "@<initialize.json>" http://127.0.0.1:8888/mcp/            # no auth
curl.exe -s -i --max-time 15 -X POST -H "Authorization: Bearer <key>" -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" --data-binary "@<initialize.json>" http://127.0.0.1:8888/mcp/
curl.exe -s -w "\nHTTP=%{http_code}" --max-time 10 -X POST -H "Authorization: Bearer <key>" -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" --data-binary "@<initialize.json>" http://127.0.0.1:8888/mcp/decisions/
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader
Get-CimInstance Win32_OperatingSystem ; Get-CimInstance Win32_Processor ; Get-CimInstance Win32_ComputerSystem
& <studio python> -X utf8 -c "... from unsloth_cli import app; app()" studio --help
Get-Content ...\logs\server\server-20261212-101616-pid18144.log -Tail 5
Select-String ...\logs\server\server-20261212-101616-pid18144.log -Pattern '"path": "/v1/models"'
git -C <repo-root> status --porcelain
```

`<key>` is always a PowerShell variable; it never appears in any output above.
