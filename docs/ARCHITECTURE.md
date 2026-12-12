# Architecture — Unsloth Remote

Version: **v0.3 (P2-2 doc correction)** · Date: **2026-12-12** · Owner: `architecture-engineer`
Phase: 1 (analysis and design) · Status: **proposed — frozen together with
`docs/INTERFACES.md` §4 (FROZEN-2.0, ACCEPTED by project-orchestrator 2026-12-12)**.

P1-5 changed nothing structural: no boundary, no component, no data flow and no diagram was
altered. It added the 14th table (`media_sends`, defect D-9 of `INTERFACES.md` §4.9.2) to the
ownership and retention maps, made three accuracy touches (§1.4 step 5 now names the full
reconciliation order, §3.3 records the closed Q-4.10, §10 records the resolutions), and points to
`INTERFACES.md` §4.10 for the validation record of the eleven Mermaid blocks in this file and its
sibling.

This document is the system-level view: what runs, what talks to what, in which
direction, what happens when a part fails, and who owns which data. It is **design
only**; no application code exists yet (AGENTS.md "current phase").

**Normative order.** `docs/SECURITY.md` is the operational rulebook, `docs/INTERFACES.md`
§3 is the frozen gateway contract (FROZEN-1.2), and §4 of the same file is the shared-core
contract (FROZEN-2.0, accepted by project-orchestrator 2026-12-12). Where this document and one of those disagree, they
win and this document is the bug.

**Evidence base.** Every Studio capability below comes from a recorded probe, never from
memory or from an upstream doc:

| Source | What it establishes | Used for |
| --- | --- | --- |
| `docs/INTEGRATION.md` (P1-1) | installed versions, paths, loopback state, auth scheme | §1, §7 |
| `docs/STUDIO_API.md` (P1-2, refs `E1…E21`) | REST routes, chat/SSE framing, catalog costs, error envelopes, cancel-by-disconnect | §3.3, §4 |
| `docs/MCP_TOOLS.md` (P1-3, refs `P1…P4`, `S1…S56`) | Studio's external-MCP client: registration, 8 s discovery, 300 s call budget, no session context, replay-after-`404` | §1, §3.1, §3.2, §4 |
| `docs/INTERFACES.md` §3 (FROZEN-1.2) | gateway endpoint, auth, tools, budgets, records, audit | §1, §3, §4, §5 |
| `docs/THREAT_MODEL.md`, `docs/SECURITY.md` (P1-7) | trust boundaries, assets, `SR-01…SR-40`, media rules `MC-01…MC-20` | §5, §6, §9 |
| ADR-001 / ADR-002 / ADR-003 | HTTP-only, MCP-first, approval window semantics | throughout |

Anything not backed by those is marked **UNVERIFIED** with the test that would settle it.

---

## 1. Context and deployment

### 1.1 What the product is, in one process

Unsloth Remote is **one Python process** on the owner's machine. It has exactly one
inbound listener (the loopback MCP gateway) and two outbound channels (Telegram Bot API
over HTTPS, Studio REST over loopback). Studio runs as a separate, independently
installed and independently upgraded process that we never modify (ADR-001).

```mermaid
flowchart LR
    subgraph PC["owner PC, one OS user, loopback only"]
        BOT["telegram transport"]
        GW["MCP gateway<br/>127.0.0.1:8790/mcp"]
        SEC["security<br/>approvals, allowlist, audit"]
        MED["media store"]
        DB["SQLite WAL<br/>data db"]
        LOG["logs<br/>app and audit jsonl"]
        STU["Unsloth Studio<br/>127.0.0.1:8888"]
        AGENT["Studio agent"]
    end
    OWNER["owner phone"] --> TG["Telegram cloud, third party"]
    BOT -->|HTTPS long polling, outbound only| TG
    TG -->|updates| BOT
    BOT --> STU
    BOT --> DB
    BOT --> MED
    MED --> DB
    SEC --> DB
    SEC --> LOG
    GW --> SEC
    GW --> DB
    AGENT -->|tools call with bearer| GW
    AGENT --> STU
```

Physical facts the diagram assumes, each verified:

| Fact | Evidence |
| --- | --- |
| Telegram is reached by **outbound** long polling only; no inbound port, no webhook | requirement `REQUIREMENTS_REVISED`; `telegram.webhook_url` must be null (§4.5.3) |
| The gateway listener is the product's only inbound socket, on the IPv4 literal | §3.1, SR-01 |
| Studio's own listener is loopback-only and not ours to change | `docs/INTEGRATION.md` §2 (`secure:false`, `cloudflare_url:null`) |
| Studio calls us; we never call the gateway | `§3.1`, P1-3 §2.5 (Studio stores our URL and the bearer header) |
| The phone chat path is `POST /v1/chat/completions`, not MCP | ADR-002 §6, `STUDIO_API` §3.3 |
| Nothing leaves the machine except requests to `api.telegram.org` | the two outbound channels above, and no other client exists in the tree (§8) |

**No public inbound port exists.** Telegram is reached by outbound HTTPS long polling
(`REQUIREMENTS_REVISED` "must have"); the gateway binds the IPv4 literal `127.0.0.1`
(§3.1, SR-01); Studio already binds loopback only (`secure:false`, `cloudflare_url:null`,
`docs/INTEGRATION.md` §2).

### 1.2 Ports and endpoints

| Endpoint | Direction | Owner | Contract |
| --- | --- | --- | --- |
| `127.0.0.1:8790/mcp` | **inbound**, Studio → us | `mcp/gateway` | `docs/INTERFACES.md` §3 (FROZEN-1.2) |
| `127.0.0.1:8790/healthz` | inbound, our scripts only | `mcp/gateway` | §3.2.3 — no token, no pending counts, no secrets |
| `127.0.0.1:8888/api/*`, `/v1/*` | **outbound**, us → Studio | `studio/` | `docs/STUDIO_API.md` Appendix A |
| `https://api.telegram.org` | outbound, 443 | `telegram/` | Bot API long polling; no webhook, no public URL |
| `data/*.db`, `data/media/`, `logs/` | filesystem | `storage/`, `media/`, `security/audit` | owner-only ACL (MC-17, SR-09) |

`8790` is fixed and never auto-selected (§3.1.1); if it is taken the process **refuses to
start** with `GatewayBindError`. A fallback port would silently invalidate the URL Studio
already stored and cost the owner a 60 s tool cool-off (P1-3 §4.1).

### 1.3 Process model

| Question | Answer | Why |
| --- | --- | --- |
| How many processes? | **One** application process, one asyncio event loop. | Single owner, ~4 concurrent waits (§3.13); a supervisor split adds failure modes without buying isolation (AR-1 means same-user anyway). |
| Extra processes? | Only short-lived, bounded `ffmpeg`/`ffprobe` child processes if detected (MC-09), never a service. | Media probing is optional and must not become a daemon we own. |
| ASGI hosting | The MCP server's ASGI app is served by an in-loop `uvicorn.Server` **task**, `workers=1`, no reload. | The gateway needs the same loop as the event bus, storage and Telegram poller. |
| SQLite access | One synchronous SQLAlchemy engine driven through a **single-writer thread** (`asyncio.to_thread` into a 1-worker executor). | SQLite is single-writer; serialising removes `database is locked` races and keeps the loop free (WAL still allows the backup reader). |
| Telegram | `python-telegram-bot` async, `getUpdates` long polling, one application instance. | AGENTS.md "long polling only". A second poller would get `409 Conflict` from Telegram. |
| Shutdown | Cooperative: stop polling → drain 10 s → return `pending` for blocked calls → close listener → flush audit → checkpoint WAL. | §3.2.2. |

