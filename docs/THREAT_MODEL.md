# Threat Model — Unsloth Remote

Version: **v1.2** · Date: **2026-12-15** · Owner: `security-engineer` (task **P1-7**, **P8-2** closure, **P7-7d**)
Status: **closed** — P8-2 closure (2026-12-15) verified **P8-2-B1 and P8-2-B2
implemented, wired and tested**; TM-92, SR-32 and SR-33 are closed (§12.6). The
P8-2 review (2026-12-14) walked AR-1…AR-9 and the TM rows against code/tests; the
trust-boundary controls and accepted risks are reviewed in §12. AR-1…AR-9 remain
accepted by the orchestrator (2026-12-12); AR-10 (workspace-root exfiltration
without per-file approval) is accepted per §12.5. The two audit-completeness
blockers were open during the original P8-2 review and are closed in §12.6 with
evidence pointers. The original v0 analysis is retained unchanged below for
traceability.

Contract reviewed: `docs/INTERFACES.md` §3 **FROZEN-1.0 (candidate)** + ADR-003
(Proposed). Evidence base: `docs/MCP_TOOLS.md` (P1-3, referenced as **P1-3 §x**),
`docs/STUDIO_API.md` (P1-2), `docs/INTEGRATION.md` (P1-1), ADR-001, ADR-002,
`docs/REQUIREMENTS_REVISED.md`.

Companion document: **`docs/SECURITY.md`** — the normative operational rules
(what an implementer must do). This file is the *analysis*; `SECURITY.md` is the
*rulebook*. Where the two overlap, `SECURITY.md` carries the wording an
implementation is tested against.

## Verdict on P1-8 / ADR-003 (summary)

**Approve with conditions.** The contract's security shape is sound: closed
six-tool allowlist, loopback bind + peer + Host + Origin guards, dedicated
rotatable bearer token, exact-action fingerprint, guarded single-`UPDATE` state
transitions, fail-closed restart, artifact ids instead of paths, and a
static/discovery path with no I/O. ADR-003's central choice — *do not pretend the
gateway can consume a decision by execution* — is correct and is the only honest
position given that the gateway never executes anything.

