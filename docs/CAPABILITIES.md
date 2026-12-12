# Capabilities — what the installed Studio and this product can and cannot do

Version: **v1 (P1-6)** · Date: **2026-12-12** · Owner: `architecture-engineer`
Task: `docs/tasks/P1-6.md` · Phase 1 (analysis and decisions — no code)
Companions: `docs/STUDIO_API.md` (P1-2, refs `E1…E21`), `docs/MCP_TOOLS.md` (P1-3, refs `P1…P4`,
`S1…S56`), `docs/INTEGRATION.md` (P1-1), `docs/progress/P1-1_STUDIO_ENVIRONMENT.md`,
`docs/INTERFACES.md` §3/§4 (frozen), `docs/SECURITY.md` + `docs/THREAT_MODEL.md` (P1-7),
ADR-001/ADR-002/ADR-003, `docs/REQUIREMENTS_REVISED.md`.

This is the single list that decides what may be promised. If a capability is not in this
file, it is not a capability. If a row says `UNVERIFIED`, no code may depend on it and no
document may advertise it.

---

## 0. How to read this document

### 0.1 Status vocabulary (closed set — exactly one per row)

| Status | Meaning |
| --- | --- |
| `VERIFIED` | Observed working on the **installed build** (`v0.1.933-beta` / `unsloth 2026.12.7`), with a probe or a served-schema citation. |
| `VERIFIED WITH CAVEAT` | Works, but has a documented limit, condition or correct-usage rule that a user-facing claim must repeat. |
| `UNVERIFIED` | Declared in the schema, documented in the installed package's own docs, or determined by reading the installed source — but **not exercised**. The row names the next test. No feature may ship on it. |
| `NOT PRESENT` | Not available on this build/configuration, or the mechanism does not exist. |
| `PLANNED` | An Unsloth Remote feature (or a frozen product default) that is designed but **not implemented**. Phase 2+ work. |
| `OUT OF SCOPE` | Deliberately not built, with the reason recorded. |

### 0.2 Three rules that stop the matrix from lying

1. **`VERIFIED` describes the dependency, not our code.** A `VERIFIED` row means Studio (or
   Telegram) really behaves that way. Whether Unsloth Remote implements the feature in front
   of it is the *Phase / test owner* column — and today nothing in `src/` exists. Do not read
   `VERIFIED` as "the bot does this".
2. **The P1-3 evidence labels map onto this vocabulary.** P1-3 uses `RUNTIME-VERIFIED`,
   `DOCUMENTED-SOURCE`, `INFERRED`, `UNVERIFIED`. Here: `RUNTIME-VERIFIED` → `VERIFIED`;
   `DOCUMENTED-SOURCE` (of the installed build) and `INFERRED` → **`UNVERIFIED`** unless the
   behaviour was independently exercised. Reading the source of the exact installed build is
   strong evidence, but it is not an observation, and an upgrade invalidates it silently.
3. **Fail closed on a contradiction.** Where two verified signals disagree (vision, §2.16) the
   capability is `UNVERIFIED` and the guarded behaviour is "refuse", never "pick the friendliest
   signal".

### 0.3 Baseline this matrix is valid for

| Item | Value | Evidence |
| --- | --- | --- |
| Studio app | `v0.1.933-beta` | `GET /api/health` (auth) `studio_version`; `STUDIO_API` §1.1 (E5) |
| `unsloth` package / OpenAPI `info.version` | `2026.12.7` | `STUDIO_API` §1.1 (E1, E5); `INTEGRATION` §1 |
| MCP SDK / FastMCP inside Studio | `mcp` 2.3.0 / `fastmcp` 4.2.9 | `INTEGRATION` §1; `MCP_TOOLS` §1.1 |
| llama.cpp build | `b13146` | `STUDIO_API` §1.1 (E7) |
| Studio base URL | `http://127.0.0.1:8888` (loopback, plain HTTP, `secure:false`, `cloudflare_url:null`) | `STUDIO_API` §1.1/§6.1; `INTEGRATION` §2 |
| Runtime state at baseline | one chat model resident (`HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive`, Q4_K_M, context 24,192, 33/33 layers on GPU) | `STUDIO_API` §5.6 |
| GPU / host | RTX 4050 Laptop, 6.0 GB VRAM, Windows 11, Python 3.13.15 | `STUDIO_API` §6.1 (E16); `INTEGRATION` §1 |
| Gateway (ours) | `http://127.0.0.1:8790/mcp`, streamable HTTP, six tools | `INTERFACES` §3 |

Any Studio upgrade invalidates every `VERIFIED` row until P4-6's startup probe re-establishes
it (`STUDIO_API` §9.3). This matrix is not a capability *promise across versions*.

### 0.4 Counts per status

| Status | Rows |
| --- | --- |
| `VERIFIED` | 32 |
| `VERIFIED WITH CAVEAT` | 10 |
| `UNVERIFIED` | 59 |
| `NOT PRESENT` | 7 |
| `PLANNED` | 43 |
| `OUT OF SCOPE` | 31 |
| **Total rows** | **182** |

Rows per section: §1 15 · §2 21 · §3 20 · §4 14 · §5 11 · §6 25 · §7 7 · §8 17 · §9 17 ·
§10 16 · §11 8 · §12 11.

Counts are of the matrix rows in §1–§12 only (verified with the counting rule in §14.1).
`UNVERIFIED` is the largest group by design: Studio declares far more than this product has
exercised, and pretending otherwise is exactly the failure this document exists to prevent.

---

## 1. Studio runtime and auth

| ID | Capability | Status | Evidence | Phase / test owner | User-facing note |
| --- | --- | --- | --- | --- | --- |
| 1.1 | `GET /api/health` (public) answers liveness plus capability banner | `VERIFIED` | `STUDIO_API` §3.1, §6.1 (E2) | P4-1 / P4-6 | The bot can tell "Studio is up" without a credential. |
| 1.2 | `GET /api/liveness` lightest liveness probe | `VERIFIED` | `STUDIO_API` §3.1 (E2) | P4-6 | Alternative to health; not used on a hot path. |
| 1.3 | Authenticated health banner: `version`, `studio_version`, `secure`, `server_url`, `cloudflare_url`, `tool_calls_paused`, `device_type` | `VERIFIED` | `STUDIO_API` §3.1, §6.1 (E5) | P4-6 | Observed Studio versions are logged at startup. |
| 1.4 | Owner API key over `Authorization: Bearer`, resolves to `role:"owner"`, `via_api_key:true` | `VERIFIED` | `STUDIO_API` §2.1 (E5) | P2-1 / P4-1 | The owner performs a one-time key creation in Studio → Settings → API; the key is a secret we never display. |
| 1.5 | `X-API-Key` accepted as an alternative header | `VERIFIED WITH CAVEAT` | `STUDIO_API` §2.1; `P1-1` §4.1 | P4-1 | Studio accepts it; we deliberately standardise on `Authorization` and never send both. |
| 1.6 | Server identity proof `GET /api/auth/identity?nonce=` (HMAC over nonce + peer) | `VERIFIED WITH CAVEAT` | `STUDIO_API` §2.3 (E6) | P4-6 | Only padded base64url nonces work; a stripped-padding nonce returns `400`. Optional preflight, never a security boundary. |
| 1.7 | Public OpenAPI document (700 paths / 843 operations, sha256 recorded) | `VERIFIED` | `STUDIO_API` §1.2 (E1) | P1-2 (done) | Not a runtime dependency; it is evidence and a drift check. |
| 1.8 | Distinguishing "Studio down" vs "credential rejected" vs "no model loaded" | `VERIFIED` | `STUDIO_API` §6.2 (E2, E3, E4, E7) | P4-6 | The bot says which of the three it is instead of "something failed". |
| 1.9 | Keyless (no-credential) Studio access | `NOT PRESENT` | `P1-1` §6; `STUDIO_API` §1.4 | — | Never relied on; keyless scope is off on this build and would not cover MCP anyway. |
| 1.10 | Session-JWT login (`/api/auth/login`, `/desktop-login`, …) | `OUT OF SCOPE` | ADR-001 §3; `STUDIO_API` §1.4 | — | One owner key, no password storage, no JWT minting. |
| 1.11 | Version-drift detection at startup (app vs package vs this matrix) raising a capability warning | `PLANNED` | `STUDIO_API` §9.3; `INTEGRATION` §1 | P4-6 | After a Studio upgrade the bot warns and degrades instead of failing silently. |
| 1.12 | Studio is bound to loopback only on this host, no TLS, no tunnel | `VERIFIED` | `INTEGRATION` §2; `STUDIO_API` §6.1 | — | Nothing leaves the machine except Telegram traffic. |
| 1.13 | Our config refuses a non-loopback `studio.base_url` without a hand-edited override | `PLANNED` | `INTERFACES` §4.5.3; ADR-001 §5; SR-01 | P2-1 | A remote Studio URL is a startup error, not a quiet LAN deployment. |
| 1.14 | Studio install provenance and update status read (`install_source`, `update-status`) | `VERIFIED` | `P1-1` §2; `STUDIO_API` §3.5 | P4-6 | Read-only provenance shown in status. |
| 1.15 | Triggering a Studio self-update, restart or shutdown | `OUT OF SCOPE` | `STUDIO_API` §7.2 (`/api/shutdown`, desktop shutdown) | — | Updating Studio stays a manual, owner-driven action. |

