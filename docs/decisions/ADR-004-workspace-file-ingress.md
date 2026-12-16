# ADR-004 — Workspace file ingress: a seventh gateway tool inside owner-configured roots

- Status: **Accepted** (2026-12-14) — accepted by `project-orchestrator` after the P7-7C
  security review; conditions **C1, C2 and C5 are closed** (commit pointers below).
  **C3, C4, C6 and C7 remain binding** before enabling `send_workspace_file` (P7-8/P7-9) or
  release.
- Deciders: `architecture-engineer` (proposal) → `security-engineer` (review) →
  `project-orchestrator` (acceptance 2026-12-14)
- Related: `docs/tasks/P7-7-workspace-contract.md`, `docs/tasks/P5-10-workspace-resolver.md`,
  `docs/INTERFACES.md` §1.1, §3.2.3, §3.2.4, §3.3.3, §3.4.3, §3.5, §3.7.7, §3.14.2,
  §3.16, §3.17, §4.4.2, §4.5.3, §4.5.5; ADR-002; `docs/REQUIREMENTS_REVISED.md`;
  `docs/THREAT_MODEL.md`; `docs/SECURITY.md`.
- Reversal cost: **medium** — it changes the frozen tool set from six to seven and adds one
  configuration key, but the new surface is read-only, removed by deleting the tool schema and
  setting `media.workspace_roots: []` disables `send_workspace_file` without touching any other
  tool.

## Context

### The live gap (P7-5)

