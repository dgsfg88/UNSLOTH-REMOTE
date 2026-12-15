# Task Registry

Updated by `project-orchestrator`. One row per task; statuses:
`todo`, `in_progress`, `blocked`, `review`, `done`.

## Phase 0 — Team

| ID | Task | Owner | Status | Evidence |
| --- | --- | --- | --- | --- |
| P0-1 | Verify OpenCode version and config syntax | orchestrator | done | V2.4.3; V2 docs fetched; `debug agents` |
| P0-2 | Create team agents and scoped permissions | orchestrator | done | `.opencode/agents/*.md` |
| P0-3 | Ownership + delegation protocol + commands | orchestrator | done | `docs/TEAM.md`, `.opencode/commands/` |
| P0-4 | Work plan and registry | orchestrator | done | `docs/WORKPLAN.md`, this file |
| P0-5 | Validate configuration | orchestrator | done | `docs/progress/PHASE0_VERIFICATION.md`; `docs/progress/CONFIG_AUDIT_2026-12-12.md` |

## Phase 1 — Analysis

| ID | Task | Owner | Status | Evidence / depends on |
| --- | --- | --- | --- | --- |
| P1-1 | Detect installed Studio version/paths/ports/auth | architecture-engineer | done | [`P1-1_STUDIO_ENVIRONMENT.md`](progress/P1-1_STUDIO_ENVIRONMENT.md); ADR-001 approved |
| P1-2 | REST endpoint inventory with evidence | unsloth-integration-engineer | done | [`STUDIO_API.md`](STUDIO_API.md); chat/stream verified; 1 model left loaded |
| P1-3 | MCP integration surface (Studio external client + optional server) | unsloth-integration-engineer | done | [`MCP_TOOLS.md`](MCP_TOOLS.md); aligned to ADR-003 final (300 s, resolvability window) |
| P1-4 | Module boundaries, error model, events, gateway placement | architecture-engineer | done | `ARCHITECTURE.md`; `INTERFACES.md` §4 draft; 11 Mermaid blocks |
| P1-5 | Freeze `docs/INTERFACES.md`, ADRs, diagrams | architecture-engineer | done | `INTERFACES.md` v1.0 §4 FROZEN-2.0 accepted; `ARCHITECTURE.md` v0.2 |
| P1-6 | Capability matrix + unsupported decisions | architecture-engineer | done | [`CAPABILITIES.md`](CAPABILITIES.md); 182 rows, 20 do-not-promise items |
| P1-7 | Threat model v0 + media constraints + P1-8 security review | security-engineer | done | [`THREAT_MODEL.md`](THREAT_MODEL.md), [`SECURITY.md`](SECURITY.md); v0 accepted, closure at P8-2 |
| P1-8 | Upstream MCP gateway contract (tools/auth/timeouts/approvals) | architecture-engineer + security-engineer | done | `INTERFACES.md` §3 FROZEN-1.2 accepted; ADR-003 accepted |

## Phase 2 — Core platform

| ID | Task | Owner | Status | Evidence / depends on |
| --- | --- | --- | --- | --- |
| P2-0 | Package/test bootstrap: `pyproject.toml`, minimal package, tool config | devops-engineer | done | editable install, ruff/mypy green, pytest 0 tests expected, pydantic mypy plugin enabled |
| P2-1 | Pydantic config: YAML + env, secret separation, safe defaults | architecture-engineer | done | `config.py`, 102 tests; commit `bfc7b35` |
| P2-1b | Secret file loader, ACL and pairwise distinctness | security-engineer | done | `security/secrets.py`; 148 security tests; commits `8b52d8f`, `f97a840` |
| P2-1c | Shared `errors.py` and `ports.py` from INTERFACES §4.2/§4.4 | architecture-engineer | done | 51 codes, 20 protocols, 35 carriers; 439 core tests; commit `ffa5b48` |
| P2-2 | SQLite models, migrations, repositories, indexes, WAL, backup hooks | architecture-engineer | done | 14 tables, 29 indexes, 3 triggers; 143 storage tests; commit `f500688` |
| P2-3 | Async event bus, typed events, subscriber isolation | architecture-engineer | done | 38 payloads, bus/latch/journal; 233 tests; commit `1501eac` |
| P2-4 | Structured logging, redaction, health primitives | architecture-engineer | done | JSON logs, redaction, health; 128 monitoring tests; commit `f46c0d9` |
| P2-5 | Composition root, lifecycle, Clock and IdGenerator | architecture-engineer | done | Runtime lifecycle, Clock/Ids; 1259 tests; commits `7da445d`, `94d22dd` |
| P2-6 | Core integration tests and Phase 2 verification | qa-engineer | done | 69 integration tests, 92% coverage; commit `9603eb2` |

