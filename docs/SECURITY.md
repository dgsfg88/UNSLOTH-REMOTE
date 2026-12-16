# Security — Operational Rules and Mandatory Controls

Version: **v1.5** · Date: **2026-12-15** · Owner: `security-engineer` (tasks **P1-7**, **P8-2**, **P7-7d**)
Status: normative for **P2–P8**. Analysis and rationale: `docs/THREAT_MODEL.md`
(asset IDs `A-n`, threat IDs `T-nn`, accepted risks `AR-n`, requirements `SR-nn`).

`MUST` = release gate, a phase cannot close without it. `SHOULD` = deviation
needs a recorded reason in `docs/TASK_REGISTRY.md`. `NEVER` = prohibited by
`AGENTS.md`/ADR-001/ADR-002 independently of this document.

Scope: the whole product, with emphasis on `src/unsloth_remote/security/**`
(`auth`, `allowlist`, `secrets`, `approvals`, `gateway_auth`, `gateway_policy`),
the Telegram bot, the media store, and the Studio-side registration.

---

## 0. Non-negotiables (the ten rules)

1. No inbound public port. The gateway binds `127.0.0.1` only, with **no**
   override flag (SR-01).
2. Four separate secrets, never reused: Studio API key, gateway token, Telegram
   bot token, secret-file contents (SR-06).
3. Unknown Telegram user → no processing, one minimal refusal, one audit row
   (SR-10).
4. Only the owner may decide an approval or answer a question (SR-12).
5. An approval is bound to **exactly the text the owner saw** (SR-16) and to
   nothing else; no blanket, no "always allow", no auto-approve.
6. The gateway executes nothing. No shell, no model/training control; no tool
   accepts a path except the read-only, server-contained `send_workspace_file`
   of ADR-004 when enabled (SR-20, SR-41, `THREAT_MODEL.md` RR-1).
7. Files are bytes, never paths. Storage names are generated; ids are opaque
   (SR-30, SR-37). A workspace path is resolved server-side inside an
   owner-configured root and is never stored, logged or returned (MC-21).
8. Nothing received is ever executed or auto-extracted (SR-35).
9. No secret in git, logs, errors, tool results, `/healthz` or SQLite bodies
   (SR-07, SR-32, SR-34).
10. Every state change is one guarded `UPDATE`; `rowcount` is the only authority
    (SR-23).

---

## 1. Secret inventory

| ID | Secret | Format | Storage | Read by | Never appears in |
| --- | --- | --- | --- | --- | --- |
| S-1 | Studio API key | `sk-unsloth-…` | env `UNSLOTH_REMOTE_STUDIO_API_KEY` or secret file, mode `0600` | `studio/**` REST client only | logs, results, git, SQLite, MCP payloads |
| S-2 | Gateway token | `urg_` + `secrets.token_urlsafe(32)` (47 chars) | env `UNSLOTH_REMOTE_GATEWAY_TOKEN` or secret file **and** Studio's `mcp_servers.headers_json` (AS-8) | gateway auth, and Studio (as a header) | logs, results, git, `/healthz`, audit |
| S-3 | Telegram bot token | `<bot_id>:<secret>` | env `UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN` or secret file | telegram module only | logs, results, git, gateway payloads |
| S-4 | Secret-file encryption key (only if a secret file is encrypted) | — | OS keyring / env | `security/secrets.py` | as S-1 |

**S-1…S-3 MUST be pairwise distinct.** `security/secrets.py` computes the
SHA-256 of each configured value at startup and refuses to start on a collision
(SR-06). The mechanism, its env-vs-file coverage and its accepted limits are
recorded in §1.1; the tests are in `tests/unit/security/test_secrets_distinctness.py`
and assert `config_secret_collision` for two equal secrets.

### 1.1 Loading rules (SR-07, SR-09)

Implemented by task **P2-1b** in `src/unsloth_remote/security/secrets.py`
(`SecretFileProvider`, which satisfies `config.SecretProvider`) and
`src/unsloth_remote/security/_win_acl.py` (the only Win32 security surface).
Tests: `tests/unit/security/**`. Loading is fail-closed: the first violated rule
stops startup with a typed `ConfigError`, and no error, `repr` or log record of
the loader ever carries a secret value or a filesystem path.

- Precedence: environment variable → secret file → **fail** (no built-in
  default, no `config.yaml` fallback, no prompt). Environment values win inside
  the provider too: it only fills the names the environment does not define, so
  it can never override an environment secret.
- `config.yaml` holds **no** secret, not even an empty placeholder with the right
  key name. A key named like a secret in YAML is a startup error.
- Secret file lives under `secrets/` (git-ignored), owner-only. Startup verifies
  the ACL before any byte of content is read; a failure refuses to start with
  `config_secret_file_permissions` (the message names `security.secret_file` and
  the unmet rule — never the path or a value; the owner fixes it with the §1.2
  commands).
- File grammar is deliberately smaller than a shell's: `KEY=VALUE` lines, blank
  lines, whole-line `#` comments and optional quotes. No expansion, no `export`,
  no inline comment (rejected rather than absorbed), no escape processing, no
  duplicate key, no NUL or control character. An unknown key is a startup error
  naming the key and line. A blank value means "unset". Caps: 64 KiB per file,
  4096 characters per value.
- Values are read once into memory at startup; nothing re-reads them from disk
  per request (also required by the discovery rule, SR-15).
- Secrets MUST NOT be placed in `os.environ` of a child process, in a
  dataclass that is `repr`-ed, or in a Pydantic model without
  `SecretStr`-equivalent masking. `repr`, `str`, `model_dump` and logging of a
  secret-bearing object MUST print `***`.

**Owner-only ACL — Windows (SR-09).** The file's DACL may name only these
principals: `SYSTEM` (`S-1-5-18`), `Administrators` (`S-1-5-32-544`), the file
owner, and the two owner-resolved placeholders `CREATOR OWNER` (`S-1-3-0`) and
`OWNER RIGHTS` (`S-1-3-4`) — both resolve to the object's own owner, and normal
`%TEMP%`/drive-root inheritance produces them, so refusing them would reject a
legitimately owner-only file. Any other SID (`Users` `S-1-5-32-545`, `Everyone`
`S-1-1-0`, `Authenticated Users`, a second user), a NULL DACL, an ACE type the
reader does not model, or an ACL that cannot be read at all refuses startup with
`config_secret_file_permissions`. A Win32 call failure is reported as
"permissions could not be verified" — an unreadable ACL is never mistaken for a
restrictive one.

**Finding — inherited ACEs.** `GetExplicitEntriesFromAclW` returns **zero**
entries for an ACL made only of inherited ACEs (measured against a real file that
`icacls` shows as granting `SYSTEM`, `Administrators` and a user). Using it would
have silently accepted a file inheriting a `Users:(R)` grant. The reader
therefore walks the raw ACL with `GetAce` and converts each SID itself
(`ConvertSidToStringSidW`), so inherited ACEs are reported. `INHERIT_ONLY` ACEs
are skipped (they only shape children); deny, audit/alarm, mandatory-label,
resource-attribute, scoped-policy and process-trust ACEs are skipped because they
cannot grant access; an **unmodelled** ACE type fails closed instead of being
assumed harmless. No `subprocess`, no `icacls` parsing in product code.

**Owner-only ACL — POSIX (SR-09).** `mode & 0o077 == 0` (i.e. `0600` or
stricter) **and** `st_uid == geteuid()`; otherwise
`config_secret_file_permissions`. A named-user POSIX ACL always surfaces in the
mask, i.e. in the group permission bits, so the mode test also covers the common
extended-ACL case. **Accepted risk:** POSIX extended ACLs are not enumerated with
`getfacl`, and no SELinux/AppArmor context is checked — a policy that grants
access to the file through a mechanism other than the mode bits is not detected.

**Path and file identity.** The file must be a regular file, not a symbolic link,
junction or mount point (`lstat` `S_ISLNK` / `FILE_ATTRIBUTE_REPARSE_POINT`), its
resolved location must stay inside `app.secrets_dir`, and it must be at most
64 KiB. Reading uses `O_NOFOLLOW` and compares the descriptor's `fstat`
identity (`st_dev`, `st_ino`) with the `lstat` taken before the ACL check, so a
file swapped in between check and read is rejected instead of read.
**Accepted risk (TOCTOU):** a local attacker able to create or replace files
inside `secrets/` inside that window — or to write to the file after the check —
already holds the owner's filesystem reach, which is `AR-1`; the check in front of
it is defence in depth, not a sandbox.