The product's verified gateway path has exactly six tools. `send_file(artifact_id, caption?,
kind?)` sends only an artifact that the **media layer already owns** through an opaque id
(ADR-002 §3, `INTERFACES.md` §3.7.5). That is correct for Telegram → Studio media and for
artifacts produced by the media pipeline, but a real Studio workflow also creates files
**locally** by work the agent itself performs (a generated report, chart, dataset, checkpoint
summary, PDF export) in a directory the owner gave the Studio agent to work in. In the P7-5
journey there is no verified path that turns such a locally generated file into a Telegram
upload:

- Studio's MCP tool call transmits only model-generated JSON arguments (`P1-3 §7.1`); it does
  not transmit a binary stream or a filesystem handle.
- `send_file` refuses any path by design (`INTERFACES.md` §1.1, §3.16).
- Asking the model to move the file into the media store would require a write path or a shell,
  both of which are explicitly refused.

The user approved direction on 2026-12-14: add a **seventh** tool
`send_workspace_file(path, caption?, kind?)` that ingests a locally generated file and sends it,
where the **server** accepts the path only if it resolves inside an **owner-configured root**
(`media.workspace_roots`). No user-specific path is committed.

### Why base64 is rejected

A tempting alternative is to let the model read the file and send its bytes as base64 inside a
tool argument. It is rejected for concrete, verified reasons:

| Reason | Consequence if base64 were used |
| --- | --- |
| Model-generated JSON | The model must first pull the whole file into its context and re-emit it as a JSON string. That is token-expensive, lossy for many model families, and easily exceeds context limits at even 1 MiB. |
| Gateway body cap | `gateway.max_body_bytes` is 256 KiB (`INTERFACES.md` §3.3.2). Any base64 payload above ~192 KiB of file bytes is refused at the HTTP layer. Studio's own MCP body cap (4 MiB) is not ours to raise and is still far below the 50 MiB Telegram upload ceiling. |
| No binary stream | MCP `tools/call` here is request/response JSON; there is no binary channel and no streaming upload in the gateway contract. |
| Wrong trust boundary | Base64 hands the bytes to the model, letting it read/replay/alter any file it can access through its own tools. `send_workspace_file` keeps the bytes on our side: the model supplies **only a path**, and the server opens the file once inside the owner's roots. |
| Validation | The media pipeline validates magic bytes, size and quota on the staged content; base64 would still need the same checks after decoding, with a much larger untrusted JSON layer in front. |

The correct boundary is therefore a path argument with **server-side containment**, not an
encoded blob.

### Constraints inherited from ADR-002 and AGENTS.md

- The gateway is communication-only: no shell, no arbitrary paths, no writes, no deletes
  (AGENTS.md rules 3–5, ADR-002 §8).
- Studio is the agent runtime; we do not add an agent loop or file browser.
- Tool names use Studio's known-verb vocabulary (`send` is known, P1-3 §6.3) so
  `permission_mode: "auto"` does not add a second Studio approval card.
- Every tool schema is flat and bounded (`INTERFACES.md` §3.7), discovery is static
  (§3.3.3), and every tool result/error is ≤ 300 chars with no path, token or body (§3.14.2,
  §3.16).

## Decision

### 1. Seventh tool: `send_workspace_file`

Add `send_workspace_file(path, caption?, kind?)` to the gateway tool set. Schema, description
and result are frozen in `INTERFACES.md` §3.7.7:

- `path` (required): absolute, or relative **only** when exactly one workspace root is
  configured.
- `caption` (optional, ≤ 1000 chars): same sanitise → sentinel-neutralise → outbound
  secret-shape scan → plain-text pipeline as `send_file`.
- `kind` (optional enum): advisory hint only; stored detected kind wins.
- Risk: **medium**; blocks for the ingest plus the short upload budget
  (`gateway.send_file_budget_s`, default 60 s, else `queued`); result statuses `delivered` or
  `queued`.
- Rate limit: **10/min**, sharing the existing `gateway.rate_limits.send_file` bucket. No new
  gateway rate-limit key is added (§3.17 stays unchanged except the documented sharing note).
- The tool never writes, deletes, renames, lists directories or executes anything. It has one
  capability: read a regular file inside a configured root, ingest it into the media store (one
  descriptor, size/MIME/quota checks), and hand the resulting artifact to the existing egress
  path.

`send_file` stays unchanged and remains the tool for artifacts that already have an
`artifact_id`. `send_workspace_file` is additive.

### 2. Owner-configured roots: `media.workspace_roots`

Add `media.workspace_roots: list[Path]` to the settings tree (implemented in P7-7):

| Property | Frozen rule |
| --- | --- |
| Default | `[Path.home() / ".unsloth" / "studio" / "sandbox"]` — the generic Studio sandbox. **The default is computed at runtime from `Path.home()`; no user name or home path is committed** in source, tests or examples. |
| Multiple roots | Allowed, order preserved, **at most 16 entries** (P7-7b; more is a config error). An absolute path may fall under any root; overlapping roots are resolved to the most specific containing root. |
| Disallowed broad roots | A filesystem root / drive root (`/`, `C:\`) is rejected at config time (P7-7b). Since P7-7d (C1) a root that is equal to or an **ancestor** of `Path.home()`, `~/.unsloth`, `~/.unsloth/studio`, `tempfile.gettempdir()` or, on Windows, the Windows directory (`SystemRoot`, including `Windows\Temp`), the shared `Users` directory or `Users\Public` is also rejected. Only equality/ancestorhood is rejected: the default Studio sandbox and roots nested inside it (or elsewhere inside Studio state) remain allowed. Error messages name the field index and a fixed label only, never a path value. |
| Protected-path overlap | A root must not equal, contain or be contained in `app.data_dir`, `app.secrets_dir`, `app.log_dir`, `security.secret_file`, `security.audit_dir` or the selected config file (P7-7b). The overlap check uses resolved paths (`strict=False`, existence not required), so a missing protected config file is still protected; missing non-overlapping workspace directories remain allowed. |
| `~` expansion | String entries are expanded with `expanduser()`; the result must be absolute (a relative entry is resolved against the process working directory at config load, like other configured paths). An unexpanded `~` is a config error. |
| Missing directories | **Allowed at config time**; existence, directory type and link/reparse checks happen at tool time. A missing sandbox therefore does not stop startup. |
| Empty list | Allowed; it disables workspace ingress (`workspace_root_not_configured`) without touching the other six tools. |
| Rejected at config time | empty/whitespace entries, `.`, any `..` component, NUL, UNC (`\\server\share`, `//server/share`), device namespace (`\\?\`, `\\.\`, leading `\`), drive-relative (`C:foo`), ADS/extra colons, Windows device names (`CON`, `NUL`, `COM1`…, `LPT1`…). Validation errors name the field index only and never echo the path. |
| Precedence | Standard §4.5.1: environment JSON list (`UNSLOTH_REMOTE_MEDIA__WORKSPACE_ROOTS=["/a","/b"]`) > `config.yaml` > default. |
| Reload | Restart required (§4.5.5); not in `HOT_RELOAD_PATHS`. |
| Logging | Roots are never logged at any level, not included in audit payloads, and not rendered in tool errors. |