## Phase 3 — Telegram

| ID | Task | Owner | Status | Evidence / depends on |
| --- | --- | --- | --- | --- |
| P3-0 | Telegram dependency bootstrap | devops-engineer | done | PTB 22.8; commit `9d81aa7` |
| P3-1 | Bot bootstrap, polling, shutdown, dedup, error handler | telegram-engineer | done | PTB 22.x long polling, allowlist, /start /help /status; 1369 tests; commit `9e1ff1e` |
| P3-1b | Wire TelegramBot into Runtime lifecycle | architecture-engineer | done | Runtime starts/stops bot, optional health; 1385 tests; commit `fc20248` |
| P3-2 | Command framework + `/settings` + unknown command | telegram-engineer | done | registry + 4 real commands; 1437 tests; commit `44e214c` |
| P3-3 | Inline approvals/questions, callbacks, replay protection | telegram-engineer | blocked | P3-1, P2-3, approvals P7 |
| P3-4a | `/chat` handler + session mapping (ports) | telegram-engineer | done | 1709 tests; commit `28910ac` |
| P3-4b | Wire StudioChat/SessionStore into Runtime/Telegram | architecture-engineer | done | 60 lifecycle tests; commit `b66f796` |
| P3-4 | Conversation/session mapping and history | telegram-engineer | done | P3-4a + P3-4b; `/chat` wired |
| P3-5 | Chunking, Markdown fallback, rate limits, reconnection | telegram-engineer | done | 260 Telegram tests; commit `2b101d1` |
| P3-6 | Telegram tests with mocked updates/bot API | telegram-engineer + QA | todo | P3-1..P3-5 |

## Phase 4 — Studio bridge and upstream gateway

| ID | Task | Owner | Status | Evidence / depends on |
| --- | --- | --- | --- | --- |
| P4-0 | Promote httpx to runtime dependency | devops-engineer | done | httpx 0.28.1; commit `6e476a5` |
| P4-0b | MCP SDK + ASGI server dependency | devops-engineer | done | mcp 2.3.0, uvicorn 0.56.0; commit `c9b8a67` |
| P4-1 | Studio HTTP client foundation | unsloth-integration-engineer | done | 1545 tests; commit `f89ea64` |
| P4-2 | Models catalog + loaded state (read-only) | unsloth-integration-engineer | done | 1602 tests; commit `04f8cfd` |
| P4-2b | Controlled load/unload probe and mutation API | unsloth-integration-engineer | todo | P4-2; requires owner-approved mutation test |
| P4-3 | Chat non-streaming + streaming + cancellation | unsloth-integration-engineer | done | 1664 tests; commit `ac54732` |
| P4-4 | Jobs/training status read paths | unsloth-integration-engineer | todo | P4-1 |
| P4-5 | Optional downstream MCP client | unsloth-integration-engineer | todo | P4-1, P1-3 |
| P4-6 | Health/capability snapshot and reconnect/backoff | unsloth-integration-engineer | done | 251 studio tests; commit `33b1bdf` |
| P4-6b | Wire health monitor/catalog cache into Runtime | architecture-engineer | done | included in P7-4a (`f8b2a08`) |
| P4-7 | Bridge tests with MockTransport and fake Studio | unsloth-integration-engineer + QA | todo | P4-1..P4-6 |
| P4-8 | Upstream MCP gateway server | unsloth-integration-engineer | done | 245 MCP tests; commit `e7c1866` |
| P4-9 | Gateway tools: notify/approval/wait/ask/send_file | unsloth-integration-engineer | done | same task/commit `e7c1866` |
| P4-10 | Gateway tests: auth, discovery, timeout, pending, replay | qa-engineer | done | 105 E2E tests, PASS; commit `e5bb92e` |
| P4-8c | Gateway restart fix (D-1) and dead-code cleanup | unsloth-integration-engineer | done | restart-safe, no SystemExit; 357 MCP tests; commit `63ca3e3` |