### 1.4 Startup order

The order is a contract (§3.2.1): **discovery must never fail because Telegram is still
connecting**, and **no approval may outlive a revocation**.

| # | Step | Failure policy |
| --- | --- | --- |
| 1 | Load `config.yaml` + env + secret file; validate; refuse non-loopback `gateway.host` | exit `ConfigInvalid` / `ConfigLoopbackRefused` |
| 2 | Initialise monitoring (structured logging, redaction) | logging first, so every later failure is recorded |
| 3 | Verify secret-file ACL and pairwise-distinct secrets (SR-06, SR-09) | exit `SecretFilePermissions` / `ConfigSecretCollision` |
| 4 | Open SQLite, apply migrations, `PRAGMA` setup, quick `integrity_check` | exit `StorageMigrationFailed` / `StorageCorrupt` |
| 5 | Load pending approvals/questions; expire everything past `expires_at`; if `rotation_grace_s = 0`, expire every `pending` record with `expired_reason='token_rotated'` **before the listener opens**; run the rest of the reconciliation order of `docs/INTERFACES.md` §4.6.3 (fail-closed cards, `queued → failed` for notifications and sends, export backlog, journal prune, `ref_count`) | fail closed (H-3, TM-81) |
| 6 | Build the event bus, subscribe consumers (audit export, health, journal) | degraded, not fatal |
| 7 | Bind `127.0.0.1:8790`, serve `/mcp` from the static catalogue and `/healthz` | exit `GatewayBindError` — no fallback port |
| 8 | Start the Studio health monitor (probes) and the catalog refresher | degraded, never blocks |
| 9 | Start the Telegram bot (long polling) | retry with backoff; the gateway stays up |
| 10 | Emit `app.started`; log observed Studio versions and MCP availability at INFO | — |

Shutdown is the reverse order: Telegram → drain in-flight MCP requests → close the
listener → drain the bus → audit flush → `PRAGMA wal_checkpoint(TRUNCATE)` → close.

### 1.5 Version drift

Studio is upgraded independently (`install_source: pypi`, `/api/studio/update-status`).
We therefore probe at startup and warn, never assume: `GET /api/health`,
`GET /v1/unsloth/capabilities`, `GET /api/system/hardware` (`docs/STUDIO_API.md` §6.2,
ADR-001 §6). A mismatch against `docs/INTEGRATION.md` §1 is a **capability warning**
(`app.health.changed` degraded), not a hard failure.

---

## 2. Components and boundaries

### 2.1 Component table

`Forbidden` lists the imports a module may **not** make; everything not forbidden must
still respect §2.2.

| Component | Responsibility | Owned paths | Inputs → outputs | Forbidden dependencies |
| --- | --- | --- | --- | --- |
| **Composition root** | Wire dependencies, run the lifecycle, own no business logic | `src/unsloth_remote/main.py`, `lifecycle.py` | config → started/stopped subsystems | anything domain-specific beyond wiring calls |
| **config** | Pydantic settings, env + YAML precedence, validation, safe loopback defaults, immutable snapshot | `src/unsloth_remote/config.py` | env, YAML, (secret values supplied by `security/secrets`) → `Settings` | any other package module |
| **storage** | SQLite engine/session, models, migrations, repositories, WAL, backup hooks | `src/unsloth_remote/storage/**` | repository calls → rows | `telegram`, `mcp`, `studio`, `media`, `security`, `agents` |
| **events** | Typed event bus, subscriber isolation, bounded queues, event journal, resolution latch | `src/unsloth_remote/events/**` | `Event` → subscriber callbacks | `telegram`, `mcp`, `studio`, `media`, `security`, `agents` |
| **monitoring** | Structured logging, redaction, correlation ids, clock, id generator, health primitives | `src/unsloth_remote/monitoring/**` | log calls, clock reads, health probes → JSONL records, ids, health state | `telegram`, `mcp`, `studio`, `media`, `security`, `agents` |
| **security** | Allowlist, secrets, gateway auth/policy, approval + question state machines, audit sink, rate limits | `src/unsloth_remote/security/**` | actor + record + decision → `rowcount`/outcome, audit rows | `telegram`, `mcp`, `studio`, `media` |
| **telegram** | Long polling, commands, allowlist gate, inline keyboards, callbacks, message chunking, cards as given, chat transport | `src/unsloth_remote/telegram/**` | updates → routing decisions, Telegram sends → message ids | `mcp` internals (only `ports`), `storage` internals (only repositories via ports) |
| **studio** | REST client: health, loaded state, catalog, chat (stream/non-stream), cancel, jobs read | `src/unsloth_remote/studio/**` | HTTP requests → typed results | `telegram`, `media`, `agents`, `mcp` |
| **mcp** | Upstream gateway: transport guards, static catalogue, tool handlers, cards rendering, envelopes, waiters, status snapshot; **optional** downstream client | `src/unsloth_remote/mcp/**` | JSON-RPC request → JSON-RPC response | `telegram` (direct), `media` (direct), `studio` (except `get_status` cache input via injected `StudioHealth`) |
| **media** | Ingest, magic-byte typing, sanitisation, SHA-256, atomic storage, quota, cleanup, egress verification | `src/unsloth_remote/media/**` | `MediaIngestRequest` → `MediaRecord`; `artifact_id` → verified descriptor | `telegram`, `mcp`, `studio`, `agents` |
| **agents** | Persona registry and Telegram-conversation → persona/session routing; **no agent loop** | `src/unsloth_remote/agents/**` | `SessionKey` → `SessionRecord`, `Persona` | `telegram`, `mcp`, `studio`, `media` |
| **ports** | Protocol + frozen dataclass declarations only; every cross-module seam | `src/unsloth_remote/ports.py` | types | every package module (it imports none) |
| **errors** | Shared error base class, taxonomy, correlation handling | `src/unsloth_remote/errors.py` | exception types | every package module (stdlib only) |

`ports.py` and `errors.py` are an **addition to the module list** in the P1-4 brief; the
rationale and the P1-5 confirmation request are in `docs/INTERFACES.md` §4.9 **Q-4.1**.

### 2.2 Dependency direction (no cycles)

