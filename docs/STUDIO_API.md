# Unsloth Studio — Verified HTTP API Inventory

Version: **v1 (P1-2)** · Date: **2026-12-12** · Owner: `unsloth-integration-engineer`
Companion documents: `docs/INTEGRATION.md` (v0 facts), `docs/progress/P1-1_STUDIO_ENVIRONMENT.md`
(environment), `docs/decisions/ADR-001-local-integration-surface.md` (approved surface),
`docs/MCP_TOOLS.md` (MCP inventory — P1-3, separate path).

This document is the authoritative, evidence-backed reference for the HTTP surface of the
**installed** Unsloth Studio. Every row cites a probe (appendix §10, ids `E1…E21`) or the served
`/openapi.json`. Anything not exercised at runtime is marked `UNVERIFIED` or `NOT PRESENT` with the
next test. No secret value appears in this document; the credential is always `<key>`.

> **Runtime state at the end of this task: one model is left loaded** —
> `HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive` (Q4_K_M, 33/33 layers on GPU, ~2.58 GB GPU
> weights, context 24,192). It was auto-loaded by the single controlled chat probe (§4.1) and was
> **not** unloaded, because unload is outside this task's mutation budget (see §7). See §5.6 for
> pre/post state and how the owner can release it.

---

## 1. Scope and installed surface

### 1.1 Versions (re-verified during this task)

| Component | Value | Evidence |
| --- | --- | --- |
| Studio app | **v0.1.933-beta** | `GET /api/health` (auth) `studio_version`; `GET /v1/unsloth/capabilities` (`E5`) |
| `unsloth` package / OpenAPI `info.version` | **2026.12.7** | `/api/health` `version`; `/openapi.json` (`E1`) |
| OpenAPI `info.title` | `Unsloth UI Backend` | `E1` |
| Backend | FastAPI + Uvicorn (Python 3.13.15) | `/api/system` (`E16`) |
| llama.cpp build | `b13146` | `/v1/status` (`E7`) |
| Base URL probed | `http://127.0.0.1:8888` (loopback) | all probes |
| TLS | none (`secure:false`) | `/api/health` (auth) (`E5`) |

### 1.2 OpenAPI document facts (E1)

| Fact | Value |
| --- | --- |
| Fetched | `GET /openapi.json`, public, 2026-12-12 10:37 CET |
| Size | **1,400,206 bytes** |
| SHA-256 | **`56a77e3028b5ece89f4c9548d197db973baf804289ad333897fc930474ed91c2`** |
| `openapi` | `3.1.0` |
| `info.version` | `2026.12.7` |
| Paths / operations | **700 paths / 843 operations** |
| Security schemes | one: `HTTPBearer` (`type: http`, `scheme: bearer`); **no global `security`** |
| Operation-level security | **798 ops** declare `[{ "HTTPBearer": [] }]`; **45 ops** are public (39 unique paths) |

The checksum is identical to P1-1 (`E1`), so the served schema has not drifted between tasks.

### 1.3 Path families

| Family | Unique paths | Operations | Notes |
| --- | --- | --- | --- |
| `/api/*` (app + OpenAI mirrors) | 629 | 765 | App-internal UI surface; includes `/api/inference/*` duplicates of `/v1/*` |
| `/v1/*` (OpenAI/Anthropic-compatible) | 61 | 68 | The documented client surface |
| `/p/*`, `/{full_path}` (preview/SPA) | 9 | 9 | Preview pages + SPA catch-all — not used by us |
| `/` | 1 | 1 | SPA shell (public) |
| **Total** | **700** | **843** | |

Method split: `GET` 346, `POST` 319, `PUT` 83, `DELETE` 70, `PATCH` 19, `HEAD` 6.
**491 mutating** operations (`POST/PUT/PATCH/DELETE`) vs **352 read** operations. 5 operations are
flagged `deprecated`. 28 operations mention streaming (SSE/chunked downloads).

Largest `/api` groups by operation tag (an operation may carry one tag): `inference` 172,
`settings` 140, `chat` 48, `hub` 43, `rag` 33, `training` 30, `models` 30, `data-recipe` 25,
`providers` 24, `characters` 24, `library` 22, `mcp` 19, `export` 15, `auth` 14, `system` 1 + the
five `/api/system/*` paths, `training-history` 4.

### 1.4 Public vs Bearer (E1)

`/openapi.json` and `/docs` are public. The **public operations** (no credential) that a client may
actually encounter are:

| Public operations | Why it matters to us |
| --- | --- |
| `GET /api/health`, `GET /api/liveness` | Liveness probes; no key needed |
| `GET /api/auth/status`, `GET /api/auth/identity` | Preflight / identity proof |
| `POST /api/auth/login`, `/desktop-login`, `/refresh`, `/desktop-initial-password` | Session-JWT auth — **not used** (ADR-001) |
| `GET/HEAD /api/inference/sandbox/{session_id}[/…]`, `/v1/sandbox/…` | Sandbox file serving — **public by design**; security note |
| `GET …/gallery/{id}/file-signed`, `/signed-url` (audio/image/video, RAG) | Signed-URL access — **public by design** |
| `GET/HEAD /api/library/items/{download,stream}`, `/api/hub/proxy/*`, `/api/data-recipe/jobs/{id}/download` | Public download relays (signed/opaque ids) |
| `GET /`, `GET /{full_path}`, `/p/*` | SPA + preview pages |
| `POST /p/{run}[/{checkpoint}]/v1/chat/completions`, `GET /p/…/v1/models` | Unauthenticated *preview* chat against a finished run |

**Security note for P1-7:** preview chat under `/p/*` and sandbox file serving are reachable without a
key. Our product must never proxy them and must not treat "200 without key" as a supported surface.

### 1.5 How this document was produced

- Parsed `/openapi.json` locally (temp dir, never committed) and generated a full operation table
  (`method, path, family, mutating, tags, security`).
- Probed the live server with `curl.exe` on loopback only, short timeouts, one controlled model load.
- Credential: no `UNSLOTH_API_KEY` was set, so the existing full-access key was read **inside a
  PowerShell variable** from `%USERPROFILE%\.unsloth\studio\auth\agent_api_key.json` (the one-off use
  allowed by ADR-001). It was never printed, logged, or written to disk/repo; only loopback was called.
- Nothing was installed, started, stopped, reconfigured, or read from `auth.db`/`studio.db`.

---

## 2. Authentication and common errors

### 2.1 Scheme

`Authorization: Bearer sk-unsloth-…` on every functional route. `X-API-Key` is also accepted
(P1-1); we standardise on `Authorization`. Bearer is the only security scheme in `/openapi.json`.
The credential used for verification resolved to `role:"owner"`, `via_api_key:true` (`E5`).

### 2.2 Error envelopes (both verified live, E3/E4/E18)

There are **three** concrete error shapes; a client must parse by route family, not by status alone.

| Family | Status | Content-Type | Body (verbatim shape) | Extra headers |
| --- | --- | --- | --- | --- |
| `/v1/*` | 401 | `application/json` | `{"error":{"message":"Not authenticated","type":"authentication_error","param":null,"code":null}}` | `www-authenticate: Bearer` |
| `/api/*` | 401 | `application/json` | `{"detail":"Not authenticated"}` | `www-authenticate: Bearer` |
| `/v1/*` | 400 | `application/json` | `{"error":{"message":"Invalid JSON in request body","type":"invalid_request_error","param":null,"code":null}}` | — |
| `/v1/*` (schema validation) | **400** (not 422) | `application/json` | `{"error":{"message":"messages: Field required","type":"invalid_request_error","param":"messages","code":null}}` | — |
| `/v1/*` | 404 (unknown route) | `application/json` | `{"error":{"message":"API endpoint not found","type":"not_found_error","param":null,"code":null}}` | — |
| `/v1/*` | 404 (unknown model) | `application/json` | `{"error":{"message":"The model '<id>' does not exist","type":"not_found_error","param":"id","code":"model_not_found"}}` | — |
| `/v1/*` | 405 | `application/json` | `{"error":{"message":"Method Not Allowed","type":"api_error","param":null,"code":null}}` | — |
| `/api/*` | 400 | `application/json` | `{"detail":"<reason>"}`, e.g. `"nonce must be base64url"` | — |
| `/api/*` | 404 | `application/json` | `{"detail":"API endpoint not found"}` | — |
| `/api/*` | 405 | `application/json` | `{"detail":"Method Not Allowed"}` | — |
| `/api/*` (FastAPI validation) | **422** | `application/json` | `{"detail":[{"type":"missing","loc":["query","threadId"],"msg":"Field required","input":null}]}` | — |

Consequences for `studio/api_client.py`:

1. A JSON body with a `"detail"` **string** is an app error; `"detail"` as an **array** is request
   validation; a body with `"error"` is OpenAI-style.
2. `/v1` schema violations are **400**, not 422 — retry logic must not treat 400 as retryable, and
   must not map 400 to "bad credential".
3. `401` never means "Studio is down"; `www-authenticate: Bearer` accompanies it.

### 2.3 Identity handshake — observed nuance (E6)

`GET /api/auth/identity?nonce=<base64url>` is public and side-effect free, returns
`{"proof":"<64 hex>"}` (HMAC-SHA256 hex over nonce + socket address + port).

The nonce **must be padded base64url**. Verified matrix:

| Nonce length | Padding | Result |
| --- | --- | --- |
| 44 chars (32 bytes) | `=` kept | `200 {"proof":"…"}` |
| 43 chars (padding stripped) | none | `400 {"detail":"nonce must be base64url"}` |
| 24 chars (16 bytes) | `=` kept | `200` |
| 22 chars | none | `400` |
| 88 chars (64 bytes) | `=` kept | `200` |
| missing `nonce` | — | `422` (detail array) |

Practical rule: generate 16–64 random bytes, `urlsafe_b64encode`, **do not strip `=`**. A client that
strips padding (a common JWT-style habit) will get a 400 and wrongly conclude "wrong host".

---

## 3. Endpoint table

`Auth` column: `public` = no credential; `bearer` = `Authorization: Bearer`. `Status` is the status
**observed** in this task (evidence id in brackets); `—` means declared only.

### 3.1 Health, auth, identity

| Method | Path | Auth | Purpose | Key request fields | Key response fields | Observed | Evidence |
| --- | --- | --- | --- | --- | --- | --- | --- |
| GET | `/api/health` | public | Liveness + capability banner | `detect_hardware` (bool, default false) | `status`, `service`, `chat_only`, `desktop_*`, `studio_root_id`, `hf_endpoint` | `200` 6 ms | E2 |
| GET | `/api/health` | bearer | Version/capability banner | — | + `version`, `studio_version`, `secure`, `server_url`, `chat_only_reason`, `device_type`, `cloudflare_url` | `200` 36 ms | E5 |
| GET | `/api/liveness` | public | Lightest liveness | — | `status:"alive"`, `service`, `studio_root_id` | `200` 12 ms | E2 |
| GET | `/api/auth/status` | public | Auth-mode probe | — | `initialized`, `login_mode:"single"`, `full_access:true` | `200` 26 ms | E2 |
| GET | `/api/auth/identity` | public | Host identity proof | `nonce` (padded base64url) | `proof` (64 hex) | `200` / `400` | E6 |
| GET | `/api/auth/account` | bearer | Who is this key | — | `account_id:"owner"`, `username`, `role:"owner"`, `via_api_key:true` | `200` 69 ms | E5 |
| GET | `/api/auth/api-keys` | bearer | Key metadata list | — | key id/prefix/purpose/access/expiry | `200` (P1-1) | P1-1 |
| POST | `/api/auth/login` | public | Session JWT | `AuthLoginRequest` | `Token` | `—` (not used) | E1 |
| GET | `/docs` | public | Swagger UI shell | — | 966 B HTML | `200` | E2 |

### 3.2 Models and loaded state

| Method | Path | Auth | Purpose | Key request fields | Key response fields | Observed | Evidence |
| --- | --- | --- | --- | --- | --- | --- | --- |
| GET | `/v1/models` | bearer | OpenAI model list (downloaded chat models + `loaded`) | `output_modalities` (opt.) | `{"object":"list","data":[{id, object, created, owned_by, loaded, quant, display_name, status:{value}}]}` | `200` 6.97 s first, 60–139 ms warm | E8 |
| GET | `/v1/models/{model_id}` | bearer | Single model metadata | path `model_id` (URL-encoded `/`) | same entry + `context_length`, `native_context_length`, `status.value:"loaded"` | `200` 26 ms | E9 |
| GET | `/api/models/local` | bearer | **Local inventory** (folders + HF cache + custom) | `models_dir` (default `./models`) | `models_dir`, `hf_cache_dir`, `lmstudio_dirs`, `hermes_dirs`, `models[]{id,display_name,path,source,model_id,model_format,task,active_cache,partial}` | `200` 348 ms, 13 entries | E7 |
| GET | `/api/models/list` | bearer | **Curated browse/download catalog** (not local state) | — | `models[]`/`default_models[]` `{id,name,is_vision,is_gguf,is_embedding,is_decision,is_lora,is_audio…}` (22 entries) | `200` 58 ms | E7 |
| GET | `/api/models/cached-models` | bearer | Separate "cached models" list | `X-Unsloth-HF-Token` (opt.) | `{"cached":[]}` | `200` 176 ms | E7 |
| GET | `/api/models/check-vision/{model_name}` | bearer | Real vision capability check | path `model_name`, `hf_token` | `{model_name, is_vision}` | `200` **14,218 ms** | E17 |
| GET | `/api/inference/loaded-models` | bearer | **Cheap resident-state probe** | — | `{"object":"list","data":[{id,…,loaded:true,quant,context_length,native_context_length}]}`; `data:[]` when idle | `200` 84 ms (27 B idle) | E7/E12 |
| GET | `/v1/status` | bearer | Full inference status (149 keys) | `model` (opt.) | `active_model`, `loaded[]`, `loading[]`, `serving[]`, `load_in_flight`, `multi_model_mode`, `is_vision/is_audio/is_diffusion`, `context_length`, `supports_tools`, `offloaded_layers`, `gpu_weights_mib`, `llama_cpp_installed_tag` | `200` 66 ms (3,879 B) | E7/E12 |
| GET | `/v1/load-progress` | bearer | Load progress | — | `{phase:"ready",bytes_loaded,bytes_total,fraction,warning}` | `200` | E12 |
| POST | `/v1/load` | bearer | Load a model | `LoadRequest` (`model_path` + optional `gguf_variant`, `max_seq_length`, `load_in_4bit`, …) | `LoadResponse` | `—` (**auto-load via chat observed instead**) | E11 |
| POST | `/v1/unload` | bearer | Unload | `UnloadRequest{model_path, cancel_load_request_id?, force_cancel_active?}` | `{status, model}` | `—` (not executed) | E1 |
| GET | `/api/inference/status` | bearer | App-side inference status (superset) | — | 12,219 B, includes `active_model/loaded/serving/load_in_flight/is_vision` | `200` 107 ms | E16 |
| GET | `/api/inference/active-generations` | bearer | In-flight generations | — | `{"active":[],"count":0,"thread_ids":[],"parallel_slots":4}` | `200` 68 ms | E15 |
| GET | `/api/inference/chat-runs/active` | bearer | Active chat runs | **`threadId` required** | `422` detail array without it | `422` | E15 |

### 3.3 Chat / inference (contract detail in §4)

| Method | Path | Auth | Purpose | Key request fields | Key response fields | Observed | Evidence |
| --- | --- | --- | --- | --- | --- | --- | --- |
| POST | `/v1/chat/completions` | bearer | OpenAI chat (non-stream + SSE) | `messages` (required); `model` (informational), `max_tokens`/`max_completion_tokens`, `temperature`, `top_p/k/min_p`, `stop`, `seed`, `tools`, `stream`, `stream_options.include_usage`, `image_base64`, `audio_base64`, `video_base64`, `enable_thinking`, `reasoning_effort`, `context_overflow`, `permission_mode`, `cancel_id` … | `chat.completion` or SSE `chat.completion.chunk` | `200` 7.2 s cold (incl. auto-load), TTFB 39 ms warm stream | E10–E15 |
| POST | `/v1/chat/count_tokens` | bearer | Prompt token counting | `messages` (+ same x-unsloth fields) | token breakdown | `—` | E1 |
| POST | `/v1/chat-runs` (app) | bearer | Create generation run (UI path) | — | run id | `—` (not used) | E1 |
| POST | `/api/inference/cancel` | bearer | Cancel inference by id | — | — | `—` (not used; **client disconnect worked**) | E1/E15 |
| POST | `/v1/responses` | bearer | OpenAI Responses API | — | — | `—` (UNVERIFIED) | E1 |
| POST | `/v1/messages` | bearer | Anthropic Messages API | — | — | `—` (UNVERIFIED) | E1/E20 |
| POST | `/v1/completions` | bearer | Legacy text completion | — | — | `—` (UNVERIFIED) | E1 |
| POST | `/v1/embeddings` | bearer | Embeddings | — | — | `—` (UNVERIFIED) | E1 |
| POST | `/v1/generate/stream` | bearer | App streaming generate | — | — | `—` (UNVERIFIED; do not use instead of chat) | E1 |