Two **blockers** and four **high** findings must be closed before the contract is
frozen (`docs/INTERFACES.md` §3 is currently marked "subject to P1-7 security
review"). The exact minimal changes are listed in §5.0 and restated in the task
report to the orchestrator.

| Blockers | Why they block |
| --- | --- |
| **B-1** card text can be shorter than the fingerprinted text (§3.7.2, §3.7.4) | The owner would approve text they never saw → action substitution by truncation. Defeats exact-action binding at the human layer. |
| **B-2** no outbound secret-shape control on text sent to Telegram (§3.7.1, §3.16) | `notify_user`/`ask_user`/`send_file` publish text to a third-party cloud; an agent that quotes a credential leaks a secret off-device where it persists. |

## 0. How to read this document

**Impact** — `Critical` = owner's money/physical safety, credential compromise,
or an action the owner did not authorise; `High` = wrong or unauthorised action on
the local machine, loss of the approval channel; `Medium` = information disclosure
to a party who is already local, or degraded availability; `Low` = nuisance, audit
noise.

**Likelihood** — `High` = reachable by a local process holding a Studio API key
(the documented minimum bar for an attacker, P1-3 §2.3) or by a routine failure;
`Medium` = requires an unusual configuration or a second mistake; `Low` = requires
local code execution as the owner's OS user or physical access; `Very low` =
requires the OS user's account to be fully compromised *and* an additional
assumption to fail.

**Test ID** — the row must be demonstrable by a test. IDs `TM-nn` are the contract
matrix in `docs/INTERFACES.md` §3.19; `TM-76`…`TM-92` and `MT-nn` are **additions
requested by this document** (§9). "Proof" means the control is guaranteed by
construction and cannot regress without deleting a structural invariant.

## 1. Deployment model and assumptions

```
        Telegram cloud (third party)                Unsloth Studio (localhost)
                 ^   | outbound HTTPS long poll            ^  |
                 |   v                                      |  | MCP client
  +--------------+-------------------+          +-----------+--+-----------+
  |   telegram module (bot)           |          |  routes/mcp_servers.py   |
  |   allowlist, callbacks, cards     |          |  studio.db: headers_json |
  +--------------+-------------------+          +-----------+--------------+
                 |                                          |
     ports (in-process, no network)          bearer urg_…   |  loopback HTTP
                 |                                          v
  +--------------+------------------------------------------+--------------+
  |  gateway (127.0.0.1:8790/mcp)  6 tools, no execution, records only      |
  +--------------+------------------------------------------+--------------+
                 |                                          |
             media store (data/, ACL 0600)          audit log (append-only)
```

| ID | Assumption | If it fails |
| --- | --- | --- |
| AS-1 | Single-owner deployment: exactly one Telegram user is the owner and the approval authority. | Attribution collapses (P1-3 §7.1: no session identity). Multi-user allowlists are **not** supported; see SR-13. |
| AS-2 | The host is a personal workstation, not a shared server. Studio binds `127.0.0.1` only (`secure:false`, no Cloudflare; P1-1). | The loopback threat model in §4 AC-2 becomes AC-1, and the gateway token's blast radius grows. Requires a new review. |
| AS-3 | Studio API keys are **full access** (`/api/auth/status` → `full_access:true`) and Studio exposes ~700 paths including `/api/settings/*`, `/api/accounts`, `/api/shutdown`, `/api/sandbox`, `/api/computer-use` (`docs/STUDIO_API.md` §3.6). | If Studio ever gains a *read-only* key scope, the residual-risk calculus in AR-2 improves; nothing in this model depends on it. |
| AS-4 | The OS user account is trusted. A process running as that user can read `studio.db`, our secret file and our media root. | A compromised OS user is game over by definition; see AR-1. |
| AS-5 | Paired install: Telegram **bot** token and Studio **API key** are distinct from the **gateway** token and from each other (§3.4.1). | Reuse would make one leak a two-system compromise; SR-06 forbids it. |
| AS-6 | Studio never transmits chat/thread/session identity to a tool (P1-3 §7.1, DOCUMENTED-SOURCE). | If a future build adds context, §3.12 already reserves `ResolvedChannel`; it must stay an *explicit* argument, never inferred. |
| AS-7 | The gateway process executes **no** model-supplied action. It creates records and messages only. | If any future tool executes, this threat model is void and needs a new ADR. See RR-1. |
| AS-8 | Studio's MCP headers are stored plaintext in `studio.db` and are returned by `GET /api/mcp/servers/` to any Studio API-key holder (P1-3 §2.3, §3.4). | Cannot be fixed from our side (ADR-001 §2). This is the root of AR-2 and drives SR-04/SR-05. |

## 2. Assets

| ID | Asset | Why it matters | Where it lives | Sensitivity |
| --- | --- | --- | --- | --- |
| A-1 | Telegram bot token | Full control of the bot: read the owner's messages, send as the bot | env / secret file | **Critical** |
| A-2 | Studio API key (`sk-unsloth-…`) | Full control of Studio: chat, models, training, settings, shutdown (AS-3) | env / secret file | **Critical** |
| A-3 | Gateway token (`urg_…`) | The six communication tools against the owner's Telegram | env / secret file **and** `studio.db` (AS-8) | **High** |
| A-4 | Approval integrity | Whether "approved" means the owner authorised *this exact text* | SQLite + Telegram cards | **Critical** |
| A-5 | Owner identity and chat binding | Who may decide; where messages go | config | **High** |
| A-6 | Media artifacts | Owner's files and Studio output; may contain private data | `data/` filesystem | **High** |
| A-7 | Audit log | The only record of what was asked, decided and sent | append-only file / SQLite | **High** (integrity) |
| A-8 | Studio availability and GPU time | The owner's working session; a wedged Studio costs the whole machine | Studio process | Medium |
| A-9 | Gateway availability | If it is down, the agent cannot reach the owner at all | process/port 8790 | Medium |
| A-10 | Telegram channel integrity | The owner must be able to trust what arrives in the bot | Telegram account/chat | **High** |
| A-11 | Owner's attention | Approval and notification channel; flooding destroys its value | human | **High** |
| A-12 | Repository contents | No secret may be committed | git | **Critical** |
| A-13 | Files inside configured workspace roots (`media.workspace_roots`) | Owner's local files that may contain private data; read-only exposure to `send_workspace_file` (ADR-004) | owner filesystem | **High** |

## 3. Trust boundaries

| ID | Boundary | What crosses | Enforcement point | Failure mode if crossed |
| --- | --- | --- | --- | --- |
| TB-1 | Telegram cloud ↔ bot (outbound long poll only) | Updates (untrusted text, user ids, callback data), messages | P3: allowlist + callback validation, before routing (SR-10…SR-14) | Unknown user acts as owner |
| TB-2 | Local OS user ↔ our process | Files, env, config, port 8790 | Bind guard, peering, token, file ACLs (SR-03…SR-09) | Local process impersonates Studio or reads secrets |
| TB-3 | Studio ↔ gateway | JSON-RPC tool calls carrying model-authored text + the bearer token | §3.4 auth, §3.7 schemas, §3.16 allowlist (SR-04, SR-20) | Unbounded capability, secret leak, DoS |
| TB-4 | MCP client ↔ gateway (protocol) | `initialize`, `tools/list`, `tools/call`, session id | Static catalogue, closed tool set, body caps (SR-15, SR-19) | Discovery failure → silent channel loss |
| TB-5 | Filesystem ↔ media store | Received and produced bytes | Magic-byte MIME, generated ids, containment, no execution (`SECURITY.md` §8, MC-01…MC-20) | Path traversal, bombs, arbitrary egress |
| TB-6 | Model output ↔ tools | Model-authored `action`, `summary`, `details`, `question`, `caption`, `task_id` | Sanitisation + exact-action binding + card wording (SR-16…SR-18) | Approval farming, phishing, secret exfiltration |
| TB-7 | Human decision ↔ agent execution | `approved` / `denied` / answer | Approval record, fingerprint, windows (SR-21…SR-28) | Unauthorised or doubled execution |
| TB-8 | Owner workspace root ↔ gateway (`send_workspace_file`) | A model-supplied path string; server-opened file bytes | Server-side containment in `media.workspace_roots`, lexical/`lstat`/`realpath`/descriptor checks, magic-byte MIME, owner-chat-only egress (`SECURITY.md` MC-21) | Arbitrary file exfiltration or traversal outside the roots |

## 4. Attacker model

| ID | Attacker | Capability assumed | Reachable assets |
| --- | --- | --- | --- |
| AC-1 | Remote Telegram user | Can message the bot, send files, send arbitrary callback data | TB-1 |
| AC-2 | Local non-privileged process, **same OS user** (this includes any process holding a Studio API key, AS-8) | Read `studio.db` and our secret file, connect to `127.0.0.1:8790`, register an MCP server in Studio, run a chat with the model, call `POST /api/mcp/servers/{id}/ui-tool-call` | TB-2, TB-3, TB-5 |
| AC-3 | Local process, **different OS user** | Connect to loopback ports some services expose; cannot read our files | TB-2 |
| AC-4 | LAN / internet peer | Nothing, unless a service binds non-loopback | TB-2 |
| AC-5 | Malicious or compromised **content** the model reads (file, web page, MCP result) | Indirect prompt injection into the agent's context → drives the six tools | TB-6, TB-7 |
| AC-6 | Compromised Studio (malicious skill/plugin/update, stolen API key) | Everything Studio can do, plus the gateway token (AS-8) | TB-3 + everything |
| AC-7 | Backup / disk image / cloud-sync copy of `data/`, `secrets/`, `studio.db` | Offline read of all local secrets | A-1, A-2, A-3, A-6 |

**Explicitly out of scope** (no control claimed): a compromised OS kernel/root, a
compromised Telegram server, a compromised Python interpreter or our own supply
chain at install time (partially addressed by P8-3 dependency audit), and
physical coercion of the owner.

## 5. Threats

Column `Residual` names the accepted risk (`AR-n`) or states "must be fixed";
`—` means the contract as written is sufficient. Rows whose controls are marked
**B-n**/**H-n**/**M-n** carry a finding listed in §5.0.

### 5.0 Findings against the reviewed contract

**Verdict: approve with conditions.** Two blockers and four high findings must be
closed before `docs/INTERFACES.md` §3 leaves "subject to P1-7 security review".
Everything else is a medium/low hardening item with a named test.

| # | Sev | Finding | Contract ref | Required change (minimal) |
| --- | --- | --- | --- | --- |
| **B-1** | Blocker | `details` may be 8000 chars and `summary` 2000, but one Telegram message holds ≤ 4096. The fingerprint covers text the owner cannot see, so an agent can hide the operative part of the action after the truncation point. Exact-action binding fails at the human layer. | §3.7.2, §3.7.4, §3.16 | Define one `card_text` = fixed lines + `action` + `summary` + `details`; require `card_text` ≤ one message with an inline keyboard (≈3500 chars); overflow → `invalid_argument` naming the field; **never** truncate, split or link; assert `card_text == fingerprinted_text` in TM-76/TM-77. Tighten the schema maxima accordingly (`summary` ≤ 1200, `details` ≤ 2400). |
| **B-2** | Blocker | Nothing stops a model from putting a credential into `message`, `summary`, `details`, `question`, an option or `caption`. Telegram is a third-party cloud where it persists. §3.7.1 only *asks* for "no secrets". | §3.7.1, §3.16 | Mandatory outbound scan of every user-visible string for `urg_…`, `sk-unsloth-…`, `<bot_id>:<secret>`, private-key blocks and a configurable high-entropy guard → `invalid_argument` + audit `secret_shaped_content`; nothing is sent. Add TM-78. |
| **H-1** | High | A decided record stays **resolvable** for the whole 24 h retention, so `wait_for_approval` returns the same machine-readable `approved` hours later. The "short, decision-anchored window" applies only to `request_approval`, not to `wait_for_approval`. | §3.7.3, §3.9, ADR-003 §2 | One window, one meaning: resolvability ends at `decided_at + approval_replay_window_s` → `unknown_approval`; retention is audit-only and discloses nothing. Add TM-79. |
| **H-2** | High | The contract never says what happens to an unknown or expired `Mcp-Session-Id`. If the implementation answers `404`, Studio treats it as `Session terminated` and replays the call once (P1-3 §5.2) — a second approval request and a duplicate card. | §3.2.4, §3.3.1, §3.15 | Explicit: an unknown/expired/malformed session id is tolerated — mint a new one and process the call; `DELETE` for an unknown session → `204`; never `404` on `/mcp`. Add TM-80. |
| **H-3** | High | Rotation has only the planned path: 600 s grace keeps a leaked token valid, and O-3 forbids rotating while an approval is pending — i.e. exactly when you must. There is no emergency mode. | §3.4.3 | Add emergency revocation: `rotation_grace_s` may be `0`, old token rejected immediately, pending approvals/questions expired with `expired_reason=token_rotated`, audit `gateway.token_revoked`; document the "delete the MCP server row" variant. Add TM-81/TM-89. |
| **H-4** | High | The global 120/min limit, the 16-session cap and the 32-request cap all sit in front of `initialize`/`tools/list`. A local process holding the token can exhaust them, discovery fails, Studio cools off for 60 s and the agent silently loses all six tools. | §3.2.4, §3.5, §3.13 | Exempt `initialize`/`tools/list` from the global limit; never `429` them; evict the least-recently-used idle session instead of refusing `initialize`. Add TM-82. |
| **M-1** | Medium | `approval_replay_window_s` default 900 s. The lost-response case needs seconds, not 15 minutes; 900 s triples the double-execution window for no recovery benefit. | §3.17, ADR-003 §3 | Default **300 s** (validation 0–3600). ADR-003 change note. |
| **M-2** | Medium | No cap on approval cards per hour. Ten cards a minute is within limits and destroys the value of the channel (AR-6). | §3.5, §3.13 | `gateway.approval_cards_per_hour` default 30 → `rate_limited` + audit. Add TM-83. |
| **M-3** | Medium | `send_file` verifies the digest but the contract does not require hash and upload to use the **same descriptor**, leaving a swap window. The id-entropy half is **closed by O-13** (`{22,40}` is now frozen). | §3.6.2, §3.7.5 | Remaining: open once → identity check → re-hash → upload on the same descriptor. Add TM-88. |
| **M-4** | Medium | "Peer address is loopback" is under-specified. `ipaddress` handles IPv4-mapped addresses differently across versions, so `::ffff:127.0.0.1` may be reported as **not** loopback — a dual-stack listener then silently rejects legitimate peers, and a naive rewrite accepts anything. | §3.4.2 | Bind the IPv4 literal only; normalise IPv4-mapped IPv6 to IPv4 **before** the loopback test; never rely on `is_loopback()` alone; explicit test in both directions. Add TM-84. |
| **M-5** | Medium | §3.3.3 requires zero storage I/O on discovery, §3.16 requires an audit row per request. Both cannot hold if discovery is audited synchronously. | §3.3.3, §3.16 | State that `initialize`/`tools/list` are audited asynchronously via the event bus (bounded queue), never on the request path. Add TM-85. |
| **M-6** | Medium | `_meta.ui.visibility: ["model"]` is INFERRED (P1-3 §4.5). If it fails open, any Studio API-key holder can invoke the six tools without a model — a scriptable phishing path. | §3.3.3, TM-75 | Keep the declaration; make TM-75 (`ui-tool-call` → `403`) a P7-4 release gate, and note in §3.4.4 that the blast radius includes scripted `ask_user`. |
| **M-7** | Medium | Sentinel neutralisation (`__MCP_UI__:` / `__MCP_IMAGES__`) is specified for `notify_user` only, but `reason`, `answer.text` and the echoed `caption` also flow into results. | §3.6.1(7), §3.7.3, §3.7.4 | Apply the neutralisation to **every** untrusted string before it enters a result. Add TM-86. |
| **M-8** | Medium | The contract does not require the card to say that a Telegram approval is advisory and does not bind Studio's own tool execution. Owners will assume it does. | §3.7.2, §3.16 | Freeze the §4.4 card wording of `SECURITY.md` (attribution + scope sentence). |
| **M-9** | Medium | Audit fields omit `decided_by`, and the contract does not require append-only/rotation/retention or an auth-failure row with the presented `token_id`. | §3.16 | Add those fields and rules (SR-32/SR-33). Add TM-92. |
| **M-10** | Medium | `answer.text` has no maximum length in the result contract. | §3.7.4 | Cap at 4000 chars, sanitised, quoted as data. |
| **L-1** | Low | `/healthz` is unauthenticated and discloses the gateway version. | §3.2.3 | Accepted; keep it to `status`/`version`/`uptime_s`/`tools` and apply the peer guard. |
| **L-2** | Low | Two-token comparison can be written as `a == t or b == t`, which short-circuits and leaks a byte. | §3.4.1 | `hmac.compare_digest(a, t) or hmac.compare_digest(b, t)` — but **both** calls must be evaluated before the boolean is combined (no short-circuit). |
| **L-3** | Low | `token_id` derivation was 32 bits, so ids could collide across a long history. | §3.4.1 | **Closed by O-12**: §3.4.1 freezes 12 hex chars (48 bits); collision risk is negligible. Kept for traceability. |
| **L-4** | Low | No rule about `parse_mode`/link previews, so a model-supplied URL in an approval could render as a link. | §3.7, §3.16 | Never set `parse_mode`; `disable_web_page_preview`; no clickable links inside approval cards. |
| **L-5** | Low | `risk` is model-supplied but reads as an assessment. | §3.7.2 | Render as "agent-declared"; it must never reduce friction or auto-approve (RR-4). |
| **L-6** | Low | N callers can join one `pending` approval and all receive the same `approved`. | §3.7.2 | Cap joiners per approval (e.g. 8); audit the join count. |
| **L-7** | Low | No `Content-Type` check; no rule for HTTP/1.0 without `Host`. | §3.3.1 | Require `application/json` on `POST /mcp`; missing `Host` → `403`. |

### 5.1 Telegram identity and callbacks (TB-1)

| ID | Threat / vector | Impact | L | Controls | Residual | Test |
| --- | --- | --- | --- | --- | --- | --- |
| T-01 | Unknown Telegram user sends a command or a file | High | High | Allowlist membership checked **before** routing; non-member gets one minimal refusal and an audit row; no Studio call, no media download, no model tokens spent (SR-10) | Refusal text exists at all (proves a bot is listening on that username); accepted | TM-90 (new) |
| T-02 | Unknown user sends a hand-crafted callback with a guessed `apr_` id | Critical | Very low | Callback accepted only if `chat_id == owner_chat_id` **and** `from.id == owner_user_id` **and** the `approval_id` resolves **and** the card's `telegram_message_id` matches (SR-11); 64-bit ids | None known | TM-40 (exists) + TM-91 |
| T-03 | Old card re-tapped after the decision (replay) | High | Medium | Guarded `UPDATE … WHERE state='pending' AND expires_at > now`; `rowcount=0` → UI acknowledges, no state change, one audit row (SR-23) | None known | TM-34 |
| T-04 | An allowlisted **non-owner** user decides | Critical | Medium (only if AS-1 is violated) | `decided_by` must equal `telegram.owner_user_id`; router rejects others with `forbidden_actor` (SR-12) | A multi-user allowlist silently makes non-owners second-class; unsupported → SR-13 | TM-40 |
| T-05 | Callback for an expired/undeliverable record tries to revive it | Critical | Low | No code path transitions `expired`/`closed` → `pending`; callback answers "this approval is closed" and audit-logs it (SR-24) | — | TM-35, TM-87 |
| T-06 | Forwarded or screenshotted card used to decide | High | Very low | Telegram forwards drop inline keyboards; ids are not secrets but deciding still requires owner identity + chat binding | None known | TM-40 |
| T-07 | **Crash between "card sent" and "message id committed"** leaves a live card for a record that will be expired on load | High (owner believes they approved; nothing was approved) | Medium | Send → capture `telegram_message_id` → commit; on commit failure, best-effort edit/delete the card; a callback for `expired` + `card_state='failed'` must answer "nothing was approved" explicitly (SR-25) | One commit wide; the wording makes the failure safe for the human | TM-87 (new) |

### 5.2 Gateway authentication and reachability (TB-2, TB-3)

| ID | Threat / vector | Impact | L | Controls | Residual | Test |
| --- | --- | --- | --- | --- | --- | --- |
| T-08 | Gateway token read from `studio.db` or `GET /api/mcp/servers/` by a Studio API-key holder or a same-user process | High | **High** (documented, P1-3 §2.3) | Dedicated audience, loopback-only reachability, closed tool allowlist, per-tool rate limits, per-call audit, rotation, **no secret in any result**. Blast radius: messages, questions, approval requests and artifact re-sends **to the owner only** — plus the phishing/approval-farming consequence in T-19/T-20 | **AR-2 accepted**; the token is a "message the owner" capability for any local full-access Studio key holder | TM-05, TM-69, TM-75 |
| T-09 | Gateway token leaked through a log, traceback, `/healthz` or an error body | High | Medium | Token never logged (only `token_id = sha256(token)[:12]`); redaction of `urg_`, `sk-unsloth-`, bot-token shape, `Bearer <x>` at every level; error policy forbids exception text (§3.14.2); `/healthz` has no token and no counts | Redaction is regex-based; a *novel* secret format can slip through → AR-4 | TM-68, TM-67 |
| T-10 | Gateway token leaked through the Studio MCP server JSON being exported, pasted into a chat/issue, or committed | High | Medium | `SECURITY.md` §3.5: never paste/commit the server JSON unredacted; repo secret scan before every release (SR-08) | Human behaviour | scan |
| T-11 | A local process binds `127.0.0.1:8790` **before** us and answers Studio as the gateway (impersonation of the notification channel to the owner) | High | Low | Fixed port + **refuse to start** if taken (`GatewayBindError`, no fallback); `/healthz` and audit make a wrong process visible; the real owner can verify the process/port | A same-user attacker can bind first; the owner sees *a* card either way → AR-5 | TM-07 |
| T-12 | Gateway configured to bind non-loopback (mistake or "convenience" flag) | Critical | Low | Config validation refuses a non-loopback `gateway.host`; **no override flag exists** (unlike `studio.base_url`); adding one requires an ADR (SR-03) | None (this is a hard refusal) | TM-06 |
| T-13 | Browser-driven request via DNS rebinding or a malicious local page POSTs to the gateway | High | Low | Peer must be loopback; `Host` must be `127.0.0.1:<port>` / `localhost:<port>`; **any** `Origin` header → `403` (SR-03) | A local native process still passes — that is AC-2 | TM-04, TM-05 |
| T-14 | Token brute force or a detail oracle that distinguishes "no token", "wrong token", "retired token" | High | Very low | `hmac.compare_digest`, 47-char CSPRNG token, identical `401` body, `WWW-Authenticate: Bearer`, no timing/path distinction (SR-04) | — | TM-01, TM-02 |
| T-15 | IPv4-mapped IPv6 peer (`::ffff:a.b.c.d`) passes or fails the loopback test incorrectly | High | Low | Bind the IPv4 literal only; normalise a mapped peer before the loopback test and test both directions (SR-03, TM-84) | Depends on the ASGI server's peer representation | TM-84 (new) |
| T-16 | Discovery is starved (session cap / global rate limit) so Studio's 8 s probe fails → 60 s cool-off → the agent silently loses all six tools | Medium (loss of the channel, A-9/A-10) | Medium | `initialize`/`tools/list` served from a static catalogue, exempt from the global rate limit, never `429`-ed by the session cap (LRU evict instead); no storage/network I/O on that path (SR-15) | A local process can still hold the port or the machine's CPU → AR-5 | TM-17, TM-18, TM-82 (new) |
| T-17 | Notification/approval storm from a looping agent exhausts Telegram's rate limits and the owner's attention | High (A-11) | Medium | Per-tool + global limits; `rate_limited` is explicit, never a silent drop; hourly card cap; no auto-approve (SR-29) | The owner must still read; fatigue is the residual → AR-6 | TM-25, TM-44, TM-83 (new) |
| T-18 | Slowloris / connection exhaustion / oversized body against the loopback listener | Medium | Low | 256 KiB body cap → `413` (not a socket reset); connect+read timeouts; bounded concurrent requests; bounded sessions (SR-19) | Local-only; a same-user attacker can always kill the port | TM-12, TM-16 |

### 5.3 Approvals and decisions (TB-7)

| ID | Threat / vector | Impact | L | Controls | Residual | Test |
| --- | --- | --- | --- | --- | --- | --- |
| T-19 | Prompt-injected agent calls `ask_user`/`notify_user` with attacker text to **phish the owner** (e.g. "reply with your API key to finish") | Critical (credential disclosure by the human) | Medium | Cards are structurally attributed ("Studio agent request"); a fixed line states the gateway never executes anything and never needs credentials; free-text answers are data; outbound secret-shape scan blocks echoing secrets; no markup, no link previews (SR-16, SR-17, B-2) | A determined injection can still ask a *plausible* question (AR-3) | TM-76, TM-78 |
| T-20 | Approval **farming**: attacker text gets the owner to approve something plausible on Telegram, which then primes them to accept a *different* Studio-side card (the Telegram approval does not bind Studio's tool execution) | Critical | Medium | Card text is the *only* authorised text; card says "this approval covers only the text above; Studio may ask separately"; `details` must be fully displayed (B-1); no blanket approval (SR-18, SR-21) | **AR-3 accepted**: our approval is advisory to the human, not a control over Studio | TM-37, TM-39, TM-76 |
| T-21 | **Action substitution by truncation**: `details` ≤ 8000 chars but a Telegram card holds ≤ 4096, so the fingerprinted text is not fully shown | Critical | **High** (structural) | **B-1 (blocker)**: one card budget; overflow → `invalid_argument`; fingerprint covers exactly the displayed text (SR-16) | — (must be fixed) | TM-76 (new) |
| T-22 | Approval **replay** inside the replay window: agent re-issues the identical request and acts twice | High | Medium | Fingerprint dedupe → same record, `replay: true`, `delivery: "repeat"`, explicit warning text; short, decision-anchored window; `delivery_count` audited (SR-22) | A misbehaving agent can still execute twice inside the window → AR-7 (bounded) | TM-36, TM-37, TM-39 |
| T-23 | **Standing authorisation**: a decided record stays resolvable by `wait_for_approval` for the 24 h retention, so the same machine-readable `approved` is returned hours later | Critical | High | **H-1 (must fix)**: resolvability bounded by `decided_at + approval_replay_window_s`, then `unknown_approval`; retention exists for audit only (SR-22) | After the fix, the window is the only grant lifetime | TM-79 (new) |
| T-24 | Approval bound to a *different* action (fingerprint excludes something material) | Critical | Low | Fingerprint covers `action`+`summary`+`details`+`risk` after sanitisation, canonical JSON; excludes only retry mechanics (`timeout_s`, `task_id`, session); `additionalProperties:false` (SR-21) | Nothing excluded is user-visible authorisation | TM-38 |
| T-25 | Expired approval accepted; clock skew abused; record resurrected after restart | Critical | Low | Expiry is server-side and monotonic; `expires_at <= now` closed on load; guarded UPDATE includes `expires_at > now`; ±2 s skew tolerance with ≥5 s budgets (SR-24) | — | TM-35, TM-41 |
| T-26 | Two simultaneous taps / double click decides twice | High | Medium | Single conditional UPDATE; `rowcount` is the only authority; second tap acknowledged and discarded (SR-23) | — | TM-34 |
| T-27 | Duplicate card or duplicate decision after a gateway restart or a Studio `404`-replay | High | Medium | `telegram_message_id` stored, cards never re-sent; unknown/expired `Mcp-Session-Id` must **never** `404` (would trigger Studio's one replay) → **H-2**; fingerprint dedupe absorbs the rest (SR-26) | — | TM-41, TM-80 (new) |
| T-28 | Agent tries to approve on the owner's behalf, or to widen its own authority | Critical | Low | The gateway exposes no approval-granting input; `decided_by` comes only from a Telegram callback; `tools/list` is a static constant; no tool registers tools, models or permissions (SR-20) | — | TM-08, TM-40, TM-65 |

### 5.4 Files, artifacts and media (TB-5)

| ID | Threat / vector | Impact | L | Controls | Residual | Test |
| --- | --- | --- | --- | --- | --- | --- |
| T-29 | `send_file` sends an arbitrary file (path, glob, URL, gallery id) | Critical | Low | Only `artifact_id` is accepted (`^art_[A-Za-z0-9_-]{22,40}$`, ≥128 bits); resolution through the owner-scoped store; no path in the port signature; `artifact_missing` otherwise (SR-30) | The model may send any artifact **the owner already stored**; bounded by T-30 and by the owner chat being the only recipient | TM-55, TM-56 |
| T-30 | Artifact id guessing or enumeration | High | Low | Ids ≥128-bit CSPRNG, schema `^art_[A-Za-z0-9_-]{22,40}$` (`SECURITY.md` MC-04); owner-scoped lookup; per-tool rate limit; audit | Id-entropy part of M-3 closed by the frozen 22-char minimum; the descriptor/TOCTOU part remains open (T-32) | TM-55 |
| T-31 | Path traversal / absolute path / drive letter / ADS / UNC in a *received* filename | Critical | High | Names are metadata only; storage name is generated from the id + detected type; `realpath` containment; no-follow open; reject `..`, `/`, `\`, `:`, trailing dots, Windows reserved names (MC-04, MC-05) | — | MT-05, MT-06 |
| T-32 | Symlink or TOCTOU swap: the file is replaced between hash check and upload | High | Low | Open once, verify identity (`st_dev`/`st_ino`, no symlink), re-check size and re-hash **on the same descriptor** used for the upload (MC-05, MC-07) | — | TM-88 (new), MT-09 |
| T-33 | Malicious MIME: an executable or HTML/SVG disguised as `.jpg`, or a polyglot | Critical | Medium | Magic-byte detection is authoritative; extension and Telegram `mime_type` are untrusted metadata; allowlist only; executables/scripts/HTML/SVG refused (MC-02, MC-03) | A valid image with a valid PDF appended is accepted as an image and never opened by us | MT-03, MT-04 |
| T-34 | Oversized download/upload, or Telegram accepting a size we then choke on | Medium | High | Pre-check `file.size` before download; configurable caps; egress re-check at `send_file`; runtime verification of Telegram limits at P5-8 (MC-01) | — | TM-57, MT-02 |
| T-35 | ZIP bomb / nested archive / archive path traversal / encrypted entry | High | Medium | Never auto-extract; central-directory limits (entries, total uncompressed, ratio, depth); reject traversal names, symlink/device entries, encrypted entries; classification only (MC-08) | Extraction, if ever added, needs its own review | MT-10…MT-13 |
| T-36 | Decompression bomb image (small file, enormous pixel buffer) | Medium | Medium | Pixel cap before decode; `DecompressionBombError` treated as a rejection (MC-18) | — | MT-14 |
| T-37 | Received file executed (`subprocess`, shell interpolation, Python import) | Critical | Low | Nothing received is ever executed; FFmpeg only via explicit argv, no shell, `-nostdin`, bounded duration; no `eval`/`exec`/`pickle`/`yaml.load` on media (MC-09) | — | MT-15 |
| T-38 | Secret or personal data left in artifact metadata / SQLite | High | Medium | Metadata carries ids, digests, sizes, detected type, sanitised display name only; no bodies, no binary blobs, no secrets (MC-10) | The *content* is the owner's own file; that is intended | MT-17 |

### 5.5 Secret hygiene, audit, and the environment (TB-2, A-7, A-12)

| ID | Threat / vector | Impact | L | Controls | Residual | Test |
| --- | --- | --- | --- | --- | --- | --- |
| T-39 | Secret committed to git (`.env`, `config.yaml`, a test fixture, a pasted header) | Critical | Medium | `.gitignore` covers `.env*`, `config.yaml`, `secrets/`, `*.secret`, `data/`, `logs/`, `*.db*`; secrets exist only in env/secret file; secret scan before every release (SR-08) | A human can force-add; the scan is the backstop | scan |
| T-40 | Secret in an error message or a tool result the model then repeats to the owner | High | Medium | Error policy: fixed vocabulary, ≤300 chars, no path/token/SQL/traceback; `isError` only when nothing was delivered (SR-31) | — | TM-67 |
| T-41 | Message bodies written to logs at INFO, or a full body in SQLite | High | Medium | Bodies forbidden at INFO; `gateway.log_message_bodies` default false and DEBUG-only with a cap; audit stores an args **digest**, not the args (SR-32) | A DEBUG session can capture a body → AR-4 | TM-68 |
| T-42 | Audit log tampering / deletion hides what was asked, decided or sent | High | Low | Append-only writer (no UPDATE/DELETE path in code), daily rotation, owner-only ACL, retention ≥ 30 d, `fsync` on rotation (SR-33) | A same-user attacker can edit files (AC-2) → AR-8 | TM-92 (new) |
| T-43 | Studio compromise (malicious skill/plugin/update, or a stolen API key) drives the gateway | Critical | Medium | The gateway is a *bounded* capability: six tools, owner-only target, rate limits, artifact ids only, no execution. It cannot escalate to shell/files/model/training (SR-20) | The attacker already holds Studio; they can also use the owner as an oracle → AR-2/AR-3 | TM-65, TM-75 |
| T-44 | Our own process grows a dangerous capability later (shell, file read/write, model/training control) "just for convenience" | Critical | Low | The tool set is closed by contract; a new tool requires a new ADR; a `grep`-based release check asserts exactly six tool names and no `subprocess` in `mcp/**` (SR-20, SR-34) | — | review (P8-2) |
| T-45 | `data/`, `logs/` or `secrets/` copied by a backup, disk image, or cloud-sync folder | Critical | Medium | Owner-only ACLs; documented "do not sync the data directory"; backup guidance excludes `secrets/`; rotation on any suspected copy (SR-35) | Physical/offline access → AR-1 | ops |
| T-46 | Telegram's own cloud retains notification and card content indefinitely | High (A-6, A-10) | High | Never put secrets, file contents or long extracts in cards; body caps; secret-shape scan; documented retention reality (SR-17) | **AR-9 accepted** | TM-78 |
| T-47 | Prompt-injected model/agent or gateway-token holder calls `send_workspace_file` to send any readable regular file inside a configured workspace root to the owner's Telegram, without a per-file approval card | High (A-6, A-13; third-party cloud) | Medium | Server-side containment only in owner-configured `media.workspace_roots`; read-only, no write/delete/list/glob/URL; regular files only, no traversal/links/hardlinks; one descriptor; magic-byte MIME, size/quota caps; model never receives bytes; recipient always the owner's private chat; shared 10/min rate limit + global 120/min; dedupe; audit with `artifact_id`/`sha256`/`size_bytes`/`args_digest` and no path; narrow default sandbox; protected-path/ancestor rejection; ≤16 roots; `workspace_roots: []` kill switch (`SECURITY.md` MC-21) | **AR-10 accepted** (no per-file approval by default); file lands in Telegram cloud/device history under **AR-9** (explicitly accepted) | TM-93, TM-95 |
| T-48 | Owner configures a broad or dangerous workspace root (drive root, home, ancestor of Studio state/temp, shared/system dir, or a folder holding unrelated secrets) exposing sensitive files to `send_workspace_file` | High (A-13, A-2) | Medium | Config validation rejects filesystem/drive root, home itself, ancestors of home / `~/.unsloth` / `~/.unsloth/studio` / system temp and shared/public/system dirs (C1), protected-path overlap (`data_dir`, `secrets_dir`, `log_dir`, secret file, audit dir, config file), >16 roots, lexical bad forms; errors never echo the path; roots never logged; not hot-reloadable; `SECURITY.md` MC-21 narrow-root policy | A *valid but broad* owner root remains owner responsibility (**AR-10**); no tool can reach files outside the roots | TM-94 |
| T-49 | Workspace path escape: traversal, `..`/`.. `, absolute/relative confusion, symlink/junction root or component, hardlink, ADS/UNC/device/drive-relative form, Windows 8.3 short name | Critical (arbitrary file read) | Low | Lexical validation with zero filesystem access; usable-root check (exists, directory, not symlink/junction/reparse; C2); component `lstat`; `realpath` + `commonpath` containment; `O_NOFOLLOW`; descriptor `(st_dev, st_ino)` match; hardlink rejection `st_nlink > 1` on `lstat` and `fstat`; regular-file-only; zero filesystem access on schema failure (SR-41) | Filesystems that misreport link counts (`st_nlink`), network/mapped filesystems (`st_dev`/`st_ino` semantics), Windows 8.3 short names/case-insensitive aliases, concurrent write after open (hash/size describe the bytes actually read) — hardlink wording corrected under C5/C7 | TM-93, TM-96 |
| T-50 | Workspace path, filename or file bytes leak through tool results, errors, logs, SQLite, events or audit rows | Medium (A-6) | Medium | Fixed error/`next_action` sentences ≤300 chars with no path/body; success result carries only `artifact_id`/`sha256`/`size_bytes`/`kind`/status; logs only `artifact_id`/size/detected type; audit `args_digest` + optional `artifact_id`/`sha256`/`size_bytes` and no path/filename/bytes; caption secret-scanned before ingestion (SR-42) | None once C4 audit wiring lands; C4/P8-2-B1 are blockers before enablement, not accepted risks | TM-95 |
| T-51 | Memory amplification: whole-file-in-memory read of up to 50 MiB per concurrent `send_workspace_file` call | Medium (availability, A-8) | Medium | Effective cap `min(media.max_upload_bytes, gateway.max_artifact_bytes, Telegram bot upload limit)` ≤ 50 MiB; oversize refused pre-open/while streaming and before any stored artifact; shared 10/min bucket + global 120/min | **C6 tracked** (concurrency bound or documented accepted residual required before enabling the tool; not accepted yet) | TM-93 |

## 6. Accepted risks (require orchestrator acceptance)

**Orchestrator decision (2026-12-12):** AR-1…AR-9 are **accepted as documented**.
P1-8/ADR-003 are **accepted** after B-1, B-2, H-1…H-4, M-1…M-10 and L-6 were
applied in `docs/INTERFACES.md` v1.2 and ADR-003. The revisit points and phase
owners in the table remain binding. Risks RR-1…RR-5 are refused and must not be
reintroduced.

**P7-7d C5 direction (2026-12-14):** **AR-10** (workspace-root exfiltration
without per-file approval, ADR-004) is accepted under the narrow-root policy of
`SECURITY.md` MC-21; **AR-9** (Telegram cloud/device retention) is explicitly
reaffirmed accepted and applies to files sent by `send_workspace_file`. ADR-004
and `INTERFACES.md` v1.1 status is unchanged; C3/C4/C6 remain binding before the
tool is enabled.

| ID | Risk | Why we accept it | Compensating controls | Owner of the acceptance | Revisit |
| --- | --- | --- | --- | --- | --- |
| **AR-1** | A process/attacker running as the owner's OS user can read every secret and impersonate everything. | No local-only design can defend against code running as the same user without an OS-level boundary the product does not own (AS-4). | Loopback-only, dedicated audiences, ACLs, rotation, audit. | orchestrator | if a service/VM split is introduced |
| **AR-2** | The gateway token is readable inside Studio (`studio.db`, `GET /api/mcp/servers/`) by any Studio API-key holder (P1-3 §2.3/§3.4). | Cannot be fixed without modifying Studio (ADR-001 §2). The exposure is bounded: six communication tools, owner-only target, no execution, no secret returned. | Dedicated `urg_` token, rotation + emergency revocation (H-3), per-call audit with `token_id`, rate limits, closed tool set, artifact-id-only egress. | orchestrator (ADR-002 already accepted the direction) | every Studio upgrade |
| **AR-3** | A Studio agent (including a prompt-injected one) can ask the owner a plausible question or request a plausible approval. The Telegram approval does **not** bind Studio's own tool execution. | The gateway cannot evaluate intent and cannot see what Studio will execute; ADR-002 §4 explicitly places execution outside the gateway. | Structural card wording ("Studio agent request"; "covers only this text"; "Studio may ask separately"); fully displayed fingerprinted text; no markup; secret-shape scan; rate/fatigue caps; audit. | orchestrator | Phase 8 |
| **AR-4** | Redaction and secret-shape detection are pattern-based and can miss novel formats; a DEBUG session can capture a message body. | Enumerating every secret format is impossible; DEBUG is opt-in and off by default. | Three concrete patterns + generic `Bearer` masking; bodies off at INFO; no body in audit; secret scan in CI/release. | orchestrator | Phase 8 |
| **AR-5** | A same-user process can bind `127.0.0.1:8790` first, or kill/hold our port, hijacking or blocking the notification channel. | Port ownership cannot be authenticated without OS support; AS-4. | Refuse-to-start on bind failure (never fall back to another port); `/healthz` and audit expose the wrong process; rotation and log review. | orchestrator | if a service install is added |
| **AR-6** | Approval/notification fatigue: an agent that produces many correct-but-noisy cards trains the owner to tap without reading. | The gateway can bound volume but not attention. | Per-tool + global limits, hourly card cap, explicit `rate_limited`, `dedupe_key`, no auto-approve, risk shown as agent-declared. | orchestrator | Phase 7 acceptance |
| **AR-7** | Double execution inside the approval replay window (≤ `approval_replay_window_s`), and re-read of the same decision inside the same window. | The gateway cannot observe execution (ADR-003 §"the gateway never executes the action"), so "consumed by execution" is unimplementable. The alternative — strict consumption — loses a decision on any dropped response (ADR-003 alternatives). | Short decision-anchored window (recommend 300 s default, H/M-1), `replay`/`delivery` flags in every result, explicit "do not act twice" text, `delivery_count` in audit, single card per fingerprint. | orchestrator | Phase 7 (`TM-37`) |
| **AR-8** | The audit log is a plain file: a same-user attacker can edit or delete it. | Tamper-evident logging needs an external anchor (another host or a TPM) the product does not require. | Append-only writer, rotation with `fsync`, owner-only ACL, retained ≥ 30 d, structured rows. | orchestrator | Phase 8 |
| **AR-9** | Everything sent to Telegram is retained by Telegram's cloud and by the owner's devices. | Telegram is the product's transport by requirement; E2E-secret chats are not available to bots. | No secrets/file contents/extracts in cards, body caps, secret-shape scan, retention note in `SECURITY.md`. | orchestrator | Phase 8 |
| **AR-10** | Any regular file under a configured workspace root can be sent to the owner's Telegram **without per-file approval**, regardless of which Studio agent/session generated it; a prompt-injected model or gateway-token holder with tool access can exfiltrate any readable file inside those roots, where Telegram's cloud and devices retain it (AR-9). | The tool is read-only, owner-configured, server-contained and owner-chat-only; per-file approval would recreate the approval fatigue ADR-002 removed, and the owner controls exposure through the roots (ADR-004, P7-7c/P7-7d C5). | Narrow dedicated root(s), default narrow sandbox, protected-path overlap and dangerous-ancestor rejection (C1), max 16 roots, owner-only config, read-only/no traversal/links/hardlinks, shared 10/min rate limit, caption secret scan, audit with `artifact_id`/`sha256`/`size_bytes`/`args_digest` and no path (C4), `workspace_roots: []` kill switch; Telegram retention under AR-9. | orchestrator direction 2026-12-14 (P7-7d C5) | before enabling `send_workspace_file` (P7-8/P7-9) and on any change to roots or the approval model |

## 7. Risks refused (must not be accepted)

| ID | Refused position | Why |
| --- | --- | --- |
| RR-1 | "Add a small shell/file tool to the gateway, it is only loopback." | ADR-002 §8, AGENTS.md rule 3. The entire blast-radius argument in AR-2 collapses the moment the tool set can execute or read paths. |
| RR-2 | "Approve-all / remember-this-decision / always-allow." | ADR-002 §4, P1-3 §8.4. A blanket approval makes every other control cosmetic. |
| RR-3 | "Bind the gateway to `0.0.0.0` so I can use it from my phone directly." | Requirement "no inbound public ports"; ADR-001 §5. Telegram long polling is the remote path. |
| RR-4 | "Skip the card and auto-approve low-risk actions." | The `risk` field is model-supplied and therefore untrusted (`SECURITY.md` §7). |
| RR-5 | "Reuse the Studio API key as the gateway token to simplify setup." | AS-5/SR-06: one leak would cross both audiences, and the Studio key is *already* the more exposed of the two. |

## 8. Security requirements to freeze (P1-5) and to test (P2/P3/P4/P5/P7)

Normative wording lives in `docs/SECURITY.md`; this table is the traceability
index. `MUST` items are release gates.

| ID | Requirement | Freeze in | Test in | Level |
| --- | --- | --- | --- | --- |
| SR-01 | Gateway binds `127.0.0.1` only; a non-loopback host is a startup error with **no** override flag. | P1-5 | P4-10 TM-06 | MUST |
| SR-02 | Peer, `Host` and `Origin` guards run before body parsing; any failure → `403`, no processing, audit. | P1-5 | TM-04/TM-05/TM-84 | MUST |
| SR-03 | Peer check normalises IPv4-mapped IPv6; only `127.0.0.0/8` and `::1` are accepted; `0.0.0.0` bind is impossible. | P1-5 | TM-84 | MUST |
| SR-04 | One constant-time token comparison per request covering current + previous generation, no short-circuit, identical `401`. | P1-5 | TM-01/TM-02/TM-69 | MUST |
| SR-05 | Token rotation = planned (grace ≤ 600 s) **and** emergency (grace 0, pending approvals expired). Both audited by `token_id` only. | P1-5 | TM-69/TM-81 | MUST |
| SR-06 | Four distinct secrets (Studio key, gateway token, Telegram bot token, secret-file key if any); no reuse; startup refuses a shared value. | P1-5 | P2-1 unit | MUST |
| SR-07 | Secrets only from env or a permission-restricted secret file; never from YAML, never in a tool result, never in `/healthz`. | P1-5 | P2-1 | MUST |
| SR-08 | Repository secret scan (three shapes + generic bearer) blocks a release; `.gitignore` covers secrets and data. | P1-5 | P8-3 | MUST |
| SR-09 | Secret file and `data/` ACL is owner-only on Windows (`icacls` inheritance removal) and Linux (`0600`, `0700`). | P1-5 | P2-1/P8-4 | MUST |
| SR-10 | Unknown Telegram user → no routing, one minimal refusal, one audit row. | P1-5 | P3-6 TM-90 | MUST |
| SR-11 | Callback accepted only for owner `chat_id` + owner `user_id` + resolvable `approval_id` + matching `telegram_message_id`; answered once, idempotent. | P1-5 | P3-6 TM-02/TM-91 | MUST |
| SR-12 | Only the owner user id may decide or answer; every other actor → `forbidden_actor` + audit. | P1-5 | TM-40 | MUST |
| SR-13 | Multi-user allowlists are refused or explicitly unsupported for approvals (no attribution channel). | P1-5 | P2-1/P3-6 | MUST |
| SR-14 | Received Telegram files are untrusted input: magic-byte sniffed, size pre-checked, downloaded to temp, never executed. | P1-5 | P5-9 | MUST |
| SR-15 | `initialize`/`tools/list` are served from a constant catalogue: no DB, no network, no filesystem, no lock held by a blocked call, no rate limit, no session-cap rejection; target < 1 s, p99 ≤ 50 ms. | P1-5 | TM-17/TM-18/TM-82 | MUST |
| SR-16 | Approval/question cards display **exactly** the fingerprinted text; overflow is `invalid_argument`, never truncation. | P1-5 | TM-76/TM-77 | MUST |
| SR-17 | Outbound text to Telegram is plain text (no `parse_mode`), no link previews, secret-shape scanned, length-capped; `__MCP_UI__`/`__MCP_IMAGES__` neutralised on every untrusted path. | P1-5 | TM-27/TM-78/TM-86 | MUST |
| SR-18 | Approval cards carry a fixed attribution + scope sentence and never request credentials; no "approve all"/"remember"/"always allow" wording. | P1-5 | TM-76 | MUST |
| SR-19 | Body ≤ 256 KiB → `413`; bounded sessions/requests; connect/read timeouts; over-cap → `429` with `Retry-After`. | P1-5 | TM-12/TM-16 | MUST |
| SR-20 | Exactly six tools; no shell, no path, no model/training control; unknown tool → `-32602`; adding a tool requires an ADR. | P1-5 | TM-08/TM-65 | MUST |
| SR-21 | `action_fingerprint = sha256(canonical_json(action, summary, details, risk))` over post-sanitisation values; `additionalProperties:false`. | P1-5 | TM-38/TM-39 | MUST |
| SR-22 | One window, one meaning: a decision is resolvable until `decided_at + approval_replay_window_s` only; retention is audit-only. | P1-5 | TM-32/TM-79 | MUST |
| SR-23 | Every state transition is one guarded `UPDATE`; `rowcount` is the only authority; no read-then-write. | P1-5 | TM-34 | MUST |
| SR-24 | Expiry is monotonic and survives restart; no path from `expired`/`closed` to `pending`. | P1-5 | TM-35/TM-41 | MUST |
| SR-25 | Card delivery is fail-closed and two-phase: send → capture id → commit; a failure expires the record and an undeliverable card can never be answered. | P1-5 | TM-42/TM-87 | MUST |
| SR-26 | Unknown/expired `Mcp-Session-Id` is never answered `404`; `DELETE` of an unknown session is `204`. | P1-5 | TM-80 | MUST |
| SR-27 | Pending records survive a restart: reloaded, cards never re-sent, expired closed on load. | P1-5 | TM-41 | MUST |
| SR-28 | Bounded state: `max_pending_*`, `max_concurrent_waits`, hourly card cap; over cap → explicit error with `retry_after_s`, never a silent queue. | P1-5 | TM-44/TM-83 | MUST |
| SR-29 | Per-tool + global rate limits are enforced and reported as `rate_limited`; no silent drop. | P1-5 | TM-25 | MUST |
| SR-30 | `send_file` accepts only an artifact id; resolution is owner-scoped, containment-checked, no symlink, hash re-verified on the uploaded descriptor. | P1-5 | TM-55/TM-56/TM-88 | MUST |
| SR-31 | Error model: fixed codes, ≤300 chars, no token/path/SQL/stack/upstream body; retryable vs terminal explicit. | P1-5 | TM-67 | MUST |
| SR-32 | Audit: one row per call and per decision with `ts, tool, token_id, mcp_session_id, task_id?, approval_id?, decision, decided_by, outcome, error_code, latency_ms, args_digest`; no body, no token. | P1-5 | TM-68/TM-92 | MUST |
| SR-33 | Audit log is append-only, rotated daily, retained ≥ 30 d, owner-only ACL, `fsync`ed at rotation. | P1-5 | TM-92 | MUST |
| SR-34 | Redaction covers `urg_…`, `sk-unsloth-…`, `<bot_id>:<secret>`, `Bearer <x>` at every level; bodies forbidden at INFO. | P1-5 | TM-68 | MUST |
| SR-35 | Nothing received is executed; FFmpeg (if present) via explicit argv, no shell; no `pickle`/`yaml.load`/`eval` on media. | P1-5 | MT-15 | MUST |
| SR-36 | Temp files are `0600` in a private directory, swept by TTL, never in a world-writable location. | P1-5 | MT-16 | MUST |
| SR-37 | Artifact ids are ≥128-bit CSPRNG, opaque, never derived from a name or a path. | P1-5 | MT-04 | MUST |
| SR-38 | Studio registration is loopback URL + dedicated header + `is_enabled`; never stdio, never builtins, never OAuth, never Studio's own `/mcp/`. | P1-5 | P7-4 review | MUST |
| SR-39 | Our bot's Studio chat path never uses `permission_mode:"full"`; `ask` mode double-approval is documented at startup. | P1-5 | P4-3/P7-4 | SHOULD |
| SR-40 | A pending approval survives a restart or fails closed; a timed-out tool call can never execute later (the gateway executes nothing, and the record cannot be revived). | P1-5 | TM-41/TM-42 | MUST |
| SR-41 | `send_workspace_file` (ADR-004) is read-only and server-contained to owner-configured `media.workspace_roots` (≤16 dedicated directories; protected-path overlap and dangerous-ancestor rejection; default narrow sandbox; `[]` disables); rejects traversal/links/junctions/hardlinks (`st_nlink > 1`)/non-regular files; one descriptor; model never receives bytes; recipient owner chat only; shares the `send_file` 10/min bucket; no per-file approval (AR-10). | P1-5/ADR-004 | TM-93/TM-94/TM-96 | MUST (before enabling `send_workspace_file`) |
| SR-42 | Workspace calls/ingests audit one row with `args_digest`, optional `artifact_id`/`sha256`/`size_bytes` and outcome; no path, filename or bytes in audit, logs, SQLite, results or errors; zero filesystem access on schema failure; caption secret-scanned before ingestion. | P1-5/ADR-004 | TM-95 | MUST (before enabling `send_workspace_file`) |

## 9. Test additions required by this review

Requested from the owners of `docs/INTERFACES.md` §3.19 (architecture) and
`tests/**` (QA). Existing IDs are reused where a row already covers the case.

| ID | Case | Expected |
| --- | --- | --- |
| TM-76 | `request_approval` whose displayed card text would exceed one Telegram message | `invalid_argument`; nothing sent; assert `card_text == fingerprinted_text` for every accepted call |
| TM-77 | `ask_user` with 10 × 200-char options | card shows **every** option or the call is refused; `choice_index` maps to the text the owner saw |
| TM-78 | `message`/`summary`/`details`/`question`/`caption` containing a credential shape | `invalid_argument` + audit `secret_shaped_content`; nothing sent |
| TM-79 | `wait_for_approval` after `decided_at + approval_replay_window_s` | `unknown_approval`; no decision disclosed; record retained for audit |
| TM-80 | `Mcp-Session-Id` unknown/expired on `tools/call`; `DELETE` unknown | call processed with a newly minted session (never `404`); `DELETE` → `204` |
| TM-81 | Emergency revocation | old token rejected immediately; pending approvals expired; audit rows for both |
| TM-82 | Global rate limit exhausted, session table full, then `initialize` + `tools/list` | still `200` in < 1 s; never `429` |
| TM-83 | Hourly approval-card cap | `rate_limited` with `retry_after_s`; no card sent; audit row |
| TM-84 | Peer presented as `::ffff:127.0.0.1`, and a config attempt at `0.0.0.0` | mapped peer handled per SR-03; non-loopback bind refused |
| TM-85 | Discovery path instrumentation | zero storage reads/writes and zero network calls during `initialize`/`tools/list` |
| TM-86 | `reason`, `answer.text` and echoed caption containing `\n__MCP_UI__:` / `\n__MCP_IMAGES__` | neutralised in the result text; never emitted verbatim |
| TM-87 | Crash after the Telegram send but before the message id is committed | card id retained best-effort; a callback for the expired record answers "nothing was approved"; no resurrection |
| TM-88 | Artifact swapped on disk between hash and upload; artifact behind a symlink | `artifact_checksum_mismatch` / rejected; nothing sent; assert one descriptor |
| TM-89 | Rotation attempted while an approval is blocking | documented outcome only; emergency path expires the record (H-3) |
| TM-90 | Unknown Telegram user sends a command, a file and a callback | no routing, one refusal, three audit rows, zero Studio/Telegram send |
| TM-91 | Callback with the right `approval_id` but a foreign `message_id` or an old card generation | rejected, record untouched, audit `forbidden_actor` |
| TM-92 | Audit completeness and append-only behaviour | every tool call, decision, send and auth failure has exactly one row; no code path updates or deletes a row; rotation keeps ≥ 30 d |
| TM-93 | `send_workspace_file` containment and read pipeline: outside-root absolute path, relative path with two roots, missing/empty roots, symlink/junction root and component, hard-linked file (`st_nlink > 1`), directory/device, ADS/UNC/`..`/`.. `, oversize file, unsupported magic-byte type, schema failure | Typed error per ADR-004 §4; zero filesystem access on schema/type failure; no stored artifact or temp file on pre-ingest failure; model result has no path, filename or bytes |
| TM-94 | Workspace root guardrails: 17 roots, drive/filesystem root, home directory, ancestor of home / `~/.unsloth` / Studio state / system temp, shared/public/system dir, protected-path overlap (`data_dir`, `secrets_dir`, `log_dir`, secret file, audit dir, config file) | `config_invalid` naming the field index only, never echoing the path; default narrow sandbox accepted |
| TM-95 | Workspace call/ingest audit and caption pipeline: one success, one pre-ingest error, one secret-shaped caption, one post-ingest egress failure | One SR-32 audit row each with `args_digest` and (when ingested) `artifact_id`/`sha256`/`size_bytes`; no path/filename/body; secret-shaped caption refuses before any ingestion/storage; rate bucket shared with `send_file` 10/min |
| TM-96 | Hardlink/descriptor edge cases: `st_nlink > 1` on `lstat` or `fstat`, file length changes during read, file swapped between `lstat` and open | `workspace_path_not_regular` / fail closed; hash and size describe bytes actually read; one descriptor, `O_NOFOLLOW` where available |

Medium (P5 / media, owned by `media-engineer`, details in `SECURITY.md` §8):
`MT-01` size caps; `MT-02` Telegram runtime limit check; `MT-03` magic-byte vs
extension conflict; `MT-04` id entropy and generated-name layout; `MT-05`
traversal names (`..`, `C:\`, `\\?\`, `name:stream`); `MT-06` Windows reserved
names and trailing dots/spaces; `MT-07` unicode/RTL override and 300-char name;
`MT-08` null byte and control characters; `MT-09` symlink and TOCTOU;
`MT-10` zip with 10 001 entries; `MT-11` 100:1 ratio bomb; `MT-12` zip entry with
`../`; `MT-13` encrypted and nested archive; `MT-14` decompression-bomb image;
`MT-15` no execution (assert no `subprocess`/`eval` on the media path);
`MT-16` temp-file ACL and TTL sweep; `MT-17` no binary blob or secret in
SQLite/metadata; `MT-18` quota, LRU eviction and "do not evict a referenced
artifact".

## 10. Unverified assumptions that this model depends on

| ID | Assumption | Named test | If it fails |
| --- | --- | --- | --- |
| U-1 | `_meta.ui.visibility: ["model"]` keeps the six tools off the widget ingress `POST /api/mcp/servers/{id}/ui-tool-call` (P1-3 §4.5, INFERRED) | TM-75 | A token-equivalent caller could invoke `ask_user` without a model. Blast radius unchanged (AR-2), but the phishing path (T-19) becomes scriptable → raise AR-3 to a condition. |
| U-2 | `405` on `GET /mcp` does not degrade the real client (O-1) | TM-09/TM-20 | Serve an idle SSE stream with a 15 s keepalive. |
| U-3 | Inline-keyboard callbacks still work after a bot restart (O-7) | TM-45 | `SECURITY.md` §4.3 `/approve <id>` fallback becomes mandatory, not optional. |
| U-4 | Studio's `tool_call_timeout` is ≥ 70 s in the owner's chats (O-2) | P7-6 | Lower the default block to ≤ 45 s and document a minimum. |
| U-5 | Telegram's bot upload ceiling is 50 MiB and message text 4096 chars (O-8) | P5-8 | Config values, not code; adjust `SECURITY.md` §8. |
| U-6 | Studio still returns `Authorization` from `GET /api/mcp/servers/` in this build | P1-3 §2.3 (DOCUMENTED-SOURCE, source-level) | If fixed upstream, AR-2 shrinks but remains (plaintext `studio.db`). |

## 11. Change log

| Date | Version | Change | By |
| --- | --- | --- | --- |
| 2026-12-15 | v1.2 | **P8-2 closure — P8-2-B1 and P8-2-B2 CLOSED.** Verified gateway auth/call/rotation/revocation, Telegram unknown-user/notification, media ingest/sweep/egress and workspace-ingest audit rows (`lifecycle.py::_GatewayAuditSink`, `mcp/gateway_server.py`, `telegram/audit.py`+`bot.py`+`notifier.py`, `media/audit.py`+`store.py`+`egress.py`+`workspace.py`, commits `history-redacted`, `history-redacted`, `history-redacted`, `5992348`); verified tier-2 `AuditExporter` rotation/fsync/retention/ACL/health wiring (`history-redacted`, `5992348`); `config.reloaded` has no producer (not applicable); TM-92/SR-32/SR-33 closed; added §12.6. No accepted risk weakened. | `security-engineer` |
| 2026-12-14 | v1.1 | **P7-7d C5 (ADR-004 documentation acceptance).** Added A-13 workspace-root files, TB-8 workspace-root trust boundary, T-47…T-51 (exfiltration without per-file approval, broad-root misconfiguration, path/link escape, path leakage, memory amplification), SR-41/SR-42 and TM-93…TM-96; recorded accepted residual **AR-10** (orchestrator direction 2026-12-14) with the narrow-root policy and reaffirmed **AR-9** Telegram cloud retention as accepted; corrected hardlink wording (`st_nlink > 1` rejected by the resolver; residual is filesystems that misreport link counts, network/mapped filesystems, 8.3 short names/case aliases, concurrent write after open). ADR-004/INTERFACES status unchanged; C3/C4/C6 remain prerequisites before enabling the tool. | `security-engineer` |
| 2026-12-14 | v1.0 | **P8-2 closure review.** Added §12: trust-boundary verification with evidence pointers, AR-1…AR-9 review, per-threat closure status, explicit open blockers P8-2-B1 (audit-event wiring absent in the composition root / gateway tools) and P8-2-B2 (tier-2 audit JSONL export/rotation/retention absent), fixed TM-87 restart fail-closed gap in `security/approvals.py`/`security/questions.py` and the approval revocation duplicate-audit race (+3 integration tests), recorded P8-2a logging-guard closure. No accepted risk weakened; the two blockers are not accepted risks. | `security-engineer` |
| 2026-12-12 | v0.1 | P1-5 alignment (O-12/O-13): artifact-id schema is `^art_[A-Za-z0-9_-]{22,40}$` (T-29, T-30, M-3 partially closed); `token_id` is 12 hex chars (T-09, L-3 closed). No control weakened. | `security-engineer` |
| 2026-12-12 | v0 | Created under P1-7: P1-8/ADR-003 review (approve with conditions), 46 threats, 9 accepted risks, 40 security requirements, 17 requested tests. | `security-engineer` |

## 12. P8-2 closure review (2026-12-14)

**Verdict: PASS (closed 2026-12-15).** The trust boundaries, secret handling, gateway
authentication/rotation, Telegram gate/callbacks, approval/question state machines,
media rules and redaction are verified with code and executed tests (exact commands
and results in `docs/progress/P8-2_SECURITY_REVIEW.md`). One security-owned
fail-closed defect was found and fixed (TM-87: a pending row with no committed
`telegram_message_id` survived `rehydrate`; both services now expire it as
`undeliverable`; two integration tests added). The two audit-completeness blockers
(**P8-2-B1** event wiring and **P8-2-B2** tier-2 export) were implemented, wired
and tested and are **CLOSED** as of 2026-12-15 (§12.6); SR-32/SR-33 and TM-92 are
closed. The original blocker descriptions are retained in §12.1 for traceability.

### 12.1 Resolved blockers (not accepted risks; CLOSED 2026-12-15)

> **Resolution (2026-12-15):** both original blockers are **CLOSED**. P8-2-B1 was
> closed by `history-redacted` (gateway audit hook), `history-redacted` (lifecycle sink + exporter
> wiring), `history-redacted` (artifact ids/digests), `history-redacted` (Telegram hooks), `history-redacted`
> (media/workspace hooks) and `5992348` (Telegram/media hook wiring); P8-2-B2 was
> closed by `history-redacted` (tier-2 exporter/health) and the `history-redacted`/`5992348` lifecycle
> wiring. Evidence: `docs/progress/P8-2_SECURITY_REVIEW.md` §9, `SECURITY.md` §9.1,
> and §12.6 below. No remaining audit blocker.

| ID | Severity | Original finding and evidence | Owner / required change (fulfilled) |
| --- | --- | --- | --- |
| **P8-2-B1 — CLOSED (2026-12-15)** | High (audit completeness, SR-32/TM-92) | The composition root constructed `GatewayServer` without an audit sink (`lifecycle.py::_start_gateway`), so `GatewayRuntime._audit` was `None`; `gateway.call.audited` reached nothing (`gateway_tools.py::_emit`) and `gateway.auth_failed`/`gateway.token_rotated` reached only WARNING/INFO logs (`gateway_server.py::_audit_hook`). Unknown Telegram users (`telegram.unknown_user`), notification sends, artifact sends, media ingest/cleanup were not persisted to `audit_logs`; approval/question lifecycle and startup revocation were. | Closed: `mcp/gateway_server.py` forwards auth/rotation/revocation to the injected sink; `lifecycle.py::_GatewayAuditSink` persists gateway, Telegram and media/workspace events with ids/enums/digests/sizes only; `TelegramBot`/`TelegramNotificationPort`, `FileMediaStore`/`MediaArtifactEgress`/`WorkspaceFileIngress` receive the hook. Tests: `tests/unit/mcp/test_gateway_audit.py`, `tests/unit/core/test_lifecycle.py`, `tests/unit/telegram/test_telegram_audit.py`, `tests/integration/telegram/test_audit_wiring.py`, `tests/unit/media/test_media_audit.py`, `tests/integration/media/test_media_audit_integration.py`. |
| **P8-2-B2 — CLOSED (2026-12-15)** | Medium-High (audit retention, SR-33/TM-92) | Tier-2 daily JSONL export (`logs/audit-YYYY-MM-DD.jsonl`, daily rotation, `fsync`, ≥ 30 d retention from `security.audit_retention_days`, owner-only ACL, startup writable check, `AuditHealth`) was not implemented in `src/` (storage `pending_export`/`mark_exported` and the one-way marker existed and were tested). | Closed: `security/audit.py::AuditExporter` implements bounded batch export, rotation/fsync/retention/ACL/health; `Runtime._start_audit`/`_stop_audit` construct, start, expose and stop it (optional `audit` health component, degraded path). Tests: `tests/unit/security/test_audit_export_policy.py`, `tests/integration/security/test_audit_export.py`, `tests/unit/core/test_lifecycle.py`. |

**Deferred contract note (not a blocker):** `audit_logs` has no `join_count` column
(L-6) and no per-record `expired_reason` column; `security/audit.py` records this as
a contract gap and stores ids/digests only. `join_count` is on the record row and
reachable by `approval_id`; `expired_reason` is on the approval/question row.

### 12.2 Accepted risks AR-1…AR-9 — P8-2 review

Orchestrator acceptance remains the 2026-12-12 decision in §6; P8-2 verified the
compensating controls still match the accepted wording and no control was weakened.

| ID | Status | Evidence reviewed (P8-2) | Residual / note |
| --- | --- | --- | --- |
| AR-1 | Accepted, unchanged | Loopback binds (`config.py`, `gateway_server.py`, `gateway_auth.py`), secret-file ACL/path tests (`tests/unit/security/test_secrets_*.py`: 228→231 security tests), media containment (`media/storage.py`). | Same-OS-user attacker still owns process memory/files; documented. |
| AR-2 | Accepted, unchanged | Dedicated `urg_` token, constant-time compare/rotation/revocation (`tests/e2e/mcp/test_gateway_rotation.py`, `tests/e2e/mcp/test_gateway_transport.py`), six-tool closed set, owner-only target, no execution. | Studio stores the header plaintext; revisit on each Studio upgrade. |
| AR-3 | Accepted, unchanged | Card wording/fingerprint/secret scan (`mcp/text.py`, `mcp/gateway_tools.py`), journey scenario 8, `test_journey_approvals.py` binding tests. | Telegram approval remains advisory to the human, not a Studio execution control. |
| AR-4 | Accepted, unchanged (P8-2a closed) | Redaction shapes + configured secrets (`tests/unit/monitoring`: 142 passed), third-party logger guard (`test_monitoring_third_party_logging.py`), body policy; DEBUG bodies opt-in default false (`config.py`). | Pattern-based detection can miss novel formats; DEBUG capture is opt-in. |
| AR-5 | Accepted, unchanged | `GatewayBindError` / no fallback port (`tests/e2e/mcp/test_gateway_lifecycle.py`), loopback literal validation. | Same-user process can still bind/kill the port. |
| AR-6 | Accepted, unchanged | Per-tool/global rate limits, durable hourly card cap, pending caps, explicit `rate_limited` (`tests/e2e/mcp/test_gateway_tools.py`, `tests/e2e/journey/test_journey_closure.py`). | Attention/fatigue remains a human residual. |
| AR-7 | Accepted, unchanged | One-window rule `terminal_at + approval_replay_window_s` (300 s default), `delivery`/`replay` flags, double-tap guards (`tests/e2e/journey/*`, `tests/integration/security/*`). | A misbehaving agent can still act twice inside the window; explicit warning text and `delivery_count`. |
| AR-8 | Accepted, B1/B2 closed 2026-12-15 | DB append-only triggers and one-way marker (`tests/integration/core/test_audit_integrity.py`); id/digest-only audit row shape and tier-2 export/rotation/fsync/retention/ACL/health (`security/audit.py`, `tests/unit/security/test_audit_export_policy.py`, `tests/integration/security/test_audit_export.py`); lifecycle wiring (`tests/unit/core/test_lifecycle.py`, `tests/integration/core`). | A same-user attacker can edit local files (AR-8); the former audit blockers (B1/B2) are closed, not residual. |
| AR-9 | Accepted, unchanged (reaffirmed 2026-12-14 for workspace files) | Secret-shape outbound scan (`mcp/text.py`, `media/egress.py`), body caps, plain text/no preview, journey scenario 8. | Telegram cloud/device retention is inherent to the transport; applies equally to files sent from workspace roots under AR-10. |

AR-10 (workspace-root exfiltration without per-file approval) was recorded after
this P8-2 review window under P7-7d C5; see §12.5.

### 12.3 Threat matrix closure (TM/MT rows)

Statuses: **CLOSED** = control + evidence verified; **ACCEPTED** = closed with the
named accepted risk; **LIMITED** = control verified but a named blocker/assumption
remains; **FIXED (P8-2)** = defect found and corrected in this review.

| Threat IDs | Status | Evidence (code + executed tests) |
| --- | --- | --- |
| T-01 | CLOSED | `telegram/access.py`, `telegram/bot.py` group-`-1` gate + double check; `tests/unit/telegram/test_access.py`, `test_bot_gate.py`, `test_token_hygiene.py`. `telegram/bot.py` emits `telegram.unknown_user` to the injected hook (`telegram/audit.py`), persisted by `lifecycle.py::_GatewayAuditSink` with `outcome=rejected`/`error_code=forbidden_actor` and no user id/body: `tests/unit/telegram/test_telegram_audit.py`, `tests/integration/telegram/test_audit_wiring.py`, `tests/unit/core/test_lifecycle.py`. |
| T-02, T-03, T-04, T-05, T-06 | CLOSED | `telegram/callbacks.py`, `security/approvals.py`, guarded UPDATE; `tests/unit/telegram/test_callbacks.py` (forbidden actor/malformed/stale/unknown), `tests/integration/security/test_approval_service.py`, `tests/e2e/journey/test_journey_closure.py`. |
| T-07 | **FIXED (P8-2)** | `ApprovalService.rehydrate`/`QuestionService.rehydrate` now expire pending rows with no committed `telegram_message_id` as `undeliverable` (`security/approvals.py`, `security/questions.py`); also `ApprovalService.revoke` skips rows expired by another reason so a racing timeout is not re-audited as `token_rotated`; regression tests `test_rehydrate_expires_a_pending_row_with_no_committed_card`, `test_rehydrate_expires_a_pending_question_with_no_committed_card`, `test_revoke_does_not_re_audit_a_row_expired_by_another_reason` (231 security tests passed). |
| T-08 | ACCEPTED AR-2 | Dedicated token, loopback, closed six-tool set, per-call logs; `tests/e2e/mcp/test_gateway_transport.py`, `test_gateway_rotation.py` (109 e2e MCP tests passed). |
| T-09 | CLOSED | Redaction + uniform 401 + `token_id` only (`mcp/gateway_auth.py`, `monitoring/redaction.py`), P8-2a third-party logger guard (`tests/unit/monitoring/test_monitoring_third_party_logging.py`), secret scans clean. |
| T-10 | CLOSED (procedural) | `SECURITY.md` §3.5 + `OPERATIONS.md` §4 (no paste/commit; scan); working-tree/history scan found no real token. Human behaviour remains the inherent limit. |
| T-11 | ACCEPTED AR-5 | Refuse-to-start on bind failure, no fallback (`gateway_server.py`, `tests/e2e/mcp/test_gateway_lifecycle.py`). |
| T-12, T-13, T-14, T-15 | CLOSED | Config loopback refusal (`config.py` lines 1293–1297; no override), peer/Host/Origin guards before body (`gateway_server.py`), `hmac.compare_digest` without short-circuit and uniform 401 (`gateway_auth.py`); `tests/e2e/mcp/test_gateway_transport.py`, `test_gateway_app.py`. |
| T-16 | CLOSED (unit/transport) / note | Static catalogue, no storage/network on discovery, initialize exempt from session cap/LRU (`mcp/catalog.py`, `mcp/sessions.py`); `tests/e2e/mcp/test_gateway_discovery.py`; per TEST_REPORT the `max_sessions` 429 path is unit-tested but not exercised end-to-end. |
| T-17 | CLOSED | Rate windows + durable hourly card budget/pending caps (`mcp/state.py`, `mcp/gateway_tools.py`); `test_gateway_tools.py`, `test_journey_closure.py`. |
| T-18 | CLOSED | 256 KiB body cap `413`, explicit timeouts, drain/shutdown (`gateway_server.py`); `test_gateway_transport.py`, `test_gateway_lifecycle.py`. |
| T-19, T-20 | ACCEPTED AR-3 | Card attribution/scope wording, no markup/link preview, secret-shape refusal, answers-as-data; `mcp/text.py`, `mcp/gateway_tools.py`, `tests/e2e/journey/test_journey_messaging.py` scenario 8, `test_journey_approvals.py`. |
| T-21 | CLOSED | One card budget, never truncate, fingerprint over displayed sanitised text (`mcp/text.py`, `security/cards.py`); `tests/unit/security/test_approval_predicates.py`, `tests/e2e/journey/test_journey_approvals.py`. |
| T-22 | ACCEPTED AR-7 | Replay window + flags/warnings + `delivery_count`; `test_journey_approvals.py`, `test_journey_closure.py`, `test_approval_service.py`. |
| T-23, T-24, T-25, T-26, T-27, T-28 | CLOSED | One-window resolvability (`security/approvals.py`, `storage/repositories/approvals.py`), guarded UPDATE rowcount, monotonic expiry, no 404 session handling; `tests/integration/security/*`, `tests/e2e/journey/test_journey_closure.py`, `tests/e2e/mcp/test_gateway_discovery.py`, `test_gateway_approvals.py`. |
| T-29, T-30 | CLOSED | Artifact-id regex before any FS access, owner-scoped lookup, ≥128-bit CSPRNG ids (`media/egress.py`, `media/storage.py`, `storage/identifiers.py`); `tests/unit/media/test_egress.py`, `tests/e2e/mcp/test_gateway_tools.py`, `tests/unit/media/test_storage.py`. |
| T-31, T-32 | CLOSED | Generated storage names, `resolve_contained`/no-follow/realpath, single verified egress descriptor (`media/storage.py`, `media/store.py`, `media/egress.py`); media suite (488 telegram+media tests passed), `test_validators.py`, `test_storage.py`, `test_egress.py`. |
| T-33, T-34 | CLOSED | Magic-byte authoritative detection + allowlist, declared extension refusal, size caps before download/egress (`media/validators.py`, `media/egress.py`); `test_validators.py`, `tests/integration/media/test_media_integration.py`, `tests/e2e/journey/test_journey_messaging.py`. |
| T-35, T-36 | CLOSED | ZIP central-directory-only limits (entries, total/per-entry size, ratio, nesting, traversal, encryption, symlink/device, macro/JAR) and PNG/GIF pixel caps (`media/validators.py`); `test_validators.py`, media fixtures. |
| T-37 | CLOSED | No `subprocess`/`os.system`/`shell=True`/`eval`/`exec` in `security/**` or `mcp/**` (G-3 scan; only a docstring reference in `_win_acl.py`), none on media path; `tests/unit/media/test_validators.py`, `test_media_integration.py`. |
| T-38 | CLOSED | Metadata/schema has no body/blob/secret column (`tests/integration/core/test_audit_integrity.py`, media store tests); sanitised display name only. |
| T-39 | CLOSED (current tree/history) | `.gitignore` covers `.env*`, `config.yaml`, `secrets/`, `*.secret`, `data/`, `logs/`, `*.db*`; working-tree + history scan: only synthetic `sk-unsloth-<synthetic-fixture>` test fixtures; no token shape in tracked files, docs, logs/, data/, config.yaml (local ignored `secrets/secrets.env` is the intended store). Human force-add remains the procedural limit. |
| T-40 | CLOSED | Fixed error vocabulary ≤300 chars, no exception body (`errors.py`, `mcp/gateway_tools.py`); `tests/unit/core/test_errors.py`, `test_gateway_tools.py`, `test_approval_predicates.py` (no card body echoed). |
| T-41 | CLOSED | Body policy/redaction (`monitoring/logging.py`, `monitoring/redaction.py`), audit row shape has no body (`test_audit_integrity.py`), gateway debug bodies default off; `tests/unit/monitoring` 142 passed, `test_approval_service.py`/`test_question_service.py` body-marker assertions. |
| T-42 | **CLOSED (B2 fixed 2026-12-15) / ACCEPTED AR-8** | DB append-only triggers, immutable content columns and one-way export marker verified (`test_audit_integrity.py`, `test_audit.py`); tier-2 JSONL exporter with bounded batches, daily UTC rotation, `fsync`, >=30 d retention, owner-only ACL, path-free `AuditHealth` and degraded start implemented (`security/audit.py`) and wired into `Runtime` startup/shutdown/rollback (`lifecycle.py`); tests `tests/unit/security/test_audit_export_policy.py`, `tests/integration/security/test_audit_export.py`, `tests/unit/core/test_lifecycle.py`. Same-user file edit remains AR-8. |
| T-43 | ACCEPTED AR-2/AR-3 | Gateway is a bounded six-tool capability, no execution/path/model/training control; `catalog.py`, `gateway_tools.py`, `tests/e2e/mcp/test_gateway_tools.py`. |
| T-44 | CLOSED | Release-gate scans: G-3 no shell/eval in `security`/`mcp`; G-4 `TOOL_NAMES` exactly 6; no new tool/ADR. |
| T-45 | LIMITED (AR-1, ops) | Backup excludes `secrets/` and docs state no sync (`OPERATIONS.md`); directory ACLs are P8-4 ops; secret-file ACL tested. Offline/backup access remains AR-1. |
| T-46 | ACCEPTED AR-9 | Outbound secret scan/caps/plain text, no file contents in cards; `mcp/text.py`, journey scenario 8. |
| TM-76…TM-92 (requested suite) | CLOSED | Card budget/fingerprint (TM-76/77), secret scan (TM-78), one-window (TM-79), session tolerance (TM-80), revocation + wake (TM-81/89; `test_journey_closure.py`, `test_rotation_closure.py`), discovery exemption (TM-82), card cap (TM-83), loopback/mapped peer (TM-84), zero-discovery-I/O (TM-85), sentinel neutralisation (TM-86), crash-unsent-card (TM-87 fixed P8-2), descriptor/hash (TM-88), unknown Telegram user (TM-90), callback binding (TM-91) — evidence in `tests/e2e/*`, `tests/unit/security/*`, `tests/integration/security/*`, `tests/unit/telegram/*`, `tests/unit/media/*`. **TM-92 (audit completeness)** is **CLOSED (2026-12-15)**: gateway auth/call/rotation/revocation, Telegram unknown-user/notification, media ingest/sweep/egress and workspace-ingest rows persisted with ids/enums/digests only, helper/sink failures swallowed with logged counters, tier-2 export/rotation/fsync/retention/ACL/health wired — §12.6. |
| MT-01…MT-18 (media) | CLOSED (as designed) | `tests/unit/media` + `tests/integration/media` in the 488 passed telegram+media run; ZIP inspection is central-directory metadata only (never extracts), FFmpeg/exec path absent. |

### 12.4 Notes and assumptions still open

- **U-1 (`_meta.ui.visibility`)** remains INFERRED (not re-verified against a live
  Studio in this review, per the no-real-credentials constraint); it does not change
  AR-2's blast radius, but if it fails open `ask_user` becomes scriptable and AR-3's
  phishing exposure widens. Re-verify in the owner-run live acceptance.
- **U-4/U-5** (Studio tool timeout / Telegram limits) are not re-measured here; values
  are config, not code.
- **Low observation (outside security scope):** `GatewayApp.__call__` forwards
  non-`http` ASGI scopes (including WebSocket) to the inner MCP app after the guard
  chain instead of explicitly refusing them; the inner streamable-HTTP app exposes no
  WebSocket route, so no data path was found, but an explicit refusal is cleaner
  defence in depth. Reported to `unsloth-integration-engineer`.
- **P8-2a closure:** local `logs/` had 0 secret-shape matches, tracked files/history
  contain only synthetic test fixtures, and the token rotation/registration
  procedure is documented in `SECURITY.md` §1.2/§3 and `OPERATIONS.md` §4.

### 12.5 Workspace file ingress — ADR-004 C5 acceptance (2026-12-14)

P7-7d C5 records the security acceptance of the workspace-ingress residual
described in `SECURITY.md` MC-21: **AR-10** — any regular file under a
configured workspace root can be sent to the owner's Telegram without per-file
approval, and a prompt-injected model or gateway-token holder with tool access
can exfiltrate any readable file inside those roots — is accepted by
orchestrator direction with the narrow-root policy (dedicated narrow root(s),
default narrow sandbox, protected-path overlap rejection, dangerous-ancestor
rejection, max 16 roots, owner-only config), read-only server containment,
shared `send_file` 10/min rate limit, audit with `artifact_id`/`sha256`/
`size_bytes`/`args_digest` and no path, and the `media.workspace_roots: []`
kill switch. Files sent this way inherit **AR-9** (Telegram cloud/device
retention), explicitly reaffirmed accepted. Hardlink wording corrected: the
resolver rejects `st_nlink > 1` on both `lstat` and `fstat`; only filesystems
that misreport link counts (plus network/mapped filesystems, Windows 8.3 short
names/case aliases and concurrent modification after open, where hash/size
describe the bytes actually read) remain residual. ADR-004 and `INTERFACES.md`
v1.1 status is **unchanged** (still Proposed) — C5 is documentation acceptance
only. C1/C2 are applied under P7-7d; C4 audit wiring is satisfied by the P8-2-B1
closure (§12.6); C3/C6 remain tracked conditions, not accepted risks.

### 12.6 P8-2 closure — B1/B2 verification (2026-12-15)

**Verdict: PASS — P8-2-B1 and P8-2-B2 CLOSED; no audit blocker remains.**
Reviewed against the implementation commits and executed tests; no source or test
was modified by this review.

**P8-2-B1 — audit-event wiring (CLOSED).**

- **Gateway:** `mcp/gateway_server.py::_audit_hook` forwards
  `gateway.auth_ok|auth_failed|token_rotated|token_revoked` to the injected sink;
  `GatewayRuntime.attach_audit` + `_emit` deliver `gateway.call.audited`;
  `lifecycle.py::_start_gateway` passes `audit=audit_sink` to `GatewayServer`.
  Fields are `token_id`/`old_token_id`/`new_token_id` hashes, enums, tool name,
  `args_digest`, latency, ids (`approval_id`, `question_id`, `notification_id`,
  `artifact_id`, `send_id`), `sha256` and `size_bytes` — never a raw token, body or
  path; a raising sink is swallowed (`tests/unit/mcp/test_gateway_audit.py`).
- **Lifecycle sink:** `lifecycle.py::_GatewayAuditSink` maps the gateway events,
  `telegram.unknown_user`, `telegram.notification.delivered|queued|failed`,
  `media.ingested`, `media.ingest_failed`, `media.swept` and
  `media.egress.delivered|queued|failed` to `AuditRecord` rows through a bounded
  queue (256) and named `gateway-audit-sink` worker. `_safe_audit_field` rejects
  `/`, `\`, whitespace and control characters, enforces id/enum shape and drops any
  value the configured `Redactor` would mask; `_digest` requires 64-hex SHA-256;
  `size_bytes` is bounded. No path, filename, caption, body, chat/user id or token
  is mapped. `GatewayServer`, `TelegramBot`, `TelegramNotificationPort` receive the
  sink at construction; `FileMediaStore.audit_hook` is attached after `_start_audit`
  and detached on stop/rollback; `MediaArtifactEgress` receives it at construction.
  Hook mapping/enqueue/append failures and queue saturation are logged with event
  name/error class/counters only (`audit.gateway_map_failed`,
  `audit.gateway_dropped`, `audit.gateway_append_failed`) and never break auth, a
  tool call, routing, sending, ingest or sweep; tier-1 approval/question audit
  appends still raise `AuditAppendError` (fail closed). Evidence:
  `tests/unit/core/test_lifecycle.py` (gateway auth/call/rotation/revocation rows,
  artifact ids/digest/size, Telegram and media rows, failing hook/mapping failure,
  redacted fields, rollout/hook detach), `tests/integration/telegram/test_audit_wiring.py`,
  `tests/unit/telegram/test_telegram_audit.py`, `tests/unit/media/test_media_audit.py`,
  `tests/integration/media/test_media_audit_integration.py`.
- **Telegram:** `telegram/audit.py::emit_audit` swallows hook failures and
  propagates `CancelledError`; `bot.py` emits `telegram.unknown_user` with
  `outcome=rejected`, `error_code=forbidden_actor` (no user id, throttle preserved);
  `notifier.py` emits delivered/queued/failed (including outbox final outcomes and
  `aclose` drops) with `notification_id`/`status`/`error_code`/`outcome` and no
  message text or chat id.
- **Media:** `media/audit.py::emit_media_audit` swallows hook failures;
  `store.py` emits `media.ingested` (artifact/sha256/size/detected_mime/direction)
  and `media.ingest_failed` (error_code/direction); `sweep` emits `media.swept`
  (counts/outcome; lifecycle deliberately maps only outcome because the frozen row
  has no count columns); `egress.py` emits `media.egress.*` with
  `send_id`/validated `artifact_id`/status/error_code/size_bytes/sha256 and never
  caption/path; malformed/path-shaped requested artifact ids are never copied;
  `workspace.py` emits `media.ingest_failed` with error_code/direction only on the
  pre-store failure path and no path or filename.
- **Config-change audit:** no runtime hot-reload path exists — `reload_settings` is
  defined but never called and `ConfigReloaded` has no producer (grep over `src/`);
  `config.reloaded` is **not applicable**, not a blocker. Adding a reload path must
  wire that row (`lifecycle.py` docstring and `SECURITY.md` §9.1).

**P8-2-B2 — tier-2 export/rotation/retention/ACL/health (CLOSED).**

- `security/audit.py::AuditExporter`: reads `pending_export` oldest first
  (`ts_ms`, `audit_id`) in bounded `security.audit_export_batch` batches; writes one
  deterministic compact JSON object per frozen §4.8.4 field, redacted through the
  configured `Redactor`; moves the one-way `exported_at` marker only after write +
  flush/`fsync`; rescans retained files and skips existing `audit_id`s so a marker
  failure/restart is idempotent; trims an incomplete trailing line; rotates by UTC
  date, `fsync` on rotate/close (`security.audit_fsync_on_rotate` default true);
  retention floor 30 d (`security.audit_retention_days`) unlinks only whole
  canonical `audit-YYYY-MM-DD.jsonl` files older than the window (never current,
  future, symlink or unrelated names); owner-only directory/file (POSIX 0700/0600,
  Windows protected DACL via the secret-file ACL helper); startup on an
  unwritable/unsafe dir degrades `AuditHealth` with path-free reason codes
  (`audit_dir_unwritable`, `audit_acl_invalid`, `audit_export_failed`,
  `audit_retention_failed`) and never raises; `health()` is cached with no I/O and
  carries counts/timestamp/reason only; background task with bounded retry; tier-1
  `append` does no file I/O and propagates `AuditAppendError`. Evidence:
  `tests/unit/security/test_audit_export_policy.py`,
  `tests/integration/security/test_audit_export.py` (batch/order/backlog, rotation/
  fsync, retention, ACL/tamper/symlink, unwritable degradation/recovery, idempotent
  rerun/marker recovery, partial-tail repair, no path/body/secret in health/file,
  stop flush/no orphan task).
- **Lifecycle wiring:** `Runtime._start_audit` constructs `AuditExporter` with the
  configured redactor and starts it after events and before startup-revocation
  audit/Telegram/gateway; `Runtime.audit_exporter`/`audit_health` expose state;
  optional `audit` health component is registered `required=False`; `_stop_audit`
  drains the sink, flushes/fsyncs/closes the exporter after bus drain and before
  storage close (and on startup rollback). Evidence: `tests/unit/core/test_lifecycle.py`
  (`test_audit_exporter_starts_health_reports_and_stops_cleanly`,
  `test_an_unwritable_audit_dir_degrades_and_never_blocks_readiness`,
  `test_audit_tier2_export_uses_the_configured_redactor`,
  `test_audit_stops_after_bus_drain_and_before_storage_close_with_final_flush`,
  `test_audit_exporter_and_sink_stop_on_startup_rollback`).

**Executed verification (working tree at commit `history-redacted` + docs edits only):**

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

**Secret scan:** regex scan (`urg_…`, `sk-unsloth-…`, `<bot_id>:<secret>`,
private-key block, long `Bearer`) over all tracked + untracked non-ignored working
tree files: **0 matches** (after docs edits re-verified, 0 matches). No real
credential was read, printed or written. Remaining non-blocking notes from §12.4
and P8-2-N1/N2 (contract gap, ASGI scope hardening) and U-1 (owner-run `_meta.ui`
verification) are unchanged and are **not** audit blockers.
