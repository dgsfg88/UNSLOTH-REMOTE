# Integration Record — Unsloth Studio

Version: **v0 (P1-1)** · Date: **2026-12-12** · Owner: `architecture-engineer`
(jointly owned with `unsloth-integration-engineer` for `docs/STUDIO_API.md` and
`docs/MCP_TOOLS.md`).

This file records **only verified facts** about the installed Unsloth Studio and
the exact gaps still open. Every row cites the probe or source that supports it.
Anything not verified is marked `UNVERIFIED` with the next test. Full evidence
tables: `docs/progress/P1-1_STUDIO_ENVIRONMENT.md`.

> **Revision 2 (MCP-first).** The primary MCP direction is now **upstream**:
> Studio agents call Unsloth Remote's gateway to notify/ask/approve on Telegram.
> The `/mcp/` material below is retained as optional reference (Studio as an MCP
> server); it is no longer a critical dependency. See ADR-002 and
> `docs/REQUIREMENTS_REVISED.md`.

## 1. Version matrix (verified 2026-12-12)

| Component | Installed | Source of truth |
| --- | --- | --- |
| Unsloth Studio app | **v0.1.933-beta** | authenticated `GET /api/health` → `studio_version`; `GET /v1/unsloth/capabilities` |
| `unsloth` package | **2026.12.7** | `importlib.metadata`; `/api/health` → `version`; `/api/system/hardware` |
| `unsloth_zoo` | 2026.12.6 | `importlib.metadata` |
| `unsloth-studio-i8gemm` | 1.0.0 | `importlib.metadata` |
| Studio distribution name | none (`studio/` + `unsloth_cli/` in site-packages) | `importlib.metadata` scan; `unsloth-studio` not found |
| Install source / state | pypi, up to date | `GET /api/studio/install-source`, `/api/studio/update-status` |
| Python | 3.13.15 (venv over uv 0.13.5 CPython) | `sys.version`; `pyvenv.cfg` |
| FastAPI / Uvicorn | 0.141.1 / 0.52.1 | `importlib.metadata` |
| MCP SDK / FastMCP | `mcp` 2.3.0 / `fastmcp` 4.2.9 | `importlib.metadata`; `serverInfo.version` on `/mcp/decisions/` |
| Torch / Transformers / TRL / PEFT | 2.11.0+cu130 / 5.5.4 / 0.23.1 / 0.18.1 | `importlib.metadata`; `/api/system/hardware` |
| CUDA | 13.0 (backend `cuda`) | `/api/system/hardware` |
| llama.cpp build | `b13146` | `/v1/status` |
| OS / GPU | Windows 11 Pro 10.0.26300 · RTX 4050 Laptop 6 GB, driver 581.57 | `Get-CimInstance`; `nvidia-smi`; `/api/system` |
| OpenAPI schema | 1,400,206 B · 700 paths · sha256 `56a77e30…ed91c2` | `GET /openapi.json` (public) |

## 2. Environment facts — pass / fail against the brief

| Brief constraint | State | Evidence |
| --- | --- | --- |
| Studio already installed locally | **PASS** | install root `%USERPROFILE%\.unsloth\studio`; pypi install |
| No modification of Studio internals required | **PASS** | everything used is HTTP + in-package docs |
| Local service reachable on loopback | **PASS** | `127.0.0.1:8888`, `[::1]:8888` |
| No public bind / no tunnel | **PASS** | no `0.0.0.0`/`::`; `cloudflare_url:null`; `secure:false` |
| Machine-usable credential exists | **PASS** | full-access `sk-unsloth-…` keys; Bearer + `X-API-Key` |
| Chat path (OpenAI-compatible) | **UNVERIFIED** (declared + auth-gated) | `/v1/chat/completions` in OpenAPI; not exercised in P1-1 |
| Streaming | **UNVERIFIED** | `ChatCompletionRequest.stream` → SSE; `/v1/generate/stream` |
| Training/job status readable | **PASS** | `/api/train/status`, `/v1/fine_tuning/jobs`, `/api/train/runs` |
| Model load/unload controllable | **UNVERIFIED** | routes declared; mutation not executed |
| GPU/system status readable | **PASS** | `/api/system`, `/api/system/hardware`, `/api/system/gpu-visibility`, `/api/train/hardware` |
| MCP server available | **UNAVAILABLE (off)** — optional downstream only | `POST /mcp/` → 404 + "MCP is off" hint |
| Decisions MCP available | **PASS** | `POST /mcp/decisions/` initialize → 200 |
| No arbitrary shell from Telegram | n/a (design rule) | — |

## 3. Interface contract inputs for the bridge

These are the facts the client code in `src/unsloth_remote/studio/**` may rely on
**now**; anything else needs P1-2/P1-3 evidence first.