## 2. Models

| ID | Capability | Status | Evidence | Phase / test owner | User-facing note |
| --- | --- | --- | --- | --- | --- |
| 2.1 | `GET /v1/models` — downloaded **chat-capable** models with `loaded`/`quant` | `VERIFIED WITH CAVEAT` | `STUDIO_API` §5.1, §5.2 (E8) | P4-2 | Lists what can chat (2 entries at baseline), not everything on disk; the first call after start can take minutes. |
| 2.2 | Catalog kept off every request path (background refresh + cached snapshot) | `PLANNED` | `STUDIO_API` §5.3, §5.4; `INTERFACES` `studio.catalog_read_timeout_s` 600 | P4-2 | A cold catalog must never delay a reply or a notification. |
| 2.3 | `GET /api/models/local` — everything discovered on disk/in HF cache (13 entries incl. diffusion) | `VERIFIED` | `STUDIO_API` §5.1, §5.2 (E7) | P4-2 | "On this machine" is a different question from "can chat". |
| 2.4 | `GET /api/models/list` — curated browse/download catalog | `VERIFIED WITH CAVEAT` | `STUDIO_API` §5.1, §5.2 (E7) | P4-2 | Never used as inventory: its 22 entries are mostly not installed. |
| 2.5 | `GET /api/models/cached-models` semantics (empty despite 13 local entries) | `UNVERIFIED` | `STUDIO_API` §5.1, §8 | P4-2 next test | Not used by any feature; do not present it as a cache view. |
| 2.6 | `GET /api/inference/loaded-models` — cheap resident-state probe (84 ms) | `VERIFIED` | `STUDIO_API` §5.1 (E7, E12) | P4-6 | "Is a model loaded?" is answered in milliseconds; empty means "no model", not an error. |
| 2.7 | `GET /v1/status` — full inference state (149 keys: `active_model`, `loaded`, `serving`, `load_in_flight`, `context_length`) | `VERIFIED WITH CAVEAT` | `STUDIO_API` §3.2 (E12) | P4-2 / P4-6 | Used for detail only; its `is_vision` flag is not trustworthy on this build (see 2.16). |
| 2.8 | `GET /v1/load-progress` — `phase`, `bytes_loaded`, `fraction` | `VERIFIED` | `STUDIO_API` §3.2 (E12) | P4-2 | Enables an honest "loading model…" state instead of a timeout. |
| 2.9 | Explicit `POST /v1/load` (response shape, `load_request_id`, progress phases) | `UNVERIFIED` | `STUDIO_API` §7.2, §8 | P4-2 next test | Not used: a chat call auto-loads (2.12). |
| 2.10 | Explicit `POST /v1/unload` (`force_cancel_active`, `409` with an active chat) | `UNVERIFIED` | `STUDIO_API` §7.2, §7.3, §8 | P4-2 next test | "Unload from the phone" is not promised. |
| 2.11 | An API key **cannot** unload a chat model loaded from a local folder | `UNVERIFIED` | `INTEGRATION` §4.2 (installed `studio/MCP.md` known limits); `STUDIO_API` §7.4.4 | P4-2 | Model lifecycle control is partial at best; never describe it as "unload anything". |
| 2.12 | A chat call with a downloaded model id **auto-loads** it | `VERIFIED` | `STUDIO_API` §4.1 (E10, E11) | P4-3 | The first message after Studio start can take a load's worth of time (observed 7 s here, unbounded in principle). |
| 2.13 | One resident model at a time (`multi_model_mode:"off"`) on a 6 GB GPU | `VERIFIED WITH CAVEAT` | `STUDIO_API` §5.6, §7.4.6 (E12, E16) | P4-2 | Loading a second model evicts or fails; 0.92 GB VRAM free with a 4B Q4 resident. Serialise model-changing operations. |
| 2.14 | `supports_tools` reported per model | `VERIFIED` | `STUDIO_API` §3.2 (E12) | P4-2 | A reported flag, not proof that a tool round-trip works (2.15). |
| 2.15 | A model actually performing tool calls through `/v1/chat/completions` | `UNVERIFIED` | `STUDIO_API` §4.6, §8 | P4-3 next test | Not advertised; the gateway's own tools are called by Studio, not by us. |
| 2.16 | Vision capability of a model (`/v1/status.is_vision` vs `/api/models/check-vision/{id}`) | `UNVERIFIED` | `STUDIO_API` §5.5 (E12 = `true`, E17 = `false`, same instant) | P5-4 (resolve before any upload path) | The two signals contradict each other on a text GGUF; image input fails closed until a probe proves otherwise. |
| 2.17 | Audio-capable model (`is_audio`) | `UNVERIFIED` | `STUDIO_API` §3.2, §4.6 | P5-5 | Not advertised. |
| 2.18 | Embeddings (`POST /v1/embeddings`) | `UNVERIFIED` | `STUDIO_API` §3.3, §4.6 | none planned | No planned feature depends on it. |
| 2.19 | Model download / delete from our product | `OUT OF SCOPE` | `STUDIO_API` §7.2 | — | Downloads stay in Studio (GBs, VRAM and disk effects we do not manage). |
| 2.20 | Per-persona model pinning | `OUT OF SCOPE` | `STUDIO_API` §4.1; `INTERFACES` Q-4.10 | — | A persona is a prompt plus parameters; the resident model answers. |
| 2.21 | Model list/state on Telegram (`/model`, status line) | `PLANNED` | `STUDIO_API` §5.4; `WORKPLAN` P4-2 | P4-2 / P3-2 | Shows resident model, quant and context; no switching promise. |

## 3. Chat

