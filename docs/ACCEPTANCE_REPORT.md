# Acceptance Report — Unsloth Remote `0.1.0a0`

- Date: 2026-12-15
- Version: `0.1.0a0` (local pre-release; no remote push)
- Basis: [`REQUIREMENTS_REVISED.md`](REQUIREMENTS_REVISED.md) (Revision 2, MCP-first)
- Evidence: [`TEST_REPORT.md`](TEST_REPORT.md),
  [`progress/P8-1_FULL_GATE.md`](progress/P8-1_FULL_GATE.md),
  [`progress/P8-2_SECURITY_REVIEW.md`](progress/P8-2_SECURITY_REVIEW.md),
  [`progress/SESSION_HANDOFF_2026-12-14.md`](progress/SESSION_HANDOFF_2026-12-14.md)
- Scope: documentation acceptance report (P8-5). No source, test, security,
  threat-model, workplan or registry file was modified. The orchestrator owns the
  final P8-6 acceptance audit and any commit.

## 1. Current capability state

| Area | State in `0.1.0a0` |
| --- | --- |
| Upstream MCP gateway | Loopback `http://127.0.0.1:8790/mcp`, streamable HTTP, dedicated `urg_` bearer token, uniform 401, loopback/Host/Origin guards, rotation grace and emergency revocation, 8 s discovery budget, **7 tools**: `notify_user`, `request_approval`, `wait_for_approval`, `ask_user`, `send_file`, `get_status`, `send_workspace_file`. |
| Workspace ingress | `send_workspace_file` reads one regular file under owner-configured `media.workspace_roots` (default narrow `~/.unsloth/studio/sandbox`, max 16 roots), validates path containment/symlinks/size/MIME, stores SHA-256/size metadata, never logs paths/filenames/bodies, and returns the typed error envelope (`workspace_path_outside_root`, `workspace_root_not_configured`, etc.). |
| Approvals / questions | Storage-backed SQLite records: exact-action fingerprint, expiry, single use, replay window, joiners/caps, pending-id fallback (`wait_for_approval` / `ask_user`), restart rehydration without card re-send, fail-closed undelivered cards; inline Telegram Approve/Reject and answer callbacks. |
| Notifications | `notify_user` with dedupe, per-tool/global rate limits, outbound secret-shape refusal, queued/delivered/failed status and audit; Telegram long polling only. |
| Media | `FileMediaStore` with generated names, magic-byte validation, SHA-256, quota/cleanup and temporary storage; `MediaArtifactEgress` with owner-scoped artifact lookup, MIME/size checks, dedupe and Telegram `send_document` uploader. Live-verified Studio → Telegram egress. Inbound Telegram media is deferred (§5). |
| Audit | Tier-1 append-only SQLite `audit_logs` (ids, enums, digests, sizes only) with gateway auth/rotation/tool-call, approval/question, Telegram unknown-user/notification, media ingest/sweep/egress and workspace producers wired; tier-2 daily `logs/audit-YYYY-MM-DD.jsonl` export with rotation, `fsync`, retention, owner-only ACL and health. P8-2-B1/B2 closed. |
| Studio bridge / health | Verified REST/OpenAI-compatible client (health, models, chat stream/non-stream, cancellation) with explicit timeouts and bounded retries; health snapshot, reconnect/backoff and catalog cache wired into the runtime; startup validation and clean shutdown. |
| Telegram | Long polling, allowlist gate before routing, `/start`, `/help`, `/status`, `/settings`, `/chat <text>` (tool-free phone chat through Studio REST), approval/question cards, callback validation/replay protection, chunking, Markdown fallback, rate limits, reconnect/backoff. |
| Packaging / operations | Console entry point `unsloth-remote` (`--version` only, no config/secrets loaded), editable install, minimal audited dependencies, `config.example.yaml`/`.env.example`, and Windows + Linux scripts for install, update, health check, backup/restore, gateway-token generation/rotation, Studio registration/refresh, autostart (Task Scheduler / systemd user unit) and uninstall. No hidden service, no public port. |

## 2. Live verification evidence (owner-run)

Reference installation: Windows PC with Unsloth Studio `v0.1.933-beta` on
`127.0.0.1:8888`, Unsloth Remote gateway on `127.0.0.1:8790/mcp`, and a real
Telegram bot. Only public ids are recorded below; no token, API key, chat id,
private path or message body is included. These checks were run by the owner on
that reference host and are not reproducible inside the offline test gate.

### 2.1 Studio registration and discovery