| Contract item | Value |
| --- | --- |
| Base URL | `http://127.0.0.1:8888` (configurable; must stay loopback in our defaults) |
| Auth header | `Authorization: Bearer sk-unsloth-…` (or `X-API-Key`; Bearer preferred) |
| Credential source | owner-created key in **Settings → API**, injected as a secret; **never** read `auth.db` (ADR-001) |
| Public routes (no credential) | `GET /`, `/api/health`, `/api/liveness`, `/api/auth/status`, `/api/auth/identity?nonce=`, `/docs`, `/openapi.json` |
| Unauthenticated `/v1/*` error | `401` `{"error":{"message":"Not authenticated","type":"authentication_error","param":null,"code":null}}` + `www-authenticate: Bearer` |
| Unauthenticated `/api/*` error | `401` `{"detail":"Not authenticated"}` |
| Liveness probe | `GET /api/health` → `200` (budget: <100 ms) |
| Loaded-model probe | `GET /api/inference/loaded-models` → `{"object":"list","data":[…]}` (37 ms) |
| Catalog | `GET /v1/models` — **cold call can take minutes**; budget ≥ 180 s or warm in background |
| Model state detail | `GET /v1/status` → `loaded[]`, `active_model`, `load_in_flight`, `is_vision`, `is_audio` |
| Capability banner | `GET /v1/unsloth/capabilities` → `protocol_version:1`, `capabilities.tools:true` |
| MCP endpoint | `http://127.0.0.1:8888/mcp/` (trailing slash, streamable HTTP), **off until the owner enables it** |
| MCP auth | full-access API key only; no OAuth; foreign `Origin` → 403; body >4 MiB → 413 |
| Decisions MCP | `http://127.0.0.1:8888/mcp/decisions/`, same Bearer gate, currently enabled |
| Version pinning | none — capabilities must be probed at startup (`/api/health`, `/v1/unsloth/capabilities`, `/api/system/hardware`) |

## 4. Documented limitations that shape our design

1. **MCP is opt-in.** Default `404` on `/mcp/`. Enabling: Settings → Agents →
   *Allow agent connections*, or `UNSLOTH_STUDIO_ENABLE_MCP=1` at launch. Our
   product must function without MCP and report the state honestly.
2. **An API key cannot unload a chat model loaded from a local folder**
   (`studio/MCP.md` §Known limits). Model lifecycle control is therefore
   *partially* available; do not promise "unload everything" in the UI.
3. **Cold catalog scan is minutes.** `/v1/models` scans model folders before
   answering; use `/api/inference/loaded-models` for anything latency-sensitive.
4. **One Data Recipe job at a time**; recipe job ids are not account-scoped, so
   anyone with a key who knows an id can read that job's status.
5. **No TLS** on the default launch; the API is plain HTTP on loopback.
6. **Keyless access is off** and would not cover MCP anyway.

## 5. Open questions (owners and exact next tests)

| ID | Question | Owner | Next test |
| --- | --- | --- | --- |
| I-1 | Exact request/response/status/timeout matrix for `/v1` + `/api` | P1-2 (integration) | Enumerate `GET /openapi.json` (public, sha256 above), then exercise read-only routes with a key; publish `docs/STUDIO_API.md` |
| I-2 | Chat + streaming semantics (SSE framing, `[DONE]`, cancel) | P1-2 → P4-3 | One minimal completion, one `stream:true`; record first-token latency and cancel behaviour |
| I-3 | Cold/warm timings for every catalog route (`/v1/models`, `/api/models/list`, `/api/models/local`, `/api/models/cached-models`) | P1-2 | Time each cold then warm; compare ids |
| I-4 | Load/unload semantics incl. locally-loaded-model restriction | P1-2 → P4-2 | Load one listed model, verify `/v1/status`, unload, capture the documented failure for local-folder models |
| I-5 | **Full Studio MCP tool list + JSON schemas** | P1-3 (blocked) | Owner enables agent connections (or restarts with `UNSLOTH_STUDIO_ENABLE_MCP=1`); `initialize` → `tools/list` (paginate) → `prompts/list`; diff against `studio/MCP.md` |
| I-6 | Decisions MCP tool list | P1-3 | `tools/list` on `/mcp/decisions/` |
| I-7 | Vision pipeline availability | P4-2/P5-4 | Load a vision-capable model; `GET /v1/status.is_vision`, `GET /api/models/check-vision/{model}` |
| I-8 | GPU-busy / retry contract across chat, load, training | P4-6 | Drive two GPU operations concurrently; record status codes and `retry_after` hints |
| I-9 | Upstream docs vs installed version drift | P1-2/P1-3 | Compare `unsloth.ai` docs and the upstream repo tag matching `v0.1.933-beta` / `unsloth 2026.12.7` against §3; record differences |

## 6. Evidence index

- Full probe log, ACLs, process/port evidence, timings:
  `docs/progress/P1-1_STUDIO_ENVIRONMENT.md`
- Decisions taken: `docs/decisions/ADR-001-local-integration-surface.md`
- In-install documentation (authoritative for this version):
  `…\studio\unsloth_studio\Lib\site-packages\studio\MCP.md`
- Machine-readable surface: `http://127.0.0.1:8888/openapi.json` (public)