| ID | Capability | Status | Evidence | Phase / test owner | User-facing note |
| --- | --- | --- | --- | --- | --- |
| 3.1 | Non-streaming `POST /v1/chat/completions` | `VERIFIED` | `STUDIO_API` §4.2 (E11) | P4-3 | The OpenAI-compatible path works against the resident model. |
| 3.2 | Streaming (SSE): `data: <json>` frames, blank-line separated, terminal `data: [DONE]`, `finish_reason` semantics | `VERIFIED` | `STUDIO_API` §4.3 (E13, E19) | P4-3 | Replies can be shown as they are generated. |
| 3.3 | Streamed usage and `timings` via `stream_options.include_usage` | `VERIFIED` | `STUDIO_API` §4.3 (E14) | P4-3 | Token counts are available for status/telemetry. |
| 3.4 | Cancellation by closing the HTTP stream (generation stops; `active-generations.count` returns to 0) | `VERIFIED` | `STUDIO_API` §4.4 (E15) | P4-3 | "Stop" actually stops; implemented as a disconnect, not a cancel call. |
| 3.5 | Explicit cancel (`POST /api/inference/cancel`, `cancel_id`) | `UNVERIFIED` | `STUDIO_API` §4.4, §8 | P4-3 next test | Not used; disconnect is the verified path. |
| 3.6 | Tool calling through chat (`tools`, `tool_choice`, `enable_tools`) | `UNVERIFIED` | `STUDIO_API` §4.6, §8; `MCP_TOOLS` §6.2 | P4-3 next test | Phone chat is tool-free by default (11.1); do not promise tool use in Telegram chat. |
| 3.7 | Image input (`image_base64`) | `UNVERIFIED` | `STUDIO_API` §4.6, §5.5 | P5-4 | Blocked by the vision contradiction (2.16). |
| 3.8 | Audio/video input and audio output (`modalities`) | `UNVERIFIED` | `STUDIO_API` §4.6 | P5-5 / P5-6 | Not advertised. |
| 3.9 | `/v1/responses`, `/v1/messages`, `/v1/completions` | `UNVERIFIED` | `STUDIO_API` §3.3, §4.6 | only if a feature needs them | Chat is the supported path; the others are declared only. |
| 3.10 | `response_format` guided JSON | `UNVERIFIED` | `STUDIO_API` §4.6 | P4-3 | No structured-output guarantee is offered to users. |
| 3.11 | Reasoning toggles (`enable_thinking`, `reasoning_effort`, `preserve_thinking`) | `UNVERIFIED` | `STUDIO_API` §4.6 | P4-3 | Not exposed as a user control. |
| 3.12 | Prompt token counting (`POST /v1/chat/count_tokens`) | `UNVERIFIED` | `STUDIO_API` §8 | P4-3 | We use the usage numbers from real calls instead. |
| 3.13 | Usage block on non-streaming responses (`prompt/completion/total` + `*_details`) | `VERIFIED` | `STUDIO_API` §4.2 (E11) | P4-3 | Always present on this build. |
| 3.14 | Context length reported per loaded model (`context_length` 24,192, native 262,144, `vram_fit_context_length`) | `VERIFIED` | `STUDIO_API` §5.2 (E9), §5.6 (E12) | P4-2 | Real usable context is the VRAM-fit value, not the native maximum. |
| 3.15 | Context-overflow policy (`context_overflow:"error"`) returning a typed `400` | `UNVERIFIED` | `STUDIO_API` §7.3 | P4-3 | Long conversations are trimmed by us; we do not promise server-side overflow handling. |
| 3.16 | Parallel decoding slots (`parallel_slots: 4`) | `VERIFIED WITH CAVEAT` | `STUDIO_API` §4.4 (E15) | P4-3 | Concurrent turns share one GPU; the bot queues model work instead of fanning out. |
| 3.17 | `n>1`, `logprobs`, and other declared-only parameters | `UNVERIFIED` | `STUDIO_API` §4.6 | P4-3 if ever needed | Not used. |
| 3.18 | Phone chat: a Telegram message becomes a Studio chat and the answer returns to Telegram | `PLANNED` | `REQUIREMENTS_REVISED` use case 3; `WORKPLAN` P4-3 | P4-3 / P3-4 | The primary "ask from the phone" flow; not implemented yet. |
| 3.19 | Streaming the answer into one Telegram message by editing it | `PLANNED` | `INTERFACES` Q-4.9 (`telegram.edit_interval_ms` 1000) | P3-5 | Replies appear progressively, coalesced once per second. |
| 3.20 | Studio's own chat history, threads and context windows | `OUT OF SCOPE` | `ARCHITECTURE` §2.3 | — | We store transport history for restart/persona continuity only; Studio remains the owner of its chats. |

## 4. Jobs and training

| ID | Capability | Status | Evidence | Phase / test owner | User-facing note |
| --- | --- | --- | --- | --- | --- |
| 4.1 | `GET /api/train/status` training FSM (`phase`, `is_training_running`, `details`, `metric_history`) | `VERIFIED` | `STUDIO_API` §3.4 (E16) | P4-4 | "Is training running?" is answerable. |
| 4.2 | `GET /api/train/runs` run history | `VERIFIED` | `STUDIO_API` §3.4 (E16) — returned `{"runs":[],"total":0}` | P4-4 | Works, but the baseline had no runs; an empty list is normal. |
| 4.3 | `GET /api/train/runs/{run_id}` run detail | `UNVERIFIED` | `STUDIO_API` §3.4, §8 | P4-4 next test (needs one run) | Run drill-down is not promised until a run exists to read. |
| 4.4 | `GET /api/train/metrics` live metrics (`loss_history`, `lr_history`, …) | `VERIFIED` | `STUDIO_API` §3.4 (E16) | P4-4 | Loss/lr curves can be summarised. |
| 4.5 | `GET /v1/fine_tuning/jobs` OpenAI-compatible job list | `VERIFIED` | `STUDIO_API` §3.4 (E16) | P4-4 | Alternative view of the same state. |
| 4.6 | Job detail, events and checkpoints (`/v1/fine_tuning/jobs/{id}/{events,checkpoints}`) | `UNVERIFIED` | `STUDIO_API` §3.4 | P4-4 | Not advertised; no jobs existed to probe. |
| 4.7 | `POST /api/train/progress` SSE progress stream | `UNVERIFIED` | `STUDIO_API` §3.4 | P4-4 | Not used; polling the read routes is enough. |
| 4.8 | Training start/stop/reset and job create/cancel/pause/resume routes **exist** in Studio | `UNVERIFIED` | `STUDIO_API` §3.4, §7.2 (declared, never executed) | P4-4, only with explicit owner approval | These exist but we treat them as untouchable (4.9). |
| 4.9 | Unsloth Remote exposes training control from Telegram | `OUT OF SCOPE` | `ARCHITECTURE` §2.3; `REQUIREMENTS_REVISED` | — | Read-only by decision: starting a multi-hour GPU job from a phone tap is not worth the risk. |
| 4.10 | One training job at a time and the `409`/`429`/`503` admission answers | `UNVERIFIED` | `STUDIO_API` §7.3 | P4-4 / P4-6 | Not verified, so not reported as "GPU busy" until it is. |
| 4.11 | Diffusion training state (`/api/train/diffusion/status`) | `UNVERIFIED` | `STUDIO_API` §3.4 | not exposed | Out of the product's surface. |
| 4.12 | Data Recipes (`/api/data-recipe/*`, one job at a time, ids not account-scoped) | `OUT OF SCOPE` | `MCP_TOOLS` §9; `STUDIO_API` §3.6; `INTEGRATION` §4.4 | — | Not exposed; the id scoping weakness alone rules it out of a shared-key surface. |
| 4.13 | Training/job status summarised on Telegram | `PLANNED` | `WORKPLAN` P4-4 | P4-4 / P3-2 | Status only: phase, step, loss, ETA. |
| 4.14 | An internal job scheduler/watchdog inside Unsloth Remote | `OUT OF SCOPE` | `REQUIREMENTS_REVISED` ("explicitly reduced"); ADR-002 §6 | — | Studio drives; we transport. A watchdog can be reconsidered later only if the owner asks. |

## 5. System and GPU