The root list is **not** constrained to `app.data_dir`: the point is to let the owner expose a
specific working directory (for example a project output folder). That makes the root list a
security control the owner must choose narrowly; the default sandbox is deliberately a single
dedicated directory.

### 3. Server-side resolution and containment (P5-10 implements)

The gateway forwards `path` to the media layer's `WorkspaceFileIngress`; the gateway itself
never opens a file and never resolves a path. The resolver must follow this order, failing
closed at the first violation:

1. **Root presence** — if `media.workspace_roots` is empty, or no configured root is usable
   (exists, is a directory, is not a symlink/junction/reparse point), return
   `workspace_root_not_configured` before touching the requested path.
2. **Lexical validation** (zero filesystem access) — reject NUL/control characters, any `..`
   component, UNC/device forms, drive-relative paths, ADS/extra colons, Windows device names,
   empty/overlong values (schema cap 4096), and any `~` expansion (the tool does not expand
   home) or glob expansion (the literal name is used). Any lexical violation returns
   `workspace_path_outside_root` (schema/type/length violations are `invalid_argument`).
   The raw path is never echoed in the error, log or audit row.
3. **Absolute versus relative** — an absolute path is used as given; a relative path is joined
   to the **single** configured root only when exactly one root is configured. With more than
   one root a relative path returns `workspace_path_ambiguous`.
4. **Containment** — normalise root and candidate (`abspath`/`normpath`, `normcase` on
   Windows) and compare with `os.path.commonpath`; a `ValueError` (different drives) is not
   contained. The candidate must be inside or equal to a root; the **most specific** matching
   root is used when roots nest. Candidate equal to a root is a directory and fails step 6.
5. **Existence and link checks** — `lstat` the candidate and every component below the root;
   missing → `workspace_path_not_found`; any symlink, junction or reparse point on the path →
   `workspace_path_symlink`. The root itself must also be a real directory, not a link.
6. **Regular file** — the final object must be a regular file; directory, device, socket, FIFO
   or other special file → `workspace_path_not_regular`.
7. **One descriptor, start to finish** — open once with no-follow semantics
   (`O_NOFOLLOW` where available plus `O_BINARY` on Windows), `fstat` on that descriptor to
   confirm regular file, `(st_dev, st_ino)` matching the `lstat`, no Windows reparse attribute,
   and size ≤ `media.max_upload_bytes` (and later ≤ `gateway.max_artifact_bytes` at send).
   Oversize → `media_too_large`; read **once** on that same descriptor, compute SHA-256 while
   reading, detect MIME by magic bytes with the existing validators, reject unsupported types
   with `media_type_rejected`, enforce quota (`media_quota_exceeded`) and disk failures
   (`media_disk_full`), then commit with `FileMediaStore.save_artifact(...)`. There is no
   hash-then-reopen swap window (same property as TM-88 for `send_file`).
8. **No path leakage** — the path is never written to SQLite, logs, events, audit rows or tool
   results. Audit may carry the existing `args_digest` (SHA-256 of canonical args), the
   resulting `artifact_id`, `sha256` and `size_bytes`; never the raw path or file bytes.