## Phase 8 — Release (parallel workstream)

| ID | Task | Owner | Status | Evidence / depends on |
| --- | --- | --- | --- | --- |
| P8-3a | Packaging/install skeleton: config templates, scripts, docs | devops-engineer | done | dry-run + syntax checks; commit `e63ba30` |
| P8-3b | Console entry point, dependency audit, final packaging | devops-engineer | done | 39 devops tests; commit `f5683fc`; wheel build verified; `python -m build` absent |
| P8-4 | Windows/Linux install, update, autostart, backups | devops-engineer | done | 68 devops tests; commit `76ed0cc`; parser/syntax checks |
| P8-2a | Third-party logging must not leak credentials | architecture-engineer | done | 152 tests; commit `71db758`; SECURITY.md rule added in P8-2 |
| P8-1 | Full test suite, coverage, reconnection and concurrency | qa-engineer | done | 2608 passed/3 skipped, coverage 91%; commit `e8ad97e` |
| P8-2 | Security review and threat-model closure | security-engineer | done (PASS, 2 blockers) | 231 security tests; commit `9dae637`; B1/B2 open |
| P8-2-B1a | Gateway audit hook lossless (auth/rotation/call) | unsloth-integration-engineer | done | 375 MCP tests; commit `f38e2b5` |
| P8-2-B2 | Tier-2 audit export/rotation/retention/health | security-engineer | done (wiring pending) | 265 security tests; commit `2efe8bc` |
| P8-2-B1b/B2b | Wire AuditExporter and gateway audit into Runtime | architecture-engineer | done | 161 core tests; commit `dca2f04`; B1c producers remain |
| P8-5 | Final docs, release notes, acceptance report | devops-engineer + orchestrator | in_progress | task in `docs/tasks/P8-5-release.md` |
| P8-6 | Acceptance audit against REQUIREMENTS_REVISED | orchestrator | todo | P8-1..P8-5 |

## Workspace file ingress (new capability)

| ID | Task | Owner | Status | Evidence / depends on |
| --- | --- | --- | --- | --- |
| P7-7 | ADR-004, INTERFACES and `media.workspace_roots` | architecture-engineer | done (Proposed) | commit `b85b1db`; error registry/guardrails `c2436f9` |
| P7-7c | Security review of ADR-004 | security-engineer | done (CONDITIONS) | evidence `98b30e4`; C1/C2 block acceptance |
| P7-7d | Apply ADR-004 conditions C1/C2/C5 (C3/C4/C6/C7 tracked) | architecture/media/security | in_progress | task in `docs/tasks/P7-7d-workspace-conditions.md` |
| P7-8 | `send_workspace_file` MCP tool + GatewayServices | unsloth-integration-engineer | done | 416 MCP/e2e tests; commit `6342363` |
| P7-9 | Lifecycle wiring + e2e for workspace ingress | architecture-engineer + QA | done | 93 lifecycle + 5 journey tests; commits `16c4f3e`/`4190e10` |

## Phase 5 — Media (parallel workstream)

| ID | Task | Owner | Status | Evidence / depends on |
| --- | --- | --- | --- | --- |
| P5-1 | Media storage layout, IDs, SHA-256, metadata, quota, cleanup | media-engineer | done | 91 media tests; commit `411ef8c` |
| P5-3 | Validators: magic bytes, sanitisation, ZIP safety, traversal | media-engineer | done | commit `411ef8c` |
| P5-8 | ArtifactEgressPort + uploader seam + send_file | media-engineer | done | commit `411ef8c`; TelegramFileUploader + lifecycle wiring = P5-8b |
| P5-8b | TelegramFileUploader over Bot API | telegram-engineer | done | 397 Telegram tests; commit `1654721` |
| P5-8c | Wire MediaStore + MediaArtifactEgress into Runtime | architecture-engineer | done | 77 lifecycle tests; commit `5349bf9` |
| P5-10 | Workspace file resolver/ingest helper | media-engineer | done | 109 media tests; commit `6fc74c7`; roots config in P7-7 |
| P5-2 | Telegram downloader | media-engineer | todo | P5-1, P3-1 |
| P5-4 | Images/vision gate | media-engineer | todo | P5-2, P5-3 |
| P5-5 | Audio/voice/transcription | media-engineer | todo | P5-2, P5-3 |
| P5-6 | Video frames/vision pipeline | media-engineer | todo | P5-2, P5-3 |
| P5-7 | Documents PDF/TXT/MD/JSON/CSV/DOCX/ZIP | media-engineer | todo | P5-3 |
| P5-9 | Media tests and fixtures | media-engineer + QA | todo | P5-1..P5-8 |