- External MCP server registered in Studio: display name `Unsloth Remote`, server
  id **`ce28143deb6644c2`**, URL `http://127.0.0.1:8790/mcp`, streamable HTTP.
- After the gateway restarted with the P7-9 build and the server tools were
  refreshed, Studio discovery reported **7 tools** including `send_workspace_file`.
- The registration/refresh helper is `scripts/register_studio_gateway.py`
  (`--register`, `--status`, `--register --refresh`, `--remove`), covered by
  offline tests in `tests/unit/devops/test_register_studio_gateway.py`.

### 2.2 Tool calls and error path

| Tool / case | Public evidence | Observed result |
| --- | --- | --- |
| `notify_user` | `ntf_90c60a89d49d3442` | Delivered on Telegram; persisted audit row verified. |
| `request_approval` | `apr_3bee967bd42b0149` | Card reached Telegram, approved from the phone, card edited, decision returned; audit written once. |
| `ask_user` | `qst_2cf8c060ab2dcb3c` | Question reached Telegram; owner answered `Beta`; answer returned. |
| `send_file` | `snd_3619f717b91c7554`, artifact `art_W9FKLAr1Qy_vjnB5MusGKA` | 68 B, 1x1 PNG (SHA-256 `431ced…`); artifact delivered to Telegram; audit row verified. |
| `send_workspace_file` | `snd_020cc46df41f3a1e`, artifact `art_jDgDu9VGaYKYSDuJLk9U4g` | 735730 B, SHA-256 `943963277a28bdb40b62a357bb5cd6d8306d8c3af080ed60043a122e352bba79`, Telegram message id `10`; detected `image/png`, state `ready`, direction `egress`, send row delivered after 1 attempt; audit row has `artifact_id`/`send_id`/`sha256`/`size_bytes` and no path or filename. |
| Outside-root refusal | Error envelope `workspace_path_outside_root` | Request for a Windows system path outside the configured roots returned `is_error=true`, `structured_content.error.code=workspace_path_outside_root`, `retryable=false`, `retry_after_s=null`, `next_action` set; no Telegram upload and no path echo in result or audit row. |

Live notes from [`TEST_REPORT.md`](TEST_REPORT.md):

- Audit rows were verified for the live calls and contain public ids/digests/
  sizes only, with no token, secret, file body or path.
- The 1x1 transparent PNG preview rendered black in Telegram while the bytes,
  digest and size transferred intact; this is a Telegram preview characteristic,
  not a transport defect.
- Logs were rescanned clean after the Telegram token was rotated following the
  earlier `httpx` logging incident (fixed in P8-2a).
- The live run exercised real MCP calls and Studio discovery; invoking the tools
  from a Studio chat model turn is available to the owner once the seven-tool
  catalogue is refreshed and remains a user-facing action (P7-9 limitation).
- **Owner-run items not recorded as live evidence:** a Telegram `/chat`
  conversation against a live Studio model, real Task Scheduler/systemd service
  registration or start, restore against a live database, and a long disconnect/
  restart soak. `/chat` and the offline reconnect/restart paths are covered by
  tests; the service operations remain owner-run verification steps.

## 3. Operations links and workspace-root warning

| Operation | Documentation |
| --- | --- |
| Install (Windows/Linux, non-interactive, dry-run) | [`INSTALLATION.md`](INSTALLATION.md) §3 |
| Configure non-secret settings | [`CONFIGURATION.md`](CONFIGURATION.md) §5; [`INSTALLATION.md`](INSTALLATION.md) §4 |
| Secrets and secret-file ACL | [`INSTALLATION.md`](INSTALLATION.md) §5 |
| Generate/rotate/revoke gateway token | [`INSTALLATION.md`](INSTALLATION.md) §5.2, §6.3; [`OPERATIONS.md`](OPERATIONS.md) §4 |
| Register / refresh / remove Studio MCP server | [`INSTALLATION.md`](INSTALLATION.md) §6; `scripts/register_studio_gateway.py` |
| Update and rollback | [`OPERATIONS.md`](OPERATIONS.md) §1 |
| Health check | [`OPERATIONS.md`](OPERATIONS.md) §2; `scripts/healthcheck.ps1` / `.sh` |
| Backup and restore | [`OPERATIONS.md`](OPERATIONS.md) §3; `scripts/backup.*`, `scripts/restore.*` |
| Autostart (Task Scheduler / systemd user unit) | [`OPERATIONS.md`](OPERATIONS.md) §5 |
| Uninstall and purge | [`OPERATIONS.md`](OPERATIONS.md) §6; [`INSTALLATION.md`](INSTALLATION.md) §10 |
| Logs, rotation and tier-2 audit files | [`OPERATIONS.md`](OPERATIONS.md) §7 |
| Restart and recovery | [`OPERATIONS.md`](OPERATIONS.md) §8 |
| Release highlights, fixes and known limits | [`RELEASE_NOTES.md`](RELEASE_NOTES.md) |