**Pairwise distinctness (SR-06).** Each configured value is hashed with SHA-256
and the digests are compared with `hmac.compare_digest`, so no raw string
comparison happens and the check is constant time. Any collision refuses startup
with `config_secret_collision`, naming the two secrets only (never a value). The
check covers the four canonical names, so it includes:
`UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS` equal to the current gateway token
(a no-op rotation is a startup error), and an **environment** value equal to a
**file** value (the provider is built with the same environment snapshot
`load_settings` uses). Missing and blank secrets never collide, so a disabled
gateway cannot produce a false collision. Because the provider only sees what it
is given, the composition root also calls
`security.secrets.verify_effective_secrets(settings)` once after
`load_settings`; that re-runs the same check over the loaded tree and catches two
equal environment values. Full digests are never exposed, logged or stored — only
the fixed `token_id` of §1.3 identifies a token.

**Scope — file only.** This task verifies the ACL of `secrets/secrets.env`. The
ACLs of the directories themselves (`app.secrets_dir`, `app.data_dir`,
`app.log_dir`, media roots) remain the operations work of **P8-4** (MC-17,
SR-09); until then a directory that other users can create files in is not
detected by this check.

**Accepted risk — values in memory.** Secrets are held in process memory as
plain `str` inside the provider (and as `SecretStr` in the settings tree).
`SecretStr` only controls *rendering*: it is not encryption and does not defend
against a process-memory reader or a debugger attached to the same OS user
(`AR-1`). Nothing in the loader writes a value to disk, a log, an exception or a
child environment.

### 1.2 Generating the gateway token

```powershell
# Windows: write directly into the secret file; do not echo to the terminal or a chat.
New-Item -ItemType Directory -Force secrets | Out-Null
python -c "import secrets,pathlib; pathlib.Path('secrets/gateway_token').write_text('urg_'+secrets.token_urlsafe(32), encoding='utf-8')"
icacls secrets\gateway_token /inheritance:r /grant:r "$env:USERNAME:(R,W)"
```

```bash
# Linux: umask first, then write; chmod 600
( umask 077; python -c "import secrets;open('secrets/gateway_token','w').write('urg_'+secrets.token_urlsafe(32))" )
chmod 600 secrets/gateway_token
```

The value is typed into Studio's MCP server form exactly once (§3). It is never
pasted into a chat, an issue, a commit, a screenshot or a shell history.

### 1.3 Forbidden sinks (checked by TM-68)

Logs at any level, exception text and tracebacks, tool results and
`structuredContent`, `/healthz`, the audit log, SQLite message bodies, test
fixtures, README/docs, `.env.example`, git history. The only acceptable
identifier is `token_id = "tok_" + sha256(token)[:12]` (12 hex chars, as frozen in
`docs/INTERFACES.md` §3.4.1).

---

## 2. Gateway authentication and request pipeline (SR-01…SR-04, SR-19)

Ordered checks. Each MUST reject before the next one runs.

| # | Check | Failure | Notes |
| --- | --- | --- | --- |
| 1 | Bind guard at startup: `gateway.host` is loopback | `GatewayBindError`, process exits | No override flag exists; adding one requires an ADR |
| 2 | Port available (8790) | `GatewayBindError` naming the port; **no fallback port** | A fallback silently breaks Studio's stored URL and costs a 60 s tool cool-off |
| 3 | Peer address is loopback | `403 forbidden_peer` | Normalise `::ffff:a.b.c.d` → `a.b.c.d` **before** the test; `ipaddress`'s handling of the mapped form is version-dependent, so never rely on `is_loopback()` alone |
| 4 | `Host` is `127.0.0.1:<port>` or `localhost:<port>` | `403 forbidden_host` | Blocks DNS rebinding |
| 5 | No `Origin` header at all | `403 forbidden_origin` | Studio's client is not a browser |
| 6 | `Authorization: Bearer` matches current **or** previous token | `401` + `WWW-Authenticate: Bearer` + `{"error":"unauthorized"}` | `hmac.compare_digest` on bytes, both compared without short-circuit, identical body for every failure |
| 7 | Body size ≤ `gateway.max_body_bytes` (256 KiB) | `413 request_too_large` | Read cap while streaming, not after full read |
| 8 | Session table has room | `429 session_limit` (never for `initialize`, see §2.2) | LRU evict the oldest idle session instead |
| 9 | JSON-RPC validation, tool allowlist | `-32600`/`-32601`/`-32602` | Exactly six tool names |

Rules:

- **No detail oracle.** The `401` body is byte-identical for "missing",
  "malformed", "wrong", "retired after grace". Never distinguish.
- **Never log the presented token.** On `401`, log `auth_failed` with the
  presented value's `token_id` (a hash), the peer address and the timestamp —
  that is enough to diagnose "Studio is still sending the old header" without
  recording a secret (SR-34).
- **`/healthz` needs no token** and returns only `status`, `gateway_version`,
  `uptime_s`, `tools`. It MUST NOT report Telegram/Studio reachability, pending
  counts, ids or any secret. The peer/host guards still apply.
- **Timeouts.** Connect and per-request read timeouts MUST be set explicitly.
  There are no unbounded awaits except the intended blocking waits, which are
  themselves bounded by `gateway.block_max_s`. A blocked tool call MUST NOT hold
  a lock that the discovery path needs (SR-15).
- **No proxying.** `X-Forwarded-For`, `X-Real-IP`, `Forwarded` and
  `X-Forwarded-Proto` are ignored entirely; no logic may depend on them.