### 3.4 Jobs / training (read paths verified; control not executed)

| Method | Path | Auth | Purpose | Key request fields | Key response fields | Observed | Evidence |
| --- | --- | --- | --- | --- | --- | --- | --- |
| GET | `/api/train/status` | bearer | Training state | — | `{job_id:"", phase:"idle", is_training_running:false, message:"Ready to train", error:null, warnings:[], details:{epoch,step,total_steps,loss,eta_seconds,output_dir}, metric_history}` | `200` 65 ms | E16 |
| GET | `/api/train/runs` | bearer | Run history | `limit` 1–200 (50), `offset` | `{"runs":[],"total":0}` | `200` 48 ms | E16 |
| GET | `/api/train/runs/{run_id}` | bearer | Run detail | path `run_id` | `TrainingRunDetailResponse` | `—` (no runs) | E1 |
| GET | `/api/train/metrics` | bearer | Live metrics | `expected_job_id` (opt.) | `{job_id, loss_history:[], lr_history:[], step_history:[], current_loss:null…}` | `200` 69 ms | E16 |
| GET | `/api/train/hardware` | bearer | GPU/VRAM for training | — | `{available, backend:"cuda", devices:[{vram_used_gb,vram_total_gb,utilization,temp,power}], …}` | `200` 65 ms | E16 |
| GET | `/api/train/diffusion/status` | bearer | Diffusion training | — | `DiffusionTrainingStatusResponse` | `—` | E1 |
| GET | `/v1/fine_tuning/jobs` | bearer | OpenAI jobs list | `after`, `limit` 1–100 (20) | `{"object":"list","data":[],"has_more":false}` | `200` 62 ms | E16 |
| GET | `/v1/fine_tuning/jobs/{job_id}` | bearer | Job detail | — | — | `—` (no jobs) | E1 |
| GET | `/v1/fine_tuning/jobs/{job_id}/{events,checkpoints}` | bearer | Job events / checkpoints | `after`, `limit` | — | `—` | E1 |
| POST | `/api/train/start` | bearer | Start training | `TrainingStartRequest` | — (declares 400/409/422/429/503) | `—` **not executed** | E1 |
| POST | `/api/train/stop`, `/reset` | bearer | Stop / reset | `TrainingStopRequest`, `TrainingResetRequest?` | — | `—` **not executed** | E1 |
| POST | `/v1/fine_tuning/jobs` | bearer | Create fine-tune | `FineTuningJobCreate{model, training_file, hyperparameters…}` | — | `—` **not executed** | E1 |
| POST | `/v1/fine_tuning/jobs/{id}/{cancel,resume,pause}` | bearer | Job control | — | — | `—` **not executed** | E1 |
| POST | `/api/train/progress` | bearer | Stream training progress (SSE) | `expected_job_id` | — | `—` | E1 |

### 3.5 System / GPU / hardware

| Method | Path | Auth | Purpose | Key request fields | Key response fields | Observed | Evidence |
| --- | --- | --- | --- | --- | --- | --- | --- |
| GET | `/api/system` | bearer | CPU/RAM/disk/GPU telemetry + capability flags | `refresh_memory`, `gpu_max_age`, `probe_media` | `platform`, `python_version`, `device_backend:"cuda"`, `cpu{logical_count,physical_count,usage_percent}`, `memory{total_gb,available_gb,percent_used}`, `disk{}`, `gpu{devices[{name,memory_total_gb,vram_used_gb,vram_free_gb,temperature_c}]}`, `export_supported`, `video_supported` | `200` 546 ms | E16 |
| GET | `/api/system/hardware` | bearer | Static hardware + versions | `include_details` | `gpu`, `device_backend`, `versions{unsloth,torch,transformers,cuda,rocm,mlx}`, `export_supported`, `video_supported` | `200` 154 ms | E16 |
| GET | `/api/system/gpu-visibility` | bearer | Effective GPU pool | — | `{available, devices[{index,name,memory_total_gb}], backend:"cuda"}` | `200` 51 ms | E16 |
| GET | `/api/system/live` | bearer | Live counters (incl. child processes) | — | `sampled_at`, `cpu`, `process{threads, processes[{pid,name,rss_bytes}]}`, `disk`, `network` | `200` 252 ms | E16 |
| GET | `/api/system/disk` | bearer | Disk space | — | — | `—` | E1 |
| GET | `/api/studio/install-source` | bearer | Install provenance | — | `install_source:"pypi"` | `200` (P1-1) | P1-1 |
| GET | `/api/studio/update-status` | bearer | Update check | — | current | `200` (P1-1) | P1-1 |
| GET | `/v1/unsloth/capabilities` | bearer | Protocol banner | — | `{"object":"unsloth.instance.capabilities","protocol_version":1,"studio_version":"v0.1.933-beta","capabilities":{"tools":true}}` | `200` 39 ms | E5 |
| GET | `/v1/props`, `/props`, `/version` | bearer | **llama-server-compatible props (hidden from OpenAPI)** | — | llama.cpp generation params / version | `200` (9,916 B / 27 B) | E20 |

### 3.6 Settings / internal / preview (declared, deliberately unused)

`/api/settings/*` (87 ops), `/api/hub/*` (39), `/api/chat/*` (43), `/api/data-recipe/*` (23),
`/api/providers/*` (21), `/api/characters/*` (14), `/api/rag/*` (26), `/api/export/*` (15),
`/api/library/*` (19), `/api/mcp/*` (17), `/api/accounts`, `/api/browser`, `/api/computer-use`,
`/api/editor-preview`, `/api/skills`, `/api/npu`, `/api/llama`, `/api/prompt*`, `/api/picker`,
`/api/profile`, `/api/sandbox`, `/api/scheduled-tasks`, `/api/whisper`, `/api/youtube`,
`/api/shutdown`, `/api/desktop/shutdown` — **not probed, not needed**. They are UI-server surface and
several mutate global state (`/api/shutdown`, `/api/settings/*`, `/api/accounts`). Our client must
never call them. Marked `NOT PRESENT` in our contract (they exist in Studio but are out of scope).

---

## 4. Chat and streaming contract

### 4.1 Preconditions and auto-load (E10/E11)

- `ChatCompletionRequest.model` is **informational**: "the active model is used". The request does
  **not** need to match the resident model id.
- With **no** model resident:
  - an **unknown/un-downloaded** model id → `404` immediately after a catalog scan (7.9 s), with the
    available ids enumerated in the message:
    `{"error":{"message":"The model 'unsloth/does-not-exist' is not downloaded on this server. Available models: HauhauCS/Gemma-4-E4B-Uncensored-HauhauCS-Aggressive, HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive. Download more in Unsloth Studio, or list them with GET /v1/models.","type":"not_found_error","param":"model","code":"model_not_found"}}`
  - a **downloaded** model id → the request **auto-loads** that model and answers. Observed
    TTFB 7.209 s (load + prompt), `200`.
- **Contract consequence:** the first chat call after Studio start can take as long as a load
  (seconds to minutes). It is not retryable, not cancellable by timeout without leaving a load in
  flight, and must be budgeted separately from follow-up calls.

### 4.2 Non-streaming completion (E11)

Request (redacted):

```http
POST /v1/chat/completions
Authorization: Bearer <key>
Content-Type: application/json

{"model":"HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive",
 "messages":[{"role":"user","content":"Reply with exactly OK"}],
 "max_tokens":8,"temperature":0}
```

Observed response — `200`, `application/json`, 605 B, `time_total=7.209 s`, `time_starttransfer=7.208 s`:

```json
{"id":"chatcmpl-e2acbfb8db9e","object":"chat.completion","created":1797068356,
 "model":"HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive",
 "choices":[{"index":0,
   "message":{"role":"assistant","content":"OK","refusal":null,"reasoning_content":null,
              "tool_calls":null,"audio":null},
   "finish_reason":"stop","logprobs":null}],
 "usage":{"prompt_tokens":16,"completion_tokens":2,"total_tokens":18,
   "prompt_tokens_details":{"cached_tokens":0,"audio_tokens":0},
   "completion_tokens_details":{"reasoning_tokens":0,"audio_tokens":0,
     "accepted_prediction_tokens":0,"rejected_prediction_tokens":0}},
 "system_fingerprint":null}
```

Notes for the response model:

- `id` = `chatcmpl-` + 12 hex; `created` is a Unix epoch (int).
- `message` always carries `refusal`, `reasoning_content`, `tool_calls`, `audio` keys (null when unused).
- `usage` is always present and includes both `*_details` objects.
- `model` echoes the request's model string, not necessarily the resident model.