| ID | Capability | Status | Evidence | Phase / test owner | User-facing note |
| --- | --- | --- | --- | --- | --- |
| 5.1 | `GET /api/system` — platform, CPU, RAM, disk, GPU telemetry, `export_supported`, `video_supported` | `VERIFIED` | `STUDIO_API` §3.5, §6.1 (E16) | P4-6 | Machine health can be reported without loading torch. |
| 5.2 | `GET /api/system/hardware` — versions (`unsloth`, `torch`, `transformers`, `cuda`, `rocm`, `mlx`) | `VERIFIED` | `STUDIO_API` §3.5 (E16) | P4-6 | Version drift is visible to the owner. |
| 5.3 | `GET /api/system/gpu-visibility` — effective GPU pool and backend | `VERIFIED` | `STUDIO_API` §3.5 (E16) | P4-6 | Which GPUs Studio will actually use (one here). |
| 5.4 | `GET /api/system/live` — live counters and child processes (`llama-server`, Studio) | `VERIFIED` | `STUDIO_API` §3.5 (E16) | P4-6 | Shows which processes hold the machine. |
| 5.5 | `GET /api/train/hardware` — VRAM free/used, utilisation, temperature for training | `VERIFIED` | `STUDIO_API` §3.5 (E16) | P4-4 / P4-6 | VRAM headroom before a training or load decision. |
| 5.6 | `GET /api/system/disk` | `UNVERIFIED` | `STUDIO_API` §3.5 (declared only) | P4-6 | Disk figures come from `/api/system` (5.1) instead. |
| 5.7 | VRAM is the scarce resource (6 GB total, 0.92 GB free with a 4B Q4 resident) | `VERIFIED WITH CAVEAT` | `STUDIO_API` §6.1 (E16), §7.4.6 | P4-2 / P4-6 | Only one model or one training job fits; the bot serialises instead of queueing GPU work invisibly. |
| 5.8 | GPU-busy / `503` / `retry_after` behaviour across chat, load and training | `UNVERIFIED` | `STUDIO_API` §7.3; `INTEGRATION` I-8 | P4-6 next test | The bot will not claim "GPU busy, retry" until the real answers are recorded. |
| 5.9 | GPU/system facts obtained only over HTTP from Studio (no CUDA, no torch in our process) | `VERIFIED` | `STUDIO_API` §3.5; ADR-001 §2 | — | Unsloth Remote installs no GPU stack and cannot disturb the Studio environment. |
| 5.10 | Health/GPU snapshot on Telegram (status command) | `PLANNED` | `WORKPLAN` P3-2 / P4-6 | P3-2 / P4-6 | A short status card: Studio up/down, model, VRAM, catalog age. |
| 5.11 | Starting/stopping Studio, changing GPU drivers or backend settings | `OUT OF SCOPE` | ADR-001 §5 | — | Studio's lifecycle stays the owner's. |

## 6. External MCP client behaviour and the upstream gateway

`MCP_TOOLS` labels most of this `DOCUMENTED-SOURCE`, which is `UNVERIFIED` here (rule 0.2.2):
the source of the *installed* build says it, nobody watched it happen. The one controlled
end-to-end test is P7-4.

| ID | Capability | Status | Evidence | Phase / test owner | User-facing note |
| --- | --- | --- | --- | --- | --- |
| 6.1 | `/api/mcp/` router present at runtime: 17 paths / 19 operations (list, create, update, delete, refresh, test, import, tools) | `VERIFIED` | `MCP_TOOLS` §2.1 (P1) | P7-4 | Registration is possible over HTTP, not only in the UI. |
| 6.2 | Registering our gateway results in a working, callable tool connection | `UNVERIFIED` | `MCP_TOOLS` §2.2–§2.6 | P7-4 (M-1) | The single most important unverified item in the product; acceptance criterion 1. |
| 6.3 | An API key (not a UI session) may register an `http(s)` server | `UNVERIFIED` | `MCP_TOOLS` §2.3 | P7-4 | Setup can be a documented step; a UI registration is still recommended so the owner can see and revoke it. |
| 6.4 | Creation does not probe the server (a dead URL is accepted silently) | `UNVERIFIED` | `MCP_TOOLS` §2.4 | P7-4 | Registration success is not proof of reachability; the first chat send is. |
| 6.5 | Streamable HTTP is chosen for any URL without an `/sse` path segment | `UNVERIFIED` | `MCP_TOOLS` §3.1 (S20, S52) | P7-4 | Our path is `/mcp`, never `/sse`. |
| 6.6 | Loopback MCP client is built with `trust_env=False` (no proxy can intercept) | `UNVERIFIED` | `MCP_TOOLS` §3.2 (S17) | P7-4 | The bearer token cannot be routed through a proxy. |
| 6.7 | Discovery budget: 8.0 s end-to-end for `initialize` + `tools/list` | `UNVERIFIED` | `MCP_TOOLS` §4.1, §5.1 (S18) | P7-4 (M-2) | Hard requirement on us: if the gateway is slow or down at chat-send time, the agent loses the tools. |
| 6.8 | Failed-probe cool-off of 60 s, during which the tools are invisible | `UNVERIFIED` | `MCP_TOOLS` §4.1 | P7-4 | An outage can silently mute the notification channel for a minute; documented for the owner. |
| 6.9 | Tool naming `mcp__<16-hex-server-id>__<tool>` under the 64-char OpenAI limit, with aliasing on collision | `UNVERIFIED` | `MCP_TOOLS` §4.4 (S33, S34) | P7-4 | Our names are short on purpose so they appear verbatim in the model's prompt. |
| 6.10 | `GET /api/mcp/servers/{id}/tools` answers from cache, `409` when cold | `UNVERIFIED` | `MCP_TOOLS` §4.3 (S8) | P7-4 | Diagnostics only. |
| 6.11 | Tool-call budget `tool_call_timeout`, default 300 s | `UNVERIFIED` | `MCP_TOOLS` §5.1 (S42, S46) | P4-3 / P7-4 | Sets the outer bound on a blocking approval; our own maximum is 240 s. |
| 6.12 | Retry semantics: reconnect + replay **once** before dispatch or after `404`; **no** replay after a transport error | `UNVERIFIED` | `MCP_TOOLS` §5.2 (S28) | P4-10 / P7-4 | Studio may deliver the same approval request twice; idempotency is ours by contract (`INTERFACES` §3.9). |
| 6.13 | Permission modes `off`/`auto`/`ask`/`full` and when a Studio approval card appears | `UNVERIFIED` | `MCP_TOOLS` §6.1 (S47) | P4-3 / P7-4 | In `ask` mode the owner gets two taps (Studio card, then Telegram). Documented, not suppressed. |
| 6.14 | `auto` mode produces **no** Studio card for our six tool names | `UNVERIFIED` | `MCP_TOOLS` §6.3 (INFERRED from the classifier) | P7-4 (M-4) | If wrong, the flow still works but with an extra tap on the PC. |
| 6.15 | The `400` confirm-gate matrix (`stream`, `X-Unsloth-Events: 1`, `permission_mode`) | `UNVERIFIED` | `MCP_TOOLS` §6.2 (S40, S41, S43) | P4-3 (M-3) | Shapes our phone-chat request; getting it wrong is a hard `400`. |
| 6.16 | Studio transmits **no** chat/thread/persona identity to the MCP server | `UNVERIFIED` | `MCP_TOOLS` §7.1 (S28, S38) | P7-4 | All events route to the owner chat; `task_id` is a display hint, never an authorisation boundary. |
| 6.17 | Paths `/mcp/decisions` and `/mcp/studio-tools` are answered in-process regardless of port | `UNVERIFIED` | `MCP_TOOLS` §1.3 (S19) | P7-4 (confirm) | The gateway path is `/mcp`; this can never become a config value. |
| 6.18 | Widget ingress `POST /api/mcp/servers/{id}/ui-tool-call` is callable with an API key | `UNVERIFIED` | `MCP_TOOLS` §4.5 (S12); `THREAT_MODEL` U-1 | TM-75 (release gate) | If `visibility: ["model"]` fails open, our tools could be called without a model; card wording carries the load. |
| 6.19 | The gateway token is stored in plaintext and readable by any Studio API-key holder | `UNVERIFIED` | `MCP_TOOLS` §2.3, §3.4 (S4, S14); `THREAT_MODEL` U-6 | P7-4 re-check every upgrade | Accepted risk AR-2: the token is treated as semi-public and stays communication-only. |
| 6.20 | `PUT` of url/headers invalidates the tool cache and closes open sessions (rotation path) | `UNVERIFIED` | `MCP_TOOLS` §2.5 (S6) | P7-4 / P7-6 | Rotation is a documented two-step procedure, not a restart. |
| 6.21 | Our upstream gateway: `127.0.0.1:8790/mcp`, streamable HTTP, six communication tools, static discovery | `PLANNED` | `INTERFACES` §3.1–§3.7 | P4-8 / P4-9 | Not built yet; this is the channel the product exists for. |
| 6.22 | A Studio agent calls `notify_user` and the owner receives it on Telegram | `PLANNED` | ADR-002 §3; `WORKPLAN` P7-5 | P7-5 (M-1) | The first acceptance criterion of the product. |
| 6.23 | Session reuse when the caller supplies `thread_id` (fewer round trips per tool call) | `UNVERIFIED` | `MCP_TOOLS` §7.3 (S37) | P4-3 | Optimisation only; correctness must not depend on it. |
| 6.24 | stdio-transport external MCP servers | `OUT OF SCOPE` | `MCP_TOOLS` §2.3 (needs a UI session), §8.2 | — | Our gateway is HTTP on loopback; no process spawning. |
| 6.25 | OAuth for our gateway | `OUT OF SCOPE` | `MCP_TOOLS` §2.2, §8.1 | — | A static bearer header is enough for a loopback server. |

