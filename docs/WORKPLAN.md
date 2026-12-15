# Work Plan — Unsloth Remote

Status: **Phases 1–8 accepted for local alpha `0.1.0a0` (2026-12-15).** Deferred scope (P5 inbound media, P6 personas, P4-2b/P4-4/P4-7) is documented in `docs/ACCEPTANCE_REPORT.md`; no push and no phase skipped.

> **Parallel workstreams (2026-12-12).** P3-4b (Runtime wiring), P3-5 (Telegram
> hardening) and P8-3a (install skeleton) touch disjoint paths and run in
> parallel. P8-3a does not close Phase 8; it prepares the install path while the
> bridge is completed.

> **Phase 3/4 interleaving (orchestrator-approved 2026-12-12).** Telegram
> transport and the command framework (P3-1, P3-1b, P3-2) are complete. P3-3
> (approval callbacks), P3-4 (session/chat routing), P3-5 (chunking/rate limits)
> and P3-6 (Telegram tests) depend on the Studio bridge and/or approvals, so
> Phase 4 starts now. This is a dependency interleave, **not** a skipped phase;
> the Phase 3 exit gate remains open until those tasks resume.
Scope authority: `docs/REQUIREMENTS_REVISED.md` + ADR-002. The original brief is
the source of intent; Revision 2 (MCP-first) resolves it into a simpler product.

> **Revision 2 — MCP-first.** Studio is the primary agent runtime. Unsloth Remote
> exposes a loopback MCP gateway so Studio agents can notify, ask and request
> approval on Telegram. The internal autonomous agent engine, scheduler and
> delegation framework are removed from the critical path. Downstream use of
> Studio's own MCP server is optional.

## Guiding decisions

- Independent addon; never modify Unsloth Studio.
- Telegram long polling only; every local service binds to `127.0.0.1`.
- **Studio drives; Unsloth Remote transports.** No duplicate agent runtime.
- The upstream MCP gateway is communication-only: notify, ask, approve, send file.
- Phone-initiated chat uses Studio's REST/OpenAI-compatible chat API.
- Chat API and MCP are separate paths. MCP is not a chat transport.
- Interface-first: every phase freezes its contracts in `docs/INTERFACES.md`.
- Evidence-based: no endpoint, MCP behavior or Studio capability is coded until
  verified against the installed version.
- Security and tests are part of each task, not a final afterthought.

## Phase 0 — OpenCode team (complete)

| ID | Task | Owner | Status |
| --- | --- | --- | --- |
| P0-1 | Verify OpenCode version and supported config syntax | orchestrator | done |
| P0-2 | Create nine project-local agents with path-scoped permissions | orchestrator | done |
| P0-3 | Define ownership, delegation protocol, commands | orchestrator | done |
| P0-4 | Create work plan and task registry | orchestrator | done |
| P0-5 | Validate configuration with V2 CLI | orchestrator | done |

**Exit gate:** all agents load, default agent resolves, no permission/path
conflicts. Evidence: `docs/progress/PHASE0_VERIFICATION.md`.

## Phase 1 — Analysis and interfaces

| ID | Task | Owner | Status / depends on |
| --- | --- | --- | --- |
| P1-1 | Detect installed Studio version, paths, ports, auth, capabilities | architecture-engineer | done |
| P1-2 | REST/OpenAI-compatible endpoint inventory with evidence | unsloth-integration-engineer | done |
| P1-3 | Studio external MCP client behavior + optional server inventory | unsloth-integration-engineer | done |
| P1-8 | Upstream gateway contract: tools, auth, timeouts, approvals, session routing | architecture-engineer + security-engineer | done |
| P1-4 | Module boundaries, error model, event taxonomy, gateway placement | architecture-engineer | done |
| P1-5 | Freeze `docs/INTERFACES.md`, ADRs, Mermaid diagrams | architecture-engineer | done |
| P1-6 | Capability matrix and unsupported-feature decisions | architecture-engineer | done — 182 rows; 20 do-not-promise items |
| P1-7 | Threat model v0: gateway token, approvals, media, Telegram | security-engineer | done — AR-1…AR-9 accepted |

**P1-3 focus (reframed):** how Studio registers and calls an **external** HTTP MCP
server, tool discovery/naming/visibility, transport and headers, MCP client
timeout, approval interaction, and whether any Studio session/thread context is
passed to the tool. Studio's own `/mcp/` tool catalog is optional reference; its
runtime is currently off.