```mermaid
flowchart TB
    subgraph L3["Layer 3 — transports"]
        TEL["telegram"]
        MCP["mcp gateway"]
    end
    subgraph L2["Layer 2 — domain services"]
        SEC["security"]
        STU["studio"]
        MED["media"]
        AGT["agents"]
    end
    subgraph L1["Layer 1 — foundations"]
        STO["storage"]
        EVT["events"]
        MON["monitoring"]
        CFG["config"]
    end
    subgraph L0["Layer 0 — contracts"]
        PORTS["ports"]
        ERR["errors"]
    end
    MAIN["main"] --> TEL
    MAIN --> MCP
    MAIN --> SEC
    MAIN --> STU
    MAIN --> MED
    MAIN --> AGT
    MAIN --> STO
    MAIN --> EVT
    MAIN --> MON
    MAIN --> CFG
    TEL --> SEC
    TEL --> MED
    TEL --> AGT
    TEL --> STU
    TEL --> STO
    TEL --> EVT
    TEL --> PORTS
    MCP --> SEC
    MCP --> STO
    MCP --> EVT
    MCP --> PORTS
    SEC --> STO
    SEC --> EVT
    SEC --> MON
    SEC --> PORTS
    STU --> MON
    STU --> EVT
    STU --> PORTS
    MED --> SEC
    MED --> STO
    MED --> EVT
    MED --> PORTS
    AGT --> STO
    AGT --> EVT
    AGT --> PORTS
    STO --> MON
    STO --> CFG
    STO --> PORTS
    EVT --> MON
    EVT --> CFG
    EVT --> PORTS
    MON --> CFG
    MON --> PORTS
    CFG --> PORTS
```

The graph shows the **principal** edges for legibility; `docs/INTERFACES.md` §4.1.2 is the
exhaustive matrix. `errors` is importable by every module and imports nothing, so it is
omitted; `monitoring` and `config` are imported by every layer for logging and settings and
their edges are drawn only where they are load-bearing.

Normative rules:

1. **Foundations never import features.** `config`, `monitoring`, `events`, `storage`
   and `ports` import no feature module — this is the structural reason the graph is
   acyclic.
2. **Contracts before implementations.** A module consumes another capability through a
   protocol in `ports.py` and receives the instance from `main`. `telegram` therefore
   never imports `mcp`, `media` never imports `telegram`, and `mcp` never imports
   `telegram`.
3. **Transport never contains policy.** `telegram` may not compute a fingerprint, decide
   a record, scan for secrets or render a card; `mcp` may not send to Telegram.
4. **One writer per table.** The table → module map in §6.2 is binding.
5. **`main` is the only module allowed to know every concrete class.** It wires, starts,
   stops; it holds no business rule.

Two edges deserve a note because they are the ones a reviewer will question:

- `MED → SEC` (media calls the audit sink and rate limits) is allowed; `SEC → MED` is not,
  so a compromised media path cannot widen approval authority.
- `TEL → STU` (phone chat) is allowed; `STU → TEL` is not, so the Studio client can never
  collapse into a bot wrapper.

### 2.3 Studio is the runtime — what we deliberately do not build

| Studio owns | We never implement | Consequence for our design |
| --- | --- | --- |
| Agent loop, tool executor, permission modes | our own planner/executor | the gateway's only job is to *ask a human*; it cannot act (`§3.1`, AR-3) |
| Model loading, VRAM eviction, GPU admission | a loader wrapper or a queue that pretends to control VRAM | chat calls may auto-load for minutes (`STUDIO_API` §4.1); we show "loading", not a fake timeout |
| Chat history, threads, context windows | our own conversation engine | we persist *transport* history for restart and persona continuity only |
| Training/job control | start/stop/resume | we read status (`P4-4`); read-only, never mutating |
| MCP tool catalogue of Studio | a second catalogue | our six tools are ours; Studio's `/mcp/` stays off (ADR-002 §7) |

---

## 3. Data flows

### 3.1 `notify_user` — Studio agent → Telegram

```mermaid
sequenceDiagram
    autonumber
    participant SA as Studio agent
    participant SC as Studio MCP client
    participant GW as Gateway 8790
    participant SEC as Security service
    participant TEL as Telegram notifier
    participant TG as Telegram cloud
    participant BUS as Event bus
    SA->>SC: tools/call mcp_ID_notify_user message
    SC->>GW: POST /mcp json-rpc tools/call with Bearer
    GW->>GW: peer Host Origin guards then token compare
    GW->>GW: schema validate sanitise sentinel strip secret scan
    GW->>SEC: rate limit and dedupe claim dedupe_key
    alt duplicate inside the window
        SEC-->>GW: existing notification_id
        GW-->>SC: Delivered same notification_id no second send
    else new notification
        GW->>TEL: NotificationPort.submit text deadline 2 s
        TEL->>TG: sendMessage plain text previews off
        TG-->>TEL: message_id
        TEL-->>GW: NotifyReceipt delivered or queued
        GW->>SEC: persist notification record with digest only
        GW-->>SC: status notification_id server_time
    end
    GW->>BUS: gateway.notify.requested digest and ids only
    Note over BUS: subscriber queues are bounded, a full queue drops the row with a counter
```

Failure paths: Telegram unreachable → `telegram_unavailable`, **nothing** delivered and
no record left in an answerable state (§3.14.2, TM-26); rate limited → `rate_limited` with
`retry_after_s`, never a silent drop (§3.13).

### 3.2 `request_approval` — card, callback, timeout, restart

```mermaid
sequenceDiagram
    autonumber
    participant SC as Studio MCP client
    participant GW as Gateway 8790
    participant SEC as Approval service
    participant TEL as Telegram cards
    participant OWN as Owner phone
    participant LATCH as Resolution latch
    participant DB as SQLite
    SC->>GW: tools/call request_approval action summary details risk timeout_s
    GW->>GW: sanitise scan render card_text measure 3500 compute fingerprint
    GW->>SEC: reserve fingerprint fields ttl
    alt fingerprint pending or inside replay window
        SEC-->>GW: existing record replay true
    else new record
        SEC->>DB: INSERT guarded by partial unique index commit
        SEC-->>GW: approval_id created
        GW->>TEL: present card_text verbatim with keypad
        alt card delivered
            TEL->>OWN: card with Approve and Reject
            TEL-->>GW: CardReceipt ok message_id
            GW->>DB: commit telegram_message_id
        else card failed
            TEL-->>GW: CardReceipt ok false
            GW->>SEC: close record undeliverable fail closed
            GW-->>SC: Error telegram_unavailable nothing was delivered
        end
    end
    par blocking wait
        GW->>LATCH: wait approval_id deadline effective_wait
        OWN->>TEL: tap Approve with callback data
        TEL->>TEL: owner user chat and message_id checks
        TEL->>SEC: decide approval_id approved decided_by
        SEC->>DB: UPDATE where state pending and expires_at gt now rowcount
        SEC-->>TEL: applied true
        TEL->>OWN: edit card to Approved at time
        TEL->>LATCH: resolve approval_id decision
        LATCH-->>GW: Decision approved first
        GW->>SEC: mark delivered once delivered_at
        GW-->>SC: status approved approval_id decided_at
    and budget exhausted
        GW-->>SC: Pending with approval_id at least 5 s before the deadline
        Note over SC: the agent may call wait_for_approval with the id
    and gateway restart
        Note over DB: pending rows reloaded, no card re-sent
        SC->>GW: wait_for_approval approval_id
        GW->>SEC: resolve inside the one window
        SEC->>DB: SELECT state terminal_at window
        alt inside resolvability window
            SEC-->>GW: decision repeat
            GW-->>SC: Approved delivery repeat
        else outside the window
            GW-->>SC: Error unknown_approval not retryable
        end
    end
```