## 7. Studio's own MCP server (downstream path — optional, not promised)

| ID | Capability | Status | Evidence | Phase / test owner | User-facing note |
| --- | --- | --- | --- | --- | --- |
| 7.1 | `GET /mcp/` returns `404` — Studio's own MCP server is off | `VERIFIED` | `MCP_TOOLS` §9 (P2); `P1-1` §7 | — | Off by default on this install. |
| 7.2 | `GET /mcp/decisions/` returns `401` — Decisions MCP is on and key-gated | `VERIFIED` | `MCP_TOOLS` §9 (P3); `P1-1` §7 | — | Internal Studio surface; not our channel. |
| 7.3 | Studio MCP tool catalogue (`studio_status`, `chat`, `load_model`, `start_training`, `transcribe`, …) enumerable | `NOT PRESENT` | `P1-1` §7; `MCP_TOOLS` §9 | — | Cannot be listed while the server is off, and we will not enable it. |
| 7.4 | Enabling Studio's own `/mcp/` server | `OUT OF SCOPE` | ADR-001 §3.4; ADR-002 §7 | — | Never touched, in either direction. |
| 7.5 | Using `/mcp/decisions/` in the product | `OUT OF SCOPE` | `MCP_TOOLS` §9 | — | Not a substitute for chat and not a dependency. |
| 7.6 | Downstream client: invoking Studio tools from the phone | `OUT OF SCOPE` | `REQUIREMENTS_REVISED` ("optional"); ADR-002 §7 | — | Deferred; nothing in the primary flow needs it. |
| 7.7 | Studio MCP prompts (`make_short_film`, `build_dataset_and_train`) | `NOT PRESENT` | `MCP_TOOLS` §9; `P1-1` §7 | — | Unreachable on this configuration. |

## 8. Telegram

Telegram is a third-party platform, so most rows are `PLANNED` (our side) or `UNVERIFIED`
(platform limits the brief assumes but we have not measured).

| ID | Capability | Status | Evidence | Phase / test owner | User-facing note |
| --- | --- | --- | --- | --- | --- |
| 8.1 | Long polling, outbound only, no inbound port or public URL | `PLANNED` | `REQUIREMENTS_REVISED` must-have; `INTERFACES` §4.5.3 (`telegram.webhook_url` must be null) | P3-1 | Works behind NAT, CGNAT or a phone hotspot; nothing to port-forward. |
| 8.2 | Webhook mode | `OUT OF SCOPE` | `INTERFACES` §4.5.3 (any value is a startup error) | — | No public exposure, so no webhook. |
| 8.3 | Owner allowlist; every other user gets one refusal and no routing | `PLANNED` | `SECURITY` §4.1; SR-10 | P3-1 / P3-6 | A stranger who finds the bot gets nothing. |
| 8.4 | Command and help/status surfaces | `PLANNED` | `WORKPLAN` P3-2 | P3-2 | The exact command list is frozen at P3-2, not here. |
| 8.5 | Inline approval and question cards with validated callbacks | `PLANNED` | `SECURITY` §4.2; SR-11; `INTERFACES` §3.6.3 | P3-3 | Approve/Reject from the phone, one card per request. |
| 8.6 | Forged or replayed callback rejection (owner id + chat id + resolvable id + message id) | `PLANNED` | SR-11; TM-91 | P3-3 | Tapping an old or foreign card changes nothing. |
| 8.7 | Streaming a reply by editing one message in place | `PLANNED` | `INTERFACES` Q-4.9 | P3-5 | Progressive output without a wall of messages. |
| 8.8 | Sending and receiving files | `PLANNED` | `WORKPLAN` P5-2 / P5-8 | P5-2 / P5-8 | A file in Telegram can become an artifact; `send_file` can send one back. |
| 8.9 | Message length limit (4096) and our 4000-char chunking | `UNVERIFIED` | `THREAT_MODEL` U-5, O-8; `INTERFACES` `telegram.message_chunk_chars` 4000 | P3-5 / P5-8 | Long answers are split; the exact platform ceiling is re-checked at P5-8. |
| 8.10 | Bot download and upload ceilings (20 MiB / 50 MiB) | `UNVERIFIED` | `THREAT_MODEL` U-5; `SECURITY` MC-01 | P5-8 | Files above the ceiling are refused with a clear message; no "any size" promise. |
| 8.11 | Telegram send-rate limits and the bot's own throttling | `UNVERIFIED` | `SECURITY` §5.6 (our limits); platform rates not measured | P3-5 | Bursts are coalesced and rate-limited rather than hammering the API. |
| 8.12 | Inline keyboards surviving a bot restart | `UNVERIFIED` | `THREAT_MODEL` U-3 | TM-45 (P3-3) | If they do not, the documented fallback is `/approve <id>`; both are planned. |
| 8.13 | Reconnection, backoff and update de-duplication across restarts | `PLANNED` | `WORKPLAN` P3-1 / P3-5; `INTERFACES` `telegram.update_dedupe_ttl_s` | P3-1 / P3-5 | A dropped connection self-heals; no duplicate replies after a restart. |
| 8.14 | Notification policy, deduplication and quiet hours | `PLANNED` | `WORKPLAN` P7-1 | P7-1 | Progress messages do not become noise. |
| 8.15 | Group chats, channels, topics and forwarded-origin chats | `OUT OF SCOPE` | `SECURITY` §4.1 | — | Private chat with the owner only. |
| 8.16 | Multi-user / team operation, including multi-user approvals | `OUT OF SCOPE` | SR-12 / SR-13 | — | One owner. Studio transmits no session identity, so attribution is impossible anyway. |
| 8.17 | End-to-end secrecy of Telegram messages | `NOT PRESENT` | `THREAT_MODEL` AR-9 | — | Telegram retains bot messages; secret-shaped text is scanned and blocked before send, but nothing is E2E-secret. |