> **Workspace-root warning — keep roots narrow.** `send_workspace_file` can send
> any regular file under a configured `media.workspace_roots` directory to your
> Telegram by a Studio agent **without a per-file approval** (accepted residual
> AR-10). The default is `~/.unsloth/studio/sandbox`; configure dedicated
> directories only — never your home folder, a drive root, a shared/system
> directory, or a project directory containing `.env`, `.git` or other secrets.
> At most 16 roots are allowed; broad ancestors, symlinks/junctions and protected
> paths are refused. Changes require a restart. Removing a root or setting
> `workspace_roots: []` is the kill switch. Full validation rules:
> [`CONFIGURATION.md`](CONFIGURATION.md) §5 (ADR-004).

## 4. Final gate

Recorded on **HEAD `history-redacted` (2026-12-15)**. Commits after `history-redacted` through
`history-redacted` touched documentation/registry only (no `src/**` or `tests/**` change;
verified with `git diff --stat history-redacted..HEAD`). Environment: Windows (`win32`),
CPython 3.13.12, pytest 8.4.2, ruff 0.17.7, project venv `.venv`, MCP SDK 2.3.0;
no real Telegram/Studio/GPU/network.

```text
.\.venv\Scripts\python.exe -m pytest -q
2836 passed, 3 skipped in 204.63s

.\.venv\Scripts\python.exe -m ruff check .
All checks passed!

.\.venv\Scripts\python.exe -m ruff format --check .
367 files already formatted

.\.venv\Scripts\python.exe -m mypy src
Success: no issues found in 94 source files
```

- The 3 skips are the pre-existing POSIX-only ACL tests in
  `tests/unit/security/test_secrets_acl.py` (Windows host); no xfail remains and
  no test was weakened or skipped.
- **Coverage:** `91 %` is the last recorded P8-1 baseline measurement (on HEAD
  `history-redacted`: 13114 statements, 1056 missed, 3214 branches, 426 partial). The final
  `history-redacted` gate did **not** re-run `--cov`, so no new coverage total is claimed
  and no coverage threshold was invented. Coverage gaps and reasons are in
  [`progress/P8-1_FULL_GATE.md`](progress/P8-1_FULL_GATE.md) §2.
- **Security closure:** P8-2 security review PASS with no audit blocker;
  P8-2-B1/B2 closed 2026-12-15 (`history-redacted`, evidence
  [`progress/P8-2_SECURITY_REVIEW.md`](progress/P8-2_SECURITY_REVIEW.md) §9);
  secret scans found 0 matches in tracked/untracked files and history only
  contained synthetic test fixtures; P8-2a third-party logger guard closed the
  token logging incident.
- **Documentation checks (P8-5):** `ruff format --check` on the changed docs and a
  secret/home-path scan were run; no secret, placeholder token value or
  user-specific home path is present in the new/updated docs.

## 5. Limitations and deferred work