Residual risks documented for security review: hardlinks (a hardlink inside a root to an
outside inode is indistinguishable from a normal file without a broader scan; content is still
inside the owner-chosen root), 8.3 short names / case-insensitive filesystems on Windows,
network or mapped filesystems, changes made by another local process after validation (the
single descriptor closes the swap window but not a concurrent write before open; size and hash
are computed from the opened bytes), and roots the owner configures too broadly (for example a
whole home directory). The default sandbox is narrow and the design forbids writes.

### 4. Error contract

`send_workspace_file` returns the standard tool-level error envelope (`isError: true`,
`structuredContent.error`) **plus two fields** for this tool: optional `artifact_id` and
required `next_action`. Every `message` and `next_action` is a constant sentence ≤ 300 chars
containing no path, token, chat id, body, stack trace or exception class. `retry_after_s` is
omitted or `null` when not retryable. `artifact_id` is present only when the file was already
ingested and is `ready`, so the caller can retry with `send_file(artifact_id)` instead of
re-ingesting.

| Code | Retryable | `retry_after_s` | `artifact_id` | `next_action` | Message (≤ 300 chars) |
| --- | --- | --- | --- | --- | --- |
| `workspace_root_not_configured` | no | null | never | Ask the owner to create a workspace root or configure `media.workspace_roots`. | `Error: no workspace root is configured or usable. Ask the owner to set media.workspace_roots; do not retry.` |
| `workspace_path_not_found` | no | null | never | Check the path inside the configured workspace; do not guess. | `Error: the workspace file was not found. Check the path inside the configured root; do not retry.` |
| `workspace_path_outside_root` | no | null | never | Use only a regular file inside a configured workspace root; do not retry. | `Error: the path is outside the configured workspace roots. Use only files inside them; do not retry.` |
| `workspace_path_ambiguous` | no | null | never | Pass an absolute path, or configure exactly one workspace root. | `Error: a relative path is ambiguous with multiple workspace roots. Pass an absolute path; do not retry.` |
| `workspace_path_not_regular` | no | null | never | Pass a regular file path, not a directory or device. | `Error: the workspace path is not a regular file. Pass a file, not a directory or device.` |
| `workspace_path_symlink` | no | null | never | Pass the real file path; links, junctions and reparse points are refused. | `Error: the workspace path is a link or reparse point. Pass the real file path; do not retry.` |
| `media_too_large` | no | null | never | Use a smaller file within `media.max_upload_bytes`. | `Error: the file is too large for media ingress. Use a smaller file; do not retry.` |
| `media_type_rejected` | no | null | never | Use a supported media type detected by content. | `Error: that file type is not accepted. Use a supported media type.` |
| `media_quota_exceeded` | yes | 60 | never | Wait for cleanup or free media quota, then retry once. | `Error: the media store quota is full. Retry after 60s or free space.` |
| `media_disk_full` | yes | 60 | never | Free disk space, then retry once. | `Error: not enough disk space; nothing was stored. Retry after 60s.` |
| `storage_busy` | yes | 5 | optional (if already ingested and `ready`) | Retry after 5s; if `artifact_id` is present call `send_file` instead. | `Error: storage is busy. Retry after 5s.` |
| `telegram_unavailable` | yes | 5 | present when ingested | Retry `send_file` with the returned `artifact_id` after 5s; do not re-ingest. | `Error: Telegram is not reachable; nothing was delivered. Retry after 5s.` |
| `telegram_rejected` | no | null | present when ingested | Do not retry; tell the owner to restart the bot; the `artifact_id` may be sent later via `send_file`. | `Error: Telegram rejected the upload; the owner must restart the bot. Do not retry.` |
| `telegram_too_large` | no | null | present when ingested | Do not retry this file; tell the owner it exceeds the upload limit. | `Error: the file exceeds Telegram's upload limit. Do not retry; tell the owner.` |