## 9. Media

The three audio paths are deliberately separate: **transcription** (speech to text),
**audio understanding** (a chat model hearing the audio) and **speech generation**. None of
the three is verified, and no row here assumes raw video input.

| ID | Capability | Status | Evidence | Phase / test owner | User-facing note |
| --- | --- | --- | --- | --- | --- |
| 9.1 | Image ingest with magic-byte typing (JPEG/PNG/WEBP/GIF), size cap, generated names | `PLANNED` | `SECURITY` MC-01…MC-04; P5-2 / P5-3 | P5-2 / P5-3 | A photo is stored safely and described by its real bytes, not its extension. |
| 9.2 | Image → Studio vision input (`image_base64`) | `UNVERIFIED` | `STUDIO_API` §5.5, §4.6 | P5-4 (blocked by 2.16) | Refused until the vision gate is proven; the bot says so instead of pretending. |
| 9.3 | A Studio-generated image reaching Telegram | `UNVERIFIED` | `STUDIO_API` §3.6 (`/v1/images/generations` declared), §1.4 (galleries are public-by-design signed URLs we must not proxy) | P5-4 (no verified egress path) | Image *generation* is not a product feature. |
| 9.4 | Audio transcription (ASR) over HTTP | `UNVERIFIED` | `STUDIO_API` §3.6 (`/api/whisper` declared, deliberately unprobed) | P5-5 next test | Voice notes are stored; turning them into text is not promised. |
| 9.5 | Studio MCP `transcribe` / `analyze_audio` tools | `NOT PRESENT` | `MCP_TOOLS` §9 (server off) | — | Unreachable on this configuration. |
| 9.6 | Audio understanding by a chat model (`audio_base64`, `is_audio`) | `UNVERIFIED` | `STUDIO_API` §4.6 | P5-5 | Not advertised. |
| 9.7 | Speech generation (`/v1/audio/*`) | `UNVERIFIED` | `STUDIO_API` §3.6 | not planned | Not a product feature. |
| 9.8 | Voice-note (Ogg/Opus) ingest as an artifact | `PLANNED` | `SECURITY` MC-03, MC-13; P5-5 | P5-5 | A voice note is kept as a file with a checksum; nothing is executed or auto-extracted. |
| 9.9 | Video input to a chat model | `UNVERIFIED` | `STUDIO_API` §4.6 (`video_base64` declared); `/api/system.video_supported` is a platform flag, not evidence of chat input | P5-6 | Not assumed. `video_supported:true` does not mean "send a video". |
| 9.10 | Video frame-extraction / vision pipeline | `OUT OF SCOPE` | `REQUIREMENTS_REVISED` (deferred); `WORKPLAN` P5-6 marked optional | — | No pipeline is promised; rely on Studio where it exists. |
| 9.11 | Documents (PDF/TXT/MD/JSON/CSV/DOCX) ingested as bytes with optional text extraction | `PLANNED` | `SECURITY` MC-02, MC-03; P5-7 | P5-7 | Text extraction is opt-in and size-capped; archives are never auto-extracted. |
| 9.12 | ZIP/OOXML classified, stored and reported without unpacking | `PLANNED` | `SECURITY` MC-08, MC-15 | P5-3 | A zip is a file, not an instruction to expand 200 MiB. |
| 9.13 | Studio artifact → Telegram via `send_file` (opaque `artifact_id`, never a path) | `PLANNED` | `INTERFACES` §3.5, §3.6.2; `SECURITY` MC-12 | P4-9 / P5-8 | The agent can hand back a file it produced *and we stored*; it cannot ask for an arbitrary path. |
| 9.14 | Binary media stored in SQLite | `OUT OF SCOPE` | `AGENTS.md` ("binary media never goes into SQLite"); MC-10 | — | Bytes live on disk with a digest; the database holds metadata only. |
| 9.15 | EXIF/GPS stripping or in-place media rewriting | `OUT OF SCOPE` | `SECURITY` MC-14 | — | Files are stored as received; no derived metadata decisions in v1. |
| 9.16 | Studio-side document ingestion / RAG into a chat | `UNVERIFIED` | `STUDIO_API` §3.6 (`/api/rag/*` unprobed) | P5-7 (only if needed) | Publishing a document into a Studio knowledge base is not a promised flow. |
| 9.17 | Media quota, retention and cleanup (7 d TTL, 5 GiB quota, LRU) | `PLANNED` | `SECURITY` MC-11; `INTERFACES` `media.*` | P5-1 | Storage does not grow without bound and never evicts a pending send. |

## 10. Security and approvals

| ID | Capability | Status | Evidence | Phase / test owner | User-facing note |
| --- | --- | --- | --- | --- | --- |
| 10.1 | Gateway binds `127.0.0.1:8790` only, with no override flag | `PLANNED` | `INTERFACES` §3.1, §3.4.2; SR-01 | P4-8 | Unreachable from the network, by construction. |
| 10.2 | Dedicated `urg_` gateway token, pairwise distinct from the Studio key and the Telegram token | `PLANNED` | `SECURITY` §1; SR-06 | P2-1 / P4-8 | Three separate secrets, three separate blasts; a leak of one does not open the others. |
| 10.3 | Constant-time token comparison with a byte-identical `401` for every failure | `PLANNED` | SR-04; `INTERFACES` §3.4.1 | P4-10 (TM-01, TM-02) | A wrong token learns nothing, not even whether it was close. |
| 10.4 | Planned rotation and emergency revocation (grace 0, pending records expired) | `PLANNED` | SR-05; `INTERFACES` §3.4.3; `SECURITY` §3.2–§3.3 | P7-6 | The token can be replaced, or killed outright, without losing track of what was pending. |
| 10.5 | The gateway token is readable inside Studio (`studio.db`, `GET /api/mcp/servers/`) | `UNVERIFIED` | `MCP_TOOLS` §2.3, §3.4; AR-2; `THREAT_MODEL` U-6 | P7-4 (re-check each upgrade) | Accepted and bounded: the token can only reach the owner's chat, and only the six tools. |
| 10.6 | An approval is bound to exactly the text the owner saw (fingerprint = rendered card) | `PLANNED` | SR-16, SR-21; `INTERFACES` §3.6.3 | P7-2 (TM-76) | What you approve is what was hashed; overflow is refused, never truncated. |
| 10.7 | Expiry plus a bounded decision window (300 s default) and bounded replay | `PLANNED` | ADR-003; SR-22 | P7-2 (TM-79) | A stale approval cannot be used later; after the window the id behaves as if it never existed. |
| 10.8 | Pending approvals survive a restart, and a card is never sent twice | `PLANNED` | SR-27; `INTERFACES` §3.15 | P7-6 (TM-41) | Restarting the bot does not lose or duplicate a decision. |
| 10.9 | Append-only audit (one row per call, decision and send, 30 d retention) | `PLANNED` | SR-32, SR-33; `SECURITY` §9 | P2-2 / P4-10 | Every notification and decision can be reconstructed, without storing message bodies. |
| 10.10 | Outbound secret-shape scan before anything reaches Telegram | `PLANNED` | SR-17, B-2; `SECURITY` §6 | P4-9 (TM-78) | Text that looks like a credential is refused instead of published to a third-party cloud. |
| 10.11 | Media validation: magic bytes, size pre-check, traversal/symlink rejection, archive limits | `PLANNED` | `SECURITY` MC-01…MC-20 | P5-3 (MT-01…MT-18) | A hostile file is refused at the door; nothing received is ever executed. |
| 10.12 | Redaction of every secret shape in logs at every level | `PLANNED` | SR-34; `SECURITY` §9.2 | P2-4 (TM-68) | Support logs can be shared without leaking a token. |
| 10.13 | Suppressing Studio's own approval card from outside | `NOT PRESENT` | `MCP_TOOLS` §6.4 | — | In `ask` mode the owner taps twice (PC, then phone). We cannot remove Studio's card and will not try. |
| 10.14 | `permission_mode:"full"` from our bot's chat path | `OUT OF SCOPE` | `MCP_TOOLS` §6.4; SR-39 | — | The bot never disables Studio's own sandbox or approval mechanism. |
| 10.15 | Defence against a process running as the same OS user | `OUT OF SCOPE` | `THREAT_MODEL` AR-1 | — | Out of reach for any local-only design; loopback, ACLs, rotation and audit are the compensating controls. |
| 10.16 | Repository secret scan as a release gate | `PLANNED` | SR-08; `SECURITY` §11 (G-2) | P8-3 | A token cannot reach a commit. |