| Item | Status / impact | Evidence / owner |
| --- | --- | --- |
| P5-2 Telegram inbound downloader; P5-4 image/vision; P5-5 audio/voice; P5-6 video frames; P5-7 document extraction; P5-9 media tests | **Deferred.** Telegram → Studio file ingestion is unavailable. Studio → Telegram egress is implemented and live-verified. | Registry rows `todo`; [`MEDIA_PIPELINE.md`](MEDIA_PIPELINE.md); `TEST_REPORT.md` P7-9 limitations |
| P6-1..P6-4 personas | **Deferred.** No Telegram-conversation → named Studio persona mapping or independent persona sessions; `agents.*` settings only validate default persona and history limits. | `WORKPLAN.md` Phase 6; no implementation |
| P4-2b model load/unload mutation | **Deferred.** No controlled load/unload probe/mutation API. | Registry `todo`; owner-approved mutation test required |
| P4-4 jobs/training read paths | **Deferred.** No jobs/training status read endpoint client. | Registry `todo` |
| P4-5 optional downstream Studio MCP client | **Deferred (optional by design).** Not required for the primary Studio → Telegram flow. | ADR-002 §7; registry `todo` |
| P4-7 bridge tests with MockTransport/fake Studio | **Deferred as a task**, while bridge/chat/health tests exist under other suites. | Registry `todo`; `tests/unit/studio`, `tests/integration/studio` |
| Config hot-reload | **Not implemented.** `config.reload_settings` is defined but never called; no watcher, `SIGHUP` or `/reload`; `config.reloaded` has no producer. Restart required for changes. | `lifecycle.py` docstring; `CONFIGURATION.md` §7 |
| Telegram uploads | Real uploads use Bot API `send_document`; no photo/streaming-preview-specific path. | `telegram/files.py`; live PNG preview note |
| Public exposure | **None by design.** Gateway/Studio bind `127.0.0.1`; Telegram long polling outbound only; no webhook/cloud. | AGENTS.md rule 4; config validation |
| Repository push | **Local only.** `origin/trunk` not pushed; tags only `phase-1`, `phase-2`. | Session handoff |
| Live service/autostart/restore | **Owner-run.** Scripts verified by parser/syntax/offline tests (`tests/unit/devops`, 68 tests) and dry-run/help; real Task Scheduler/systemd registration, service restart, live restore and disconnect soak were not executed in the gate. | `OPERATIONS.md` verification note |
| Live Telegram `/chat` | **Offline tested only.** `/chat` wiring and Studio chat adapter are covered by tests; a live Telegram → Studio conversation was not recorded as owner-run evidence. | `tests/integration/telegram/test_chat_wiring.py`, `tests/integration/studio/test_chat_fake.py` |
| Non-blocking security notes | `audit_logs` has no `join_count`/`expired_reason` columns (P8-2-N1); WebSocket ASGI scopes are forwarded (P8-2-N2); Studio widget `_meta.ui.visibility` enforcement is owner-run (TM-75/U-1); AR-10 requires narrow workspace roots. | `THREAT_MODEL.md` §12.4; `P8-2_SECURITY_REVIEW.md` §6 |
| Registry housekeeping | `TASK_REGISTRY.md` still lists some stale/duplicate rows (e.g. P3-6 todo, duplicate P7-5/P7-6 todo rows, P7-7d in_progress) despite completed evidence; orchestrator owns registry cleanup. | `TASK_REGISTRY.md`; session handoff |

Explicitly out of scope per [`REQUIREMENTS_REVISED.md`](REQUIREMENTS_REVISED.md):
internal autonomous agent engine/scheduler, internal multi-agent delegation,
public API/webhook/cloud deployment, and an unverified video pipeline.

## 6. Acceptance mapping to `REQUIREMENTS_REVISED.md`

The nine revised acceptance criteria are mapped below. Status values are
**Demonstrated** (executable evidence, with owner-run live evidence where noted),
**Limited** (partial implementation or missing live demonstration) and
**Deferred** (not implemented).