The three guarantees this diagram encodes: **exactly one card per fingerprint** (§3.7.2),
**no decision reported outside `terminal_at + approval_replay_window_s`** (H-1, §3.9), and
**a restart loses a response, never a record** (ADR-003 §5).

### 3.3 Phone chat — Telegram → Studio REST

```mermaid
sequenceDiagram
    autonumber
    participant OWN as Owner phone
    participant TG as Telegram cloud
    participant TEL as Telegram transport
    participant AGT as Session and persona routing
    participant STU as Studio REST client
    participant STA as Studio 8888
    participant DB as SQLite
    OWN->>TG: message
    TG-->>TEL: getUpdates long poll
    TEL->>TEL: update dedupe and allowlist gate
    alt unknown user
        TEL->>TG: one short refusal
        TEL->>DB: audit telegram.unknown_user
    else owner or allowlisted
        TEL->>AGT: resolve session for chat_id and thread
        AGT->>DB: get or create session, bind persona
        AGT-->>TEL: session_id persona and studio thread_id
        TEL->>DB: append user message
        TEL->>TG: typing action
        TEL->>STU: stream ChatRequest messages persona params thread_id
        STU->>STA: POST /v1/chat/completions stream true
        alt first call after Studio start
            Note over STA: the model may auto-load, seconds to minutes
            STA-->>STU: SSE role frame after load progress
        end
        loop SSE chunks
            STA-->>STU: data chat.completion.chunk delta
            STU-->>TEL: ChatChunk text
            TEL->>TG: coalesced editMessageText at a bounded rate
        end
        STA-->>STU: data DONE
        STU-->>TEL: ChatResult finish_reason usage monitor_id
        TEL->>DB: append assistant message with usage
        TEL->>TG: cancel typing
    end
    opt owner sends stop
        TEL->>STU: close the stream
        Note over STA: closing the stream stops generation, verified by active-generations count 0
    end
```

Notes that are contract, not implementation detail: `model` is **informational** in
Studio's chat request — the resident model answers (`STUDIO_API` §4.1), so a persona pins a
*prompt and parameters*, never a model (`INTERFACES.md` §4.5.3, Q-4.10 frozen: `model_id` is
advisory and nothing branches on it). A first call may need a load-scale budget (600 s) while later
calls are seconds; a cancelled turn is never retried automatically.

### 3.4 Media — Telegram → Studio, and Studio → Telegram

```mermaid
sequenceDiagram
    autonumber
    participant OWN as Owner phone
    participant TEL as Telegram transport
    participant MED as Media store
    participant FS as data/media
    participant DB as SQLite
    participant GW as Gateway
    OWN->>TEL: photo or document
    TEL->>TEL: allowlist and declared size pre-check
    TEL->>MED: ingest MediaIngestRequest
    MED->>MED: stream to private temp with hard cap and SHA-256
    MED->>MED: magic-byte detection and allowlist
    alt rejected type or oversize or over quota
        MED-->>TEL: MediaTypeRejected or MediaTooLarge or MediaQuotaExceeded
        TEL->>OWN: one short refusal, no filename echo
    else accepted
        MED->>FS: atomic write id and detected extension
        MED->>DB: insert metadata only digest size mime state ready
        MED-->>TEL: MediaRecord artifact_id
        TEL->>DB: append message referencing artifact_id
        TEL->>OWN: acknowledged
    end
    Note over GW,OWN: Studio to Telegram is the send_file tool
    GW->>MED: open_for_egress artifact_id owner_chat_id
    MED->>DB: owner-scoped lookup state ready
    MED->>FS: open once, identity, size, rehash on that descriptor
    alt digest mismatch or missing
        MED-->>GW: artifact_checksum_mismatch or artifact_missing
        GW-->>GW: nothing uploaded
    else verified
        MED->>TEL: TelegramFileUploader.upload descriptor caption mime
        TEL->>OWN: file with caption
        TEL-->>MED: UploadReceipt message_id
        MED-->>GW: SendReceipt delivered or queued
    end
```

The single-descriptor rule (M-3, MC-07, TM-88) is why the uploader takes a **handle**, not
a path: hash, size check and upload must observe the same inode.

### 3.5 Startup, health and shutdown

```mermaid
sequenceDiagram
    autonumber
    participant ROOT as main
    participant CFG as config
    participant DB as SQLite
    participant SEC as Security
    participant GW as Gateway
    participant MON as Health monitor
    participant TEL as Telegram
    participant STU as Studio
    ROOT->>CFG: load env yaml secret file, validate loopback
    CFG-->>ROOT: Settings snapshot
    ROOT->>ROOT: init logging and redaction
    ROOT->>DB: migrate, PRAGMAs, integrity check
    ROOT->>SEC: load gateway token metadata and secrets
    ROOT->>DB: expire past due records
    alt rotation_grace_s is 0
        SEC->>DB: expire every pending record with token_rotated
        Note over GW: happens before the listener opens
    end
    ROOT->>GW: bind 127.0.0.1 8790, serve static catalogue and healthz
    Note over GW: initialize and tools/list already answer with no database access
    ROOT->>MON: start probe loop
    MON->>STU: GET api health, loaded-models, v1 status
    ROOT->>TEL: start long polling
    TEL->>TEL: getMe then getUpdates
    ROOT->>ROOT: emit app.started, log versions
    loop every monitoring.health_interval_s
        MON->>STU: probe
        MON->>DB: read pending counts
        MON->>TEL: read reachability
        opt state changed
            MON->>MON: publish app.health.changed
        end
    end
    ROOT->>TEL: shutdown stop polling
    ROOT->>GW: drain 10 s, blocked calls return pending
    ROOT->>DB: flush audit, checkpoint WAL
```

### 3.6 Emergency revocation (`rotation_grace_s = 0`)

```mermaid
sequenceDiagram
    autonumber
    participant OPS as Owner operator
    participant CFG as Config and secret store
    participant ROOT as main
    participant DB as SQLite
    participant GW as Gateway
    participant STU as Studio
    participant AUD as Audit
    OPS->>CFG: new token, token_previous null, grace 0
    OPS->>ROOT: restart
    ROOT->>DB: expire every pending approval and question token_rotated
    DB-->>ROOT: rows expired
    ROOT->>AUD: gateway.token_revoked plus one row per expired record
    ROOT->>GW: bind listener
    Note over GW: the old token now gets 401 on every request, no grace
    STU->>GW: tools/call with the old header
    GW-->>STU: 401 unauthorized byte identical to any other failure
    OPS->>STU: PUT new header or DELETE the MCP server row
    Note over STU: deleting the row removes the token from studio.db, the safest end state
    OPS->>AUD: incident INCIDENT-1 completed
```

A tap on a card that belonged to a revoked record is answered *"this approval was
cancelled; nothing was approved"* and changes nothing (§3.4.3 step 3, TM-81).

---

## 4. Failure modes and recovery

### 4.1 Matrix

`Retry` is the bounded policy the owning module implements; nothing loops unboundedly.