## 11. Product-level decisions and what they mean for users

| ID | Capability | Status | Evidence | Phase / test owner | User-facing note |
| --- | --- | --- | --- | --- | --- |
| 11.1 | Phone chat is tool-free (`studio.mcp_enabled_in_chat: false`) | `PLANNED` | `INTERFACES` Q-4.8, §4.5.3 | P4-3 | Asking the bot a question does not let it run Studio tools. Approvals come from Studio-side chats, where the agent is actually working. |
| 11.2 | A persona is a system prompt plus sampling parameters | `PLANNED` | `INTERFACES` Q-4.10; `WORKPLAN` P6-1 | P6-1 | Personas change tone and instructions, not the machine. |
| 11.3 | A persona cannot pin a Studio model; `model_id` is advisory display only | `VERIFIED WITH CAVEAT` | `STUDIO_API` §4.1 (E10); `INTERFACES` Q-4.10 | P6-1 / P4-3 | Whatever model is loaded answers; the persona cannot force a different one. |
| 11.4 | Chat always uses the resident model (`model` in the request is informational) | `VERIFIED WITH CAVEAT` | `STUDIO_API` §4.1, §7.4.3 (E10) | P4-3 | "Chat with model X" from the phone is not a feature. |
| 11.5 | Telegram conversation → persona/session mapping with independent history | `PLANNED` | `WORKPLAN` P6-2 / P6-3 | P6-2 | Each persona keeps its own thread; context does not leak between them. |
| 11.6 | Switching persona from Telegram | `PLANNED` | `WORKPLAN` P6-4 | P6-4 | One command switches the persona for that conversation. |
| 11.7 | Traceable, deduplicated notifications with a `task_id` hint | `PLANNED` | `WORKPLAN` P7-1; `INTERFACES` §3.5 | P7-1 | Updates are grouped, not repeated; `task_id` is a label, not a permission. |
| 11.8 | Model advisory display (resident model, quant, context) in status output | `PLANNED` | `STUDIO_API` §5.4; `WORKPLAN` P4-2 | P4-2 / P3-2 | The owner can always see which model is answering. |

## 12. Unsupported and out of scope

These are the consolidated "we do not do this, on purpose" decisions. Each is a refusal, not
a gap: most of them would be reachable by writing a little more code, and that is exactly why
they are listed.

| ID | Capability | Status | Evidence | Phase / test owner | User-facing note |
| --- | --- | --- | --- | --- | --- |
| 12.1 | Public exposure of Studio, the gateway or any internal service (`0.0.0.0`, LAN bind, tunnel, Cloudflare) | `OUT OF SCOPE` | `THREAT_MODEL` RR-3; ADR-001 §5; `REQUIREMENTS_REVISED` non-goals | — | The remote path is Telegram long polling. Nothing is published to the internet. |
| 12.2 | Arbitrary shell/exec or generic file read-write from Telegram or from any MCP tool | `OUT OF SCOPE` | `AGENTS.md` rule 3; RR-1; SR-20 | — | The bot runs typed operations only; there is no shell to reach, by design. |
| 12.3 | An internal autonomous agent engine, delegation framework or scheduler | `OUT OF SCOPE` | ADR-002 §6; `REQUIREMENTS_REVISED` ("explicitly reduced") | — | Studio is the runtime. We transport, approve, store and notify. |
| 12.4 | Blanket, remembered or automatic approvals ("approve all", "always allow", "don't ask again") | `OUT OF SCOPE` | RR-2, RR-4; SR-18 | — | Every approval covers exactly one described action, once. |
| 12.5 | Reading, importing or modifying Studio internals (`import studio.*`, `auth.db`, `studio.db`, settings writes) | `OUT OF SCOPE` | ADR-001 §2 | — | One HTTP contract and one owner-created key; Studio stays untouched and upgradeable. |
| 12.6 | Any feature that depends on an `UNVERIFIED` Studio route (tool calling, image/audio/video input, embeddings, `response_format`, reasoning toggles, explicit cancel/load/unload) | `UNVERIFIED` | rows 2.9–2.18, 3.5–3.12 | the named test in each row | Not promised. Each ships only after its test passes and this file is updated first. |
| 12.7 | Studio mutating UI endpoints (`/api/settings/*`, `/api/accounts/*`, `/api/providers/*`, model download/delete, `/api/hub/*`, `/api/shutdown`) | `OUT OF SCOPE` | `STUDIO_API` §3.6, §7.2 | — | Our client never calls them; they mutate global Studio state. |
| 12.8 | `/p/*` unauthenticated preview chat and the sandbox/signed-URL file relays | `OUT OF SCOPE` | `STUDIO_API` §1.4 | — | Public by design on Studio's side; we neither proxy nor rely on them. |
| 12.9 | Webhook, public API, web UI or cloud deployment of Unsloth Remote | `OUT OF SCOPE` | `REQUIREMENTS_REVISED` non-goals; `INTERFACES` `telegram.webhook_url` | — | One local process, two outbound channels, no inbound public surface. |
| 12.10 | A local RAG / embeddings index inside Unsloth Remote | `OUT OF SCOPE` | `STUDIO_API` §3.6 (`/api/rag/*` unprobed); row 2.18 | — | No document search engine is built here; Studio owns its own. |
| 12.11 | A Telegram approval that authorises Studio's own tool execution | `NOT PRESENT` | `THREAT_MODEL` AR-3; `MCP_TOOLS` §6.4 | — | Our approval tells the agent "the owner agreed to this text". It does not bind Studio's tool cards and cannot execute anything. |

---

## 13. Do not promise

The sentences below must not appear in a README, release note, chat reply or issue. Each one is
contradicted by a row above. This list is the acceptance test for user-facing copy.

1. **"Unload any model from your phone."** Unload is `UNVERIFIED` (2.10) and an API key cannot
   unload a locally-loaded chat model (2.11). Nothing is promised beyond "one model is resident".
2. **"Chat with any model you pick."** The resident model answers; `model` is informational
   (11.4). Switching models is a Studio action, not a bot feature (2.20).
3. **"Send a photo and the model will look at it."** Image input is `UNVERIFIED` and the vision
   signals contradict each other (2.16, 9.2). Fail closed until P5-4 resolves it.
4. **"Transcribe my voice notes."** No verified ASR path: the HTTP route is unprobed (9.4) and
   the MCP tool is unreachable (9.5).
5. **"Generate images / audio / video from Telegram."** Generation routes are declared only
   (9.3, 9.7) and there is no verified egress path from a Studio gallery to us.
6. **"Send me a video / watch this clip."** Raw video input is not assumed anywhere (9.9, 9.10).
7. **"Ask the bot and it will run Studio's tools."** The phone chat path is tool-free (11.1);
   Studio's own MCP server is off and out of scope (7.4, 7.6).
8. **"Approve once and it's approved everywhere."** An approval covers exactly one text, once
   (10.6, 12.4) and cannot bind Studio's own tool execution (12.11).