| # | Requirement | Status | Evidence |
| --- | --- | --- | --- |
| 1 | Studio can register the gateway as an external HTTP MCP server. | **Demonstrated** (owner-run live) | Live registration id `ce28143deb6644c2`, URL `http://127.0.0.1:8790/mcp`, 7 tools after refresh (§2.1; `TEST_REPORT.md` P7-9 live section). Helper `scripts/register_studio_gateway.py` + `tests/unit/devops/test_register_studio_gateway.py`; [`INSTALLATION.md`](INSTALLATION.md) §6. |
| 2 | A Studio chat can call `notify_user` and the owner receives it on Telegram. | **Demonstrated** (owner-run live; model-turn nuance) | Live `ntf_90c60a89d49d3442` delivered (§2.2); 7 tools discovered in Studio (§2.1). Offline journey scenario 1 (`tests/e2e/journey/test_journey_messaging.py`) and gateway tests (`tests/e2e/mcp/test_gateway_tools.py`). Invoking from a Studio chat model turn is available after refresh and remains an owner-facing action (`TEST_REPORT.md` P7-9 limitation 1). |
| 3 | `request_approval` blocks/pauses the agent, delivers Approve/Reject, and returns the decision; expiry and replay are rejected. | **Demonstrated** | Live `apr_3bee967bd42b0149` approved from Telegram and audited once (§2.2). Offline: 8 journey scenarios (approve/deny/fingerprint/expiry/restart), 105 e2e MCP tests, P7-6 closure tests, security unit/integration tests (`TEST_REPORT.md`). |
| 4 | A Telegram message can create a Studio chat and return the answer. | **Limited** | Implemented and wired: `/chat` handler (`P3-4a`), `StudioChat` + `SessionStore` wiring (`P3-4b`), Studio REST chat client (`P4-3`), covered by `tests/integration/telegram/test_chat_wiring.py` and `tests/integration/studio/test_chat_fake.py`; phone chat is tool-free (`mcp_enabled_in_chat: false`). A live owner-run Telegram → Studio conversation is not recorded in the evidence (§2.2). |
| 5 | Telegram rejects unauthorized users. | **Demonstrated** | Allowlist gate in handler group `-1` before routing, one throttled `Not authorised.`, `telegram.unknown_user` audit; `tests/unit/telegram/test_access.py`, `test_bot_gate.py`, `test_telegram_audit.py`, `tests/integration/telegram/test_audit_wiring.py`; P8-2 review §2.3. |
| 6 | An image and a document can travel Telegram → Studio and a Studio artifact can travel Studio → Telegram. | **Limited** (Studio → Telegram demonstrated; Telegram → Studio deferred) | Studio → Telegram: live `send_file` (68 B PNG, `snd_3619f717b91c7554`) and `send_workspace_file` (735730 B PNG, `snd_020cc46df41f3a1e`), audited; offline seeded PNG/PDF egress journey and egress tests. Telegram → Studio: inbound downloader P5-2 and P5-4..P5-7 extraction/P5-9 are deferred (§5), so no inbound image/document flow exists. |
| 7 | Gateway token is loopback-only, revocable, audited and absent from git/logs. | **Demonstrated** | Loopback bind/refusal (`gateway.host` immutable, non-loopback refused), uniform 401, rotation grace/revocation and `token_id`-only audit (`tests/e2e/mcp/test_gateway_transport.py`, `test_gateway_rotation.py`, `tests/unit/mcp/test_auth.py`, `tests/e2e/journey/test_journey_closure.py`). P8-2a logger guard after the live `httpx` incident + token rotation; secret scans 0 matches; P8-2 review PASS. |
| 8 | The bot survives Telegram/Studio disconnects and restarts with persistence. | **Demonstrated** (offline; live soak owner-run) | Telegram polling retry/backoff and Studio health reconnect tests (`tests/unit/telegram/test_polling_backoff.py`, `tests/unit/studio/test_health.py`, `tests/integration/studio/test_health_fake_studio.py`); restart rehydration and no card re-send (`tests/e2e/journey/test_journey_approvals.py` scenario 7, `test_journey_closure.py`, `tests/integration/mcp/test_storage_backed_tools.py`); SQLite WAL persistence; autostart restart-on-failure templates. A long live disconnect/restart soak was not executed in the gate (§5). |
| 9 | Install and configuration are documented for Windows and Linux. | **Demonstrated** (docs and scripts; live service install owner-run) | [`README.md`](../README.md), [`INSTALLATION.md`](INSTALLATION.md), [`CONFIGURATION.md`](CONFIGURATION.md), [`OPERATIONS.md`](OPERATIONS.md); Windows + Linux install/update/health/backup/restore/gateway-token/autostart/uninstall scripts; 68 devops tests, parser/bash `-n`/`--help`/dry-run checks (`P8-4`). Real Task Scheduler/systemd registration and live restore remain owner-run (§5). |

### Must-have coverage summary

| Must-have area | Status |
| --- | --- |
| Telegram long polling; no public inbound port | Demonstrated |
| Allowlist before routing | Demonstrated |
| Studio REST client: health, models, chat stream/non-stream, status; jobs read | **Partial** — health/models/chat/status implemented; jobs read deferred (P4-4) |
| Upstream MCP server on loopback with dedicated bearer token | Demonstrated (7 tools, live) |
| Approval records: unique ID, exact-action fingerprint, expiry, single use, audit, replay protection | Demonstrated |
| Media validation/size/name/SHA-256/temp storage/cleanup; transport as supported | **Partial** — egress + workspace ingress + validators/storage implemented; inbound download and extraction deferred (P5-2, P5-4..P5-7) |
| SQLite persistence, no binary blobs | Demonstrated |
| Structured logging with redaction; health check; graceful shutdown/reconnect | Demonstrated (health script + runtime health; reconnect tests) |
| Windows and Linux install/update documentation and scripts | Demonstrated (scripts/tests; live service install owner-run) |
| Tests with mocked Telegram and Studio; no real credentials | Demonstrated — 2836 passed, 3 skipped; no real credentials in tests |

## 7. Release recommendation

`0.1.0a0` is suitable as a **local alpha pre-release** for a single owner on a
personal Windows or Linux PC, with the deferred scope and owner-run checks in §5
documented and accepted. It is **not** a public-exposure or cloud release: every
service stays loopback-only and Telegram is outbound-only. No push was performed;
the orchestrator owns the P8-6 acceptance audit and the release commit/tag.