| Trigger | Detection | Behaviour | Owner-visible result | Retry | Module |
| --- | --- | --- | --- | --- | --- |
| **Studio down** (refused / timeout) | `ConnectError`/`Timeout` on `/api/health` | Studio marked unreachable; chat, catalog and jobs fail fast with `StudioUnavailable` | "Studio is not running on 127.0.0.1:8888. Start it; I keep checking." | health probe every `monitoring.health_interval_s`, no backoff growth | `studio/health` |
| **Studio credential rejected** | `401` + `www-authenticate: Bearer` | terminal, never retried; distinct from "down" | "Studio rejected the API key. Create a new key in Settings → API." | none | `studio/client` |
| **Studio route missing** | `404` on a route that must exist | terminal; version-drift warning raised | "This Studio version does not expose X." | none | `studio/client` |
| **Model not loaded** | `/api/inference/loaded-models` → `data: []` | normal state, not an error; a chat call will auto-load | "No model loaded; sending this will load one (may take minutes)." | n/a | `studio/chat` |
| **Load in flight** | `/v1/status.load_in_flight` true | chat accepted with a load-scale budget; progress polled for the typing text | "Loading the model…" | progress poll 2 s | `studio/health` |
| **Slow catalog** | `GET /v1/models` exceeds the read timeout (cold scan observed 7 s and 156 s) | catalog refresher keeps the last good snapshot; never on a request path | persona list from cache, marked stale | background refresh only, `studio.catalog_read_timeout_s` 600 | `studio/catalog` |
| **GPU busy / conflict** | `409`, `429`, `503` on chat/train | retryable with `Retry-After` or short backoff; never auto-retries a chat turn that may have started | "Studio is busy; try again in Ns." | 1 retry for idempotent reads only | `studio/client` |
| **Telegram down** | `network` error / `TelegramUnavailable` | notification returns `telegram_unavailable`; card is fail-closed (`undeliverable`); long polling reconnects | "Telegram is not reachable; nothing was delivered." | poll backoff 1→60 s, capped; sends 3 attempts / 120 s | `telegram/bot` |
| **Telegram rate limit** | `429` with `retry_after` | honour it, queue within the outbox window, then fail | "Rate limited; retry after Ns." (tool result) | honour `retry_after`, ≤ 3 attempts | `telegram/bot` |
| **Telegram conflict (409)** | second poller on the same token | terminal for the poller: stop, log ERROR, do not fight for updates | "Another bot instance is polling; stop it." | none (would drop updates) | `telegram/bot` |
| **Update backlog** | `pending_update_count` high / offset lag | process in order, batch 100, dedupe by `update_id`; backpressure visible as lag metric | none directly | offset only advances after handling | `telegram/bot` |
| **Gateway port busy** | bind fails `EADDRINUSE` | `GatewayBindError`, exit; `INCIDENT-7` identifies the owner | installer text names port 8790 and the owning PID | none — never fall back (§3.1.1, AR-5) | `mcp/http` |
| **Token rotated, planned** | new `gateway.token`, old kept as `token_previous` | both accepted for `rotation_grace_s`; audit `gateway.token_rotated` | transparent | n/a | `security/gateway_auth` |
| **Token rotated, emergency** | grace 0 | old token rejected immediately; pending records expired before the listener opens (§3.6) | blocked calls get `expired` (`token_rotated`) | none | `security`, `main` |
| **Studio replays after `404`** | unexpected repeat of the same fingerprint / `dedupe_key` | no new card, no second message: fingerprint reuse and dedupe absorb it (§3.7.2, §3.15) | one card only | n/a | `security/approvals` |
| **SQLite locked** | `SQLITE_BUSY` beyond `database.busy_timeout_ms` | one retry with jitter; then `StorageUnavailable` (retryable) and `/healthz` → 503 | "Storage is busy; retrying." | 1 retry, 50 ms + jitter | `storage/engine` |
| **SQLite corrupt** | `PRAGMA integrity_check` fails | refuse to start; never auto-repair, never delete; `INCIDENT-8` | "The database failed its integrity check; restored from backup required." | none | `storage/engine` |
| **Disk full / media quota** | `OSError` ENOSPC, `quota_bytes` exceeded | ingest refused before writing; egress still works for existing artifacts; `media.failed` audit | "Not enough space; nothing was stored." | cleanup sweep may free space | `media/store` |
| **Crash with pending records** | restart | rows reloaded; **cards never re-sent**; past-due rows expired; `card_state='failed'` rows expired; a tap on such a card answers "nothing was approved" | agent recovers via `wait_for_approval(id)` or an identical `request_approval` | n/a | `security`, `mcp/gateway` |
| **Clock jumps backwards** | `now < last_now` | WARNING; expiry uses wall clock + a monotonic guard so a record cannot be resurrected; ±2 s skew tolerated (§2) | none unless severe | n/a | `monitoring/clock` |
| **Event bus overflow** | queue full | `publish` never blocks, never raises: drop + counter + WARNING; state is always reconstructable from SQLite | none (observability loss only) | n/a | `events/bus` |
| **Audit append failure** | insert/append error | transactional audit row: the operation **fails** (an unaudited decision is not allowed); rotated-file export: spill + retry, degraded health | "Could not record this safely; nothing was changed." | export retries 5× then degraded | `security/audit` |

### 4.2 Bounded retry ladder (one table, no ad-hoc loops)

| Call class | Attempts | Delays | Jitter | Notes |
| --- | --- | --- | --- | --- |
| Studio idempotent read (`GET`) | 2 | 250 ms | ±30 % | never retries `401`, `404`, `400`, `422` |
| Studio chat completion | 1 | — | — | retried **only** on `ConnectError` **before** dispatch (non-idempotent, `STUDIO_API` §4.4) |
| Telegram `sendMessage`/`sendFile` | 3 | 0 / 1 s / 3 s | ±20 % | total ≤ `telegram.outbox_retry_window_s` (120 s), then `telegram_unavailable` |
| Telegram `getUpdates` reconnect | ∞ | 1 → 60 s, multiplicative | ±20 % | long-poll loop; never exits the process |
| Media download | 2 | 500 ms | ±20 % | re-download from Telegram, re-hash; dedupe on SHA-256 |
| Audit export | 5 | 1 / 2 / 4 / 8 / 16 s | none | then degraded health + spill file kept |
| DB write on `SQLITE_BUSY` | 2 | 50 ms | ±50 % | then `StorageUnavailable` |

Rules: no retry may exceed the caller's deadline (`§3.8`); a tool call's blocking budget is
never spent on retries of the *delivery* of its own result; every retry increments a counter
and appears in the audit as one row per attempt outcome, not one row per loop.

---

## 5. Security boundaries

Controls are **defined** in `docs/SECURITY.md` (SR-01…SR-40) and **analysed** in
`docs/THREAT_MODEL.md` (§3 trust boundaries, §5 threats, §6 accepted risks). This section
only says *where each boundary is enforced in code*; it never redefines a control.