Generic gateway errors also remain possible for this tool: `invalid_argument` (schema/type,
missing/overlong `path`, unknown field, secret-shaped caption — never echoing the path),
`rate_limited`, `gateway_shutting_down`, `internal`. The 14 codes above are added to the
tool-level vocabulary in `INTERFACES.md` §3.14.2 for `send_workspace_file`; the pre-ingest
workspace codes are also added to the §4.4.2 application taxonomy. `media_*` and `storage_busy`
already exist there; for this tool the handler returns them directly (not aliased through
`artifact_too_large`).

### 5. Success result and pipeline

Success returns `status` (`delivered` or `queued`), `send_id` (`snd_…`), `artifact_id`
(`art_…`), `size_bytes`, `sha256`, `kind` (the stored detected kind), `caption` (echo or
`null`) and `server_time`. The path and original filename are not returned. The caption runs
through the same pre-send pipeline as `send_file` (§3.7.5): sanitise, sentinel-neutralise,
secret-shape scan, plain text, no previews. A secret-shaped caption refuses the whole call
before ingestion. Each call that passes resolution ingests a new artifact; the send dedupe key
is `(artifact_id, owner_chat)` for 600 s, identical to `send_file`. If ingestion suhistory-redacted but
upload failed, the returned `artifact_id` lets a later `send_file` reuse the stored artifact
without touching the workspace again.

### 6. Tool set impact: six → seven

This is a contract change recorded in `INTERFACES.md` §6 under **v1.1** (accepted
2026-12-14; `send_workspace_file` implemented by P7-8/P7-9, not available until P7-9). It
touches:

- §3.5 tool catalogue: row 7 added; tool allowlist becomes exactly seven names.
- §3.7.7: new schema, description, result and error table.
- §3.14.2 and §4.4.2: new error codes.
- §3.2.3 `/healthz` reports `"tools": 7`; §3.3.3 discovery advertises seven tools; §3.2.4,
  §3.4.3 and §3.16 wording updated from six to seven.
- §3.16 path-safety row: `send_workspace_file` is the only tool accepting a path, read-only and
  server-contained; release grep expects seven tool names.
- §4.5.3 `media.workspace_roots` row; §4.5.5 restart-required list.
- `gateway.rate_limits.send_file` (10/min) is shared; no new gateway key.
- Studio discovers the tool through the existing static `tools/list`; tool name becomes
  `mcp__<server_id>__send_workspace_file`. No Studio setting or database change is required
  beyond the existing MCP server registration (P7-4).
- Blast radius of a leaked gateway token grows from "send/ask/approve/read health" to also
  "read a regular file inside the owner-configured workspace roots and send it to the owner's
  private chat". It still cannot write, delete, execute, escape the roots or reach another
  chat; the owner must configure narrow roots.

### 7. Alternatives considered and rejected

| Alternative | Why rejected |
| --- | --- |
| Base64/file bytes in a tool argument | Model-generated JSON, 256 KiB gateway body cap, 4 MiB Studio MCP cap, no binary stream, bytes cross the model layer, huge token cost. |
| Accept any path the model supplies | Violates AGENTS rule 3/5 and ADR-002 §8; a single prompt injection could exfiltrate any file readable by the process. |
| Let Studio's own tools upload to Telegram | Studio has no such gateway capability; we must not modify Studio or duplicate its tool execution (ADR-001, ADR-002 §6). |
| New tool taking a directory / glob / ZIP | Adds recursive traversal, archive bombs and quota amplification; not needed for a single generated file. |
| Follow symlinks / junctions inside a root | Escapes the owner-configured boundary; refused by `workspace_path_symlink`. |
| Fetch a URL instead of a path | Removes the owner-root boundary and adds SSRF/network egress; refused. |
| Reuse `send_file` with a path-shaped `artifact_id` | Breaks the opaque-id contract and `artifact_id` schema; schema failures must cause zero filesystem access. |
| Require a global approval card for every file | `send_workspace_file` already routes only to the owner's private chat and is bounded to owner-configured roots; an extra card per file recreates the noise ADR-002 removed. The owner controls exposure through the roots. |
| Default root = user home or drive root | Too broad by default; the generic sandbox is narrow and missing-by-default fails closed with `workspace_root_not_configured`. |

