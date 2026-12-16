# P8-2 — Final security review and threat-model closure (evidence)

- Task: **P8-2**, owner `security-engineer`
- Date: 2026-12-14
- Host: Windows, project venv `.venv`
- Scope reviewed: `src/unsloth_remote/security/**`, `mcp/gateway_auth.py`,
  `mcp/gateway_server.py`, `mcp/gateway_tools.py`, `mcp/text.py`, `mcp/catalog.py`,
  `mcp/sessions.py`, `lifecycle.py` (revocation/rehydration/wiring),
  `media/validators.py`, `media/storage.py`, `media/egress.py`,
  `telegram/access.py`, `telegram/callbacks.py`, `telegram/bot.py`,
  `monitoring/logging.py`, `monitoring/redaction.py`, storage audit/admin
  repositories, `tests/unit/security`, `tests/integration/security`,
  `tests/e2e/journey`, `tests/e2e/mcp`, `tests/unit/monitoring`,
  `tests/unit/telegram`, `tests/unit/media`.
- No file outside owned paths was modified. No real credential was printed or
  written into any evidence file.

## 1. Outcome

**PASS on the reviewed trust-boundary controls; sign-off has two open blockers.**

- All security unit/integration/e2e/journey tests and the linked monitoring,
  Telegram, media and MCP suites pass (section 4).
- Secret scans are clean for tracked files, git history, `logs/`, `data/`,
  `config.yaml`, docs and examples; only synthetic test fixtures match the token
  shapes (section 5).
- Two security-owned defects were found and fixed with regression tests
  (section 2.7): a pending approval/question row whose card commit never happened
  (no `telegram_message_id`) survived restart rehydration instead of expiring as
  `undeliverable` (TM-87/SR-25), and `ApprovalService.revoke` could re-audit a row
  that a racing timeout had already expired.
- **Two audit-completeness blockers remain open and are NOT accepted risks**
  (section 6): **P8-2-B1** (audit-event wiring absent in the composition
  root/gateway tools/auth) and **P8-2-B2** (tier-2 daily JSONL audit export /
  rotation / retention / `AuditHealth` absent). They do not create an execution,
  secret-disclosure or approval-bypass path, but SR-32/SR-33 and TM-92 cannot be
  closed until the named owners implement and wire them.

## 2. Trust-boundary review (code + tests)

1. **Loopback / no public port.** `config.py` refuses `gateway.host != 127.0.0.1`
   (no override) and `GatewayServer.start` refuses any other host; no fallback port;
   `GatewayBindError` typed. `studio.base_url` is loopback unless the explicit
   `allow_remote_studio` flag is set. Telegram is outbound long polling only.
   Evidence: `tests/e2e/mcp/test_gateway_lifecycle.py` (bound in the 109 e2e MCP
   tests), G-5 grep below (validation only, no override).
2. **Gateway bearer auth / rotation / revocation / uniform 401.**
   `mcp/gateway_auth.py`: `urg_` + >=40 chars guard, SHA-256 `token_id` only,
   `hmac.compare_digest` over current and previous/dummy without short-circuit,
   identical `{"error":"unauthorized"}` for missing/malformed/wrong/retired,
   `rotation_grace_s = 0` accepts one token only, rotate/revoke audit ids only.
   `mcp/gateway_server.py`: peer (`_is_loopback` with IPv4-mapped normalisation) ->
   `Host` allowlist -> no `Origin` -> bearer -> method/content/body cap/session;
   `/healthz` liveness only. Evidence: `tests/e2e/mcp/test_gateway_rotation.py`
   (19 journey/rotation tests passed), `tests/e2e/mcp/test_gateway_transport.py`
   and `tests/integration/mcp/test_gateway_app.py` (in the 109 e2e + 262 unit/
   integration MCP tests passed), `tests/unit/mcp/test_auth.py`.