### 4.3 Streaming (SSE) framing (E13/E14/E19)

Request: same body with `"stream":true`, `max_tokens:40`.

Response headers (verbatim, E19):

```
HTTP/1.1 200 OK
cache-control: no-cache
connection: close
x-accel-buffering: no
x-unsloth-monitor-id: apireq_d6d8e065fc1342e0ac31f95a9b39fce9
content-type: text/event-stream; charset=utf-8
x-frame-options: DENY
x-content-type-options: nosniff
Transfer-Encoding: chunked
```

Timing: TTFB **39 ms**, total 1.263 s, 8,473 B, **43 `data:` lines** (42 `chat.completion.chunk`
frames + `[DONE]`), 1 finish frame.

Framing rules observed:

- Every frame is one `data: <json>` line followed by **one blank line** (`\n\n`). No `event:` or
  `id:` lines are emitted.
- First frame: `{"choices":[{"index":0,"delta":{"role":"assistant"}}]}` (role only, empty content).
- Content frames: `{"choices":[{"index":0,"delta":{"content":"<piece>"}}]}`.
- Terminal frame: `{"choices":[{"index":0,"delta":{},"finish_reason":"length"}]}` then **`data: [DONE]`**.
  `finish_reason` was `"length"` because `max_tokens:40` was hit (stop reason semantics are the
  llama.cpp ones; `"stop"` observed in non-streaming).
- **No usage chunk by default.** `"usage"` appears **0 times** without `stream_options`.
- With `{"stream_options":{"include_usage":true}}` (E14) a final chunk is sent **before** `[DONE]`
  with `"choices":[]`, `usage{...}` and a `timings` object:

```json
{"id":"chatcmpl-0321b682b2cb","object":"chat.completion.chunk","created":1797068697,
 "model":"HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive","choices":[],
 "usage":{"prompt_tokens":14,"completion_tokens":2,"total_tokens":16, "...":"..."},
 "timings":{"prompt_n":14,"prompt_ms":456.084,"prompt_per_second":30.696,
            "predicted_n":2,"predicted_ms":20.971,"predicted_per_second":47.685}}
```

That stream completed in 0.519 s with 10 lines, i.e. the extra chunk costs one round trip only.

`x-unsloth-monitor-id` is a per-request correlation id (not a secret) and is the best value to log
for cross-referencing with Studio's API monitor.

### 4.4 Cancellation / abort (E15)

Test: `stream:true`, `max_tokens:600`, prompt "write a 500 word essay", client killed at
**0.408 s** after **14 chunks / 2,878 B**.

| Check | Result |
| --- | --- |
| Client exit | curl exit 28 (timeout) — connection closed by client |
| `GET /api/inference/active-generations` at +0.6 s | `{"active":[],"count":0,"thread_ids":[],"parallel_slots":4}` |
| Same at +2.6 s | identical (`count:0`) |
| Errors/log noise | none observed; the next request succeeded |

**Contract:** closing the HTTP stream is sufficient to stop generation; no explicit cancel call is
required for `/v1/chat/completions`. `POST /api/inference/cancel` and `cancel_id` exist in the schema
but were **not** exercised (`UNVERIFIED`) — the disconnect path is the one we should implement.
`parallel_slots: 4` shows the llama-server is started with 4 decoding slots; concurrent turns are
possible but share VRAM.

### 4.5 Client obligations derived from the contract

1. `Accept: text/event-stream` on stream requests; parse line-by-line, split on blank line, ignore
   keep-alive lines; treat `[DONE]` as terminal and **not** as JSON.
2. Do not assume UTF-8 chunks align with frames; use an incremental buffer and a hard cap per frame
   and per stream (observed ~200 B per frame; a 100 MB cap is generous).
3. Cancel by closing the connection; do not retry a cancelled turn automatically.
4. First chat call after start needs a load-scale timeout (`read=600 s`); later calls are
   sub-second-to-seconds.
5. `x-unsloth-monitor-id` should be captured in logs (it is the only server-side correlation id).
6. `model` must be set to a real downloaded id for the first call (it drives auto-load); afterwards it
   is informational.

### 4.6 Not exercised (UNVERIFIED)

Tool calling (`tools`/`tool_choice`/`enable_tools`), vision input (`image_base64`), audio/video input,
`/v1/responses`, `/v1/messages`, `/v1/completions`, `/v1/embeddings`, `response_format` guided
decoding, `context_overflow` policies, `n>1`, `logprobs`, reasoning toggles. Each is declared in
`ChatCompletionRequest` (§1.2) but must be tested before our code depends on it (see §8).

---

## 5. Model catalog and loaded-state strategy

### 5.1 The catalog routes are not interchangeable (E7/E8)

| Route | Time (warm) | Size | Content | `loaded` state? |
| --- | --- | --- | --- | --- |
| `GET /api/inference/loaded-models` | **84 ms** (37 ms in P1-1) | 27 B idle / 248 B loaded | Resident models only | **Yes** (`loaded:true`) + `quant`, `context_length` |
| `GET /v1/status` | 66 ms | 3,879 B idle / larger loaded | Full inference state (149 keys) | **Yes** (`active_model`, `loaded[]`, `serving[]`, `load_in_flight`) |
| `GET /v1/models` | **6.97 s** first, 60–139 ms after | 522 B | Downloaded **chat-capable** models only (2), OpenAI shape, `loaded`, `quant` | **Yes** |
| `GET /api/models/local` | 348 ms | 3,986 B | All discovered local/HF-cache/custom models (13), incl. diffusion/video, `task`, `source`, `partial` | No |
| `GET /api/models/list` | 58 ms | 11,822 B | Curated browse/download catalog (22): `is_vision`, `is_gguf`, `is_embedding`, `is_decision` … | No |
| `GET /api/models/cached-models` | 176 ms | 13 B | `{"cached":[]}` — a separate "cached" set, **empty despite 13 local entries**; does not reflect local inventory (exact semantics `UNVERIFIED`) | No |

### 5.2 Observed ids (2026-12-12, E7/E8)

`/v1/models` → exactly two entries, both `loaded:false` before the chat probe:

```json
[{"id":"HauhauCS/Gemma-4-E4B-Uncensored-HauhauCS-Aggressive","object":"model",
  "created":1797068302,"owned_by":"unsloth-studio","loaded":false,"quant":"Q6_K_P",
  "display_name":"Gemma-4-E4B-Uncensored-HauhauCS-Aggressive","status":{"value":"unloaded"}},
 {"id":"HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive","object":"model",
  "created":1797068302,"owned_by":"unsloth-studio","loaded":false,"quant":"Q4_K_M",
  "display_name":"Qwen3.5-4B-Uncensored-HauhauCS-Aggressive","status":{"value":"unloaded"}}]
```

`/api/models/local` returns the same two ids **plus** 11 diffusion/video/custom rows
(`unsloth/Qwen-Image-2.1*`, `unsloth/Krea-2-Turbo`, `unsloth/MiniMax-H3`, `unsloth/FLUX.2-klein-9B`,
`ref:…` custom folders). So `/v1/models` = the `task:"text-generation"` subset of
`/api/models/local`, and the id strings match exactly. That consistency is the basis for our join.

`/api/models/list` is completely different content: `unsloth/Qwen3.6-27B-MTP-GGUF`,
`unsloth/DeepSeek-V4.1-Flash-1017-GGUF`, `unsloth/gemma-4-*`, … — a **downloadable catalog**, none of
which is installed. Never use it as "what can I chat with".

### 5.3 Cold-start cost (P1-1, re-confirmed shape)