## Consequences

**Positive**

- A Studio agent can deliver a locally generated file to its owner's Telegram without a shell,
  a write path, or exposing arbitrary filesystem access.
- Containment is enforced by the server, not by prompt wording; the model only supplies a path.
- Existing tools and the downstream `send_file` contract are untouched; `workspace_roots: []`
  disables the new tool cleanly.
- No user-specific path or secret is committed; the default is a runtime `Path.home()` value.

**Negative / accepted**

- A token holder can now read files the owner placed under a configured root. Mitigation:
  narrow roots, default sandbox, read-only, regular files only, no traversal/links, rate limit
  shared with `send_file`, audit without path. The residual was accepted on 2026-12-14 with
  conditions C1/C2/C5 (closed; see Review conditions) and remains bounded by C3/C4/C6/C7
  before the tool is enabled or released.
- One more tool competes for Studio's discovery/tool list and the global 120/min limit.
- Hardlink and Windows short-name/network-filesystem edge cases remain documented residuals.

**Neutral**

- `media.workspace_roots` requires a restart to change; no hot reload.
- The media resolver (`P5-10`) and MCP tool handler are separate implementation tasks; this ADR
  and the config field define their contract only.

## Follow-ups

- P5-10 (`media-engineer`): implement `WorkspaceFileIngress` / resolver with the pipeline,
  typed errors and tests above.
- Gateway tool implementation (integration + QA): add `send_workspace_file` to catalogue,
  handlers, rate-limit sharing, and tests (schema, discovery count 7, error table, no path in
  logs/errors, retry via `send_file`). P7-7b already added the `ERROR_SPECS`/`GATEWAY_CODES`
  rows and config guardrails.
- `security-engineer`: cross-review the containment model and residual risks; update
  `docs/THREAT_MODEL.md`/`docs/SECURITY.md` if conditions are added.
- `devops-engineer`: add `media.workspace_roots` to `config.example.yaml` and
  `docs/CONFIGURATION.md` (owned paths outside P7-7; C7).
- `project-orchestrator`: accepted 2026-12-14; status is **Accepted** and
  `INTERFACES.md` v1.1 is frozen as Accepted. C3/C4/C6/C7 remain binding before enabling
  `send_workspace_file`/release.

## Compliance checks

- `grep` for `workspace_roots` must not reveal a commit-time user home path.
- Config validation must reject the lexical forms in §2 without echoing the value.
- Tool results, errors and logs must contain neither the raw path nor file bytes; only
  `artifact_id`/`sha256`/`size_bytes` and `args_digest`.
- Every error row in §3.7.7 must be present in `docs/INTERFACES.md` and covered by tests.
- `errors.py`/`GATEWAY_CODES` includes the new codes as of P7-7b; config guardrails (max 16
  roots, no filesystem/drive root, protected runtime ancestors of home/Studio/temp/Windows
  directories, no protected-path overlap) are enforced as of P7-7b and P7-7d (C1).

## Review conditions (P7-7C)

ADR status is **Accepted** (2026-12-14). The security review returned CONDITIONS; tracking
lives in `docs/tasks/P7-7d-workspace-conditions.md` and `docs/progress/P7-7C_ADR_REVIEW.md`.
C1, C2 and C5 are closed; C3, C4, C6 and C7 remain binding before enabling
`send_workspace_file`/release.