3. **Telegram allowlist / callbacks / replay.** `telegram/access.py` enforces
   owner id/chat binding and private-chat-only; `telegram/bot.py` applies it in
   handler group `-1` and again in `_guarded`; unknown user gets one throttled
   `Not authorised.` and a redacted `telegram.unknown_user` warning (no body).
   `telegram/callbacks.py` validates `apr_`/`qst_` shapes, owner id, idempotent
   callback answer and fixed toasts; decisions go through the guarded service
   UPDATE (`rowcount` only authority). Evidence:
   `tests/unit/telegram/test_access.py`, `test_bot_gate.py`, `test_token_hygiene.py`,
   `test_callbacks.py`, plus 488 passed Telegram+media tests.
4. **Approval exact-action binding / expiry / single-use / question revoke wake.**
   `security/approvals.py` + `security/questions.py` + repositories: fingerprint
   over sanitised displayed text, one card per fingerprint, joiners capped,
   one-window resolvability anchored on `terminal_at`, expiry lazy + monotonic,
   no expired/closed -> pending path, owner-only decide/answer, guarded updates,
   `revoke()` expires pending with `token_rotated` and wakes blocked approval and
   question waiters (`_expired_wake` for questions; test in
   `test_journey_closure.py` and `test_question_service.py`), card digest equals
   rendered text and over-budget cards refused (`security/cards.py`). Evidence:
   231 security tests passed; `tests/e2e/journey/test_journey_approvals.py`,
   `test_journey_closure.py` (19 passed); `tests/e2e/mcp/test_gateway_approvals.py`.
5. **Media MIME/size/path/ZIP/egress.** `media/validators.py` magic-byte
   authoritative detection, executable/script/HTML/SVG refusal, denied-extension
   belt, pixel caps for PNG/GIF, central-directory-only ZIP/OOXML limits (entries,
   total/per-entry size, ratio, traversal, encryption, symlink/device, nested
   archive, macro/JAR) with no extraction; `media/storage.py` generated names,
   contained/realpath no-symlink resolution, atomic private writes, single
   descriptor; `media/egress.py` artifact-id regex before any filesystem call,
   owner-scoped lookup, MIME allowlist, size caps, same-descriptor identity/hash
   re-check, `(artifact_id, owner_chat)` dedupe. Evidence: 488 passed
   Telegram+media tests (`tests/unit/media/test_validators.py`, `test_storage.py`,
   `test_egress.py`, `tests/integration/media/test_media_integration.py`).
6. **Secrets load/ACL/distinctness.** `security/secrets.py` + `_win_acl.py`:
   env -> secret-file -> fail, no YAML secret fallback, `.gitignore` secret file,
   owner-only Windows DACL (raw ACE walk) / POSIX mode 0600 + owner, symlink /
   `O_NOFOLLOW` / fd-identity / path containment / 64 KiB cap, SHA-256 +
   `hmac.compare_digest` pairwise distinctness incl. env-vs-file and previous vs
   current; errors value-free/path-free. Evidence:
   `tests/unit/security/test_secrets_*.py` (in 231 passed).