| Boundary (TB) | Crosses | Enforced by | Module |
| --- | --- | --- | --- |
| **TB-1** Telegram cloud ↔ bot | untrusted text, user ids, callback data, files | allowlist gate before routing; callback validation (owner user **and** owner chat **and** record **and** `telegram_message_id`); one refusal, one audit row | `telegram/allowlist`, `security/allowlist` |
| **TB-2** local OS user ↔ process | files, env, port 8790 | loopback bind with no override; peer/Host/Origin guards; owner-only ACLs; pairwise-distinct secrets | `config`, `security/gateway_auth`, `security/secrets` |
| **TB-3** Studio ↔ gateway | JSON-RPC with model-authored text + bearer | §3.4 token pipeline, §3.7 schemas, closed tool set, body caps, per-tool + hourly limits | `mcp/http`, `security/gateway_policy` |
| **TB-4** MCP client ↔ gateway | `initialize`, `tools/list`, `tools/call`, session id | static catalogue with zero I/O, discovery exempt from every volume control, no `404` on `/mcp` | `mcp/catalog`, `mcp/session` |
| **TB-5** filesystem ↔ media | received and produced bytes | magic-byte typing, generated ids, containment, single-descriptor egress, no execution | `media/**` |
| **TB-6** model output ↔ tools | `action`, `summary`, `details`, `question`, `caption`, `task_id` | sanitise → sentinel-strip → secret-shape scan → plain-text render; display equals fingerprint; answers quoted as data | `mcp/cards`, `monitoring/redaction`, `security/gateway_policy` |
| **TB-7** human decision ↔ agent execution | approve/deny/answer | fingerprint, guarded single `UPDATE`, one resolvability window, emergency revocation | `security/approvals`, `security/questions` |

### 5.1 Where secrets live

| Secret | Store | Never in |
| --- | --- | --- |
| Studio API key (`sk-unsloth-…`) | env `UNSLOTH_REMOTE_STUDIO_API_KEY` or `secrets/` file | YAML, DB, logs, audit, tool results, Telegram, git |
| Gateway token (`urg_…`) | env `UNSLOTH_REMOTE_GATEWAY_TOKEN` or `secrets/` file; **also** Studio's `mcp_servers.headers_json` (accepted, AR-2) | as above plus `/healthz` |
| Telegram bot token | env `UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN` or `secrets/` file | as above plus every MCP payload |
| Secret-file key (if encrypted) | OS keyring / env | everywhere else |

Values are read **once** into a masked settings object at startup, are compared
pairwise-distinct at startup (SR-06), and are never re-read per request (SR-15). Only
`token_id` (`tok_` + 12 hex) ever reaches a log or the audit.

Module ownership of those rules is split deliberately: `security/secrets.py` performs the
loading, the file-ACL verification and the distinctness check (that is what `SECURITY.md`
§1 names); `config` owns only the *path*, the precedence rules and the non-secret
validation. Neither imports the other — `main` calls the loader and hands the masked values
to the settings factory.

### 5.2 Boundary rules that are easy to violate in code

- `grep -rn "auth.db\|studio.db\|import studio" src/` must stay empty (ADR-001 compliance).
- The gateway has **no** `allow_remote_gateway` flag, and `gateway.host` validation has no
  bypass branch (G-5).
- `send_file` accepts an opaque `artifact_id`; no signature anywhere takes a path.
- `subprocess` exists only in `media/**` for `ffmpeg`/`ffprobe`, argv-only, no shell (G-3).
- A blocked tool call must never hold a lock the discovery path needs (SR-15, TM-18).

---

## 6. Data ownership and persistence

### 6.1 What is stored where

| Store | Contents | Never contains |
| --- | --- | --- |
| SQLite `data/unsloth_remote.db` (WAL) | users, sessions, messages, approvals, questions, notifications, **send records**, media **metadata**, audit rows, settings, events, personas, gateway token **metadata** | binary blobs, secret values, raw tokens, card renders |
| `data/media/YYYYMM/DD/` | artifact bytes only | secrets, shareable names (names are generated) |
| `data/tmp/` | in-flight downloads, `0600`, TTL-swept | anything that outlives its operation |
| `logs/app.jsonl` (+ rotation) | structured application log | bodies at INFO, secrets, paths of user files |
| `logs/audit-YYYY-MM-DD.jsonl` | append-only audit stream, ≥ 30 d | bodies, tokens, full messages |
| `secrets/` | the three (or four) secret values, `0600`/owner ACL | anything else |
| `config.yaml`, `.env` | non-secret configuration only | any secret (a secret-named YAML key is a startup error) |

Backups use `VACUUM INTO` (a consistent snapshot including WAL) plus a copy of `logs/`;
`secrets/` is excluded by default and documented as such (`SECURITY.md` §10 INCIDENT-4/5).

### 6.2 Table ownership (one writer per table)

| Table | Writer | Readers |
| --- | --- | --- |
| `users` | `security/allowlist` (mirror of config, audit aid) | `telegram`, `monitoring` |
| `sessions`, `messages` | `agents/sessions` via `SessionStore` | `telegram`, `agents` |
| `gateway_approvals`, `gateway_questions` | `security/approvals`, `security/questions` | `mcp/gateway`, `monitoring`, `telegram` |
| `notifications` | `security/gateway_policy` (dedupe record) | `mcp/gateway` |
| `media_files` | `media/store` | `media/egress`, `telegram`, `mcp` |
| `media_sends` | `media/egress` (one row per `send_file` record, §3.7.5) | `mcp/gateway`, `monitoring`, `security/audit` |
| `audit_logs` | `security/audit` only (append-only) | `monitoring`, support export |
| `settings` | `config` / `monitoring` (non-secret runtime state) | all |
| `events` | `events/bus` journal writer | diagnostics only |
| `personas` | `agents/personas` | `telegram`, `agents` |
| `gateway_tokens` | `security/gateway_auth` (**metadata only**) | `mcp/gateway`, `monitoring` |
| `schema_migrations` | `storage/migrations` | `storage`, `main` |

Full column lists, indexes and retention: `docs/INTERFACES.md` §4.6.

### 6.3 Retention and cleanup responsibilities

| Data | Retention | Sweeper | Audit |
| --- | --- | --- | --- |
| Approvals / questions (rows) | `gateway.retention_s` 24 h after terminal, then `closed` | `security` sweeper 30 s (expiry) + hourly (close) | one row per expiry/close |
| Notifications (dedupe) | `gateway.notify_dedupe_window_s` 600 s | `security` | failure rows only |
| Messages / chat history | `agents.history_retention_days` (default 30) | `agents` daily | count only |
| Media artifacts | `media.artifact_ttl_h` 168 h and quota LRU | `media` every `media.cleanup_interval_s` | one row per deletion |
| Send records (`media_sends`) | `gateway.artifact_dedupe_window_s` 600 s, then swept | `media` cleanup sweeper | failure rows only |
| Temp files | `media.tmp_ttl_s` 3600 s, swept at startup and periodically | `media` | failures only |
| Audit rows (DB) | **permanent / append-only** for the database's lifetime — no retention deletion exists | none: the `audit_logs` triggers refuse `DELETE` and every content `UPDATE` | — |
| Audit files (tier 2, JSONL) | ≥ 30 d (`security.audit_retention_days`), rotated daily, `fsync` at rotation | `security` | rotation row |
| Events journal | `events.journal_ttl_s` 86400 s and a row cap | `events` | — |