P1-1 recorded server-side `GET /v1/models` timings of **156,142 ms / 98,534 ms / 7,545 ms / 115 ms**
after Studio start (client had already timed out on the first two). This task saw **6.97 s then
60–139 ms**. The endpoint scans model folders before answering (`/v1/models` docstring: can take
longer than a client's HTTP deadline on slow folders), so the only safe statement is: **the first
`/v1/models` after start (or after a catalog invalidation) is unbounded-ish; later calls are cheap.**

`GET /api/inference/loaded-models` was never slower than 84 ms in either task.

### 5.4 Recommended client strategy (to be frozen in `docs/INTERFACES.md`)

1. **Liveness:** `GET /api/health`, budget 2 s, no key, retry 3× with jitter.
2. **Resident state:** `GET /api/inference/loaded-models`, budget 2 s, Bearer. Empty `data` =
   "Studio up, no model loaded" — a normal state, not an error.
3. **Detailed state:** `GET /v1/status` only when the UI needs `context_length`, `is_vision`,
   `supports_tools`, `load_in_flight`, `serving[]`; budget 2 s.
4. **Catalog:** `GET /v1/models` **only** in a background task with a ≥180 s (prefer 600 s) read
   timeout; cache the result; never block startup or a Telegram reply on it. Fallback while cold:
   `/api/models/local` + `/api/inference/loaded-models`.
5. **Do not** call `/api/models/list` or `/api/models/cached-models` for inventory; they answer
   different questions (browse catalog / separate `cached` set).
6. **Do not** infer "model not downloaded" from `/v1/models` while the catalog is cold; distinguish
   "not yet known" from "missing".

### 5.5 Vision capability: contradicting signals (E12 vs E17)

With `HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive` loaded:

| Signal | Value |
| --- | --- |
| `GET /v1/status` → `is_vision` | **`true`** |
| `GET /api/inference/status` → `is_vision` | **`true`** |
| `GET /api/models/check-vision/{id}` (14,218 ms) | **`false`** (`{"model_name":"…","is_vision":false}`) |
| `GET /api/models/list` entry (for the curated id, if present) | n/a for this third-party repo |

**Decision input for P1-6/P5-4:** `/v1/status.is_vision` is not trustworthy as a gate on this build
(it reports `true` for a text GGUF). Either use `check-vision` (accurate but ~14 s and probably
network/config-bound) or fail closed: refuse image input unless the *catalog metadata* says vision
**and** a capability probe confirms it. Never send `image_base64` based on `status.is_vision` alone.

### 5.6 Pre/post state (E7/E12/E16)

| Moment | `loaded-models` | `/v1/status` | GPU |
| --- | --- | --- | --- |
| Before (10:38, E7) | `{"object":"list","data":[]}` | `active_model:null`, `loaded:[]`, `loading:[]`, `load_in_flight:false`, `multi_model_mode:"off"` | 4.76 GB free (P1-1 baseline) |
| After first chat (10:39, E12) | 1 entry, `loaded:true`, `quant:"Q4_K_M"`, `context_length:24192`, `native_context_length:262144` | `active_model:"HauhauCS/Qwen3.5-4B-…"`, `loaded:[…]`, `serving:[…]`, `offloaded_layers:33/33`, `gpu_weights_mib:2571.6`, `host_weights_mib:497.3`, `resident_mib:4070`, `supports_tools:true`, `context_length:24192` | 5.08 GB used / 0.92 GB free (E16, 10:45) |
| End of task | **still loaded** | same | same |

`/v1/load-progress` after the implicit load: `{"phase":"ready","bytes_loaded":3383082464,"bytes_total":3383082464,"fraction":1.0,"warning":null}`.

**The model was left loaded on purpose** (task mutation budget — §7). To release it the owner can use
the Studio UI (model tab → unload) or, once P4-2 verifies it, `POST /v1/unload {"model_path": "…"}`.
This model came from the HF cache (`source:"hf_cache"`), not a local folder, so the documented
"API key cannot unload a local-folder model" limit does **not** necessarily apply — untested.

---

## 6. Operational status routes

### 6.1 What each route answers

| Route | Answers | Sample observed values |
| --- | --- | --- |
| `/api/health` (auth) | "Studio is running and here is what it is" | `status:"healthy"`, `version:"2026.12.7"`, `studio_version:"v0.1.933-beta"`, `chat_only:false`, `chat_only_reason:null`, `secure:false`, `server_url:"http://127.0.0.1:8888"`, `cloudflare_url:null`, `tool_calls_paused:false`, `device_type:"windows"` |
| `/api/liveness` | "process is alive" | `status:"alive"`, `service:"Unsloth UI Backend"` |
| `/api/system` | machine telemetry + platform capabilities | `device_backend:"cuda"`, `python_version:"3.13.15"`, `platform:"Windows-11-10.0.26300-SP0"`, `cpu{logical_count:16,physical_count:12}`, `memory{total_gb:31.71,available_gb:17.3}`, `disk{total_gb:998.27,free_gb:101.31}`, `gpu.devices[{name:"NVIDIA GeForce RTX 4050 Laptop GPU",memory_total_gb:6.0,vram_used_gb:5.08,vram_free_gb:0.92,temperature_c:41.0}]`, `export_supported:true`, `video_supported:true` |
| `/api/system/hardware` | versions | `torch:"2.11.0+cu130"`, `transformers:"5.5.4"`, `cuda:"13.0"`, `unsloth:"2026.12.7"`, `export_supported:true`, `video_supported:true` |
| `/api/system/gpu-visibility` | effective GPU pool | 1 physical GPU, `backend:"cuda"`, `parent_visible_gpu_ids:[0]` |
| `/api/system/live` | live process/counters | `processes:[{pid:2904,name:"llama-server.exe",rss_bytes:1906077696},{pid:18144,name:"Unsloth Studio",rss_bytes:1142403072}]` |
| `/api/train/status` | training FSM | `phase:"idle"`, `is_training_running:false`, `message:"Ready to train"` |
| `/api/train/hardware` | GPU for training | `vram_free_bytes:760217600`, `vram_utilization_pct:84.6`, `temperature_c:41.0` |
| `/v1/unsloth/capabilities` | protocol version + tools flag | `protocol_version:1`, `capabilities.tools:true` |

### 6.2 Distinguishing the three failure modes

| State | Signal | Must not be confused with |
| --- | --- | --- |
| Studio down | `GET /api/health` connection refused/timeout (no HTTP status) | 401 (credential rejected) |
| Studio up, credential rejected | `401` + `www-authenticate: Bearer` on `/api/*` or `/v1/*` | Studio down |
| Studio up, no model loaded | `/api/inference/loaded-models` → `{"data":[]}`; `/v1/status.active_model:null`, `loaded:[]`, `load_in_flight:false` | "chat unavailable" — it is available but will auto-load (slow) |
| Studio up, load in progress | `/v1/status.load_in_flight:true`, `loading:[…]`, `/v1/load-progress.fraction<1` | hung request |
| Studio up, generation busy | `/api/inference/active-generations.count>0`, `parallel_slots:4` | model missing |

This is the basis for `studio/health.py` (P4-6): probe `health` → `loaded-models` → optional
`v1/status`, and surface a typed `StudioDown` / `AuthRejected` / `NoModelLoaded` / `ModelLoading`.

---

## 7. Mutation boundaries

### 7.1 Executed mutations (exactly one)

| # | Action | Route | Why | Result |
| --- | --- | --- | --- | --- |
| 1 | **Implicit model load** | `POST /v1/chat/completions` with a downloaded model id | Required by the task to verify chat; documented as auto-load in §4.1 | Loaded `HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive` Q4_K_M; 7.2 s; 33/33 layers; context 24,192 |

No explicit `POST /v1/load` was needed or sent. The load happened as a normal side effect of a chat
request, i.e. the same thing a Telegram user message will do.

### 7.2 Declared but deliberately not executed

| Operation | Route(s) | Reason |
| --- | --- | --- |
| Explicit model load/unload | `POST /v1/load`, `/v1/unload`, `/api/inference/{load,unload}` | Mutation budget; unload semantics (local-folder limit, 409 on active chats) belong to P4-2 |
| Training start/stop/reset | `POST /api/train/{start,stop,reset}`, `/diffusion/*` | Explicitly out of scope; would occupy the GPU for hours |
| Job creation/control | `POST /v1/fine_tuning/jobs*` | Out of scope |
| Settings, accounts, providers, MCP switches | `/api/settings/*`, `/api/accounts/*`, `/api/mcp/*` | Never touched; `studio_mcp_enabled` must stay untouched (ADR-001) |
| Shutdown | `/api/shutdown`, `/api/desktop/shutdown`, `/api/auth/logout` | Destructive |
| Downloads/deletes | `/api/models/delete-*`, `/api/hub/*`, `/api/library/*` | Destructive / large |
| File serving | sandbox, gallery signed URLs, library download | Public by design; we do not proxy |

### 7.3 Declared conditions we did not provoke

| Condition | Declared on | Deferred to |
| --- | --- | --- |
| `409` conflict (training already running; unload with active chat; second recipe job) | `/api/train/start`, `POST /v1/unload` (`force_cancel_active`) | P4-2 / P4-6 |
| `429` (training admission) | `/api/train/start` | P4-4 |
| `503` (GPU busy / backend unavailable) | `/api/train/start` | P4-6 |
| `413` (MCP body limit; upload limits) | `/mcp/` (P1-3), upload routes | P1-3/P5 |
| Context overflow `400` | `/v1/chat/completions` (`context_overflow:"error"`) | P4-3 |

### 7.4 Known limits that shape the product

1. **Chat auto-loads.** First message after start can take a load's worth of time; the bot needs a
   "loading model…" state instead of a timeout error.
2. **`/v1/models` cold scan can exceed any sane HTTP deadline** (156 s observed). Never on a hot path.
3. **`model` in chat is informational.** The resident model answers; we cannot "chat with model X"
   without loading X.
4. **An API key cannot unload a chat model loaded from a local folder** (P1-1, `studio/MCP.md`).
   Unload capability is therefore partial; do not promise "unload everything".
5. **Vision signal is contradictory** (§5.5); fail closed on image input.
6. **One GPU, 6 GB.** `multi_model_mode:"off"`; a second model load evicts or fails. VRAM is the
   scarce resource; the bot must serialize model-changing operations (`6 GB`, 0.92 GB free while the
   4B Q4 model is resident).
7. **Plain HTTP, loopback only.** No TLS, no Origin checks on the REST surface (MCP has its own).

---

## 8. Unsupported / unverified matrix

Status vocabulary: `VERIFIED` (observed at runtime), `UNVERIFIED` (declared, not exercised),
`NOT PRESENT` (absent at runtime / out of scope).

| Capability | Status | Evidence / next test |
| --- | --- | --- |
| Health, liveness, auth status, identity proof | **VERIFIED** | E2, E5, E6 |
| Bearer auth + both 401 envelopes | **VERIFIED** | E3, E4 |
| OpenAI model list + single-model metadata | **VERIFIED** | E8, E9 |
| Loaded-state probes (`loaded-models`, `v1/status`, `load-progress`) | **VERIFIED** | E7, E12 |
| Local inventory / browse catalog / HF cache | **VERIFIED** (semantics) | E7 |
| Chat non-streaming | **VERIFIED** | E11 |
| Chat streaming (SSE framing, `[DONE]`, finish reason) | **VERIFIED** | E13 |
| Streamed usage (`stream_options.include_usage`) + `timings` | **VERIFIED** | E14 |
| Client-disconnect cancellation | **VERIFIED** | E15 |
| Explicit `/api/inference/cancel` / `cancel_id` | **UNVERIFIED** | Next: open a long stream, POST cancel with the id, observe `active-generations` |
| Explicit `POST /v1/load` (response shape, `load_request_id`, progress phases) | **UNVERIFIED** | Next (P4-2): load an unloaded model with `load_request_id`, poll `/v1/load-progress`, record `LoadResponse` |
| `POST /v1/unload` (incl. local-folder restriction, `409` with active chat) | **UNVERIFIED** | Next (P4-2): unload the non-local model, then attempt a local-folder model |
| Tool calling (`tools`, `tool_choice`, `enable_tools`, built-ins) | **UNVERIFIED** | Next (P4-3): one `tools` round-trip, assert `tool_calls` and `finish_reason:"tool_calls"` |
| Vision input (`image_base64`) | **UNVERIFIED** (and contradicted by §5.5) | Next (P5-4): load a catalog-declared vision model, send one tiny PNG, compare `check-vision` |
| Audio/video input, audio output (`modalities`) | **UNVERIFIED** | P5-5/P5-6 |
| `/v1/responses`, `/v1/messages`, `/v1/completions`, `/v1/embeddings` | **UNVERIFIED** | Only if a feature needs them; chat is the supported path |
| `/v1/chat/count_tokens` | **UNVERIFIED** | Next: one call with the same messages, compare `prompt_tokens` with chat usage |
| Reasoning toggles (`enable_thinking`, `reasoning_effort`, `preserve_thinking`) | **UNVERIFIED** | P4-3 if the bot exposes them |
| `response_format` guided JSON | **UNVERIFIED** | P4-3 |
| Training read state (`status`, `runs`, `metrics`, `jobs`, hardware) | **VERIFIED** | E16 |
| Training start/stop/reset, job creation/control | **NOT RUN** | P4-4; needs explicit owner approval |
| 409 / 429 / 503 / 413 conditions | **UNVERIFIED** | P4-6 (busy paths), P1-3 (413) |
| `/api/models/cached-models` semantics (what populates `cached`) | **UNVERIFIED** | Empty here; next: download one small model or pass a populated cache dir, then re-read |
| `/v1/props`, `/props`, `/version` (hidden compatibility routes) | **PRESENT at runtime, absent from OpenAPI** | E20; documented by upstream, so treat as "may change without schema warning" |
| `/p/*` preview chat (unauthenticated) | **NOT PRESENT in our contract** (exists, public) | Never use (§1.4) |
| Studio MCP `/mcp/` | out of scope (P1-3); currently off | P1-3 |

---

## 9. Version drift notes

### 9.1 Upstream tag matches the installed app

`GET https://api.github.com/repos/unslothai/unsloth/releases` (public, no local data sent) on
2026-12-12:

| Field | Value |
| --- | --- |
| Tag | **`v0.1.933-beta`** — exactly the installed `studio_version` |
| Name / published | "Qwen4 GGUF training + Monitor", **2026-12-11T13:51:26Z** (installed build is that release) |
| Target commit | `339a5c8d1218c3ce7ba711466228466c8357ea16` |
| Previous tag | `v0.1.932-beta` (2026-12-10) |

So the installed binary is the **newest** published release as of this task. Upstream `main`,
however, is *not* authoritative: docs pages and `main` can describe unreleased behaviour.

### 9.2 Official docs vs installed runtime

Compared against the official docs page `https://docs.unsloth.ai/basics/api` (fetched 2026-12-12,
`.md` variant), which describes the same feature set:

| Docs claim | Installed reality | Verdict |
| --- | --- | --- |
| OpenAI-compatible `POST /v1/chat/completions`, `/v1/responses`; Anthropic `/v1/messages`; `/v1/completions` | All four declared in OpenAPI | **Agree** |
| `GET /v1/models` lists loaded + locally available models, check `loaded` | Confirmed: 2 downloaded chat models with `loaded` flags | **Agree** |
| `GET /v1/models/{model_id}`, `GET /v1/props`, `POST /v1/embeddings`, `/v1/chat/count_tokens`, `/v1/messages/count_tokens` | All served; **`/v1/props` (and raw `/props`, `/version`) answer 200 but are hidden from `/openapi.json`** | **Agree + hidden-route caveat** |
| Docs state "Some compatibility routes are hidden, and manually parsed request bodies may not have complete schemas" | Confirmed: `/v1/props` 200/9,916 B not in the 700-path schema; `ChatCompletionRequest` is fully typed but `/v1/chat/completions` 200 has no response schema | **Agree (important)** |
| Image/audio/video endpoints (`/v1/images/generations`, `/v1/audio/*`, `/v1/videos*`), `/v1/systemone` | All declared | **Agree** (not exercised) |
| "Load a model in the UI before using the API" | *More permissive*: a chat call with a downloaded model id auto-loads it | **Docs understate** |
| Default tool policy differs by launch command (`unsloth run` tools on; `unsloth studio` per-request `enable_tools`, omitted = off) | `/api/health` → `tool_calls_paused:false`, `/v1/status.supports_tools:true`; not exercised | **UNVERIFIED** for our launch mode |
| Cloudflare tunnel does not survive SSE → use `stream:false` there | Irrelevant (we never use `--cloudflare`, `cloudflare_url:null`) | n/a |
| 401 troubleshooting text | Matches observed envelope exactly | **Agree** |

No route in our contract (`/api/health`, `/api/liveness`, `/api/auth/*`, `/v1/models`, `/v1/status`,
`/api/inference/loaded-models`, `/v1/chat/completions`, `/api/train/*`, `/api/system/*`,
`/v1/fine_tuning/jobs`, `/v1/unsloth/capabilities`) is missing or renamed relative to the docs.
The only drift is **hidden compatibility routes** and the **auto-load** behaviour.

### 9.3 Operational drift warning for the bridge

`info.version` is the package version (`2026.12.7`), keyed to the release cadence of *unsloth*, while
`studio_version` (`v0.1.933-beta`) is the app release. Both must be probed; a mismatch between them
or against `docs/INTEGRATION.md` should raise a capability warning, not a hard failure.

---

## 10. Evidence appendix

All commands ran on the host `<HOST>\<USER>`, 2026-12-12, loopback only. `<key>` is a PowerShell variable
loaded from the CLI cache; it is never echoed. Times are local (CET, +01:00). Server-side timestamps
would be UTC.

### E1 — OpenAPI fetch and parse

```powershell
curl.exe -s --max-time 30 -o "$env:TEMP\opencode\p12\openapi.json" http://127.0.0.1:8888/openapi.json
# sha256 = 56a77e3028b5ece89f4c9548d197db973baf804289ad333897fc930474ed91c2 ; 1,400,206 bytes
python <temp>\analyze.py
```

```
openapi: 3.1.0
info.version: 2026.12.7
info.title: Unsloth UI Backend
paths: 700
operations: 843
securitySchemes: {"HTTPBearer": {"type":"http","scheme":"bearer"}}
family: {'/api': 765, '/v1': 68, 'other': 9, 'public-root': 1}
mutating ops: 491  read ops: 352
security: 798 ops [{"HTTPBearer": []}] ; 45 public ops (39 unique paths)
tags: inference 172, settings 140, openai-compat 67, chat 48, hub 43, rag 33, training 30,
      models 30, data-recipe 25, providers 24, characters 24, library 22, mcp 19, auth 14, …
```
Artifact kept only in `%TEMP%\opencode\p12\`; the 1.4 MB document is **not** committed.

### E2 — public probes (10:37:42)

```
GET /api/health        -> 200 6 ms    {"status":"healthy","service":"Unsloth UI Backend","chat_only":false,
                                       "studio_root_id":"e850998b…","hf_endpoint":"https://huggingface.co", …}
GET /api/liveness      -> 200 12 ms   {"status":"alive","service":"Unsloth UI Backend", …}
GET /api/auth/status   -> 200 26 ms   {"initialized":true,"default_username":"unsloth","login_mode":"single",
                                       "full_access":true,"requires_password_change":false, …}
GET /                  -> 200 19 ms   HTML SPA (18 KB, "Unsloth")
GET /docs              -> 200         text/html, 966 B
GET /openapi.json      -> 200         application/json, 1,400,206 B
```

Note: the public `/api/health` deliberately omits `version`/`studio_version`/`secure`; those appear
only on the authenticated call (E5).

### E3 — unauthenticated `/api/*` (10:37)

```
curl.exe -s -i -m 8 http://127.0.0.1:8888/api/auth/account
HTTP/1.1 401 Unauthorized
www-authenticate: Bearer
content-type: application/json
{"detail":"Not authenticated"}
```

### E4 — unauthenticated `/v1/*` (10:37)

```
curl.exe -s -i -m 8 http://127.0.0.1:8888/v1/models
HTTP/1.1 401 Unauthorized
www-authenticate: Bearer
content-type: application/json
{"error":{"message":"Not authenticated","type":"authentication_error","param":null,"code":null}}

HEAD /v1/models -> 405  {"error":{"message":"Method Not Allowed","type":"api_error",…}}
```

### E5 — authenticated identity probes (10:37:50)

```
GET /api/auth/account          -> 200 69 ms  {"account_id":"owner","username":"unsloth","role":"owner","via_api_key":true}
GET /api/health                -> 200 36 ms  {…,"version":"2026.12.7","studio_version":"v0.1.933-beta",
                                                "cloudflare_url":null,"server_url":"http://127.0.0.1:8888","secure":false,
                                                "tool_calls_paused":false,"chat_only_reason":null,"device_type":"windows", …}
GET /v1/unsloth/capabilities   -> 200 39 ms  {"object":"unsloth.instance.capabilities","protocol_version":1,
                                                "studio_version":"v0.1.933-beta","capabilities":{"tools":true}}
```

### E6 — identity nonce matrix (10:38)

```
len=44 pad=True  -> {"proof":"a7ba7d5e…b01d"} __HTTP=200
len=43 pad=False -> {"detail":"nonce must be base64url"} __HTTP=400
len=24 pad=True  -> {"proof":"2a84cf26…0cc"}  __HTTP=200
len=22 pad=False -> 400
len=88 pad=True  -> {"proof":"c1675155…e52"}  __HTTP=200
nonce missing    -> 422
```

### E7 — catalog/state comparison (10:38:10)

```
loaded-models        -> 200   84 ms  size=27    {"object":"list","data":[]}
v1-status            -> 200   66 ms  size=3879  active_model:null loaded:[] loading:[] serving:[] load_in_flight:false
                                               multi_model_mode:"off" is_vision:false llama_cpp_installed_tag:"b13146"
api-models-list      -> 200   58 ms  size=11822 22 curated entries
api-models-local     -> 200  348 ms  size=3986  13 entries (2 text-gen GGUF + 11 diffusion/video/custom)
api-models-cached    -> 200  176 ms  size=13    {"cached":[]}
```

### E8 — `/v1/models` warm (10:38:22)

```
GET /v1/models -> 200 size=522 time=6.97s   (first call this session)
run1 -> 200 139 ms ; run2 -> 200 73 ms ; run3 -> 200 60 ms
```

Body: two models, `loaded:false`, `quant:"Q6_K_P"` / `"Q4_K_M"`, `status:{"value":"unloaded"}` (§5.2).

### E9 — single-model retrieve (10:46)

```
GET /v1/models/HauhauCS%2FQwen3.5-4B-Uncensored-HauhauCS-Aggressive -> 200 26 ms
{"id":"HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive","object":"model","created":1797068785,
 "owned_by":"unsloth-studio","quant":"Q4_K_M","context_length":24192,"max_context_length":24320,
 "vram_fit_context_length":24320,"native_context_length":262144,"loaded":true,"status":{"value":"loaded"}}
```

(`created` is not stable across calls — do not key on it.)

### E10 — chat with unknown model (10:38:54)

```
POST /v1/chat/completions {"model":"unsloth/does-not-exist","messages":[…],"max_tokens":4,"temperature":0}
-> 404 time=7.921 s
{"error":{"message":"The model 'unsloth/does-not-exist' is not downloaded on this server. Available models:
 HauhauCS/Gemma-4-E4B-Uncensored-HauhauCS-Aggressive, HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive.
 Download more in Unsloth Studio, or list them with GET /v1/models.","type":"not_found_error",
 "param":"model","code":"model_not_found"}}
```

### E11 — first chat call (auto-load), 10:39:09

```
POST /v1/chat/completions {"model":"HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive",
  "messages":[{"role":"user","content":"Reply with exactly OK"}],"max_tokens":8,"temperature":0}
-> HTTP=200 size=605 time=7.209 s ttfb=7.208 s
{"id":"chatcmpl-e2acbfb8db9e","object":"chat.completion","created":1797068356, …,"choices":[{"index":0,
 "message":{"role":"assistant","content":"OK","refusal":null,"reasoning_content":null,"tool_calls":null,
 "audio":null},"finish_reason":"stop","logprobs":null}],"usage":{"prompt_tokens":16,"completion_tokens":2,
 "total_tokens":18,…}}
```

### E12 — state after the implicit load (10:39:22)

```
/api/inference/loaded-models -> {"object":"list","data":[{"id":"HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive",
  "object":"model","created":1797068362,"owned_by":"unsloth-studio","quant":"Q4_K_M","context_length":24192,
  "max_context_length":24320,"vram_fit_context_length":24320,"native_context_length":262144,"loaded":true}]}
/v1/load-progress -> {"phase":"ready","bytes_loaded":3383082464,"bytes_total":3383082464,"fraction":1.0,"warning":null}
/v1/status (selected) -> active_model:"HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive",
  model_identifier:"ref:def19b0cf8e4675949643d560c3e31a7", loaded:[same], serving:[same],
  load_in_flight:false, is_vision:true, context_length:24192, offloaded_layers:33,
  offload_total_layers:33, gpu_weights_mib:2571.6, host_weights_mib:497.3, resident_mib:4070,
  supports_tools:true, engine:"auto"
```

### E13 — streaming, full (10:44:40)

```
POST /v1/chat/completions {…,"messages":[{"role":"user","content":"Count from 1 to 20, comma separated."}],
  "max_tokens":40,"temperature":0,"stream":true}
-> HTTP=200 time=1.263 s ttfb=0.039 s size=8473 ; total_lines=86  data_lines=43  DONE_present=True
data: {"id":"chatcmpl-747e16279e5d","object":"chat.completion.chunk",…,"choices":[{"index":0,"delta":{"role":"assistant"}}]}
data: {…,"choices":[{"index":0,"delta":{"content":"1"}}]}
…
data: {…,"choices":[{"index":0,"delta":{},"finish_reason":"length"}]}
data: [DONE]
usage occurrences: 0
```

### E14 — streaming with usage (10:44:57)

```
body: {…,"stream":true,"stream_options":{"include_usage":true}}
-> HTTP=200 time=0.519 s ttfb=0.032 s size=1306 ; 10 lines
data: {…,"choices":[],"usage":{"prompt_tokens":14,"completion_tokens":2,"total_tokens":16,…},
       "timings":{"prompt_n":14,"prompt_ms":456.084,"prompt_per_second":30.696,
                  "predicted_n":2,"predicted_ms":20.971,"predicted_per_second":47.685}}
data: [DONE]
```

### E15 — abort and cancellation (10:44:57)

```
long stream, max_tokens=600, cut at 0.4 s:
aborted_client: HTTP=200 exit=28 time=0.408 s bytes=2878 ; chunks_received=14
+0.6 s: /api/inference/active-generations -> {"active":[],"count":0,"thread_ids":[],"parallel_slots":4}
+2.6 s: same
/api/inference/chat-runs/active -> 422 {"detail":[{"type":"missing","loc":["query","threadId"],
                                  "msg":"Field required","input":null}]}
```

### E16 — read-only operational routes (10:45:29)

```
system              -> 200  546 ms  size=2485   device_backend:"cuda" python:"3.13.15" cpu 16/12
                                               mem 31.71/17.3 disk 998.27/101.31
                                               gpu[0] RTX 4050 Laptop 6.0 GB used 5.08 free 0.92 temp 41.0
system/hardware     -> 200  154 ms  size=549    torch 2.11.0+cu130 transformers 5.5.4 cuda 13.0 unsloth 2026.12.7
system/gpu-visibility->200   51 ms  size=258    1 physical GPU, backend cuda
train/hardware      -> 200   65 ms  size=758    vram_free_bytes 760217600, vram_utilization_pct 84.6
train/status        -> 200   65 ms  size=389    {"phase":"idle","is_training_running":false,"message":"Ready to train",…}
train/runs          -> 200   48 ms  size=21     {"runs":[],"total":0}
v1/fine_tuning/jobs -> 200   62 ms  size=44     {"object":"list","data":[],"has_more":false}
train/metrics       -> 200   69 ms  size=174    {"job_id":"","loss_history":[],"lr_history":[],…}
system/live         -> 200  252 ms  size=718    processes: llama-server.exe (2904), Unsloth Studio (18144)
inference/status    -> 200  107 ms  size=12219  active_model/loaded/serving/load_in_flight/is_vision
active-generations  -> 200   68 ms  size=58
```

### E17 — vision check conflict (10:45:29)

```
GET /api/models/check-vision/HauhauCS%2FQwen3.5-4B-Uncensored-HauhauCS-Aggressive
-> 200 time=14,218 ms  {"model_name":"HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive","is_vision":false}
(vs /v1/status.is_vision = true, same instant)
```

### E18 — error matrix (10:45:14)

```
POST /v1/chat/completions  body `{"messages": [`        -> 400 {"error":{"message":"Invalid JSON in request body",
                                                              "type":"invalid_request_error","param":null,"code":null}}
POST /v1/chat/completions  {"model":"…"} (no messages)  -> 400 {"error":{"message":"messages: Field required",
                                                              "type":"invalid_request_error","param":"messages","code":null}}
POST /v1/load              {}                            -> 400 {"error":{"message":"model_path: Field required",…}}
GET  /api/does-not-exist                                -> 404 {"detail":"API endpoint not found"}
GET  /v1/does-not-exist                                 -> 404 {"error":{"message":"API endpoint not found",
                                                              "type":"not_found_error","param":null,"code":null}}
GET  /v1/models/unsloth/not-real                        -> 404 {"error":{"message":"The model 'unsloth/not-real' does not exist",
                                                              "type":"not_found_error","param":"id","code":"model_not_found"}}
PUT  /api/health                                        -> 405 {"detail":"Method Not Allowed"}
DELETE /v1/models                                       -> 405 {"error":{"message":"Method Not Allowed","type":"api_error",…}}
POST /api/inference/loaded-models                        -> 405 {"detail":"Method Not Allowed"}
GET  /api/inference/loaded-models (no auth)              -> 401 {"detail":"Not authenticated"}
```

### E19 — response headers (10:46:58)

```
--- SSE ---
HTTP/1.1 200 OK
cache-control: no-cache
connection: close
x-accel-buffering: no
x-unsloth-monitor-id: apireq_d6d8e065fc1342e0ac31f95a9b39fce9
content-type: text/event-stream; charset=utf-8
x-frame-options: DENY
x-content-type-options: nosniff
Transfer-Encoding: chunked

--- non-stream ---
HTTP/1.1 200 OK
content-type: application/json
x-frame-options: DENY
x-content-type-options: nosniff
```

### E20 — hidden llama-server compatibility routes (10:46:25)

```
GET /v1/props  (auth) -> 200 application/json  {"default_generation_settings":{"params":{"seed":4294967295,
         "temperature":0.8,…,"top_k":40,"top_p":0.95,"min_p":0.05,…}} …}   (large)
GET /props     (auth) -> 200 application/json size=9916
GET /version   (auth) -> 200 application/json size=27
```
None of the three appears in `/openapi.json` (700 paths). They are the documented "hidden compatibility
routes" (upstream docs) and must be treated as unstable.

### E21 — secret handling and workspace checks

```powershell
$p = Join-Path $env:USERPROFILE '.unsloth\studio\auth\agent_api_key.json'
$key = (Get-Content $p -Raw | ConvertFrom-Json).servers.'http://127.0.0.1:8888'.minted[0]   # never printed
Select-String -Path <repo files> -Pattern 'sk-unsloth-' -SimpleMatch
git -C <repo-root> status --porcelain
```

Observed key metadata only: length 43, prefix `sk-unsloth-`, one entry under
`http://127.0.0.1:8888`. Scans (29 files excluding `.git`), 10:50:

| Scan | Pattern | Matches |
| --- | --- | --- |
| Exact secret value | the 43-char key, `-SimpleMatch` | **0** |
| Full-key shape | `sk-unsloth-[A-Za-z0-9_-]{30,}` | **0** |
| Literal prefix (documentation placeholders) | `sk-unsloth-` | 15 lines in 5 files: this document (6), `docs/INTEGRATION.md` (2), `docs/progress/P1-1_STUDIO_ENVIRONMENT.md` (5), `docs/progress/PHASE1_KICKOFF.md` (1), `docs/decisions/ADR-001-local-integration-surface.md` (1) — all are `sk-unsloth-…` style references, no credential |

The literal prefix matches are therefore expected documentation text that already existed in
P1-1/ADR-001; the usable secret appears nowhere. Only `docs/STUDIO_API.md` was created by this task
(mtime 10:49); the repository was already dirty before it started (`README.md` modified, `.gitignore`,
`AGENTS.md`, `.opencode/`, `docs/` untracked), and no pre-existing file was edited.

---

## Appendix A — contract summary to freeze in `docs/INTERFACES.md`

| Item | Value |
| --- | --- |
| Base URL | `http://127.0.0.1:8888` (loopback enforced; configurable port) |
| Auth | `Authorization: Bearer sk-unsloth-…`; `401` + `www-authenticate: Bearer` = rejected credential |
| Liveness | `GET /api/health` (public) budget 2 s, retry 3× with jitter |
| Readiness of model | `GET /api/inference/loaded-models` (Bearer) budget 2 s; `data:[]` = no model (normal) |
| Detailed state | `GET /v1/status` budget 2 s; `load_in_flight`, `serving[]`, `context_length`, language flags |
| Identity check | `GET /api/auth/identity?nonce=` with **padded** base64url, 16–64 random bytes |
| Catalog | `GET /v1/models` **background only**, read timeout ≥ 180 s (prefer 600 s), cache result |
| Chat | `POST /v1/chat/completions`; first call may auto-load (read timeout 600 s), later calls 1–3 s |
| Chat cancel | close the HTTP stream; verify `active-generations.count == 0` |
| Streaming | `text/event-stream`, `data: <json>\n\n`, terminal `data: [DONE]`, optional usage chunk via `include_usage` |
| Errors | `error` object for `/v1`, `detail` string/array for `/api`, 400 for `/v1` validation |
| Correlation | log `x-unsloth-monitor-id` when present |
| Never call | `/api/settings/*`, `/api/accounts/*`, `/api/mcp/*`, `/api/shutdown`, `/p/*`, sandbox/file relays, model delete/download |

## Appendix B — open items handed to other tasks

1. **P1-3** — Studio MCP is still off; `/mcp/` returns 404 + hint. Not touched here.
2. **P4-2** — explicit `load`/`unload`, the local-folder unload limit, and the `409` on active chats.
3. **P4-3** — tools, `count_tokens`, `response_format`, reasoning toggles, `cancel_id`.
4. **P4-6** — `409/429/503`/GPU-busy behaviour and `retry_after` hints.
5. **P5-4** — resolve the `is_vision` contradiction (§5.5) before any image upload path is enabled.
6. **P1-6** — recommend treating `/v1/models` as "downloaded chat models" and
   `/api/models/local` as "everything on disk"; the two must not be conflated in the capability matrix.