## Phase 7 — Notifications, approvals and Studio E2E

| ID | Task | Owner | Status | Evidence / depends on |
| --- | --- | --- | --- | --- |
| P7-1 | Telegram notification port | telegram-engineer | done | 288 Telegram tests; commit `44d5f83` |
| P7-2 | Storage-backed approval/question services | security-engineer | done | 2225 tests; commit `b90997d`; CardSender seam, rehydration, audit |
| P7-3 | Telegram approval cards, callbacks, `/approve` | telegram-engineer | done | 363 Telegram tests; commit `21e9dd9` |
| P3-3 | Inline approvals/questions, callback validation (merged into P7-3) | telegram-engineer | done | closed by P7-3 |
| P7-4a | Wire gateway, services, cards, health into Runtime | architecture-engineer | done | 70 lifecycle tests; commit `f8b2a08` |
| P7-4c | Storage-backed gateway approvals/questions | unsloth-integration-engineer | done | 248 MCP tests; commit `354da80` |
| P7-4d | Update e2e MCP fakes/tests for storage-backed tools | qa-engineer | done | 106 e2e MCP tests; commit `aae09da` |
| P7-4e | Expired approval fingerprint must not replay | architecture-engineer | done | 148 storage tests; commit `c907918` |
| P7-4f | Durable pending/card counts + question expiry delivery | security-engineer | done | 218 security tests; commit `025991b` |
| P7-4g | Use durable counts for gateway pending caps/card budget | unsloth-integration-engineer | done | 259 MCP tests; commit `dc7b64e` |
| P7-4h | Update e2e fakery for durable count methods | qa-engineer | done | 106 e2e MCP tests; commit `1c5ffb4` |
| P7-5 | End-to-end real-gateway journey (notify/approve/ask/send_file) | qa-engineer | done | 8 journey + 114 e2e tests; commit `623f6d9`; D-1 expiry audit gap found |
| P7-5b | Audit lazily expired approval on first claim | security-engineer | done | 224 security tests; commit `eee848f` |
| P7-6 | Timeout/pending/restart/token-rotation closure | qa-engineer | done | 11 new tests + 2 strict xfail; commit `9624498`; D-1/D-2/E-1 follow-ups |
| P7-6a | Startup emergency revocation audit + token_revoked event | architecture-engineer | done | 231 core/storage tests; commit `e33eb45`; xfail removed in `e568cfe` |
| P7-6b | QuestionService.revoke must wake blocked latch | security-engineer | done | 228 security tests; commit `bda12ea` |
| P7-6c | Isolate core test from repo secrets (E-1) + remove xfails | qa-engineer | done | 10 core tests; commit `4c62d33`; D-1 xfail pending fix |
| P7-4b | Studio gateway registration helper + docs | devops-engineer | done | 24 devops tests; commit `635b62a`; live chat call remains owner-run |
| P7-4 | Wire gateway/services into Runtime + register in Studio | architecture-engineer | blocked | split into P7-4a/P7-4b |
| P7-5 | End-to-end Studio → gateway → Telegram → decision | qa-engineer + security | todo | P7-4 |
| P7-6 | Timeout/pending/restart/token-rotation tests | qa-engineer | todo | P7-2..P7-5 |

## Phases 5–6, 8

Task IDs and dependencies are defined in `docs/WORKPLAN.md`. They enter this
registry when their phase starts; the orchestrator assigns one owner and an
explicit path scope at that time.