- **Rotation race (O-3).** Planned rotation MUST NOT run while an approval is
  blocking (Studio's row edit fails the in-flight call). Emergency revocation
  (§3.3) is the exception and expires the pending records.

### 2.1 Token generation and configuration

`gateway.token` MUST start with `urg_`, be ≥ 40 chars, be distinct from S-1/S-3,
and MUST NOT equal `gateway.token_previous`. `token_previous` is accepted only
while `rotation_grace_s` has not elapsed since startup-with-both (SR-05).

### 2.2 Discovery is sacred (SR-15, T-16)

`initialize` and `tools/list`:

- MUST be answered from a constant in-process catalogue: no DB, no config
  re-read, no file `stat`, no network, no lock shared with a blocking call.
- MUST NOT be rate-limited and MUST NOT be rejected by the session cap. If the
  session table is full, evict the least-recently-used **idle** session.
- MUST NOT be synchronously audited to storage. Audit goes through the event bus
  (bounded queue, async flush) so that TM-18/TM-85 can assert "zero storage
  calls on the discovery path".
- MUST advertise `{"tools": {"listChanged": false}}` and nothing else.
- MUST answer in < 1 s (p99 ≤ 50 ms warm). A failure costs the owner the entire
  notification channel for 60 s (P1-3 §4.1).

### 2.3 Session identifiers (SR-26, T-27)

`Mcp-Session-Id` is serialisation + audit correlation, never identity.

- An unknown, expired or malformed session id MUST be tolerated: mint a new one
  and process the request. **Never** answer `404` — Studio treats `404` with a
  session id as `-32600 "Session terminated"` and replays the call once
  (P1-3 §5.2), which would duplicate an approval request.
- `DELETE` with an unknown session → `204`.
- A session MUST NOT be required for `initialize` or `tools/list`.

---

## 3. Gateway token lifecycle (SR-05)

The token is the only credential Studio uses against us, and Studio stores it in
plaintext (`studio.db`) and returns it to any Studio API-key holder (P1-3 §2.3,
§3.4). Treat it as *semi-public*: it MUST stay communication-only, and it MUST
be rotatable at any moment without losing a decision.

### 3.1 Normal state

| Item | Requirement |
| --- | --- |
| Audience | exactly the six communication tools; nothing else |
| Target | the configured owner chat only |
| Value reuse | forbidden (S-1, S-2, S-3 distinct) |
| Reachability | loopback; a remote attacker needs local code execution first |
| Recorded elsewhere | Studio `mcp_servers.headers_json` (plaintext) — accepted, AR-2 |
| Audit identity | `token_id` on every audit row |

### 3.2 Planned rotation (no urgency, no pending approvals)

1. Confirm nothing is blocked: `get_status` reports
   `pending_approvals = 0` and `pending_questions = 0`. If not zero, wait, or use
   §3.3.
2. Mint a new token (§1.2) and store it as the **new** value while the old one
   stays configured (`gateway.token_previous`, `rotation_grace_s` = 600).
3. Update Studio: `PUT /api/mcp/servers/{server_id}` with
   `{"headers": {"Authorization": "Bearer <new>"}}` — Studio invalidates its tool
   cache and closes open MCP sessions (P1-3 §2.5).
4. Verify: `POST /mcp` `initialize` with the new token → `200`; `tools/list` lists
   six tools; a `notify_user` reaches the owner.
5. After the grace window, drop the old value and restart the gateway (or apply
   via the config hot-reload path if P2-1 provides one).
6. Audit one `gateway.token_rotated` row with `old_token_id`, `new_token_id`,
   timestamp — never the values.

**Rollback:** re-`PUT` the previous header value; both tokens are still valid
inside the grace window.

### 3.3 Emergency revocation (suspected leak — **MUST exist**, H-3)

`rotation_grace_s` MAY be `0`. The emergency procedure is deliberately different
from §3.2 because keeping a leaked token alive for 10 minutes is unacceptable:

1. Mint a new token; set `gateway.token` to it and `gateway.token_previous` to
   `null`; `rotation_grace_s = 0`.
2. Restart the gateway. Every request with the old token now gets `401`.
3. **Expire every pending approval/question** with
   `expired_reason = token_rotated` (fail closed). The owner may still have a card
   on their phone; tapping it MUST answer "this approval was cancelled; nothing
   was approved".
4. `PUT` the new header into Studio, or delete the MCP server row entirely
   (`DELETE /api/mcp/servers/{id}`) if the leak source is unclear — deleting is
   the safest state and removes the token from `studio.db`.
5. Audit: `gateway.token_revoked` (`old_token_id`), one row per expired record.
6. Follow `INCIDENT-1` (§10).

Deleting the server row is also the correct response to "I do not know how the
token leaked": no row means no stored token, and re-registering is a documented
two-minute operation.

### 3.4 Two independent rotations

Rotating the **Studio API key** does **not** rotate the gateway token, and vice
versa. They are separate audiences with separate stores. The operations guide
(P8-5, devops) MUST list both rotations, and the install guide MUST say so
explicitly.

### 3.5 Registration rules (SR-38)

- URL: `http://127.0.0.1:8790/mcp` — literal IPv4, no `sse` path segment, never
  `/mcp/decisions` or `/mcp/studio-tools` (Studio answers those in-process
  regardless of port, P1-3 §1.3).
- Header: `Authorization: Bearer urg_…` (S-2 only). No OAuth, no
  `use_oauth`, no stdio command, no managed builtin server.
- `is_enabled: true`; one row; no duplicate rows for the same URL.
- **NEVER** enable Studio's own `/mcp/` server for this product, and **NEVER**
  turn on `permission_mode: "full"` from our bot's chat path.
- The server JSON (which contains the header) MUST NOT be exported, pasted into
  a chat/issue/ticket, or committed. Redact `Authorization` before sharing
  (T-10).

---

## 4. Telegram identity, allowlist and callbacks (SR-10…SR-13)

### 4.1 Allowlist

- `telegram.owner_user_id` (int) and `telegram.owner_chat_id` (int) are required;
  the gateway refuses to start without them.
- `telegram.allowed_user_ids` is optional and defaults to **only the owner**. Any
  user not in it: no command routing, no file download, no Studio call, no model
  tokens; exactly one short refusal (`Not authorised.`) and one audit row
  `telegram.unknown_user`.
- **Multi-user is unsupported for approvals.** Approvals and questions are
  owner-only. If more than one user is allowlisted, startup MUST warn
  (`multiple_users_configured`) and the docs MUST state that a second user can
  consume rate limits and trigger cards the owner sees as unattributed — Studio
  transmits no session identity (P1-3 §7.1), so attribution is impossible
  (AS-1, SR-13).
- Group chats, channels and forwarded-origin chats are unsupported. A message
  whose `chat.type != "private"` or whose `chat.id != owner_chat_id` is not
  routed.

### 4.2 Callback validation (SR-11)

A callback query is accepted only if **all** hold:

1. `callback_query.from.id == owner_user_id`;
2. `callback_query.message.chat.id == owner_chat_id`;
3. the callback data parses to a `(kind, id, decision)` triple whose `id` matches
   `^apr_[0-9a-f]{16}$` or `^qst_[0-9a-f]{16}$`;
4. the record exists and is answerable — `state='pending'` with
   `expires_at > now`; and its stored `telegram_message_id` equals the callback
   message id;
5. the record's `decided_by` is not already set to a *different* user.

A decided record is **not** re-decided: a tap on a card whose record is already
`approved`/`denied`/`expired` changes nothing (one generic answer, one audit row).

Then: answer the callback exactly once (idempotent by `(id, decision)`), apply one
guarded `UPDATE`, edit the card, emit an event, write one audit row.

Rejections are silent to the caller (one generic answer), explicit in the audit
(`forbidden_actor`, `unknown_approval`, `stale_callback`) and never change state.

### 4.3 Free text is data

- A reply to a question is data. It is length-capped, control characters are
  stripped, and it is quoted as data in the tool result (`Answered. The owner
  replied: "…"`) with the tool description stating that answers are not
  instructions (SR-17, T-19).
- A message that is not a reply to a pending question goes to the chat path, not
  to a decision.
- `/approve <id>` / `/deny <id>` (manual fallback) are **owner-only**, validated
  against the same record rules, and MUST exist if TM-45 shows that inline
  buttons die across a bot restart (O-7).

### 4.4 Card wording (mandatory, SR-18)

Every approval card MUST contain, in this order:

1. one fixed attribution line — `Studio agent request via Unsloth Remote`;
2. the action text and summary — **complete**, never truncated (SR-16);
3. `details` if present — **complete**;
4. the agent-declared risk, labelled as declared by the agent;
5. a fixed scope line — `This approves only the text above. Nothing else is
   authorised, and Studio may ask again for its own tools.`;
6. the short `approval_id`, for audits and support.

The card MUST NOT contain: "approve all", "remember", "always allow", "don't ask
again", a credential request, a hyperlink in the action text, or any text
suggesting the gateway will perform the action.

---

## 5. Approval integrity (SR-16…SR-28)

### 5.1 Fingerprint

```
action_fingerprint = sha256(canonical_json({
  "action": <sanitised str>, "summary": <sanitised str>,
  "details": <sanitised str|null>, "risk": <str>
}))
```

Canonical JSON = UTF-8, sorted keys, no insignificant whitespace, `null`
preserved. Computed **after** sanitisation, over exactly the strings that are
displayed. Excluded: `timeout_s`, `task_id`, session id, timestamps.

### 5.2 The one window rule (H-1, SR-22)

A decision is a **short-lived, action-scoped** report, never standing authority.
Two distinct things must not be confused:

| Concept | Window | After it ends |
| --- | --- | --- |
| **Resolvability** (`wait_for_approval` / repeated `request_approval`) | `decided_at + approval_replay_window_s` (recommend default **300 s**, max 3600) | `unknown_approval`; the agent must request a new approval and the owner sees a new card |
| **Retention** (audit, support, `get_status` counters) | `gateway.retention_s` (24 h) then `closed` | row kept for the audit export only; not resolvable, not disclosed |

The 24 h retention MUST NOT be a 24 h grant. `wait_for_approval` on a record
whose resolvability window has elapsed returns `unknown_approval` even though the
row still exists.

### 5.3 Display equals fingerprint (B-1, SR-16)

- Compute `card_text` from `action` + `summary` + `details` + fixed lines.
- If `len(card_text)` would exceed one Telegram message with an inline keyboard,
  reject with `invalid_argument` naming the field to shorten. **Never** truncate,
  "show more" link, or split an approval across messages.
- Assert in a test that the string hashed equals the string rendered.

### 5.4 Single decision, atomic transitions (SR-23, SR-24, SR-26)

- Decide: `UPDATE … WHERE approval_id=? AND state='pending' AND expires_at > :now`.
  `rowcount = 0` → the first tap won; acknowledge, change nothing.
- Deliver: `UPDATE … SET delivered_at=:now, delivery_count=delivery_count+1
  WHERE approval_id=? AND delivered_at IS NULL`; `rowcount = 1` identifies the
  first report; later reads report `delivery: "repeat"`.
- Question lazy timeout expiry: `wait` returns `None` without consuming the
  delivery mark; the first `claim_delivery` reports `delivery: "first"` and writes
  the single `QUESTION_EXPIRED` audit row. Repeats audit nothing, and
  `undeliverable`/`token_rotated` expiries stay audited only by the path that
  caused them (no double audit).
- Expire: lazily on read plus a sweeper; monotonic. No code path may move
  `expired` or `closed` back to `pending`.
- **Read-then-write on approval or question state is a review blocker**
  (`grep` for a bare `UPDATE … SET state` without the `state='pending' AND
  expires_at > now` guard).

### 5.5 Fail closed (SR-25, T-07, T-25)

| Failure | Required behaviour |
| --- | --- |
| Card cannot be delivered | Record `expired` with `expired_reason=undeliverable`; call returns retryable `telegram_unavailable`; no answerable state remains |
| Crash between commit and send | Record `pending` + `card_state='failed'`; expired on load; no orphan card |
| Crash between send and commit | Keep the `telegram_message_id` if it was captured; on load expire the record; a callback for it answers **"nothing was approved"** |
| Gateway restart | Reload `pending`; never re-send or re-create a card; expire anything past `expires_at` |
| Shutdown with a blocked call | Return `pending` + id within 2 s (never a transport error, never an invented decision) |
| Studio aborts (Stop) / connection dropped | Record stays `pending`; recovery is `wait_for_approval(id)` or an identical `request_approval` |
| Revocation / emergency | Expire all pending records (§3.3) |

### 5.6 Volume control (SR-28, SR-29, AR-6)

- Per tool: `notify_user` 30/min, `request_approval` 10/min, `ask_user` 10/min,
  `wait_for_approval` 60/min, `send_file` 10/min, `get_status` 60/min; global
  120/min.
- Pending approvals ≤ 32, pending questions ≤ 32, concurrent blocking waits ≤ 4.
  The approval and question services expose durable `pending_count()` and
  `created_since(since_epoch)` (wall-clock epoch seconds) wrappers over the
  repository metadata queries, so caps can be checked from storage that survives a
  restart or crash loop rather than only from process-local counters.
- **Approval cards per rolling hour ≤ 30** (`gateway.approval_cards_per_hour`).
  Beyond it: `rate_limited` with `retry_after_s`, no card, audit row. This is the
  fatigue guard, not a technical cap.
- Breach is always an explicit `rate_limited` error with `retry_after_s`. A
  silent queue or a dropped notification is forbidden (P1-3 §8.4.6).

### 5.7 What the gateway must never assert

It MUST NOT claim that an action was performed, that an approval was consumed by
execution, that a decision is single-use in the execution sense, or that Studio
will or will not execute anything. Every result states what *the gateway* knows:
the owner's decision on this exact text, and when.

---

## 6. Untrusted text: prompt injection, phishing and secrets in transit

Everything a model writes is data. Nothing in a tool argument is an instruction to
this process, a path, an id or SQL.

| Concern | Rule (SR-17, SR-18, T-19, T-20, T-21) |
| --- | --- |
| Sanitisation | strip control characters (keep `\n`, `\t`), NFC-normalise, cap length per field, escape markup, strip `\n__MCP_UI__:` / `\n__MCP_IMAGES__` from **every** untrusted value before it enters a result or a card |
| Rendering | plain text only — no `parse_mode`, no Markdown/HTML, `disable_web_page_preview` on every message; never render a model-supplied URL as a clickable link inside an approval card |
| Outbound secret scan (**B-2**) | before any Telegram send, scan `message`, `summary`, `details`, `question`, each option and `caption` for `urg_…`, `sk-unsloth-…`, `<bot_id>:<secret>`, `-----BEGIN … PRIVATE KEY-----`, and a configurable high-entropy guard. A hit → `invalid_argument` + audit `secret_shaped_content`; nothing is sent |
| Results back to the model | quote untrusted text as data, cap it, never concatenate into SQL/shell/log-line-structured output; state in the tool description that answers are data |
| Answers | `answer.text` is capped (4000 chars) and sanitised; it is never re-used as an approval or as an id |
| Anti-phishing wording | cards never request credentials, never claim urgency on the agent's behalf, and always show the fingerprint-derived `approval_id` |

**Known residual (AR-3):** a compromised or injected agent can ask the owner a
plausible question or request a plausible approval, and the owner's Telegram
"yes" does not bind Studio's own tool approval. The card wording above is the
only mitigation and is therefore mandatory, not cosmetic.

---

## 7. Error policy (SR-31, T-40)

- Three layers only: transport (`{"error":"<code>"}`), JSON-RPC error object,
  tool-level `isError: true` with `structuredContent.error = {code, message,
  retryable, retry_after_s?}`.
- A model-facing message: ≤ 300 chars, one actionable sentence, fixed vocabulary,
  no token, no chat id, no path, no SQL, no exception class, no stack trace, no
  upstream response body, no internal hostname.
- `isError: true` **only** when nothing was delivered and nothing can be
  concluded. `pending`, `denied`, `expired` are normal outcomes.
- Retryable vs terminal is explicit per code (§3.14.2 of `INTERFACES.md`) and the
  word "do not retry" appears in terminal messages.
- Internal detail goes to the audit log with a correlation id; the model gets the
  correlation id only where it helps support.

---

## 8. Media constraints for P5 (MC-01…MC-20)

Normative for `media-engineer` under P5-1/P5-3/P5-8. Tests `MT-01…MT-18` in
`docs/THREAT_MODEL.md` §9. Nothing here permits "convenience" shortcuts: a
medium-severity file bug is a critical bug on a machine holding S-1 and S-2.

### MC-01 Size

- `media.max_download_bytes` default **20 MiB** (Telegram Bot API `getFile`
  ceiling for bots; verify at P5-8, O-8); `media.max_upload_bytes` default
  **50 MiB** (bot upload ceiling); `media.max_text_bytes` for extraction.
- Pre-check the declared `file.size` from the update **before** downloading; if
  absent, stream with a hard cap and abort the moment it is exceeded.
- Values live in config, not code. The Telegram limits MUST be re-verified at
  runtime (P5-8) and the effective limit logged at INFO on startup.
- Over-cap inbound: one short refusal to the owner, audit row, temp file removed.

### MC-02 Type detection

- **Magic bytes are authoritative.** Extension and Telegram's `mime_type` are
  untrusted metadata stored for display only.
- Store both `declared_mime` and `detected_mime`; every decision uses
  `detected_mime`.
- Detection runs on the first 4 KiB plus, where required, container parsing
  (ZIP/OOXML, MP4 `ftyp`, Ogg). No `python-magic`-style external dependency
  unless P5-1 records the reason; a small signature table in stdlib is preferred.
- Ambiguous/unknown → **reject**, never "accept as octet-stream".

### MC-03 Allowlist

| Allowed (ingest) | Notes |
| --- | --- |
| `image/jpeg`, `image/png`, `image/webp`, `image/gif` (static) | |
| `application/pdf` | never rendered/opened by us |
| `text/plain`, `text/markdown`, `text/csv`, `application/json` | UTF-8 validation, size-capped, stored as bytes with a text flag |
| `audio/ogg` (Opus voice), `audio/mpeg`, `audio/wav` | |
| `video/mp4` | metadata only |
| `application/zip`, `application/vnd.openxmlformats-*` (docx/xlsx) | opaque container, MC-08 limits |

Refused: any executable or script (`PE`, `ELF`, `Mach-O`, shebang), `.bat`,
`.cmd`, `.ps1`, `.sh`, `.js`, `.vbs`, `.scr`, `.lnk`, `.jar`, `.msi`, `.hta`,
`.reg`, `text/html`, `image/svg+xml` (active content), `application/x-*`
binaries, unknown. Refusal text must not echo the filename back.

### MC-04 Names and ids

- `artifact_id` = `art_` + **≥ 128 bits of CSPRNG** (≥ 22 base64url chars), matching
  the frozen schema `^art_[A-Za-z0-9_-]{22,40}$` (`docs/INTERFACES.md` §3.6.2).
  Never derived from a filename, hash of a name, or a counter.
- On-disk name = `` `${artifact_id}.${ext_of_detected_mime}` `` under
  `` `${media_root}/${YYYYMM}/${DD}/` ``. The original name is **metadata only**.
- Original-name sanitisation (display only, never a path): strip `/ \ : * ? " < >
  |` and control chars, remove NUL, collapse whitespace, trim trailing dots and
  spaces, reject/normalise Windows reserved names (`CON`, `PRN`, `AUX`, `NUL`,
  `COM1-9`, `LPT1-9`), NFC-normalise, strip bidi overrides (U+202A–U+202E,
  U+2066–U+2069), cap at 120 chars.

### MC-05 Path safety

- Resolve **by primary key**, never by a client string. Build the path from the
  fixed root plus the generated name; run `os.path.realpath` on both root and
  target and assert containment with `os.path.commonpath` (case-insensitive on
  Windows).
- Open with no-follow semantics (`O_NOFOLLOW` where available; on Windows open
  normally and then reject if `stat` shows a reparse point or the identity does
  not match the row).
- Verify `st_dev`/`st_ino` of the opened descriptor against the row; reject
  symlinks, junctions and hard-linked files (`st_nlink > 1`). Filesystems that
  misreport link counts are a residual (MC-21).
- Reject `..`, drive letters, UNC prefixes (`\\`, `//`), alternate data streams
  (`name:stream`), and any name containing a path separator — at the schema
  boundary, before any filesystem call.
- `send_file`'s `artifact_id` regex failure must be an `invalid_argument` with
  **zero** filesystem access attempted (assert in TM-56).

### MC-06 Atomic writes

Temp file in the destination directory with `O_CREAT|O_EXCL`, mode `0600`, write,
`flush`, `fsync`, compute SHA-256 while writing, `os.replace` into the final name,
then insert/adjust the metadata row **last**. Never write into a shared,
world-writable directory; never reuse a temp name.

### MC-07 Integrity

- SHA-256 computed at ingest over the exact bytes stored; stored in SQLite.
- On egress: open once, verify identity, re-check size, re-hash **on the same
  descriptor** that is uploaded. A mismatch (including a mid-flight swap) →
  `artifact_checksum_mismatch`, nothing sent (TM-88).
- Dedupe on `(sha256, size)` within a window for inbound; never on filename.

### MC-08 Archives (ZIP and OOXML)

- **Never auto-extract, never `extractall`, never recurse into a nested archive.**
  A received archive is classified, stored and reported — nothing else.
- Parse the central directory from bytes, with limits enforced *before* any
  inflation: entries ≤ 1000, total uncompressed ≤ 200 MiB, per-entry compression
  ratio ≤ 100:1, nesting depth ≤ 1, per-entry declared size ≤ 50 MiB.
- Reject: encrypted entries, entries whose names are absolute, contain `..`, a
  drive letter, a backslash, a NUL, or a symlink/device attribute; declared-size
  vs actual-byte mismatch; data descriptors that contradict the directory; a
  directory count that does not match.
- If text extraction is ever implemented (P5-7), stream each entry with its own
  byte cap and stop at the first violation; never write an entry to disk.

### MC-09 No execution

- Nothing received is ever executed, imported, `eval`-ed, `pickle`-loaded or
  `yaml.load`-ed. No `subprocess` may receive a received path.
- FFmpeg/ffprobe are optional and detection-based; if present, invoke with an
  explicit argv list (never `shell=True`), `-nostdin`, `-hide_banner`, a bounded
  `-t`, an output to a pipe or a private temp file, and a wall-clock timeout.
  Never interpolate a filename into a command string.
- No shell, no `os.system`, no `subprocess` with `shell=True` anywhere in
  `media/**` (release check, SR-35).

### MC-10 Persistence

- No binary blobs in SQLite: ids, digests, sizes, detected/declared MIME,
  timestamps, sanitised display name, owner, state only.
- No secrets, no message bodies, no extracted text unless the owner explicitly
  asked for extraction (and then size-capped and stored as its own artifact).
- `data/` is owner-only ACL; the DB, WAL and SHM files are covered by
  `.gitignore` already.

### MC-11 Quota, retention, cleanup

- Per-artifact TTL default 7 d; total quota default 5 GiB; LRU eviction; a
  scheduled cleanup with an audit row for each deletion.
- Refuse ingest when over quota (explicit message, not silent drop).
- **Never evict an artifact referenced by a pending `send_file`** or by an
  unexpired retention hold.
- Cleanup runs with the same ACL rules and never follows symlinks.

### MC-12 `send_file` egress

Order, all of which must pass: id format → owner-scoped lookup → state `ready` →
`detected_mime` in the **egress** allowlist → size ≤ `gateway.max_artifact_bytes`
and ≤ the runtime Telegram limit → open once, identity check → hash match →
caption sanitised, capped, secret-scanned, plain text → dedupe key
`(artifact_id, owner_chat)` → upload → audit (`artifact_id`, sha256, size,
`send_id`, outcome). The model's `kind` hint is advisory; the stored type wins.
A `failed` send is retryable with the same `send_id`.

### MC-13 Inbound Telegram specifics

`file_id`/`file_unique_id` are Telegram handles, not our ids. Always re-download
to a private temp file, hash, then ingest; a re-download of the same bytes dedupes
on SHA-256. Voice notes are Ogg/Opus; a "document" that is actually an image is
typed by magic bytes, not by the field it arrived in.

### MC-14 Metadata hygiene

No EXIF/GPS decisions in v1: keep the bytes as received, record nothing derived
from EXIF. If thumbnail/EXIF-stripping is added later, it is a new artifact with
its own digest, never an in-place rewrite.

### MC-15 Containers inside documents

A `.docx`/`.xlsx` is a ZIP: apply MC-08 in full (entry count, ratio, traversal,
nested). A PDF is never parsed for embedded files in v1.

### MC-16 Temp files

`data/tmp/`, owner-only ACL, `0600`, unique names (`O_EXCL`), TTL sweep on startup
and every N minutes, deleted in a `finally` on every path including exceptions.
Never use the system temp directory for received bytes (it can be world-readable
and is often synced/scanned).

### MC-17 Permissions

`data/`, `secrets/`, `logs/` are owner-only. On Windows remove inherited ACEs
(`icacls … /inheritance:r /grant:r "$env:USERNAME:(OI)(CI)F"`); on POSIX `0700`
directories, `0600` files. Startup verifies and refuses on a world-readable data
root.

### MC-18 Decompression bombs (images)

Cap pixels *before* decode (`Image.MAX_IMAGE_PIXELS`, e.g. 40 MP) and treat
`DecompressionBombError`/`DecompressionBombWarning` as a rejection. Never decode
an image whose header declares dimensions above the cap.

### MC-19 Media probing

`ffprobe` (if present) runs with a timeout, `-v error`, no network protocols
(`-protocol_whitelist file`), and its output is parsed as data, never executed.
Probe failure is not a hard error: the artifact is stored as opaque bytes with
`detected_mime` from magic bytes.

### MC-20 Fixtures and tests

Test fixtures are synthetic and inert: truncated headers, a 20-byte "zip bomb"
with a lied-about directory, a filename with `..` and a reserved name, a
1000×1000 PNG that declares 100000×100000 in its header. No real malware, no real
credentials, no real owner files.

### MC-21 Workspace file ingress (ADR-004, `send_workspace_file`)

Status: **conditional** — records the P7-7c/P7-7d security conditions (C5, with
C1/C2/C4/C6 referenced). `send_workspace_file` is enabled only after ADR-004 is
accepted and `INTERFACES.md` v1.1 is frozen; until then this section is the
normative policy the implementation is tested against, and
`media.workspace_roots: []` disables the tool.

**Scope.** The tool is read-only and has one capability: open one regular file
inside an owner-configured root, ingest it into the media store (one descriptor,
size/MIME/quota checks) and hand the resulting artifact to the existing egress
path. It MUST NOT write, delete, rename, list directories, expand globs, fetch a
URL or execute anything. The model supplies only a path; it never receives the
file bytes. The recipient is always the owner's private chat (SR-30, SR-41).

**Root policy (owner-controlled).**

- `media.workspace_roots` is configured by the owner only (env or `config.yaml`,
  owner-only file, not writable through any gateway tool, not hot-reloaded;
  restart required). Roots are never logged, entered into audit rows or echoed
  in errors.
- Default: the single dedicated sandbox
  `Path.home() / ".unsloth" / "studio" / "sandbox"` (computed at runtime; no
  home path committed). An empty list disables the tool
  (`workspace_root_not_configured`).
- **Dedicated narrow directories only.** A root MUST contain only files the
  owner intends to be sendable to Telegram. A root MUST NOT be a home directory,
  drive/filesystem root, project root containing `.env`/`.git` or credentials,
  Studio state, OS/system directory, shared/public/temp directory, or an
  ancestor of any of these.
- Config validation MUST reject: more than **16** roots; the home directory
  itself; a filesystem/drive root; any root equal to or an ancestor of
  `Path.home()`, `Path.home()/".unsloth"`, `Path.home()/".unsloth"/"studio"` or
  the system temp directory, and shared/public/Windows system directories (C1);
  any root equal to, containing or contained in `app.data_dir`,
  `app.secrets_dir`, `app.log_dir`, `security.secret_file`,
  `security.audit_dir` or the selected config file (resolved paths, existence
  not required); empty/whitespace, `.`, `..` components, NUL, UNC/device
  forms, drive-relative forms, ADS/extra colons and Windows device names.
  Validation errors name the field index only and never the path.
- Owner misconfiguration of a *valid but broad* root (for example a folder that
  also holds unrelated private documents) is an accepted residual (**AR-10**):
  validation refuses known dangerous ancestors but cannot judge directory
  content. The owner is the boundary.

**Resolution and containment (fail closed, first violation wins; C2).**

1. Root presence/usability: empty list, or no configured root that exists, is a
   directory and is not a symlink/junction/reparse point →
   `workspace_root_not_configured` before touching the requested path.
2. Lexical validation with **zero filesystem access**: NUL/control characters,
   `..` components (including `..` after `rstrip(" .")`), UNC/device namespace
   forms, drive-relative forms, ADS/extra colons, Windows device names,
   `~`/glob expansion, overlong values → `workspace_path_outside_root`
   (schema/type/length → `invalid_argument`).
3. Relative paths only with exactly one configured root
   (`workspace_path_ambiguous` otherwise); absolute paths are contained via
   `normpath`/`normcase`/`commonpath` against the most specific root.
4. Every component below the root is `lstat`-checked: missing →
   `workspace_path_not_found`; symlink, junction or reparse point →
   `workspace_path_symlink`; non-regular (directory, device, FIFO/socket,
   hard-linked file with `st_nlink > 1`) → `workspace_path_not_regular`.
5. One descriptor start to finish: `lstat` → open once with `O_NOFOLLOW`
   (`O_BINARY` on Windows) → `fstat` confirms regular file, `(st_dev, st_ino)`
   matches the `lstat`, no reparse attribute, `st_nlink ≤ 1`, size ≤ the
   effective cap (`min(media.max_upload_bytes, gateway.max_artifact_bytes,
   Telegram bot upload limit)`; oversize → `media_too_large` before store) →
   read once while hashing SHA-256 → magic-byte MIME detection (MC-02/MC-03) →
   quota (`media_quota_exceeded`) → `save_artifact(...)`. No hash-then-reopen
   swap window (same property as TM-88 for `send_file`).
6. No path leakage: the raw path and original filename never enter SQLite, logs,
   events, audit rows, tool results or errors. Audit carries only `args_digest`
   (SHA-256 of canonical args), optional `artifact_id`, `sha256`, `size_bytes`
   and outcome (C4 satisfied by the gateway/media audit wiring; P8-2-B1 closed
   2026-12-15 — §9.1).
7. Failure before ingestion leaves no stored artifact; a post-ingest egress
   failure returns the `artifact_id` so the caller can retry via `send_file`
   without touching the workspace again.

**Volume and egress.** `send_workspace_file` shares the
`gateway.rate_limits.send_file` bucket (10/min) and the global 120/min limit,
sends only to the owner chat, uses the same caption sanitise →
sentinel-neutralise → secret-shape scan → plain-text pipeline as `send_file`
**before** ingestion (a secret-shaped caption refuses the whole call with no
ingestion), and dedupes on `(artifact_id, owner_chat)` for 600 s. The model
never receives file bytes; the result carries `artifact_id`, `sha256`,
`size_bytes`, `kind`, caption echo and status only.

**Accepted residual — workspace-root exfiltration without per-file approval
(AR-10).**

- Any regular file under a configured root can be sent to the owner's Telegram
  **without a per-file approval card**, regardless of which Studio agent or
  session generated it (Studio transmits no session identity, AS-6).
- A prompt-injected model, a Studio agent, or any holder of the gateway token
  with tool access can exfiltrate **any readable file inside those roots** to
  the owner's private chat. The gateway cannot tell a legitimate generated
  artifact from an unrelated file that happens to sit under the root.
- The file is then retained by Telegram's cloud and the owner's devices
  (**AR-9**, explicitly accepted and reaffirmed: Telegram is the product's
  transport and E2E-secret chats are unavailable to bots). File contents of
  arbitrary type can therefore leave the machine once a root exposes them.
- **Why accepted:** the tool is read-only, server-contained, routes only to the
  owner's private chat, never returns bytes to the model, zeroes filesystem
  access on schema failure and shares the `send_file` 10/min bucket; a per-file
  approval card would recreate the noise ADR-002 removed and train the owner to
  tap without reading (AR-6). The owner controls exposure through the roots.
- **Mitigations that make acceptance conditional:** narrow dedicated root(s),
  default narrow sandbox, protected-path overlap rejection, dangerous-ancestor
  rejection (C1), max 16 roots, owner-only config, read-only/no traversal/no
  links/hardlinks, audit row with `artifact_id`/`sha256`/`size_bytes`/`args_digest`
  and no path (C4), shared 10/min rate limit, caption secret scan,
  `media.workspace_roots: []` kill switch. If any mitigation is removed the
  residual MUST be re-reviewed; per-file approval for roots **outside** the
  default sandbox is the documented alternative if the orchestrator rejects
  AR-10 (P7-7c).
- **Hardlink wording (correction, C5/C7):** the resolver rejects hard-linked
  files (`st_nlink > 1`) on both the pre-open `lstat` and the descriptor
  `fstat`; this is not an "indistinguishable hardlink" residual. What remains
  is only: filesystems that misreport link counts (`st_nlink` unreliable),
  non-local/network-mapped filesystems (`st_dev`/`st_ino` semantics), Windows
  8.3 short names/case-insensitive aliases, and a concurrent write after open
  (the hash/size describe the bytes actually read).

---

## 9. Audit and logging (SR-32, SR-33, SR-34, AR-8)

### 9.1 Audit rows (append-only)

One row per: tool call, approval/question creation and decision, notification
send, artifact send, token rotation/revocation, auth failure, config change,
media ingest/cleanup, unknown-user attempt.

Fields: `id, ts (UTC ISO-8601), event, tool, token_id, mcp_session_id, task_id?,
approval_id?, question_id?, decision, decided_by?, outcome, error_code?,
latency_ms, args_digest (sha256 of canonical args), artifact_id?, sha256?, size?`.

Never: the token, a raw body, a full message, file bytes, a chat id in a
model-facing surface.

- Append-only writer: no `UPDATE`/`DELETE` path in code; an append failure is a
  hard error for the operation it belongs to (an unaudited decision is not
  allowed).
- Rotation: daily, `fsync`, `logs/audit-YYYY-MM-DD.jsonl` (owner-only), retention
  ≥ 30 d, and a startup check that the current file is writable.
- Clock: UTC, ISO-8601 with `Z`; log a warning if the system clock jumps
  backwards (expiry depends on it).

**P8-2 status (2026-12-14).** The tier-1 database row is implemented and tested:
`audit_logs` is append-only via the frozen triggers (`trg_audit_no_delete`,
`trg_audit_no_update`, `trg_audit_export_once`), every content column is immutable,
and the one-way `exported_at` marker works (`tests/integration/core/test_audit_integrity.py`).
The tier-2 export/rotation/retention/ACL/health is implemented in
`security/audit.py` (`AuditExporter`, P8-2-B2) and tested in
`tests/integration/security/test_audit_export.py`: pending rows are drained in
bounded `security.audit_export_batch` batches, oldest first (`ts_ms`, `audit_id`),
to `security.audit_dir/audit-YYYY-MM-DD.jsonl` (UTC export date), one JSON object per
row with the frozen §4.8.4 fields through the bounded redactor; the file is
owner-only and append-only, flushed and `fsync`-ed on rotation/close (controlled by
`security.audit_fsync_on_rotate`), and the one-way `exported_at` marker is moved only
after the write succeeds. A retry rescans retained files and skips an `audit_id`
already written, so a marker failure is idempotent; a partial trailing line from a
crash is trimmed before append. Daily rotation closes/fsyncs the old file and opens
the new UTC date; retention (`security.audit_retention_days`, floor 30) unlinks only
whole `audit-YYYY-MM-DD.jsonl` files older than the window, never today's file,
future-dated files, symlinks or unrelated names. Startup checks the directory/file
is writable and owner-only (the same ACL policy as the secret file, Windows DACL and
POSIX mode); a failure degrades `AuditHealth` with a path-free reason code
(`audit_dir_unwritable`, `audit_acl_invalid`, `audit_export_failed`,
`audit_retention_failed`) instead of raising, and pending rows stay in `audit_logs`
(Q-4.4). `AuditHealth` is cached (no I/O on `health()`), carries only counts, a UTC
timestamp and the reason code — no path, body or secret — and the exporter runs as a
bounded background task with bounded retry; tier-1 `append` does no file I/O.
**Closed (2026-12-15, P8-2 closure).** Both P8-2 audit blockers are implemented,
wired and tested — **no audit blocker remains**. **B1 (event wiring):**
`_GatewayAuditSink` in `lifecycle.py` is the single synchronous hook passed to
`GatewayServer` (`gateway.call.audited`, `gateway.auth_failed`,
`gateway.token_rotated`, `gateway.token_revoked`), `TelegramBot`/`TelegramNotificationPort`
(`telegram.unknown_user`, `telegram.notification.delivered|queued|failed`) and
`FileMediaStore`/`MediaArtifactEgress`/`WorkspaceFileIngress` (`media.ingested`,
`media.ingest_failed`, `media.swept`, `media.egress.delivered|queued|failed`). The
adapter maps ids, enums, digests and bounded sizes only — never a path, filename,
caption, message body, user/chat id or raw token (a field matching the configured
redactor or containing `/`, `\`, whitespace or control chars is dropped) — through a
bounded queue and the named `gateway-audit-sink` worker. When a gateway/Telegram/media
hook fails, maps badly or saturates the queue it logs counters/event-name only
(`audit.gateway_map_failed`, `audit.gateway_dropped`, `audit.gateway_append_failed`)
and never breaks auth, a tool call, routing, sending, ingest or sweep; tier-1
approval/question audit appends still fail the operation closed (`AuditAppendError`).
**B2 (tier-2 export wiring):** `Runtime._start_audit` constructs `AuditExporter` with
the configured `Redactor` (four secrets plus extra patterns) and starts it after the
event bus and before startup-revocation audit, Telegram or the gateway; `Runtime`
exposes `audit_exporter`/`audit_health`, registers the optional `audit` health
component (`required=False`, path-free `degraded`/reason code on unwritable/unsafe
dir, never readiness-blocking) and stops the sink after bus drain, then flushes/
fsyncs/closes the exporter before storage closes (also on startup rollback). The
sweeper/egress/store hooks are detached on stop/rollback.
**Config-change audit (not applicable):** there is no runtime hot-reload path —
`config.reload_settings` is defined but never called and `ConfigReloaded` has no
producer — so `config.reloaded` is **not applicable**, not a blocker; adding a reload
path later must wire that row. Evidence, commands and results are in
`docs/progress/P8-2_SECURITY_REVIEW.md` §9 and `docs/THREAT_MODEL.md` §12.6.

### 9.2 Application logs

| Level | Allowed |
| --- | --- |
| INFO | lifecycle, tool name + outcome + latency, `token_id`, counts, observable versions. **No message bodies, no user text, no ids that are not ours.** |
| WARNING | auth failures (with presented `token_id`), Telegram/Studio unreachable, rate limits, expiry sweeps, cool-off events |
| ERROR | internal failures with a correlation id; never a secret, never a path, never a raw exception payload |
| DEBUG | allowed to include a capped body only when `gateway.log_message_bodies: true`; default false; never secrets (redaction still applies) |

Redaction (mandatory, tested by TM-68): `urg_…`, `sk-unsloth-…`,
`<bot_id>:<secret>`, `Bearer <x>` → masked; private-key blocks; `password=`,
`token=`, `secret=` values. Structured logging only — never string-concatenate a
secret into a formatted message.

**Third-party loggers (P8-2a; live-start incident, fix `history-redacted`).** Libraries
that format request URLs or headers in their own log records — `httpx`,
`httpcore`, `telegram`, `telegram.ext` and `urllib3` — MUST NOT reach the root
logger or `logging.lastResort` unredacted. `monitoring/logging.configure_logging`
installs a guard on exactly those logger names: `propagate = False`, a floor of
`WARNING` (a stricter pre-existing level is preserved), the same redacting
handlers as our own records (or a `NullHandler` when no sink is configured), and
`LoggingSetup.close()` restores the original handlers/level/propagation.
INFO/DEBUG request lines from those loggers are dropped; WARNING+ records are
rendered only after `Redactor.text` (including exception text, never a raw
traceback). A later `logging.basicConfig()` cannot re-enable raw output because
the guarded loggers do not propagate, and our own `unsloth_remote.*` loggers keep
their own redacting handlers. This is defence in depth beside the redactor: the
incident was an `httpx` INFO line containing the Telegram bot token in the URL
reaching process stderr; the leaked log file was deleted and the owner rotated the
token. Regression tests:
`tests/unit/monitoring/test_monitoring_third_party_logging.py` (synthetic tokens
only). A new third-party logger that can carry a credential in a URL or header
MUST be added to `GUARDED_LOGGER_NAMES` with a regression test.

### 9.3 What to do with the audit

The audit answers: *what was asked, by which tool, with which `token_id`, what
the owner decided and when, what was sent, and what failed*. If an incident
cannot be reconstructed from it, the audit is incomplete — that is a bug.

---

## 10. Incident runbook

Each entry: **trigger → immediate → verify → follow-up**. Commands contain no
secret. Replace `<…>` with the documented value; never paste a secret into a
ticket.

### INCIDENT-1 — gateway token leak (stolen from `studio.db`, a backup, a log or a paste)

1. **Immediate:** emergency revocation (`SECURITY.md` §3.3): new token, grace 0,
   restart, expire pending records, `PUT` the new header (or `DELETE` the MCP
   server row).
2. **Verify:** old token → `401`; `GET /api/mcp/servers/` no longer returns it
   (or the row is gone); audit shows `gateway.token_revoked`.
3. **Assess:** search the audit for calls with the leaked `token_id` outside the
   expected session pattern; list the notifications/questions/approvals/sends
   they produced; check whether the owner received unexpected cards.
4. **Follow-up:** if the leak was a Studio API key, rotate S-1 (§3.4); if it was
   a backup, switch the backup source; if it was a log, fix redaction and add a
   test.

### INCIDENT-2 — unexpected or implausible approval/question cards

1. **Immediate:** emergency revocation (§3.3). Stop trusting the channel.
2. **Verify:** audit rows for the producing `token_id`, `mcp_session_id`,
   `task_id` and `args_digest`; compare with the model's conversation.
3. **Assess:** assume prompt injection (AR-3) or a Studio-side compromise
   (T-43). Do **not** approve anything from the affected window; explicitly deny
   or let the records expire.
4. **Follow-up:** review the Studio skill/plugin/MCP server set, and any
   document or page the agent processed. Record the incident in
   `docs/TASK_REGISTRY.md`.

### INCIDENT-3 — Telegram bot token leaked

1. **Immediate:** revoke/reissue the bot token in BotFather; stop the bot; restart
   with S-3 replaced. A bot token allows reading and sending as the bot, so any
   card or answer in the window is untrusted.
2. **Verify:** old token rejected by the Telegram API; the bot is reachable with
   the new one; no unknown `chat_id` was added.
3. **Follow-up:** rotate S-2 as well if it appeared in the same place.

### INCIDENT-4 — Studio API key leaked

1. **Immediate:** revoke the key in Studio → Settings → API; mint a new one; update
   S-1; restart.
2. **Assess:** the key is full-access (AS-3) — assume Studio settings, chats,
   `studio.db` and the **gateway token** (because `GET /api/mcp/servers/` returns
   headers) are compromised. Therefore also run INCIDENT-1.
3. **Verify:** `GET /api/auth/account` with the new key; old key → `401`.

### INCIDENT-5 — a received file looks malicious

1. **Immediate:** do not open, extract or execute it. Delete the artifact and its
   temp file (audit both).
2. **Verify:** was it ever hashed into an artifact that `send_file` could reach?
   Was anything extracted? (By MC-08/MC-09 the answer must be no.)
3. **Follow-up:** add the byte signature to the refusal fixtures; if a control
   failed, treat it as a security defect, not a bug report.

### INCIDENT-6 — the owner's Telegram account may be compromised

1. **Immediate:** stop the bot (deploy with no bot token) and clear
   `telegram.owner_user_id` / `telegram.owner_chat_id` so the gateway refuses to
   start — that is the intended kill switch. Revoke S-3 in BotFather.
2. **Assess:** every approval in the window is untrusted. Assume the actions they
   authorised were not authorised by the owner.
3. **Follow-up:** new bot, new owner ids, new gateway token, review Studio state.

### INCIDENT-7 — port 8790 is held by a foreign process

1. **Immediate:** do not "just switch ports". Identify the owner of the listener:
   `Get-NetTCPConnection -LocalPort 8790 -State Listen | Select-Object OwningProcess`
   then `Get-Process -Id <pid>` (Linux: `ss -ltnp 'sport = :8790'` → `lsof -p`).
2. **Assess:** a foreign process on our port can impersonate the notification
   channel (T-11). All cards in that window are untrusted; run INCIDENT-2.
3. **Follow-up:** kill/remove the foreign process; restart the gateway; if it
   recurs, pick a new port **and** update the Studio row (a port change is a
   contract change).

### INCIDENT-8 — audit/log/DB tampering or corruption

1. **Immediate:** preserve copies (`Copy-Item`/`cp`), then stop the process.
2. **Verify:** integrity of the DB (`PRAGMA integrity_check`), gaps in the audit
   rotation sequence, unexpected mtimes.
3. **Follow-up:** rebuild from the preserved copy; treat the missing window as
   "no decisions were authorised".

### INCIDENT-9 — stop the bleeding (kill switch)

Actions, in order of blast radius: delete the Studio MCP server row → stop the bot
(revoke S-3) → remove the owner allowlist entry → stop the gateway. Any single one
of the first two stops the product from affecting the owner.

---

## 11. Release gates

A phase touching the trust boundary MUST NOT close unless:

| Gate | Check |
| --- | --- |
| G-1 | `pytest` green including every `TM-*`, `MT-*` row for that scope |
| G-2 | Secret scan clean: `urg_…`, `sk-unsloth-…`, `<bot_id>:<secret>`, `Bearer <x>` literal |
| G-3 | `grep -rn "subprocess\|os.system\|shell=True\|eval(\|exec(" src/unsloth_remote/security src/unsloth_remote/mcp` returns nothing unjustified |
| G-4 | Tool names are exactly the six; `grep -c` of the catalogue equals 6 |
| G-5 | No loopback override flag exists: `grep -rn "allow_remote_gateway\|gateway.host" src/` shows validation only, never a bypass |
| G-6 | Loopback check present for every listener (`studio.base_url`, `gateway.host`, any future FastAPI bind) |
| G-7 | `.gitignore` still covers `.env*`, `config.yaml`, `secrets/`, `*.secret`, `data/`, `logs/`, `*.db*` |
| G-8 | No secret in `config.example.yaml` or `.env.example` (placeholders only) |
| G-9 | Redaction test asserts the configured values of S-1/S-2/S-3 never appear in any log record |
| G-10 | Audit contains one row per call/decision/send and no body |

`G-3` note: `subprocess` is legitimate only inside `media/**` for FFmpeg
(MC-09) and nowhere else; a hit in `security/**` or `mcp/**` fails the gate.

---

## 12. Residual risks (see `THREAT_MODEL.md` §6)

`AR-1` same-user attacker · `AR-2` gateway token readable inside Studio ·
`AR-3` injection/phishing and the advisory nature of a Telegram approval ·
`AR-4` pattern-based redaction · `AR-5` port/availability within the same OS user ·
`AR-6` approval fatigue · `AR-7` double execution inside the replay window ·
`AR-8` audit is not tamper-evident · `AR-9` Telegram cloud retention ·
`AR-10` workspace-root file exfiltration without per-file approval (ADR-004,
narrow-root policy MC-21; enabled only after ADR-004 acceptance and C1–C6).

None of these may be weakened silently. A change that enlarges one of them
requires a change note in `docs/THREAT_MODEL.md` and orchestrator acceptance.

---

## 13. Change log

| Date | Version | Change | By |
| --- | --- | --- | --- |
| 2026-12-15 | v1.5 | P8-2 closure: §9.1 records **P8-2-B1 and P8-2-B2 CLOSED** — gateway auth/call/rotation/revocation, Telegram unknown-user/notification, media ingest/sweep/egress and workspace-ingest rows are persisted to `audit_logs` with ids/enums/digests/sizes only through the lifecycle sink; `AuditExporter` is wired into `Runtime` (start after events, optional `audit` health, drain/stop before storage close, configured redactor); failure policy documented/tested; `config.reloaded` has no producer (not applicable, not a blocker). MC-21 C4 reference updated. Evidence: `docs/progress/P8-2_SECURITY_REVIEW.md` §9, `docs/THREAT_MODEL.md` §12.6. | `security-engineer` |
| 2026-12-14 | v1.4 | P7-7d C5: added MC-21 workspace file ingress (ADR-004, read-only) — narrow-root policy, root guardrails, containment pipeline, audit without path, shared 10/min limit, hardlink wording (`st_nlink > 1` rejected; filesystems misreporting link counts, network/mapped filesystems, 8.3 short names/case aliases and concurrent write after open are the residuals), and the accepted residual AR-10 (any file under a configured root can be sent to owner Telegram without per-file approval; Telegram cloud retention under AR-9, explicitly reaffirmed accepted). Corrected MC-05 hardlink wording. No control weakened; ADR-004/INTERFACES status unchanged (documentation acceptance only). | `security-engineer` |
| 2026-12-14 | v1.3 | P8-2a/P8-2: §9.2 records the third-party logging guard (`httpx`, `httpcore`, `telegram`, `telegram.ext`, `urllib3`: no propagation, `WARNING` floor, redacted handlers/`NullHandler`, idempotent setup and close that restores state) after the live-start URL/token log incident (fix `history-redacted`); §9.1 records the P8-2 review status: tier-1 append-only `audit_logs` implemented, audit-event wiring (P8-2-B1) and tier-2 JSONL export/rotation/retention (P8-2-B2) open blockers, not accepted risks; no control weakened. Evidence: `docs/progress/P8-2_SECURITY_REVIEW.md`, `docs/THREAT_MODEL.md` §12. | `security-engineer` |
| 2026-12-12 | v1.2 | P2-1b: §1.1 records the implemented secret-file controls — owner-only ACL on Windows (SYSTEM/Administrators/owner plus owner-resolved `CREATOR OWNER`/`OWNER RIGHTS`; any other SID, NULL DACL, unmodelled ACE type or unreadable ACL → `config_secret_file_permissions`), the `GetExplicitEntriesFromAclW` inherited-ACE finding and raw-ACE walk, POSIX `mode & 0o077 == 0` plus owner check, symlink/`O_NOFOLLOW`/fd-identity/path-containment checks, SHA-256 + `hmac.compare_digest` distinctness including env-vs-file and previous-vs-current, file-only ACL scope, and the accepted risks (TOCTOU window, no `getfacl`/SELinux/AppArmor check, values as `str` in process memory, digests never exposed). No control weakened. | `security-engineer` |
| 2026-12-12 | v1.1 | P1-5 alignment (O-12/O-13): `token_id` is 12 hex chars (§1.3); artifact-id schema is `^art_[A-Za-z0-9_-]{22,40}$` (MC-04). No control weakened. | `security-engineer` |
| 2026-12-12 | v1 | Created under P1-7: secret inventory, request pipeline, token lifecycle (planned + emergency), Telegram/approval integrity, untrusted-text policy, media constraints MC-01…MC-20, audit/logging, 9 incident runbooks, 10 release gates. | `security-engineer` |