9. **"Start / stop training from the phone."** Read-only by decision (4.9); the control routes
   are untested and untouchable (4.8).
10. **"Tell me when the GPU is free."** GPU-busy semantics are unverified (5.8); we report VRAM
    and utilisation, not a guarantee of admission (4.10).
11. **"Works from anywhere, just open a port."** Loopback only, no tunnel, no public API
    (12.1, 12.9).
12. **"The bot can run a command / read a file for you."** There is no shell and no path tool
    (12.2); `send_file` takes an opaque artifact id (9.13).
13. **"Studio's MCP tools are available through Unsloth Remote."** They are off on this build
    (7.1, 7.3) and enabling them is out of scope (7.4).
14. **"Your Studio chat history is in the bot."** Studio owns chats and context (3.20); we keep
    transport history for restart and persona continuity only.
15. **"Replies stream instantly, always."** Streaming is implemented by editing one message at a
    rate we throttle, and Telegram's limits are unverified (8.7, 8.9, 8.11).
16. **"Send files of any size."** The bot ceilings are unverified and capped in config (8.10).
17. **"Multi-user / team ready."** Single owner; multi-user approvals are unsupported and
    unattributable (8.16).
18. **"Works in a group chat."** Private chat only (8.15).
19. **"Zero configuration."** The owner must create a Studio API key in Settings → API (1.4),
    mint a gateway token, and register the gateway once (6.2).
20. **"It already does all of this."** Nothing in `src/` exists: every feature the user sees is
    `PLANNED` until its phase closes. `VERIFIED` rows describe Studio, not Unsloth Remote.

---

## 14. Open tests for the `UNVERIFIED` rows

Each test is the *only* way its rows may become `VERIFIED`. When one closes, update this file
(and the row's status) **before** the dependent code is written, then record the evidence in the
owning phase's progress file.

| Test | Covers rows | What it must establish | Owner / phase |
| --- | --- | --- | --- |
| T-CAP-01 | 2.5 | Cold/warm timings again, and what populates `/api/models/cached-models` (download one small model) | P4-2 |
| T-CAP-02 | 2.9, 2.10, 2.11 | Explicit load with `load_request_id` + progress phases; unload of a non-local model; the local-folder refusal; `409` with an active chat | P4-2 |
| T-CAP-03 | 2.15, 3.6 | One `tools` round-trip: `tool_calls` present, `finish_reason:"tool_calls"`, tools executed by Studio | P4-3 |
| T-CAP-04 | 3.5 | Cancel by id while a long stream runs; `active-generations` returns to 0; no stuck slot | P4-3 |
| T-CAP-05 | 3.10, 3.11, 3.12, 3.17 | `response_format` returns valid JSON; reasoning toggles change the response; `count_tokens` agrees with chat usage; `n>1`/`logprobs` behaviour recorded | P4-3 |
| T-CAP-06 | 3.15 | `context_overflow:"error"` produces the documented `400`; record the message and the threshold | P4-3 |
| T-CAP-07 | 2.16, 3.7, 9.2 | Load a catalog-declared vision model; compare `check-vision`, `/v1/status.is_vision` and a real one-pixel-PNG round-trip; record which signal is trustworthy | P5-4 (gate for any image path) |
| T-CAP-08 | 2.17, 3.8, 9.6, 9.7, 9.9 | Audio/video input, audio output and generation routes exercised or explicitly abandoned; `video_supported:true` explained | P5-5 / P5-6 |
| T-CAP-09 | 9.4 | One real transcription call (short Ogg/Opus) if a route exists; otherwise mark the capability absent | P5-5 |
| T-CAP-10 | 9.3 | Whether any Studio-generated artifact can be fetched into our store without proxying a public signed URL | P5-4 |
| T-CAP-11 | 4.3, 4.6, 4.7, 4.8, 4.10, 4.11 | One run present: detail, events, checkpoints, progress SSE, admission answers; control routes only with explicit owner approval | P4-4 |
| T-CAP-12 | 5.6, 5.8 | `/api/system/disk`; two GPU operations concurrently; record `409`/`429`/`503` and any `retry_after` hint | P4-6 |
| T-CAP-13 | 6.2, 6.3, 6.5, 6.6, 6.7, 6.9, 6.10 | Register the gateway with the owner key; time `POST /{id}/refresh` (target ≤ 300 ms against the 8 s budget); confirm `mcp__<id>__notify_user` appears and is callable | P7-4 |
| T-CAP-14 | 6.11, 6.13, 6.14, 6.15 | Three-call permission matrix (mode omitted / `auto` / `off`, non-stream vs stream) expecting `200/400/200`; one `request_approval` in the UI in `auto` with no Studio card | P4-3, P7-4 |
| T-CAP-15 | 6.16, 6.23 | Log what the gateway receives: no thread/chat identity; `thread_id` request field yields one reused session | P7-4 |
| T-CAP-16 | 6.18 | `_meta.ui.visibility: ["model"]`: `GET /{id}/tools` lists the six, `ui-tool-call` returns `403` (**release gate TM-75**) | P7-4 / QA |
| T-CAP-17 | 6.19, 6.20, 10.5 | Does `GET /api/mcp/servers/` still return `Authorization`? Does `PUT` rotate cleanly and close sessions? Re-check on every upgrade | P7-4 / P7-6 |
| T-CAP-18 | 6.12 | Force a `404` with a session id and a transport drop; observe exactly one replay vs none; confirm our pending record is not duplicated | P4-10, P7-4 |
| T-CAP-19 | 8.9, 8.10, 8.11, 8.12 | Real message length, bot download/upload ceilings, send-rate behaviour, and whether inline keyboards survive a bot restart (**U-3/U-5**) | P3-5, P5-8 |
| T-CAP-20 | 6.17 | Register a probe server at a `…/mcp/decisions` path on another port and confirm Studio answers in-process (never over HTTP) | P7-4 |
| T-CAP-21 | 9.16 | Whether a document can be attached to a Studio chat for grounding at all; if not, mark absent and drop the flow | P5-7 |
| T-CAP-22 | 3.9, 2.18 | Only if a feature needs `/v1/responses`, `/v1/messages`, `/v1/completions` or embeddings; otherwise leave `UNVERIFIED` and unused | P4-3 (conditional) |

### 14.1 Counting rule (for the next editor)

Rows are counted with:

```
rg -c '^\| [0-9]+\.[0-9]+ \| [^|]+ \| (VERIFIED WITH CAVEAT|VERIFIED|UNVERIFIED|NOT PRESENT|PLANNED|OUT OF SCOPE) \|' docs/CAPABILITIES.md
```

per status, over §1–§12 only. The §0.4 totals, the §13 list and the §14 table are not rows.

### 14.2 Maintenance rules

1. A new route, MCP behaviour or platform limit that any code depends on must appear here with
   a status and evidence **before** the code is written.
2. A Studio upgrade invalidates every `VERIFIED` row: re-probe at startup (P4-6), and downgrade
   a row here in the same change.
3. Turning an `UNVERIFIED` row into `VERIFIED` requires the named test in §14, run once, with its
   evidence recorded in the owning phase's progress document.
4. Turning a row into `PLANNED` is not progress: it means the product decided to build it.
5. If a row contradicts `docs/INTERFACES.md`, `docs/SECURITY.md` or an ADR, the frozen contract
   wins and this file is the bug — raise it with `project-orchestrator` (P1-5 freeze rule).

---

## 15. Change log

| Date | Version | Change | By |
| --- | --- | --- | --- |
| 2026-12-12 | v1 | Created under P1-6: **182 rows** across 12 sections with the closed six-value status vocabulary, evidence per row, phase/test owner, user-facing note, counts, a 20-item do-not-promise list, 22 open tests, and the counting/maintenance rules. No code, no secret, no Studio mutation. | `architecture-engineer` |