**P1-8 focus:** freeze the gateway tool schemas and behavior:
`notify_user`, `request_approval`, `wait_for_approval`, `ask_user`, `send_file`,
`get_status`; token/auth; timeout budget; pending-ID fallback; exact-action
approval binding; how many concurrent waits are allowed; what happens on restart.

**Exit gate:** `docs/ARCHITECTURE.md`, `docs/INTEGRATION.md`,
`docs/INTERFACES.md`, `docs/STUDIO_API.md`, `docs/MCP_TOOLS.md`,
`docs/CAPABILITIES.md`, `docs/SECURITY.md`, `docs/THREAT_MODEL.md` accepted; every
capability and MCP behavior marked verified or explicitly unsupported; gateway
contract frozen; threat model v0 accepted. **PASSED 2026-12-12** —
`docs/progress/PHASE1_ACCEPTANCE.md`.

## Phase 2 — Core platform

| ID | Task | Owner | Depends on |
| --- | --- | --- | --- |
| P2-0 | Package/test bootstrap: `pyproject.toml`, minimal package, tool config | devops | P1-5 |
| P2-1 | Pydantic config: YAML + env, secret separation, safe defaults | architecture | P2-0, P1-5 |
| P2-1b | Secret file loader, ACL and pairwise distinctness | security | P2-1 |
| P2-1c | Shared `errors.py` and `ports.py` from INTERFACES §4.2/§4.4 | architecture | P2-1 |
| P2-2 | SQLite models, migrations, repositories, indexes, WAL, backup hooks | architecture | P2-1c, P1-5 |
| P2-3 | Async event bus, typed events, subscriber isolation | architecture | P2-1c, P2-2 |
| P2-4 | Structured logging, redaction, health primitives | architecture | P2-1c, P2-2, P2-3 |
| P2-5 | Composition root and lifecycle | architecture | P2-1..P2-4 |
| P2-6 | Core integration tests and Phase 2 verification | qa-engineer | P2-1..P2-5 |

**Exit gate:** `pytest` green for core; no secrets in logs; DB survives restart.

## Phase 3 — Telegram

| ID | Task | Owner | Depends on |
| --- | --- | --- | --- |
| P3-0 | Telegram dependency bootstrap (`python-telegram-bot` 22.x) | devops | P2-5 |
| P3-1 | Bot bootstrap, polling, shutdown, update dedup, error handler | telegram | P3-0, P2-5 |
| P3-2 | Commands and help/status surfaces | telegram | P3-1 |
| P3-3 | Inline approvals/questions, callback validation, replay protection | telegram | P3-1, P2-3, security hooks |
| P3-4 | Conversation/session mapping and history persistence | telegram | P3-1, P2-2, P2-3 |
| P3-5 | Long-message chunking, Markdown fallback, rate limits, reconnection | telegram | P3-1 |
| P3-6 | Telegram tests with mocked updates/bot API | telegram + QA | P3-1..P3-5 |

**Exit gate:** bot starts, rejects unknown users, delivers notifications and
approval prompts, survives restart/disconnect, all commands reachable.

## Phase 4 — Studio bridge and upstream gateway

| ID | Task | Owner | Depends on |
| --- | --- | --- | --- |
| P4-1 | HTTP client: auth, timeouts, retries, typed errors, redaction | unsloth-integration | P1-5, P2-5 |
| P4-2 | Models list/select/load/unload (verified routes only) | unsloth-integration | P4-1 |
| P4-2b | Controlled load/unload probe and mutation API | unsloth-integration | P4-2 |
| P4-3 | Chat non-streaming + streaming + cancellation | unsloth-integration | P4-1 |
| P4-4 | Jobs/training status read paths | unsloth-integration | P4-1 |
| P4-5 | **Optional** downstream MCP client (Studio tools from phone) | unsloth-integration | P4-1, P1-3 |
| P4-6 | Health/capability snapshot and reconnect/backoff | unsloth-integration | P4-1..P4-4 |
| P4-7 | Bridge tests with MockTransport and fake Studio | unsloth-integration + QA | P4-1..P4-6 |
| P4-8 | **Upstream MCP gateway server**: streamable HTTP, loopback, bearer token | unsloth-integration | P2-5, P3-3, P1-8 |
| P4-9 | Gateway tools: notify/approval/wait/ask/send_file; handler interfaces | unsloth-integration + telegram + security + media | P4-8 |
| P4-10 | Gateway tests: auth, discovery, timeout, pending ID, replay, concurrency | unsloth-integration + QA | P4-9 |

**Exit gate:** chat works against the real local Studio; the gateway is discoverable
by a local MCP client; tool auth/timeout/pending behavior is tested; downstream MCP
is optional and not required to close the phase.