## Blockers and decisions log

| Date | Item | Owner | Resolution |
| --- | --- | --- | --- |
| 2026-12-12 | Phase 0 complete | orchestrator | Nine agents load under OpenCode V2.4.3; see verification report |
| 2026-12-12 | ADR-001 approved | orchestrator | HTTP-only, owner-supplied API key; CLI cache is one-off only |
| 2026-12-12 | Studio MCP is off | owner action | Downstream `/mcp/` is optional; does not block the upstream gateway. Runtime downstream inventory can be deferred. |
| 2026-12-12 | Architecture pivot: MCP-first | user + orchestrator | ADR-002: Studio agents drive Telegram through our upstream MCP gateway; internal autonomous engine reduced |
| 2026-12-12 | Full configuration audit | orchestrator | 9 agents load; permissions narrowed; no secrets; see `docs/progress/CONFIG_AUDIT_2026-12-12.md` |
| 2026-12-12 | P1-7 security verdict | orchestrator | Approve with conditions: AR-1…AR-9 accepted; B-1/B-2/H-1…H-4/M-1…M-10 applied before freeze |
| 2026-12-12 | P1-8 accepted | orchestrator | `INTERFACES.md` §3 FROZEN-1.2 + ADR-003 accepted; P1-4 started |
| 2026-12-12 | P1-5 accepted | orchestrator | §4 FROZEN-2.0 accepted; O-12/O-13/O-14 closed; P1-6 started |
| 2026-12-12 | Phase 1 complete | orchestrator | All P1 tasks done; `PHASE1_ACCEPTANCE.md`; Phase 2 P2-0 started |
| 2026-12-12 | Atomic commit workflow | orchestrator | `docs/GIT_WORKFLOW.md`; 10 commits, tag `phase-1` at `1bd0b6b` |
| 2026-12-12 | P2-1 accepted | orchestrator | `config.py` + 102 tests; commit `bfc7b35`; decisions: `gateway.host`, single config module, MC-16 equality, pydantic-settings reserved for P2-1b |
| 2026-12-12 | P2-1c accepted | orchestrator | `errors.py`/`ports.py`; 439 core tests; commit `ffa5b48`; Event envelope in ports.py |
| 2026-12-12 | P2-2 accepted | orchestrator | Sync SQLAlchemy over sqlite3, 14 tables, append-only audit, 582 tests; commit `f500688` |
| 2026-12-12 | P2-3 accepted | orchestrator | 38 payloads, bounded bus/latch/journal; 815 tests; commit `1501eac`; reason_code v1.0d |
| 2026-12-12 | P2-4 accepted | orchestrator | JSON logs, redaction, health; 943 tests; commit `f46c0d9`; B-2 uses gateway.log_message_bodies, B-3 component+origin_module, B-4 Clock/Ids to P2-5, B-6 cap constant |
| 2026-12-12 | P2-5 accepted | orchestrator | Runtime lifecycle + Clock/Ids; 1029 tests; commit `7da445d`; app.started later, secret seam P2-1b, health loop P4-6, process-level restart |
| 2026-12-12 | P8-3a accepted | orchestrator | Config templates + Windows/Linux installers + docs; commit `e63ba30`; no service/autostart yet |
| 2026-12-12 | P7-2 accepted | orchestrator | Storage-backed approvals/questions; 2225 tests; `present(text=)` extension; `join_count`/`expired_reason` audit fields deferred as contract gaps |
| 2026-12-12 | Phase 2 complete | orchestrator | 1259 passed, 3 skipped; 92% coverage; tag `phase-2`; Phase 3 Telegram starts |

| P8-2-B1c-T | Telegram unknown-user/notification audit hooks | telegram-engineer | done | 410 Telegram tests; commit `59fd3cf`; wiring pending |
| P8-2-B1c-M | Media ingest/cleanup/egress audit hooks | media-engineer | done | 128 media tests; commit `207ea86`; wiring pending |

| P8-2-B1c-W | Wire Telegram/media audit hooks into Runtime | architecture-engineer | in_progress | task in `docs/tasks/P8-2-B1c-wiring.md` |
