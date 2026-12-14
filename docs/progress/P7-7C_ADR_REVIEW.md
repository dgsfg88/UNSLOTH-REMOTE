# P7-7c — Security review of ADR-004 workspace file ingress

- Date: 2026-12-14
- Reviewer: `security-engineer`
- Task: `docs/tasks/P7-7c-adr-review.md`
- Reviewed: ADR-004 (Proposed), `docs/INTERFACES.md` §3.5/§3.7.7/§3.14.2/§3.16/§4.4.2/§4.5.3, `src/unsloth_remote/media/workspace.py` (P5-10), `src/unsloth_remote/config.py` workspace-root guardrails (P7-7b), `src/unsloth_remote/errors.py` (P7-7b), `src/unsloth_remote/mcp/gateway_tools.py` error helper, `docs/SECURITY.md` §1/§2/§8/§9, `docs/THREAT_MODEL.md`.
- Scope of this task: review only. No ADR, INTERFACES, source or test was edited.

## Verdict: CONDITIONS (not PASS yet)

The direction is sound: read-only, server-side containment, one descriptor, no writes,
no shell, generated artifact ids, no path/body in errors/logs, shared rate limit and
`workspace_roots: []` as a kill switch. The contract is acceptable **only after** the
must-fix conditions below are closed. C1 and C2 are **must-fix-before-accept**;
C3–C5 are binding before `send_workspace_file` is enabled; C6/C7 are documentation /
hardening conditions.

| ID | Severity | Owner | Must-fix-before-accept | Required change |
| --- | --- | --- | --- | --- |
| **C1** | High | `architecture-engineer` (`config.py`) | **Yes** | Extend `media.workspace_roots` guardrails beyond exact home/overlap: reject any root that is equal to or an **ancestor** of `Path.home()`, of Studio's state directory `Path.home()/".unsloth"/"studio"` (and `Path.home()/".unsloth"`; the default sandbox remains allowed as a descendant), or of `tempfile.gettempdir()`. The current guardrails allow `C:\Users`, `C:\Windows`, `C:\Windows\Temp`, the system temp directory, `C:\Users\Public`, `~/.unsloth` and `~/.unsloth/studio` (evidence below). A root at `~/.unsloth/studio` exposes Studio's `auth.db` / `agent_api_key.json` state, conflicting with ADR-001 §2 and the "never open Studio's databases" rule; `C:\Users` on a shared host exposes other profiles; system/public temp directories are shared writable. Also document in `config.example.yaml`/`docs/CONFIGURATION.md` (devops follow-up) that roots must be dedicated directories, never a project root containing `.env`/`.git` or an OS/system directory; add tests for each rejected ancestor/Studio/temp case. |
| **C2** | High | `media-engineer` (`media/workspace.py`, tests) | **Yes** | Implement ADR §3 steps 1 and 5 in the resolver: a configured root is usable only if it exists, is a directory, and its `lstat` is not a symlink/junction/reparse point; if no root is usable, return `workspace_root_not_configured` **before** touching the requested path; also re-verify the root itself (not only components below it) before open. Currently a **symlinked/junction root is followed and accepted** (evidence below), and a missing root returns `workspace_path_not_found` (the existing test `test_missing_and_directory_and_root_missing` encodes the wrong expectation; update it). Add tests for symlink root, junction root, file-as-root, broken-link root and missing root. In `_validate_syntax`, also reject components whose `rstrip(" .")` equals `".."` (`.. `), even though the later `realpath`+`commonpath` check rejected the probe: fail-fast lexical defense in depth. |
| **C3** | High (for tool enablement) | `unsloth-integration-engineer` (+ QA) | No — binding before P7-8 activation; fix now if implemented together | Implement the §3.7.7 error envelope exactly. Today `mcp/gateway_tools.py::model_facing_sentence` has **no rows** for the 12 new tool codes and renders the generic `internal` sentence for every one (evidence below); add the exact §3.7.7 messages and `next_action`, put optional `artifact_id`/`next_action` **inside `structuredContent.error`** (current `_failure(extra=...)` merges `extra` at `structuredContent` top level), keep `retry_after_s` null/omitted when not retryable, and emit `artifact_id` only when the file was ingested and `ready` (including `telegram_unavailable`/`telegram_rejected`/`telegram_too_large`/`storage_busy` per the table). Also: run the caption sanitise→sentinel-neutralise→secret-scan pipeline **before ingestion**, share the `gateway.rate_limits.send_file` 10/min bucket (do not create a second bucket), perform zero filesystem access on schema/type/length failure, and add tests for every error row, no path/filename/body in logs/errors/results, `artifact_id` on egress failure, rate-bucket sharing, and caption secret refusal. |
| **C4** | High (audit completeness) | `architecture-engineer` + `unsloth-integration-engineer` | No — binding before P7-8 activation, not an accepted risk | `send_workspace_file` and workspace ingest must write the SR-32 audit row (`tool`, `outcome`, `error_code`, `args_digest`, optional `artifact_id`/`sha256`/`size_bytes`; never raw path, filename, bytes or token). This is a new capability under the open **P8-2-B1** audit-wiring blocker; the workspace tool must not ship while audit rows for its calls/ingests are missing. Add an integration test asserting one row per call/error with no path/filename. |
| **C5** | Medium | `security-engineer` (after orchestrator direction) | **Yes (documentation acceptance of residual)** | Record in `docs/THREAT_MODEL.md`/`docs/SECURITY.md` the new threat and accepted residual: any file under a configured root can be sent to the owner's Telegram (third-party cloud + device history, AR-9) by a prompt-injected agent or token holder **without per-file Telegram approval**; the model never receives bytes and the recipient is always the owner chat. Add the root-policy rule (dedicated narrow directories, default sandbox, never secrets/credentials/Studio state) and the broad-root owner-misconfiguration risk. Also update the hardlink wording: the resolver rejects `st_nlink > 1`, so the residual is only filesystems that misreport link counts (C7) and non-local/network mapped filesystems/8.3 short names. |
| **C6** | Medium | `media-engineer` + `unsloth-integration-engineer` | No — document/implement before release | Memory read cap is verified ≤ 50 MiB per call (`effective_limit_bytes = min(media.max_upload_bytes, gateway.max_artifact_bytes, TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES)`, all bounded at 52 428 800 bytes = 50 MiB by config and constant). The read is whole-file-in-memory (`_read_capped`), so N concurrent calls can multiply memory; add a concurrency bound for workspace ingest/send (or document the accepted residual with the shared 10/min rate limit/global limit) and test that an oversize file is refused before a stored artifact exists. |
| **C7** | Low | `architecture-engineer` (ADR/doc wording) | No | Align ADR-004 §3 residual wording with the implemented `st_nlink > 1` rejection; add `config.example.yaml`/`docs/CONFIGURATION.md` entries for `media.workspace_roots` (devops follow-up) with the owner warning from C1. |