## Phase 5 — Media

| ID | Task | Owner | Depends on |
| --- | --- | --- | --- |
| P5-1 | Storage layout, IDs, SHA-256, metadata, quota, retention/cleanup | media | P2-2 |
| P5-2 | Telegram downloader + size pre-check + streaming + cleanup | media | P5-1, P3-1 |
| P5-3 | Validators: magic bytes, sanitization, zip safety, traversal | media + security | P5-1 |
| P5-4 | Images: ingest, Studio capability gate, egress | media | P5-2, P5-3, P4-2 |
| P5-5 | Audio/voice: ingest, FFmpeg detection, transcription boundary, egress | media | P5-2, P5-3 |
| P5-6 | Video: metadata, frame extraction, vision pipeline (optional/verified) | media | P5-2, P5-3 |
| P5-7 | Documents: PDF/TXT/MD/JSON/CSV/DOCX/ZIP and text extraction | media | P5-3 |
| P5-8 | Telegram uploader + `send_file` artifact contract | media | P5-1, P5-3, P4-9 |
| P5-9 | Media tests and fixtures | media + QA | P5-1..P5-8 |

**Exit gate:** Telegram → Studio and Studio → Telegram artifact flows work with
mocks and at least one real local run; unsupported capabilities are refused
clearly.

## Phase 6 — Studio personas and session routing (lightweight)

| ID | Task | Owner | Depends on |
| --- | --- | --- | --- |
| P6-1 | Persona configs (Assistant, Developer, Researcher, Monitor, Media) as Studio model + prompt presets | multi-agent | P2-1, P1-5 |
| P6-2 | Map Telegram conversation/topic → Studio persona + session | multi-agent | P6-1, P2-2, P3-4 |
| P6-3 | Context/history assembly and persistence limits | multi-agent | P6-2 |
| P6-4 | Persona/session tests | multi-agent + QA | P6-1..P6-3 |

**Removed:** autonomous peer agents, internal delegation with permission
intersection, internal memory engine. These duplicated Studio and are out of scope.

**Exit gate:** a user can switch persona from Telegram; each persona keeps an
independent Studio session; context does not leak between personas.

## Phase 7 — Notifications, approvals and Studio end-to-end

| ID | Task | Owner | Depends on |
| --- | --- | --- | --- |
| P7-1 | Notification policy: traceable, deduplicated, per-persona, quiet hours | telegram + multi-agent | P3-1, P4-9 |
| P7-2 | Approval service: exact-action binding, expiry, single use, audit | security | P2-2, P4-9 |
| P7-3 | Telegram approve/reject/question UI and resume path | telegram | P3-3, P7-2 |
| P7-4 | Register gateway in Studio (guided UI/API) with dedicated token | devops + unsloth-integration | P4-8, P7-2 |
| P7-5 | End-to-end: Studio chat calls `notify_user`, `request_approval`, `send_file` | QA + security | P7-1..P7-4 |
| P7-6 | Timeout/pending/restart tests; token rotation test | QA | P7-2..P7-5 |

**Exit gate:** a real Studio agent can notify the owner, ask a question, block on
an approval, receive the decision, and send an artifact; expired/replayed
approvals are rejected; a bot restart does not lose a pending decision.

## Phase 8 — Stabilization and release

| ID | Task | Owner | Depends on |
| --- | --- | --- | --- |
| P8-1 | Full test suite, coverage, reconnection and concurrency tests | QA | all |
| P8-2 | Security review and threat-model closure | security | all |
| P8-3 | Packaging, dependency audit, entry point | devops | P2-5 |
| P8-4 | Windows/Linux install, update, autostart, backups | devops | P8-3 |
| P8-5 | README, installation, configuration, operations, final report | devops + orchestrator | P8-3..P8-4 |
| P8-6 | Acceptance audit against `docs/REQUIREMENTS_REVISED.md` | orchestrator | P8-1..P8-5 |

**Exit gate:** every revised acceptance criterion is demonstrated or explicitly
documented as limited/unsupported, with evidence.

## Phase order rule

No phase starts before the previous exit gate is accepted. Analysis tasks may run
in parallel only when read-only and disjoint; interface freezing is sequential.
Exceptions require an ADR and orchestrator approval.

## Definition of done

- Code in owned paths, typed, ruff-clean.
- Tests added and passing; failure paths covered.
- Docs updated; no invented capability or MCP behavior.
- Security review done for trust-boundary changes.
- Registry updated with commands and evidence.
- No secret, no public bind, no arbitrary execution, no placeholder passed off as
  complete.