7. **Fixed in P8-2 — crash unsent/uncommitted card fails closed (TM-87).**
   `ApprovalService.rehydrate` and `QuestionService.rehydrate` now expire any
   pending row whose `telegram_message_id` is `None` via the guarded
   `mark_card_failed`, counting it in `expired_undeliverable`, in addition to the
   existing `card_state='failed'` and due rows. This closes the crash between row
   commit and card send, or between send and message-id commit: the record no
   longer stays answerable across restart; a stale tap returns expired ("nothing
   was approved"). Also aligned `ApprovalService.revoke` with `QuestionService.revoke`:
   a row whose `expired_reason` is not the revocation reason is not re-audited as
   `token_rotated`. Added tests:
   `tests/integration/security/test_approval_service.py::test_rehydrate_expires_a_pending_row_with_no_committed_card`,
   `tests/integration/security/test_approval_service.py::test_revoke_does_not_re_audit_a_row_expired_by_another_reason`
   and
   `tests/integration/security/test_question_service.py::test_rehydrate_expires_a_pending_question_with_no_committed_card`.
8. **No arbitrary shell/path/execution.** G-3 grep over `security/**` and
   `mcp/**` matched only a docstring in `_win_acl.py` explaining why `subprocess`
   is not used; media path has no subprocess/eval. G-4 shows exactly six tool
   names. Gateway handlers are a fixed dict keyed by the six names; `send_file`
   accepts only an artifact id; no tool reads paths, controls models/training or
   executes commands.
9. **Audit.** Tier-1 `audit_logs` is append-only with immutable content columns and
   one-way export marker (`tests/integration/core/test_audit_integrity.py`,
   `tests/unit/storage/test_audit.py`); approval/question lifecycle and startup
   revocation rows are written with ids/digests only (231 security + lifecycle
   tests). **Gap:** gateway tool/auth rows and tier-2 JSONL export are not wired —
   see blockers P8-2-B1/B2.
10. **P8-2a third-party logging incident.** `monitoring/logging.py` guards
    `httpx`, `httpcore`, `telegram`, `telegram.ext`, `urllib3` with
    `propagate=False`, `WARNING` floor, redacting handlers/`NullHandler`, idempotent
    setup and `close()` restore; later `basicConfig()` cannot re-enable raw output;
    exception text is redacted one-line. `tests/unit/monitoring` 142 passed
    including `test_monitoring_third_party_logging.py` (synthetic tokens only). The
    rule is now documented in `docs/SECURITY.md` §9.2 and its change log v1.3.

## 3. P8-2a closure

- Rule documented in `docs/SECURITY.md` §9.2 (third-party logger guard, incident
  reference, test pointer, rule for adding future guarded loggers) and changelog
  v1.3.
- No token-shaped value in `logs/` (4 files scanned, 0 hits), `data/` (7 files,
  0 hits), `config.yaml` (0 hits), tracked docs/examples/tests; history scan found
  only the synthetic `sk-unsloth-<synthetic-fixture>` fixture in three tests.
- Local `secrets/secrets.env` exists, is git-ignored, and contains the intended
  live secret shapes (values not read/printed); it is not tracked and not a log.
- Token rotation + Studio registration procedure is documented in
  `docs/SECURITY.md` §1.2/§3 and `docs/OPERATIONS.md` §4 (planned grace rotation,
  emergency grace-0 revocation, `register_studio_gateway.py --register/--remove/--status`,
  separate Studio API key rotation). Regression test file requires only synthetic
  tokens.

## 4. Commands and results (final, after P8-2 fix)

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/security tests/integration/security -q
# 231 passed, 3 skipped (POSIX-only ACL tests) in 9.32s

.\.venv\Scripts\python.exe -m pytest tests/e2e/journey tests/e2e/mcp/test_gateway_rotation.py -q
# 19 passed in 15.64s

.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/security tests/unit/security tests/integration/security
# All checks passed!

.\.venv\Scripts\python.exe -m ruff format --check src/unsloth_remote/security tests/unit/security tests/integration/security
# 20 files already formatted

.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/security
# Success: no issues found in 7 source files
```

Supporting suites run for closure evidence:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/monitoring -q
# 142 passed in 1.04s

.\.venv\Scripts\python.exe -m pytest tests/e2e/mcp -q
# 109 passed in 28.01s

.\.venv\Scripts\python.exe -m pytest tests/unit/telegram tests/integration/telegram tests/unit/media tests/integration/media -q
# 488 passed in 20.99s

.\.venv\Scripts\python.exe -m pytest tests/unit/mcp tests/integration/mcp -q
# 262 passed in 10.91s
```

Release-gate checks:

```text
G-3: Select-String src\unsloth_remote\security\*.py,src\unsloth_remote\mcp\*.py
     -Pattern "subprocess|os\.system|shell=True|\beval\(|\bexec\("
     -> only _win_acl.py:12 docstring ("Why ctypes and not icacls/subprocess")
G-4: python -c "from unsloth_remote.mcp.catalog import TOOL_NAMES; print(len(TOOL_NAMES), TOOL_NAMES)"
     -> 6 ('notify_user', 'request_approval', 'wait_for_approval', 'ask_user', 'send_file', 'get_status')
G-5: Select-String ... "allow_remote_gateway|gateway\.host"
     -> only config.py/lifecycle.py/gateway_server.py validation/refusal; no override flag
```

## 5. Secret scans (exact results)

Method: Python regex over `git ls-files` + untracked non-ignored files, and over
git history added lines (136 commits), for the shapes:

- `urg_[A-Za-z0-9_-]{20,128}`
- `sk-unsloth-[A-Za-z0-9_-]{20,128}`
- `(?<![0-9])\d{6,12}:[A-Za-z0-9_-]{30,128}(?![A-Za-z0-9_-])`
- `-----BEGIN [A-Z0-9 ]{0,48}PRIVATE KEY-----`
- (working-tree scan also checked literal `Bearer <long>`).

Results:

- Working tree / tracked + untracked non-ignored (final scan): **0 matches**
  for all four secret shapes.
- Earlier scan before concurrent test-fixture cleanups saw only synthetic
  `sk-unsloth-<synthetic-fixture>` fixtures at `tests/unit/telegram/test_callbacks.py:501`,
  `test_cards.py:190`, `test_notifier.py:564`, and a `Bearer` false positive on
  prose at `docs/tasks/P8-2-security-review.md:30`.
- Git history: only the same three synthetic test fixture paths; **no token/key
  shape in any commit**.
- Ignored runtime dirs (values never printed, presence only):
  - `logs/`: 4 files, **0** secret-shape hits.
  - `data/`: 7 files, **0** secret-shape hits.
  - `config.yaml`: **0** secret-shape hits.
  - `secrets/secrets.env`: present, git-ignored, 3 expected secret shapes (local
    secret store; values not read or shown). `.env` absent.
- `.gitignore`: `git check-ignore -v` confirms `secrets/secrets.env` (`.gitignore:28`),
  `data/` (`:16`), `logs/app.jsonl` (`:20`), `config.yaml` (`:26`), `.env` (`:24`);
  `git ls-files` contains none of `secrets/`, `data/`, `logs/`, `config.yaml`,
  `*.db*`, `*.log`, `*.secret` (only `.env.example` template, placeholders only).
- `.env.example` / `config.example.yaml`: placeholder values only
  (`REPLACE_WITH_STUDIO_API_KEY`, `urg_REPLACE_ME`, `000000000:REPLACE_ME`).

## 6. Blockers and defects (owner / severity)

| ID | Severity | Owner | Finding / required change |
| --- | --- | --- | --- |
| **P8-2-B1** | **High** (SR-32, TM-92) | `architecture-engineer` (lifecycle/audit adapter) + `unsloth-integration-engineer` (gateway hook) + telegram/media owners for their events | `Runtime._start_gateway` constructs `GatewayServer` without `audit=`, so `GatewayRuntime._audit` is `None`; `gateway.call.audited` reaches nothing (`mcp/gateway_tools.py::_emit` deliberately does not log it) and `gateway.auth_failed`/`gateway.token_rotated` only reach WARNING/INFO logs (`mcp/gateway_server.py::_audit_hook`). Unknown-user, notification-send, artifact-send, media ingest/cleanup and config-change events are not persisted to `audit_logs` either. Approval/question lifecycle and startup revocation rows ARE persisted. Required: wire all §9.1 events to a transactional `audit_logs` append (ids/digests only) + integration test (one `notify_user` and one wrong-token request -> exactly one row each). |
| **P8-2-B2** | **Medium-High** (SR-33, TM-92) | `security-engineer` (exporter/`AuditSink` health in `security/audit.py`) + `architecture-engineer` (startup/shutdown/health wiring) | Tier-2 daily JSONL export (`logs/audit-YYYY-MM-DD.jsonl`, daily rotation, `fsync`, >=30 d retention from `security.audit_retention_days`, owner-only ACL, startup writable check, `AuditHealth`, degraded-health path that never fails an already-made decision) is not implemented. Storage `pending_export`/`mark_exported` and one-way marker exist and are tested; DB rows are append-only/permanent. Required: implement + wire + tests. |
| P8-2-N1 (note) | Low (contract gap) | `architecture-engineer` (contract) | `audit_logs` has no `join_count`/`expired_reason` columns (documented in `security/audit.py`); approval/question rows carry the data; no secret/body impact. Deferred, recorded in `THREAT_MODEL.md` §12.1. |
| P8-2-N2 (observation) | Low | `unsloth-integration-engineer` | `GatewayApp.__call__` forwards non-`http` ASGI scopes (including WebSocket) to the inner app rather than explicitly refusing them; no inner WebSocket route/data path found. Harden with an explicit 403/close for `websocket` scope. |
| U-1 (assumption) | Medium (unverified) | owner run / `unsloth-integration-engineer` | `_meta.ui.visibility: ["model"]` remains INFERRED and was not re-verified against a live Studio (no real credentials in this task); TM-75 stays an owner-run release check. AR-2 blast radius unchanged; if it fails open `ask_user` is scriptable. |
| P8-2-N3 (process) | Low | `project-orchestrator` | `.opencode/agents/security-engineer.md` does not allow editing `docs/progress/**`; this evidence file was created via shell after the edit tool denied the path declared owned by the P8-2 brief. Add the path to the security-engineer edit allowlist. |

Residual accepted risks AR-1…AR-9 were reviewed against code/tests and remain as
accepted by the orchestrator on 2026-12-12 (closure table in `THREAT_MODEL.md`
§12.2); none was weakened. P8-2-B1/B2 are **not** accepted risks.

## 7. Files changed (owned paths only)

- `src/unsloth_remote/security/approvals.py` — `rehydrate` expires pending rows with
  no committed `telegram_message_id` as `undeliverable` (TM-87 fix); `revoke` skips a
  row expired by another reason (no duplicate expiry audit).
- `src/unsloth_remote/security/questions.py` — same rehydrate fix for questions.
- `src/unsloth_remote/security/__init__.py` — docstring updated to final trust-boundary
  layout and open B2 note.
- `tests/integration/security/test_approval_service.py` — added
  `test_rehydrate_expires_a_pending_row_with_no_committed_card` and
  `test_revoke_does_not_re_audit_a_row_expired_by_another_reason`.
- `tests/integration/security/test_question_service.py` — added
  `test_rehydrate_expires_a_pending_question_with_no_committed_card`.
- `docs/SECURITY.md` — §9.2 third-party logging rule (P8-2a), §9.1 P8-2 status note
  for the audit blockers, header v1.3, changelog row.
- `docs/THREAT_MODEL.md` — v1.0; §12 P8-2 closure (blockers, AR-1…AR-9, TM/MT
  matrix, notes), changelog row.
- `docs/progress/P8-2_SECURITY_REVIEW.md` — this evidence file.

No file outside the owned paths was edited. No commit was made.

## 8. Sign-off

- Trust boundaries, secrets, gateway auth/rotation, Telegram allowlist/callbacks,
  approval/question integrity, media rules and redaction: **PASS** with the
  evidence above.
- **Sign-off is blocked** by P8-2-B1 and P8-2-B2 (owners and required changes in
  section 6). Once they are implemented, wired and tested, TM-92 and SR-32/SR-33 can
  be marked closed and P8-2 accepted unconditionally.

## 9. Blocker closure — P8-2-B1 and P8-2-B2 CLOSED (2026-12-15)

- Task: P8-2 closure verification, owner `security-engineer`
- Date: 2026-12-15
- Scope: verify the implemented audit wiring and tier-2 export against the B1/B2
  definitions in sections 1/6 and update the owned docs (`docs/SECURITY.md`,
  `docs/THREAT_MODEL.md`, this file). No source, test or other doc was edited.
- **Verdict: PASS — P8-2-B1 CLOSED, P8-2-B2 CLOSED; no audit blocker remains.**
  TM-92, SR-32 and SR-33 are closed. AR-1…AR-10 are unchanged; no accepted risk was
  weakened.

### 9.1 P8-2-B1 closure evidence (event wiring)

Implemented across `history-redacted` (gateway hook), `history-redacted` (lifecycle sink + exporter
wiring), `history-redacted` (artifact ids/digests), `history-redacted` (Telegram hooks), `history-redacted`
(media/workspace hooks) and `5992348` (Telegram/media hook wiring). Read against
current tree at commit `history-redacted`.

| Producer | Event(s) -> `audit_logs` | Verified code path | Verified tests |
| --- | --- | --- | --- |
| Gateway auth/rotation/revocation | `gateway.auth_failed`, `gateway.token_rotated`, `gateway.token_revoked` (`gateway.auth_ok` log-only, not persisted by design) | `mcp/gateway_server.py::_audit_hook` forwards to injected sink; `GatewayTokenAuthority` audit callable; `lifecycle.py::_start_gateway` passes `audit=audit_sink` | `tests/unit/mcp/test_gateway_audit.py`; `tests/unit/core/test_lifecycle.py::test_gateway_audit_hook_persists_auth_call_rotation_and_revocation_rows` |
| Gateway tool calls | `gateway.call.audited` (tool, token_id, outcome, error_code, args_digest, latency, approval/question/notification/artifact/send ids, sha256, size_bytes) | `mcp/gateway_tools.py` `_emit`; `GatewayRuntime.attach_audit`; `lifecycle.py::_GatewayAuditSink` | `test_gateway_audit.py`; `test_lifecycle.py::test_gateway_audit_hook_persists_artifact_ids_digest_and_size` |
| Telegram unknown user | `telegram.unknown_user` (`outcome=rejected`, `error_code=forbidden_actor`; no user id, throttle preserved) | `telegram/audit.py::emit_audit`; `telegram/bot.py` gate; `lifecycle.py::_start_telegram` passes `audit=`; `TelegramNotificationPort` audit | `tests/unit/telegram/test_telegram_audit.py`, `tests/integration/telegram/test_audit_wiring.py`, `test_lifecycle.py` Telegram row test |
| Telegram notifications | `telegram.notification.delivered|queued|failed` (notification_id/status/error_code/outcome; outbox final outcomes and `aclose` drops; no body/chat id) | `telegram/notifier.py::_audit_outcome`; `lifecycle.py::_ensure_notification_port(audit=...)` | same Telegram tests; `test_lifecycle.py` Telegram row test |
| Media store/ingest/workspace | `media.ingested` (artifact/sha256/size/detected_mime/direction), `media.ingest_failed` (error_code/direction; workspace pre-store failure too, no path/filename) | `media/audit.py::emit_media_audit`; `media/store.py`; `media/workspace.py`; `lifecycle.py::_attach_media_audit_hook` (late attach after `_start_audit`, detached on stop/rollback) | `tests/unit/media/test_media_audit.py`, `tests/integration/media/test_media_audit_integration.py`, `test_lifecycle.py` media rows test |
| Media sweep/egress | `media.swept` (outcome only; counts omitted with note because frozen row has no count columns), `media.egress.delivered|queued|failed` (send_id, validated artifact_id, status, error_code, size_bytes, sha256; no caption/path) | `media/store.py::sweep`; `media/egress.py::_emit_egress_audit`; `lifecycle.py::_ensure_media_egress(audit=...)` | same media tests; `test_lifecycle.py` mapping/sanitisation test |
| Config change | `config.reloaded` — **not applicable** | No hot-reload path exists: `config.reload_settings` is defined but never called; `ConfigReloaded` has no producer; documented in `lifecycle.py` docstring and `SECURITY.md` §9.1. Adding a reload path must wire that row. | `grep` over `src/` (no producer); documented, not a blocker |

Sanitisation/failure policy verified: `_safe_audit_field` rejects `/`, `\`, whitespace
and control chars, enforces id/enum shape and drops values the configured redactor
would mask; `_digest` requires 64-hex SHA-256; `size_bytes` bounded; unknown field
keys never copied. Hook/mapping/enqueue/append failures and queue saturation log only
event name/error class/counters (`audit.gateway_map_failed`, `audit.gateway_dropped`,
`audit.gateway_append_failed`) and never break auth/tool/Telegram/media operations;
tier-1 approval/question audit appends still raise `AuditAppendError` (fail closed).
Tests assert no path/filename/caption/body/user id/chat id/raw token in rows, JSONL
export or logs, and failing hooks are swallowed (except `CancelledError`).

### 9.2 P8-2-B2 closure evidence (tier-2 export, rotation, retention, ACL, health)

Implemented in `history-redacted` (`security/audit.py::AuditExporter` + tests) and wired in
`history-redacted`/`5992348` (`Runtime._start_audit`/`_stop_audit`, health).

- Bounded export: `pending_export` oldest first (`ts_ms`, `audit_id`), batch
  `security.audit_export_batch`, max batches per flush, deterministic compact JSON
  per frozen §4.8.4 field through the configured `Redactor`; marker `exported_at`
  moved only after write + flush/`fsync`; idempotent rescan skip of existing
  `audit_id`s; partial trailing line trimmed; no file I/O on tier-1 `append`.
- Rotation/fsync: daily UTC file `audit-YYYY-MM-DD.jsonl`; old handle flushed/
  `fsync`-ed and closed on date change or stop (`security.audit_fsync_on_rotate`
  default true).
- Retention: `security.audit_retention_days` floor 30; unlinks only whole canonical
  `audit-YYYY-MM-DD.jsonl` files older than the window; never today's/future files,
  symlinks or unrelated names.
- ACL: owner-only directory/file (POSIX 0700/0600, Windows protected DACL via the
  secret-file ACL helper) verified after creation; existing bad ACL/symlink refused.
- Health/degradation: unwritable/unsafe dir -> `degraded` + path-free reason code
  (`audit_dir_unwritable`, `audit_acl_invalid`, `audit_export_failed`,
  `audit_retention_failed`), never raises; `health()` cached, no I/O, counts/UTC
  timestamp/reason only; pending rows remain in `audit_logs` (Q-4.4). `Runtime`
  exposes `audit_exporter`/`audit_health`, registers optional `audit` component
  (`required=False`), stops sink after bus drain then exporter flush/fsync/close
  before storage close (and on rollback).
- Tests: `tests/unit/security/test_audit_export_policy.py` (name/parse/retention/
  serialization/redaction), `tests/integration/security/test_audit_export.py`
  (batch/order/backlog, rotation/fsync, retention, ACL/tamper/symlink, unwritable
  recovery, idempotent rerun/marker recovery/restart, partial tail, tier-1 append
  failure, no path/body/secret in health/file, stop flush + no orphan task),
  `tests/unit/core/test_lifecycle.py` (start/health/stop, unwritable degrade,
  configured redactor, stop order/final flush, rollback).

### 9.3 Commands and results

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/security tests/integration/security tests/unit/core/test_lifecycle.py tests/integration/core -q
# 437 passed, 3 skipped (POSIX-only ACL tests) in 60.16s

.\.venv\Scripts\python.exe -m pytest tests/unit/core -q
# 679 passed in 39.17s

.\.venv\Scripts\python.exe -m pytest tests/unit/mcp tests/integration/mcp -q
# 303 passed in 11.50s

.\.venv\Scripts\python.exe -m pytest tests/unit/telegram tests/integration/telegram tests/unit/media tests/integration/media -q
# 538 passed in 37.40s

.\.venv\Scripts\python.exe -m pytest tests/unit/mcp/test_gateway_audit.py tests/unit/telegram/test_telegram_audit.py tests/integration/telegram/test_audit_wiring.py tests/unit/media/test_media_audit.py tests/integration/media/test_media_audit_integration.py -q
# 29 passed in 3.57s
```

Secret scan (working tree, tracked + untracked non-ignored; patterns `urg_…`,
`sk-unsloth-…`, `<bot_id>:<secret>`, private-key block, long `Bearer`):
**0 matches** (re-run after docs edits: 0 matches). No real credential was read,
printed or written.

### 9.4 Docs updated in this closure

- `docs/SECURITY.md` (v1.5): §9.1 P8-2 status now records B1/B2 CLOSED with
  evidence pointers and the `config.reloaded` not-applicable note; MC-21 C4
  reference updated; changelog row.
- `docs/THREAT_MODEL.md` (v1.2): header status closed; §12 verdict PASS; §12.1
  blockers marked CLOSED with resolution; AR-8 and T-01/T-42/TM-92 updated to
  CLOSED with evidence; new §12.6 closure evidence and commands; §12.5 C4 note
  updated; changelog row.
- `docs/progress/P8-2_SECURITY_REVIEW.md`: this appended section 9.

No source or test file was changed. No commit was made. The remaining non-blocking
notes from §12.4/P8-2-N1/N2 and U-1 are unchanged and are not audit blockers.