**Approval question (task item 4):** per-file Telegram approval is **not required**
provided C1/C2/C5 are applied. The tool is bounded to owner-configured roots, routes
only to the owner's private chat, never writes/deletes/executes, returns no bytes to
the model, shares the `send_file` 10/min bucket and dedupes per `(artifact_id, owner_chat)`
for 600 s. The accepted residual is **exfiltration of any file under a configured root
to the owner's Telegram cloud/chat without an extra human confirmation** (and owner
attention noise); the mitigation is narrow root policy, default sandbox, protected-path
overlap checks and C1/C5. If the orchestrator does not accept that residual, the
alternative is an approval card for sends from roots outside the default sandbox —
not a blanket card for the default sandbox.

## Assessment detail

### 1. Path containment, links, TOCTOU, descriptor

Verified in `media/workspace.py` and tests (223 passed, no skips):

- Lexical validation before filesystem access rejects empty/NUL/control chars, UNC
  (`\\`, `//`), device namespace (`\\?\`, `\\.\`, leading `\`), drive-relative
  (`C:foo`), ADS/extra colons, Windows device names, and any `..` component.
- Relative paths only with exactly one root (`workspace_path_ambiguous` otherwise);
  absolute paths must be lexically contained using `normcase`/`normpath`/`commonpath`;
  nested roots choose the most specific; cross-drive `ValueError` is not contained.
- Components below the root are `lstat`-checked for symlink/junction/reparse; a second
  `realpath` + `commonpath` containment check runs before open; a final `commonpath`
  check plus `O_NOFOLLOW` on the candidate.
- One descriptor start-to-finish: pre-open `lstat`, regular-file check, `st_nlink`
  hardlink refusal, size cap before open, `O_NOFOLLOW`/`O_BINARY` open, `fstat`
  `(st_dev, st_ino)` identity match, size cap on descriptor, bounded streaming read
  (`_read_capped` aborts at limit), length equals `st_size`, magic-byte MIME, then
  `save_artifact`. Test `test_single_descriptor_open_and_no_follow` asserts exactly one
  open of the target with `O_NOFOLLOW` where available.
- Hardlinks are rejected on `st_nlink > 1` (`test_hardlink_rejected_when_supported`
  passed). Residual: filesystems that do not report link counts reliably; local
  concurrent modification after open yields the bytes actually read (hash/size are of
  the read bytes; size change fails closed via length check). 8.3 short names / case
  insensitive aliases and network/mapped filesystems remain documented residuals.

### 2. Root guardrails (P7-7b)

Verified: max 16 enforced; filesystem/drive root rejected; home directory itself
rejected; overlap with `app.data_dir`, `app.secrets_dir`, `app.log_dir`,
`security.secret_file`, `security.audit_dir` and the selected config file rejected using
resolved paths without requiring existence; missing non-overlapping directory allowed;
empty list disables; validation errors never echo paths; `workspace_roots` not hot
reloadable. Tests in `tests/unit/core/test_workspace_roots.py` cover these.

Gaps found = C1 (ancestors/Studio state/temp/public/system dirs) and C2 (resolver root
usability/link handling). Missing root allowed at config time is correct, but the
tool-time error must follow ADR §3 step 1 (`workspace_root_not_configured`).

### 3. Seventh tool contract

- Rate limit 10/min sharing `gateway.rate_limits.send_file` (no new key) — contract
  correct; verify in P7-8 that the bucket is shared, not duplicated (C3).
- Caption: same pipeline as `send_file`, secret-shaped caption refuses before
  ingestion (no new ingestion); verify in P7-8 (C3).
- Audit/no leak: contract and `workspace.py` log only `artifact_id`/size/detected_mime;
  tests assert no root path, filename or body in logs/errors/context. Audit DB wiring
  is the open P8-2-B1 blocker and needs workspace coverage (C4).
- Error table: 14 codes registered in `errors.py` (`ERROR_SPECS` 56 rows/58 codes,
  `GATEWAY_CODES` 27 codes) with correct retryability (only `media_quota_exceeded`,
  `media_disk_full`, `storage_busy`, `telegram_unavailable` retryable) and direct
  mapping; messages ≤300 chars, no secret/path fragments (`tests/unit/core/test_errors.py`).
  `artifact_id` on post-ingest egress failures (`storage_busy` optional,
  `telegram_unavailable`/`telegram_rejected`/`telegram_too_large` present) is correct
  in the contract. **Implementation gap:** `model_facing_sentence` currently lacks all
  new rows (renders `internal`), and `_failure(extra=...)` puts extra fields at the
  top level instead of `structuredContent.error` (C3). The `errors.py` application
  sentences are shorter templates while §3.7.7 freezes the full tool sentences; the
  gateway layer must use the §3.7.7 sentences, not the fallback.

### 4. Memory cap (task item 5)

`effective_limit_bytes()` = `min(media.max_upload_bytes, gateway.max_artifact_bytes,
TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES)`; config fields have `le=52_428_800` and the
constant is 50 × 1024 × 1024, so the hard cap is **≤ 50 MiB**. Oversize is rejected
pre-open and while streaming; test confirms no artifact or temp left. Residual memory
amplification from whole-file reads under concurrency = C6.

## Evidence and commands

All commands run from the repository root on Windows with the project venv. No real
credentials were used.

### Executed test suite

```powershell
.venv\Scripts\python.exe -m pytest tests/unit/media/test_workspace.py tests/unit/core/test_workspace_roots.py tests/unit/core/test_workspace_contract.py tests/integration/media/test_workspace_integration.py tests/unit/core/test_errors.py -q -rs
# 223 passed in 1.42s (0 skipped)
.venv\Scripts\python.exe -m pytest tests/unit/core/test_config.py -q
# 102 passed in 0.63s
```

### Ad-hoc probe: root link accepted / missing root code / guardrails matrix

Inline Python against `WorkspaceFileIngress` and `config._check_workspace_roots` in a
temporary directory (no repository files modified). Output (paths abbreviated):

```
root_link_created True
SYMLINK_ROOT_ACCEPTED art_0000000000000000000001 69
MISSING_ROOT_CODE workspace_path_not_found
ROOT_ALLOWED system_temp <TEMP>
ROOT_ALLOWED windows_temp C:\Windows\Temp
ROOT_ALLOWED home_parent <HOME_PARENT>
ROOT_ALLOWED studio_parent <HOME>\.unsloth\studio
ROOT_ALLOWED unsloth_parent <HOME>\.unsloth
ROOT_ALLOWED users_public C:\Users\Public
ROOT_ALLOWED windows_dir C:\Windows
ROOT_ALLOWED sandbox_default <HOME>\.unsloth\studio\sandbox
ROOT_ALLOWED other D:\ws
```

A separate probe of Windows trailing-space traversal forms (`.. \secret.png`,
`...\secret.png`, `.. .\secret.png`, `. \secret.png`, `..\secret.png`) was rejected
with `workspace_path_outside_root` by the `realpath` containment check (no escape), but
the lexical validator does not reject the `.. ` form (C2 hardening).

### Ad-hoc probe: gateway error helper

```
model_facing_sentence("workspace_root_not_configured") -> "Error: internal gateway error. Retry once; if it repeats, tell the owner."
... (same for all 12 new workspace/send tool codes)
```

### Secret scan of new/changed docs and tests

Regex scan (`urg_[A-Za-z0-9_-]{20,}`, `sk-unsloth-[A-Za-z0-9_-]{20,}`,
`\d{6,12}:[A-Za-z0-9_-]{30,}`, `Bearer\s+\S+`, private-key block) over ADR-004,
`docs/tasks/P7-7c-adr-review.md`, INTERFACES, SECURITY, THREAT_MODEL,
`tests/unit/core/test_workspace_roots.py`, `test_workspace_contract.py`,
`test_errors.py`, `tests/unit/media/test_workspace.py`,
`tests/integration/media/test_workspace_integration.py`:

- No real credential shapes in any file. Hits are documentation placeholders only
  (`Bearer <x>`, `Bearer <new>`, `Bearer <token>`) and the words `Bearer "` in the
  error-sentence test; `test_workspace_roots.py` builds synthetic fixtures by
  concatenation (`"sk-unsloth-" + "a"*32`, `"urg_" + "b"*43`, synthetic Telegram id),
  none matching a live credential shape. No user home path is committed in this
  evidence file or the reviewed docs/tests.

### Working tree

`git status --short` was clean before writing this file; this file is the only new
output of this task. No commit made.

## Residual risks (explicit)

1. **Exfiltration to Telegram without per-file approval** (accepted only with C5):
   prompt-injected or token-holding agent can send any regular file inside a configured
   root to the owner's chat; Telegram retains it (AR-9). Bounded by narrow root policy,
   read-only, no traversal/links/writes, 10/min shared limit, dedupe, audit.
2. **Hardlinks on filesystems with unreliable `st_nlink`**; **8.3 short names / case
   variants** on Windows; **network/mapped filesystems** (`st_dev`/`st_ino` semantics);
   local concurrent modification after open (same-size rewrite before read; hash/size
   describe the bytes actually read).
3. **Memory amplification** from whole-file-in-memory read under concurrency (C6).
4. **Owner broad-root misconfiguration** — require C1 and C5 documentation; configuring
   a dedicated narrow root is the primary boundary.
5. **Audit retention/completeness** — P8-2-B1/B2 and C4 remain prerequisites for a
   complete workspace-send audit trail; not accepted risks.

## Required changes outside this task's edit scope (for orchestrator)

- `architecture-engineer`: C1 in `config.py` + tests; C7 wording/config docs handoff.
- `media-engineer`: C2 in `media/workspace.py` + update/add tests; C6 concurrency bound
  or documented residual.
- `unsloth-integration-engineer` + QA: C3 (`gateway_tools.py` sentences/envelope,
  caption pipeline, shared rate bucket, no FS on schema failure, tests) and C4 audit
  wiring.
- `devops-engineer`: add `media.workspace_roots` to `config.example.yaml` and
  `docs/CONFIGURATION.md` with the narrow-root warning (ADR follow-up).
- `security-engineer`: C5 update `docs/SECURITY.md` / `docs/THREAT_MODEL.md` once the
  orchestrator accepts the residual and conditions; add workspace threat/test rows.