- **C1 (High) — CLOSED** (`config.py`, `tests/unit/core/test_workspace_roots.py`; commit
  `history-redacted` "fix(config): reject dangerous workspace root ancestors"): roots equal to or
  ancestors of home, `~/.unsloth`, `~/.unsloth/studio`, the system temporary directory and
  the Windows system/Users/Public directories are rejected; the default sandbox and its
  descendants remain allowed; protected-path overlap is unchanged; custom roots emit a
  path-free config warning.
- **C2 (High) — CLOSED** (`media/workspace.py`, resolver tests; commit `history-redacted`
  "fix(media): reject unusable workspace roots before access"): a configured root is usable
  only if it exists, is a directory and is not a symlink/junction/reparse point; no usable
  root returns `workspace_root_not_configured` before touching the requested path; the root
  is re-verified before open; components whose `.`/space-stripped form equals `..` (for
  example `.. `) are rejected lexically.
- **C5 (Medium) — CLOSED** (`docs/SECURITY.md`, `docs/THREAT_MODEL.md`; commit `history-redacted`
  "docs(security): accept workspace ingress residual and narrow-root policy"): accepted
  residual (any file under a configured root can be sent to the owner's Telegram without
  per-file approval), narrow-root policy, broad-root misconfiguration risk and hardlink
  wording recorded.
- **C3 (High) — OPEN, binding before enabling `send_workspace_file`** (integration + QA):
  §3.7.7 error envelope/messages, caption scan before ingest, shared 10/min bucket, zero FS
  on schema failure, tests.
- **C4 (High) — OPEN, binding before enabling `send_workspace_file`** (architecture +
  integration): audit rows for workspace ingest/send (`args_digest`, `artifact_id`,
  `sha256`, `size_bytes`; never path/filename/bytes), under P8-2-B1.
- **C6 (Medium) — OPEN, binding before release** (media + integration): memory bound ≤ 50
  MiB/call with concurrency handling/test and documented whole-file read residual.
- **C7 (Low) — OPEN, release hygiene** (architecture/devops): hardlink wording alignment and
  `media.workspace_roots` entries in `config.example.yaml`/`docs/CONFIGURATION.md`.

## Change record

| Date | Change | By |
| --- | --- | --- |
| 2026-12-14 | Proposed under P7-7 (ADR-004). Adds the seventh gateway tool `send_workspace_file`, `media.workspace_roots`, server-side containment and the 14-code error contract; records the six → seven tool impact and rejects base64 ingress. Status **Proposed** pending security review and orchestrator acceptance. | `architecture-engineer` |
| 2026-12-14 | **P7-7b implementation of shared pieces (still Proposed).** Added the 14 workspace/send codes to `errors.py` `ERROR_SPECS`/`GATEWAY_CODES` with ≤300-char messages and retryable flags, and added config guardrails to `media.workspace_roots` (max 16 roots; reject filesystem/drive root and the home directory itself; reject overlap with `app.data_dir`, `app.secrets_dir`, `app.log_dir`, `security.secret_file`, `security.audit_dir` or the config file after resolve without requiring existence). Missing non-overlapping directories remain allowed. | `architecture-engineer` |
| 2026-12-14 | **P7-7d C1 applied (status remains Proposed).** `media.workspace_roots` rejects any root equal to or an ancestor of home, `~/.unsloth`, `~/.unsloth/studio`, the system temporary directory and the Windows system/Users/Public directories; default sandbox and nested sandbox roots remain allowed; symmetric protected-path overlap is unchanged; custom roots log a path-free warning. C2/C5 remain open. | `architecture-engineer` |
| 2026-12-14 | **Accepted by `project-orchestrator` (status Proposed → Accepted).** P7-7C conditions C1 (commit `history-redacted`), C2 (commit `history-redacted`) and C5 (commit `history-redacted`) are closed; `docs/INTERFACES.md` v1.1 is frozen as Accepted. C3/C4/C6/C7 remain binding before enabling `send_workspace_file` (P7-8/P7-9) or release; the tool is not available until P7-9. | `architecture-engineer` |