> **Correction v0.3 (P2-2, documentation only).** The earlier row *"Audit rows (DB) —
> `security.audit_retention_days` 30 — `security` daily, after export"* contradicted the frozen
> schema: `audit_logs` is append-only through three database triggers (`trg_audit_no_delete`,
> `trg_audit_no_update`, `trg_audit_export_once`, `docs/INTERFACES.md` §4.6.2), so no module has —
> or may add — a `DELETE` or content-`UPDATE` path. **Database audit rows are therefore permanent
> for the lifetime of the database.** `security.audit_retention_days` (30 d) governs only the
> **tier-2 JSONL files** (`logs/audit-YYYY-MM-DD.jsonl`), which rotate daily and age out; long-term
> audit history is carried by those files and by database backups (§6.1), never by deleting rows.
> Purging rows would need a §4 change note first. See `docs/INTERFACES.md` §6 change note **v1.0c**.

Cleanup never evicts an artifact referenced by a pending `send_file` (MC-11) and never
follows a symlink.

---

## 7. Deployment and operations

| Topic | Decision |
| --- | --- |
| Runtime | Python **3.11+** (Studio's own venv is 3.13; we do **not** share it), a dedicated venv, `pip install -e .` or a wheel; entry point `unsloth-remote` |
| Platform | Windows 11 and Linux, same code path; ACL handling differs by `os.name` |
| Service | Windows: Task Scheduler at logon (or NSSM if the owner prefers); Linux: `systemd --user` unit. Not a system-wide service: secrets are per-user |
| No public ports | No `--host 0.0.0.0`, no tunnel, no webhook registration; verified by the bind guard and by `Get-NetTCPConnection`/`ss` in the health script |
| Port pre-flight | `scripts/check-ports.ps1` / `.sh` reports who owns 8790 before start (`INCIDENT-7`) |
| Logging | JSON lines, `logs/app.jsonl`, rotation by size, redaction always on; `gateway.log_message_bodies` default false |
| Health | `GET 127.0.0.1:8790/healthz` (gateway+storage only) and `get_status` (Studio/Telegram cached) — two different questions, neither reports secrets |
| Backups | daily `VACUUM INTO` + rotate 7; audit copy; documented restore that refuses to start on `integrity_check` failure |
| Updates | `git pull`/wheel upgrade → `pip install` → migration check → restart → verify `/healthz`, `tools/list` = 6, one `notify_user` |
| Studio upgrade | probe versions, compare with `docs/INTEGRATION.md` §1, emit a capability warning on drift; never mutate Studio settings |
| Uninstall | stop service, remove venv, **revoke** the gateway token and delete the Studio MCP row first (`SECURITY.md` §3.3) |

---

## 8. Target repository tree

```text
unsloth-remote/
├── AGENTS.md                      # binding project rules (orchestrator)
├── pyproject.toml                 # devops
├── config.example.yaml            # devops (no secrets)
├── .env.example                   # devops (placeholders only)
├── .gitignore                     # devops (secrets, data, logs, *.db*)
├── README.md                      # devops
├── docs/                          # see docs/TEAM.md for owners
│   ├── ARCHITECTURE.md            # this file            (architecture)
│   ├── INTERFACES.md              # §3 frozen, §4 draft   (architecture)
│   ├── INTEGRATION.md             #                        (architecture)
│   ├── STUDIO_API.md              #                        (integration)
│   ├── MCP_TOOLS.md               #                        (integration)
│   ├── SECURITY.md                #                        (security)
│   ├── THREAT_MODEL.md            #                        (security)
│   ├── TELEGRAM.md                #                        (telegram)
│   ├── MEDIA_PIPELINE.md          #                        (media)
│   ├── AGENT_SYSTEM.md            #                        (multi-agent)
│   ├── TESTING.md, TEST_REPORT.md #                        (qa)
│   ├── decisions/ADR-*.md         #                        (architecture)
│   ├── tasks/P1-*.md              #                        (orchestrator)
│   └── progress/**                #                        (qa)
├── scripts/                       # devops: install, update, health, backup, port check
├── src/unsloth_remote/
│   ├── __init__.py
│   ├── main.py                    # composition root + lifecycle     (architecture)
│   ├── lifecycle.py               # start/stop ordering, signals     (architecture)
│   ├── ports.py                   # every cross-module Protocol      (architecture)
│   ├── errors.py                  # shared error taxonomy            (architecture)
│   ├── config.py                  # Pydantic settings + validation   (architecture)
│   ├── storage/                   #                                    (architecture)
│   │   ├── __init__.py
│   │   ├── engine.py              # engine, PRAGMAs, single-writer executor
│   │   ├── models.py              # table models
│   │   ├── migrations/            # NNNN_*.sql + runner
│   │   ├── repositories/          # users, sessions, messages, approvals, ...
│   │   └── backup.py              # VACUUM INTO, restore checks
│   ├── events/                    #                                    (architecture)
│   │   ├── __init__.py
│   │   ├── bus.py                 # bounded queues, isolation, drop counters
│   │   ├── types.py               # typed event payloads
│   │   ├── journal.py             # bounded event journal
│   │   └── latch.py               # resolution latch used by card waits
│   ├── monitoring/                #                                    (architecture)
│   │   ├── __init__.py
│   │   ├── logging.py             # JSON lines, rotation
│   │   ├── redaction.py           # secret-shape masks (SR-34)
│   │   ├── clock.py               # Clock + IdGenerator implementations
│   │   ├── health.py              # health snapshot + change detection
│   │   └── correlation.py         # correlation id context
│   ├── security/                  #                                    (security)
│   │   ├── __init__.py
│   │   ├── allowlist.py
│   │   ├── secrets.py             # pairwise-distinct, load-once
│   │   ├── gateway_auth.py        # guards + token compare
│   │   ├── gateway_policy.py      # rate limits, caps, secret-shape scan
│   │   ├── approvals.py           # state machine + one window predicate
│   │   ├── questions.py
│   │   ├── callbacks.py           # actor/chat/message binding checks
│   │   └── audit.py               # AuditSink: DB row + JSONL export
│   ├── telegram/                  #                                    (telegram)
│   │   ├── __init__.py
│   │   ├── bot.py                 # Application, polling, error handler
│   │   ├── router.py              # command + message routing
│   │   ├── commands.py
│   │   ├── callbacks.py           # inline keyboards, answer once
│   │   ├── cards.py               # ApprovalPort/QuestionPort (verbatim text)
│   │   ├── notifier.py            # NotificationPort
│   │   ├── sender.py              # TelegramSender/TelegramFileUploader
│   │   ├── chunking.py            # 4000-char chunking, plain text only
│   │   └── formatting.py
│   ├── studio/                    #                                    (integration)
│   │   ├── __init__.py
│   │   ├── client.py              # httpx transport, timeouts, errors
│   │   ├── health.py              # StudioHealth cached snapshot
│   │   ├── chat.py                # StudioChatClient, SSE parsing
│   │   ├── catalog.py             # background /v1/models refresh
│   │   └── jobs.py                # read-only training/jobs
│   ├── mcp/                       #                                    (integration)
│   │   ├── __init__.py
│   │   ├── http.py                # listeners, guards, body caps, sessions
│   │   ├── catalog.py             # six static tool definitions
│   │   ├── tools/                 # notify, approval, question, file, status
│   │   ├── cards.py               # card_text render + fingerprint + measure
│   │   ├── envelope.py            # result text + structuredContent
│   │   ├── status.py              # StatusPort snapshot
│   │   └── downstream/            # OPTIONAL Studio MCP client (P4-5)
│   ├── media/                     #                                    (media)
│   │   ├── __init__.py
│   │   ├── ingest.py              # streaming download, caps, hashing
│   │   ├── sniff.py               # magic-byte detection + allowlists
│   │   ├── store.py               # MediaStore, atomic writes, quota
│   │   ├── egress.py              # ArtifactEgressPort, single descriptor
│   │   ├── archives.py            # ZIP/OOXML central-directory limits
│   │   ├── probe.py               # ffprobe (optional), argv only
│   │   └── cleanup.py
│   └── agents/                    #                                    (multi-agent)
│       ├── __init__.py
│       ├── personas.py            # PersonaRegistry
│       ├── sessions.py            # SessionStore usage, routing
│       └── context.py             # history assembly + limits
├── tests/                         #                                    (qa + area owners)
│   ├── conftest.py                # shared fixtures, mocks
│   ├── unit/{config,storage,events,monitoring,security,telegram,studio,mcp,media,agents}/
│   ├── integration/{studio,mcp,telegram,media,security}/
│   ├── e2e/                       # mocked Telegram + fake Studio
│   └── fixtures/                  # synthetic inert media only (MC-20)
└── data/  logs/  secrets/         # runtime, git-ignored, owner-only ACL
```

`tests/unit/<area>/**` and `tests/integration/<area>/**` are written by the area owner;
`tests/conftest.py` and `tests/e2e/**` belong to QA (`docs/TEAM.md`).

---

## 9. Requirement traceability

Grouped so a reviewer can find the module that must satisfy a `SR-nn` without reading
`SECURITY.md` twice. `SR` ids and wording are owned by `docs/SECURITY.md` §8.

| Requirement group | Primary module | Secondary |
| --- | --- | --- |
| SR-01…SR-05 (loopback, guards, token) | `security/gateway_auth` | `config`, `mcp/http` |
| SR-06…SR-09 (secrets, ACLs, scans) | `security/secrets` | `config`, `monitoring/redaction` |
| SR-10…SR-13 (Telegram identity) | `telegram/allowlist`, `security/allowlist` | `telegram/callbacks` |
| SR-14 (files are untrusted) | `media/ingest` | `media/sniff` |
| SR-15 (discovery is sacred) | `mcp/catalog`, `mcp/http` | `events/bus` |
| SR-16…SR-18 (cards, plain text, secret scan) | `mcp/cards`, `security/approvals` | `telegram/cards`, `monitoring/redaction` |
| SR-19 (body caps, timeouts) | `mcp/http` | `config` |
| SR-20 (six tools, no execution) | `mcp/tools` | release `grep` gate |
| SR-21…SR-28 (approval integrity) | `security/approvals`, `security/questions` | `storage/repositories` |
| SR-29 (rate limits reported) | `security/gateway_policy` | `telegram/sender` |
| SR-30 (artifact-only egress) | `media/egress` | `mcp/tools/send_file` |
| SR-31 (error model) | `errors`, `mcp/envelope` | `studio/client` |
| SR-32…SR-34 (audit + redaction) | `security/audit` | `monitoring/logging`, `monitoring/redaction` |
| SR-35…SR-37 (no execution, temp files, ids) | `media/**` | `monitoring/clock` |
| SR-38 (registration rules) | `config` + P7-4 runbook | `scripts/` |
| SR-39 (`permission_mode` policy) | `studio/chat` | `telegram/commands` |
| SR-40 (restart/fail-closed) | `security/approvals` | `main/lifecycle` |

---

## 10. Open questions handed to P1-5

**Resolved by P1-5:** all twelve `Q-4.1…Q-4.12` are decided and frozen in
`docs/INTERFACES.md` §4.9.1; the defaults recorded here at P1-4 were accepted as written, with one
consequence for this document (a 14th table, `media_sends`, in §6.2/§6.3 — defect D-9). The full
list, the diagrams' validation record and the remaining items for P1-6/Phase 2 are
`docs/INTERFACES.md` §4.9–§4.12. What survives here is the P1-4 snapshot, kept so a reader can see
which choices were architectural:

| ID | Question | Default used here |
| --- | --- | --- |
| Q-4.1 | `ports.py` + `errors.py` at package root vs protocol declarations inside each owner module | root files, zero package imports |
| Q-4.3 | Who implements `ArtifactEgressPort` — media (verification + orchestration) with an injected uploader, or telegram | media, with `TelegramFileUploader` injected |
| Q-4.4 | Does `SECURITY.md` §9.1's "append failure is a hard error" bind the rotated JSONL export or only the transactional row | binds the row; export degrades to a spill file |
| Q-4.10 | Can a persona pin a Studio model when `model` is informational and one model is resident | persona = prompt + parameters only |

One note added at P1-5: §3.3's earlier remark that a persona could pin a model "unless that model
is the loaded one" is closed — **no** persona pins a model, `model_id` is advisory, and nothing
branches on it (`INTERFACES.md` §4.5.3, §4.6.2).

---

## 11. Change log

| Version | Date | Change | Author |
| --- | --- | --- | --- |
| v0.1 | 2026-12-12 | Created under P1-4. Context/deployment, component table with forbidden dependencies, acyclic dependency graph, six sequence diagrams (notify, approval with callback/timeout/restart, phone chat, media in/out, startup/health, emergency revocation), failure/recovery matrix with a bounded retry ladder, security boundary map, data ownership and retention, deployment/ops, target repository tree, SR traceability. References `docs/INTERFACES.md` §3 (no restatement) and §4 (draft). No source code, no secrets, no Studio mutation. | `architecture-engineer` |
| v0.2 | 2026-12-12 | **P1-5 consistency pass (no architectural change).** Added `media_sends` to the table→module map (§6.2) and to the retention table (§6.3) — the one structural consequence of the `INTERFACES.md` §4 freeze, because `send_id` and the `send_file` dedupe key had no storage home (defect D-9); `media_files` keeps artifact identity only. §10 now records that `Q-4.1…Q-4.12` are resolved and that a persona never pins a model (the stale "open question Q-4.10" reference in §3.3 is closed, and §1.4 step 5 names the full startup reconciliation of `INTERFACES.md` §4.6.3). Header status set to "frozen with §4, accepted by project-orchestrator 2026-12-12"; the validation record for all eleven Mermaid blocks (eight in this file) is `INTERFACES.md` §4.10, including the reason rendering is deferred to P8-5. No component, boundary, flow, diagram or security claim was changed. | `architecture-engineer` |
| v0.3 | 2026-12-12 | **P2-2 documentation-only correction of §6.3 (no architectural change).** Removed the claim that database audit rows are purged daily under `security.audit_retention_days`: `audit_logs` is append-only through the three frozen triggers of `INTERFACES.md` §4.6.2, so no `DELETE` or content-`UPDATE` path exists. §6.3 now states that DB audit rows are permanent for the database's lifetime, that the 30 d retention applies to the tier-2 JSONL files only, and that purging rows would need a §4 change note. The table keeps its shape (one row corrected, one row relabelled as tier 2). No component, boundary, flow, diagram, schema or field was changed; `INTERFACES.md` §3 and §4 are untouched by this version (see that file's §6 note v1.0c). | `architecture-engineer` |
