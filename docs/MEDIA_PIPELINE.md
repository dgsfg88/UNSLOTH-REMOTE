# Media Pipeline — Storage, Validation and Artifact Egress

Status: **P5-1 / P5-3 / P5-8 foundation and P5-10 workspace resolver
implemented**. P5-2 (Telegram downloader) and P5-4..P5-7 (image/audio/video/
documents processing) are not implemented yet; see "Unsupported and optional"
below for the exact boundary.
Normative controls: `docs/SECURITY.md` §8 (MC-01…MC-20), `docs/INTERFACES.md`
§4.2.5/§4.2.9, §3.7.5 and `docs/THREAT_MODEL.md` TM-54…TM-61/MT-01…MT-18.

## 1. Module map

| File | Responsibility |
| --- | --- |
| `src/unsloth_remote/media/errors.py` | Media-layer `UnslothRemoteError` helpers (frozen §4.4.2 codes; no filename/path/bytes in messages). |
| `src/unsloth_remote/media/validators.py` | Magic-byte MIME detection, size caps, filename sanitisation, central-directory-only ZIP/OOXML inspection, allow/deny lists. |
| `src/unsloth_remote/media/storage.py` | Directory layout, private temp creation, containment checks, atomic commit, streaming hash/copy, usage accounting. |
| `src/unsloth_remote/media/store.py` | `FileMediaStore` (`ports.MediaStore`) and `OpenEgressHandle` (`ports.EgressHandle`); metadata via the storage `media_files` repository. |
| `src/unsloth_remote/media/egress.py` | `MediaArtifactEgress` (`ports.ArtifactEgressPort`), dedupe/reuse through `media_sends`, injected `TelegramFileUploader`. |
| `src/unsloth_remote/media/workspace.py` | `WorkspaceFileIngress` (P5-10): safe resolver/ingest over configured workspace roots for the future `send_workspace_file` tool. |
| `src/unsloth_remote/media/audit.py` | `MediaAuditHook` (`Callable[[str, Mapping[str, Any]], None]`) and `emit_media_audit`: optional injected audit hook for media events (P8-2-B1c-M), failure-isolated. |

Media imports only `config`, `monitoring`, `storage`, `errors` and `ports`
(§4.1.2). It **never imports `telegram`**; the upload seam is the injected
`TelegramFileUploader` protocol. No `subprocess`, shell, `eval` or `exec` is
used anywhere in `media/**`.

## 2. Supported format matrix

Detection is authoritative by content signature (MC-02); the declared extension
and Telegram's `mime_type` are stored only as untrusted metadata `declared_mime`.
Column "verified" means covered by executable tests in this task.

| Detected MIME | Kind | Detected by | Status | Notes |
| --- | --- | --- | --- | --- |
| `image/png` | image | PNG signature + `IHDR` | **verified** | Rejects malformed header, zero dimensions and declared pixels > `media.max_image_pixels` (MC-18 header cap only; no decode). |
| `image/jpeg` | image | `FF D8 FF` SOI | **verified** | Byte-preserving storage; no EXIF inspection/rewrite (MC-14). |
| `image/webp` | image | `RIFF…WEBP` + VP8/VP8L/VP8X chunk tag | **verified** | Header sanity only. |
| `image/gif` | image | `GIF87a`/`GIF89a` + logical screen size | **verified** | Pixel cap checked from header; animated GIF is not distinguished from static (see §9). |
| `application/pdf` | document | `%PDF-<digit>` + `%%EOF` tail | **verified** | Never rendered/parsed; no embedded-file inspection (MC-15). |
| `text/plain`, `text/markdown`, `text/csv` | document | Valid UTF-8, no control bytes, ≤ `media.max_text_bytes` | **verified** | Markdown/CSV are accepted as UTF-8 text and typed `text/plain`; content never decides the subtype by extension. |
| `application/json` | document | Valid UTF-8 whose stripped body starts with `{`/`[` and parses as JSON | **verified** | Invalid JSON text falls back to `text/plain`. |
| `audio/ogg` | audio | `OggS` version 0 page header | **verified (storage only)** | Opus/Vorbis bytes accepted; no transcoding or transcription. Ogg video (`theora`) refused. |
| `audio/mpeg` | audio | `ID3` tag or MPEG frame sync | **verified (storage only)** | No music-metadata parsing; no transcription. |
| `audio/wav` | audio | `RIFF…WAVE` + `fmt ` chunk | **verified (storage only)** | No transcription; no conversion. |
| `video/mp4` | video | `ftyp` box at offset 4 | **verified (storage only)** | Metadata/bytes only; no decode, no frame extraction, no vision pipeline (P5-6). |
| `application/zip` | document | ZIP local/empty/spanned signatures + central directory | **verified** | Opaque container; central directory inspected only, never extracted (MC-08). |
| OOXML docx/xlsx | document | ZIP containing `[Content_Types].xml` + `word/document.xml` / `xl/workbook.xml` | **verified** | Same ZIP safety checks in full (MC-15); macro-enabled (`vbaProject.bin`) refused. |

### Refused (terminal `media_type_rejected` or `media_quarantined`)

- Executables/scripts: `MZ`/PE, `ELF`, Mach-O/Java class magic, shebang `#!`,
  and declared extensions `.exe .dll .com .bat .cmd .ps1 .psm1 .sh .bash .zsh
  .js .mjs .cjs .vbs .vbe .jse .wsf .wsh .scr .lnk .jar .msi .msp .hta .reg
  .pif .msc .cpl .inf .py .pyw .pl .rb .php`.
- Active content: HTML (`<!doctype html`, `<html`, `<head`, `<body`, `<script`)
  and SVG (`<svg`, XML+SVG, SVG doctype).
- JAR manifests (`META-INF/MANIFEST.MF`) and macro-enabled OOXML.
- Unknown or ambiguous binary signatures (never accepted as
  `application/octet-stream`).
- Corrupt/unsafe allowed containers (`media_quarantined`): bad PNG header,
  malformed PDF without `%%EOF`, malformed/truncated ZIP, ZIP limits/traversal/
  encryption/symlink violations.
- Over cap (`media_too_large` / `artifact_too_large`).

## 3. Limits and settings

All values come from `Settings.media.*` / `Settings.gateway.*` (never silently
hardcoded). Defaults from §4.5.3:

| Setting | Default | Use |
| --- | --- | --- |
| `media.max_download_bytes` | 20 MiB | Hard cap while streaming an inbound file; also pre-checked against `declared_size_bytes` before any read. |
| `media.max_upload_bytes` | 50 MiB | Hard cap for locally saved egress artifacts and combined into the send cap. |
| `media.max_text_bytes` | 1 MiB | Cap for text/JSON validation; longer text is `media_too_large`. |
| `media.artifact_ttl_h` | 168 h (7 d) | `expires_at = created_at + ttl`; sweeper TTL. |
| `media.quota_bytes` | 5 GiB | Refuse ingest (`media_quota_exceeded`) and LRU-evict in sweep. |
| `media.tmp_ttl_s` | 3600 s | Temp-file expiry in `media.tmp_root` and `media.root/temporary`. |
| `media.max_image_pixels` | 40 000 000 | PNG/GIF header dimension cap. |
| `media.zip_max_entries` | 1000 | ZIP entry-count cap. |
| `media.zip_max_total_uncompressed` | 200 MiB | ZIP total declared uncompressed cap. |
| `media.zip_max_ratio` | 100:1 | Per-entry compression-ratio cap. |
| `media.cleanup_interval_s` | 900 s | Scheduler cadence (composition root calls `sweep`). |
| `gateway.max_artifact_bytes` | 50 MiB | Egress cap combined with `media.max_upload_bytes` and the Telegram ceiling. |
| `gateway.artifact_dedupe_window_s` | 600 s | Live `(artifact_id, owner_chat)` dedupe window in `media_sends`. |

Additional constants fixed by MC-08/MC-01 and exported by the media module:

- `ZIP_MAX_ENTRY_UNCOMPRESSED = 50 MiB` (per-entry declared uncompressed cap).
- `TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES = 50 MiB` (documented Bot API ceiling;
  combined with the configured caps via `min(...)` in
  `MediaArtifactEgress.effective_upload_limit_bytes()`). Re-verify against the
  installed Bot API version in P5-8b and at startup.
- `MAX_FILENAME_CHARS = 120` for the sanitised display name.

## 4. Storage layout and IDs

Configured under `media.root` (default `data/media`) and `media.tmp_root`
(default `data/tmp`, never the system temp dir, MC-16):

```
<media.root>/incoming/<YYYY>/<MM>/<DD>/<artifact_id>.<ext-of-detected-MIME>
<media.root>/outgoing/<YYYY>/<MM>/<DD>/<artifact_id>.<ext-of-detected-MIME>
<media.root>/temporary/      media-internal scratch, TTL-swept
<media.root>/thumbnails/     reserved for P5-4 thumbnails
<media.tmp_root>/            private staging for received bytes
```

- Artifact ids are minted through the injected `IdGenerator.new(IdKind.ARTIFACT)`
  and validated against `^art_[A-Za-z0-9_-]{22,40}$` (≥128 bits CSPRNG, M-3).
  A filename is **never** part of a path; `display_name` is sanitised metadata
  only. On-disk name = `<artifact_id>.<extension>` where the extension comes
  from the detected MIME type.
- Ingest pipeline (`FileMediaStore.ingest`):
  1. pre-check `declared_size_bytes` against the direction cap;
  2. stream chunks (sync `.read()` or async iterator) to a private temp file
     created with `O_EXCL`/0600 in `media.tmp_root`, updating SHA-256 and
     aborting the moment the cap is exceeded;
  3. validate/type the staged bytes (`media_too_large`, `media_type_rejected`,
     `media_quarantined`);
  4. refuse when `current usage + new size > quota_bytes`
     (`media_quota_exceeded`);
  5. allocate id + generated relative path; create a temp file beside the final
     path (`O_EXCL`, 0600), copy, flush, `fsync`, `os.replace` (MC-06), fsync
     directory on POSIX;
  6. insert the `media_files` row last (`state=ingesting`) and promote it to
     `ready` (`MediaRepository.mark_ready`), with `sha256`, `size_bytes`,
     `detected_mime`, `declared_mime`, sanitised `display_name`, `rel_path`,
     `owner_chat_id`, `direction`, `source_update_id`, `created_at`,
     `expires_at`;
  7. remove the staging file in `finally` on every path; on any failure the
     final file is removed and a half-created row is marked deleted.
- `FileMediaStore.save_artifact(...)` is an additive helper (not in the frozen
  protocol) for locally produced outgoing artifacts; it runs the same pipeline
  into `outgoing/`.
- SQLite receives metadata only — no BLOB, no file bytes, no caption, no user
  filename as a path (MC-10). Tests assert the PNG signature does not appear in
  the database/WAL bytes.
- `get(artifact_id, owner_chat_id)` is owner-scoped and returns `None` for
  unknown, foreign or deleted ids (indistinguishable).

## 5. Validators (`media/validators.py`)

### 5.1 MIME detection

- First 4 KiB magic table plus container checks (PDF tail, ZIP central
  directory, PNG/GIF dimensions, WAV `fmt `, MP4 `ftyp`, Ogg header).
- Text: UTF-8 strict, no NUL/forbidden controls, size ≤ `media.max_text_bytes`,
  HTML/SVG prefix/structure refusal, JSON parse detection.
- `declared_name` is consulted only for the MC-03 refused-extension belt and
  display sanitisation; it never selects the MIME type.
- `detect_mime_bytes(...)` wraps `detect_media_type(stream, size_bytes, settings,
  declared_name, size_limit)` for in-memory tests.

### 5.2 Filename sanitisation (`sanitize_filename`)

NFC-normalise; strip bidi controls (`U+202A–U+202E`, `U+2066–U+2069`,
`U+200E/F`); remove NUL; replace `/ \ : * ? " < > |` and control characters
with `_`; collapse whitespace; trim strip dots/spaces; collapse dot runs
(`..`, `...`); prefix `_` on Windows reserved device names (`CON`, `PRN`, `AUX`,
`NUL`, `COM1-9`, `LPT1-9`); cap at 120 characters. Result is metadata only.

### 5.3 ZIP / OOXML inspection (`inspect_zip`)

Central directory only (`zipfile.ZipFile(...).infolist()`); **nothing is
extracted or inflated** (`open`, `read`, `extract*` are never called on entries).
Rejected before any content access (`media_quarantined`, or
`media_type_rejected` for JAR/macro):

- more than `zip_max_entries` entries; empty/NUL/absolute/backslash/UNC/
  drive-letter/colon/`//`/`.`/`..` entry names;
- encrypted flags (`flag_bits & 0x1` or `& 0x40`);
- symlink or special Unix file types from `external_attr`; directory/file
  attribute contradictions;
- per-entry declared size > 50 MiB; total declared uncompressed >
  `zip_max_total_uncompressed`; compression ratio >
  `zip_max_ratio` (including declared data with zero compressed bytes);
- nested archive extensions (`.zip .jar .docx .xlsx .docm .xlsm .pptx .odt .ods
  .odp .rar .7z .gz .tgz .tar .bz2 .xz`);
- `META-INF/MANIFEST.MF` (JAR) and `vbaProject.bin` (macro-enabled OOXML).

OOXML classification uses central-directory names only. Corrupt central
directories raise `media_quarantined`.

## 6. Egress (`MediaArtifactEgress`)

`send(artifact_id, owner_chat_id, caption, deadline_s) -> SendReceipt`
implements §3.7.5 / MC-12:

1. **Artifact-id schema first**: malformed/path-shaped ids return
   `invalid_argument` with **zero** store calls / filesystem access.
2. Owner-scoped `MediaStore.get` → `None` gives `artifact_missing` (unknown and
   foreign are indistinguishable). `ingesting` gives `artifact_not_ready`;
   `quarantined`/`deleted` give `artifact_missing`.
3. `detected_mime` must be in the egress allowlist (same allowlist as ingest)
   and `size_bytes` ≤ `min(gateway.max_artifact_bytes, media.max_upload_bytes,
   TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES)`; ineligible MIME returns
   `media_type_rejected`, over-cap returns `artifact_too_large`.
4. `MediaStore.open_for_egress` resolves the generated path by metadata,
   checks containment/no symlink/reparse and file identity (`st_dev`/`st_ino`),
   opens the file **once**, re-hashes on that same descriptor, checks size and
   SHA-256, and returns an `EgressHandle` exposing **no `path` attribute**.
   Failures are `artifact_missing` / `artifact_checksum_mismatch`.
5. When a `MediaRepository` is injected, `(artifact_id, owner_chat)` dedupe and
   reservation go through `media_sends`:
   - a live `queued`/`delivered` row inside the window returns the first
     `send_id` with no upload;
   - a `failed` row is retried with `requeue_send` and the **same** `send_id`;
   - a new row is created with `reserve_send` (bumps `ref_count`).
   Without a repository the port still works (fresh `snd_` id, no dedupe).
6. Upload is delegated to the injected `TelegramFileUploader.upload(chat_id,
   handle, caption=..., filename=generated, mime=detected, deadline_s=...)`.
   The uploader reads the verified descriptor; media never touches the Bot API.
7. Success marks the send `delivered` (`telegram_message_id`, `delivered_at`)
   and returns `SendReceipt(ok=True, status="delivered", send_id, ...)`.
   Upload failure marks the send `failed` with the code and returns
   `SendReceipt(ok=False, status="failed", error_code=..., retry_after_s=...)`.
   A malformed id, missing artifact, checksum mismatch or oversized artifact
   never calls the uploader. A deduplicated live row returns
   `status="delivered"` or `"queued"` from the stored row.
8. The port never raises for a delivery failure; `asyncio.CancelledError`
   propagates after best-effort failure marking.

Caption handling: the port passes the already-sanitised, secret-scanned caption
from the gateway (`mcp/tools`) to the uploader unchanged; no caption text is
stored, logged or put in an event. `kind` is never derived from a model hint;
`SendReceipt.kind` is the stored kind.

## 6a. Workspace file ingress (`WorkspaceFileIngress`, P5-10)

`WorkspaceFileIngress(roots: Sequence[Path], store: FileMediaStore,
settings: Settings, owner_chat_id: int)` resolves one file from an
owner-configured workspace root and stores it as an outgoing artifact
(`direction="egress"`) through `FileMediaStore.save_artifact`. It has **no
config dependency**: the caller passes `settings.media.workspace_roots` (P7-7)
explicitly. No MCP tool or lifecycle wiring is included in this module.

### Roots model and resolution

- Roots are expanded (`~`), required to be absolute and free of `..`, and
  compared case-insensitively via `os.path.normcase` + `os.path.commonpath`.
  An empty root list fails at ingest with `workspace_root_not_configured`.
- **Root usability is validated before the requested path is touched** (C2):
  a usable root must exist, be a directory and its own `lstat` must not be a
  symlink, junction or reparse point. Missing roots, file-as-root and
  symlinked/junction/broken-link roots are unusable and skipped for path
  matching; if **no** configured root is usable, ingest fails with
  `workspace_root_not_configured`. The root selected for a path is re-verified
  immediately before open (not only the components below it).
- A **relative** path is accepted only when exactly one usable root is
  configured; otherwise `workspace_path_ambiguous` (including two usable roots
  that contain the same file). It is joined to the single usable root and
  containment-verified.
- An **absolute** path is accepted only inside a usable configured root. With
  nested roots the most specific (longest) root is selected deterministically.
  A missing target file inside a usable root remains `workspace_path_not_found`.
- Syntax is validated **before any target filesystem call** (MC-05): empty,
  NUL, control characters, UNC (`\\`, `//`) and device namespaces (`\\?\`,
  `\\.\`), alternate data streams (`:` outside an absolute Windows drive
  prefix), drive-relative forms (`C:foo`), `..` components **including trimmed
  forms such as `.. `, `.. .` and `...`** (Windows strips trailing spaces/dots,
  so these are rejected lexically as defense in depth), Windows reserved device
  names (`CON`, `PRN`, `AUX`, `NUL`, `COM1-9`, `LPT1-9`, including `.ext`
  forms) and root-relative Windows paths are refused with
  `workspace_path_outside_root`. A Windows drive path on POSIX is also
  refused.
- Every component **below** the configured root is checked with `lstat` for
  symlink/junction/reparse points (`workspace_path_symlink`); the target is
  additionally re-checked with `realpath` containment. Roots themselves must
  not be symlinks/junctions/reparse points.
- The target must be a regular file (`workspace_path_not_regular` for
  directories, devices, FIFOs/sockets, hard links with `st_nlink > 1`, or a
  file whose length changes between `lstat`/`fstat`/read).

### Single-descriptor read, validation and limits

1. `lstat` the target, then open **once** with
   `O_RDONLY | O_BINARY | O_NOFOLLOW` (where available).
2. `fstat` the same descriptor: re-check type/reparse, compare `st_dev`/
   `st_ino` with the `lstat`, re-check `st_nlink` and the size cap.
3. Read the bytes once in 64 KiB chunks with a hard cap, aborting immediately
   when exceeded; a length disagreement with `fstat` is refused.
4. Detect MIME with the existing magic-byte validator
   (`detect_mime_bytes(..., settings=settings.media, size_limit=cap)`), so the
   normal allowlist, denied extensions, ZIP/OOXML central-directory checks and
   text/JSON rules apply unchanged.
5. Call `store.save_artifact(bytes, owner_chat_id=..., direction="egress",
   declared_name=..., declared_mime=...)`, which revalidates, stages, hashes,
   enforces `media.quota_bytes` and commits atomically. `declared_name` defaults
   to the target basename and remains display metadata only; `declared_mime` is
   stored as untrusted metadata.

Effective workspace byte cap:
`min(media.max_upload_bytes, gateway.max_artifact_bytes,
TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES)` (`effective_limit_bytes()`), so a file
that could never be sent is refused early with `media_too_large`. Text/JSON
files are additionally bounded by `media.max_text_bytes`; ZIP/OOXML by the
MC-08 limits; stored size by `media.quota_bytes`.

### Error codes

| Code | Meaning |
| --- | --- |
| `workspace_root_not_configured` | No roots passed to the resolver, or no configured root is usable (missing, not a directory, symlink/junction/reparse). |
| `workspace_path_ambiguous` | Relative path supplied with zero or more than one usable root. |
| `workspace_path_outside_root` | Illegal path shape (syntax list above) or a path outside every usable configured root (lexical or `realpath`). |
| `workspace_path_symlink` | A component below the root, or the target, is a symlink, junction or reparse point. |
| `workspace_path_not_found` | Target file is missing or unreadable inside a usable root. |
| `workspace_path_not_regular` | Directory, device, FIFO/socket, hard-linked file, or file changed during the read. |
| `media_too_large` | Above the effective workspace cap or `media.max_text_bytes`. |
| `media_type_rejected` / `media_quarantined` | Magic-byte validator refusal (unknown/executable/HTML/SVG/denied extension/corrupt container). |
| `media_quota_exceeded` / `media_disk_full` | Raised by `save_artifact` from the store pipeline. |

All error messages, `user_message` and `context` are fixed strings with **no
path, filename or body**. The only success log is `media.workspace_ingested`
(`artifact_id`, `size_bytes`, `detected_mime`); rejections are not logged with
path data. No shell, subprocess or archive extraction is used.

### Tool/lifecycle seam (not wired here)

A future `send_workspace_file` tool needs, outside `media/**`:

1. `config.py` (P7-7): `media.workspace_roots: list[Path]` (already validated,
   absolute, no `..`).
2. `mcp/services.py`: a new field on `GatewayServices` (e.g. a structural
   `WorkspaceIngressPort` protocol exposing `async ingest(path, *,
   declared_name=None, declared_mime=None) -> MediaRecord`) alongside the
   existing `owner_chat_id`, `artifact`, etc.; `WorkspaceFileIngress`
   satisfies it structurally.
3. `lifecycle.py` `_start_gateway()` (where `GatewayServices(...)` is built):
   construct one `WorkspaceFileIngress(roots=settings.media.workspace_roots,
   store=self._media_store, settings=self._settings,
   owner_chat_id=self._owner_chat_id())` and pass it in; the tool then calls
   `ingest` followed by `services.artifact.send(record.artifact_id,
   services.owner_chat_id, caption, deadline_s)` (same egress path as
   `send_file`, sharing dedupe/rate limits/audit).
4. `errors.py`/INTERFACES §3.14.2 error registry rows for the new
   `workspace_*` codes (owned by architecture/security; until added,
   `UnslothRemoteError` accepts the codes but renders the generic fallback
   `user_message`). The tool layer owns `retryable`/`retry_after_s` mapping.

Residual: the `lstat`→open TOCTOU window is bounded by `O_NOFOLLOW`, the
`st_dev`/`st_ino` match and the size re-check (same accepted risk as MC-05 /
AR-1). Hard-link detection depends on `st_nlink`; filesystems that do not
report it reliably rely on the owner-only workspace ACL (MC-17).

## 7. Cleanup and retention (`FileMediaStore.sweep(now)`)

Order:

1. `MediaRepository.sweep_expired_sends(now)` — drop `media_sends` rows whose
   dedupe window ended.
2. `MediaRepository.reconcile_refs(now)` — recompute `ref_count` from still-live
   queued sends.
3. Count expired `ready` artifacts held by pending sends (`skipped_referenced`).
4. Delete expired `ready` artifacts with `ref_count = 0` via
   `cleanup_candidates` in batches; resolve each path with containment and
   never follow symlinks; remove the file, then `mark_deleted` (metadata kept).
   Per-file failures are counted, never raised.
5. Remove expired temp files from `media.tmp_root` and `media.root/temporary`
   whose mtime is older than `media.tmp_ttl_s`.
6. Quota LRU: while usage of `incoming/` + `outgoing/` exceeds
   `media.quota_bytes`, evict the least-recently-used ready artifact
   (`last_sent_at`, then `created_at`) that is not referenced; referenced
   artifacts are skipped, never evicted (MC-11).

`CleanupReport(deleted, freed_bytes, skipped_referenced, failures)` counts
artifact files and temp files in `deleted`/`freed_bytes`.

## 8. API summary

- `FileMediaStore(settings, repository, clock, ids, cwd=None, quota_bytes=None,
  audit=None)`
  - protocol: `ingest(req, origin)`, `get(id, owner)`, `open_for_egress(id,
    owner)`, `quarantine(id, reason)`, `sweep(now)`;
  - additive: `save_artifact(data, owner_chat_id, direction="egress", ...)`;
  - property: `audit_hook` (get/set) for late wiring of the optional hook.
- `MediaArtifactEgress(store, uploader, clock, ids, settings, repository=None,
  audit=None)`
  - protocol: `send(artifact_id, owner_chat_id, caption, deadline_s)`;
  - helper: `effective_upload_limit_bytes()`;
  - property: `audit_hook` (get/set).
- `media.audit`: `MediaAuditHook` (type alias) and
  `emit_media_audit(hook, event, fields)`.
- `media.validators`: `detect_media_type`, `detect_mime_bytes`, `inspect_zip`,
  `sanitize_filename`, `is_denied_extension`, `validate_egress_mime`,
  `extension_for_mime`, `kind_for_mime`, constants `ALLOWED_INGEST_MIME`,
  `EGRESS_ALLOWED_MIME`, `DENIED_EXTENSIONS`.
- `media.storage`: `MediaLayout`, `resolve_contained`, `create_private_temp`,
  `atomic_copy_into_place`, `hash_stream`, `iter_regular_files`,
  `directory_usage`, `validate_artifact_id`, `is_link_or_reparse`.
- `WorkspaceFileIngress(roots, store, settings, owner_chat_id)`
  - `async ingest(path, *, declared_name=None, declared_mime=None) -> MediaRecord`;
  - helper: `effective_limit_bytes()`.

### 8a. Audit hooks (P8-2-B1c-M)

`FileMediaStore` and `MediaArtifactEgress` accept an optional synchronous hook
`audit: Callable[[str, Mapping[str, Any]], None]` (constructor keyword `audit=`,
also settable later through the `audit_hook` property). Media never writes an
audit table row itself; the composition root supplies the hook adapter.

Emitted events carry only ids, enums, digests and counts — never a filesystem
path, workspace root, original filename, display name, caption, message body or
file bytes:

| Event | Fields |
| --- | --- |
| `media.ingested` | `artifact_id`, `sha256`, `size_bytes`, `detected_mime`, `direction` (`ingress`/`egress`), `outcome="ok"` |
| `media.ingest_failed` | `error_code`, `direction`, `outcome="failed"` (for store ingest pre-check/validation/quota/commit errors and for workspace pre-store resolution/MIME rejects; no artifact id/digest/size/path is reported) |
| `media.swept` | `deleted`, `expired`, `skipped`, `failed`, `freed_bytes`, `outcome` (`ok` when `failed == 0`, else `partial`) |
| `media.egress.delivered` | `send_id`, `artifact_id`, `status="delivered"`, `error_code=None`, `size_bytes`, `sha256` |
| `media.egress.queued` | same fields with `status="queued"` (live dedupe row, no upload) |
| `media.egress.failed` | same fields with `status="failed"` and the failure `error_code`; a malformed/path-shaped requested id is reported as `artifact_id=None`, never echoed |

Guarantees:

- A normal exception raised by the hook is swallowed and logged as
  `media.audit_hook_failed` with the event name and error class only; it never
  breaks ingest, sweep or send.
- `asyncio.CancelledError` propagates; a cancelled operation emits no failure
  event.
- `WorkspaceFileIngress` takes no separate hook: successful workspace ingests
  and store-level failures are audited through the store's hook
  (`direction="egress"`), and workspace pre-store rejections (path resolution,
  magic-byte validation) emit `media.ingest_failed` through
  `store.audit_hook` with `error_code` only.
- This task implements the media-side hook only. Persisting these events to
  `audit_logs` requires the lifecycle audit adapter to map the event names and
  pass the hook (owned by architecture/lifecycle; see §9).

Error codes emitted by media: `media_too_large`, `media_type_rejected`,
`media_quarantined`, `media_quota_exceeded`, `media_disk_full`,
`artifact_missing`, `artifact_not_ready`, `artifact_too_large`,
`artifact_checksum_mismatch`, `invalid_argument`,
`workspace_root_not_configured`, `workspace_path_not_found`,
`workspace_path_outside_root`, `workspace_path_ambiguous`,
`workspace_path_not_regular`, `workspace_path_symlink`.

## 9. Unsupported, conditional and known limitations

- **Workspace resolver has no MCP tool or lifecycle wiring yet (P5-10).**
  `WorkspaceFileIngress` is implemented and tested with explicit roots; the
  seventh `send_workspace_file` tool, `GatewayServices` field, lifecycle
  construction, `media.workspace_roots` config (P7-7) and INTERFACES/error
  registry rows are owned by other paths and listed in §6a.
- **No image processing / vision (P5-4).** No decoding, resizing, thumbnailing,
  EXIF stripping or navigation of Studio vision capabilities. PNG/GIF header
  pixel caps are enforced, but pixel content is never decoded. Animated GIFs are
  accepted and not distinguished from static GIFs (MC-03 says static; this is
  an explicit follow-up for P5-4 or a stricter validator).
- **No video pipeline (P5-6) and no FFmpeg/ffprobe.** `media.ffmpeg_path` is
  unused; frame extraction, probing and audio-track extraction are not
  implemented. FFmpeg detection/conversion (P5-5) is not implemented either;
  missing FFmpeg is therefore not yet surfaced as a message because no flow
  depends on it.
- **No transcription, audio understanding or speech generation (P5-5).**
  Audio/video bytes are stored and typed only. Do not claim transcription or TTS.
- **No document text extraction (P5-7).** PDFs/ZIPs/OOXML are classified and
  stored, never parsed for text or embedded files; no archive entry is ever
  written to disk or inflated.
- **ZIP verification depth.** Central-directory metadata is validated but
  entry CRC/content consistency is not checked because nothing is inflated;
  data-descriptor-vs-directory byte agreement and per-entry content magic are
  not validated (if text extraction is added in P5-7 it must stream each entry
  with its own byte cap). Nested archives are detected by entry extension only.
- **Active content inside containers.** A `.zip` or `.docx` may contain an
  executable as opaque bytes; it is never extracted or executed, and the
  container is only delivered to the owner on `send_file` if allowed.
- **Telegram transport not wired (P5-2 / P5-8b).** No downloader from Telegram
  exists yet; `MediaArtifactEgress` uses the injected uploader protocol and does
  not implement the Bot API call. `telegram/sender.py` uploader belongs to the
  telegram owner. Bot API size limits are represented by the exported constant
  and must be re-verified against the installed version.
- **Metadata cache for sync `open_for_egress`.** The frozen protocol method is
  synchronous while the storage repository is async; `FileMediaStore` keeps an
  in-memory cache populated by `ingest`/`save_artifact`/`get`/`quarantine`.
  `MediaArtifactEgress` always calls the owner-scoped async `get` immediately
  before `open_for_egress`. A direct caller of `open_for_egress` after a
  restart (without `get`) receives `artifact_missing`.
- **Audit hook lifecycle wiring is not done here.** `FileMediaStore` and
  `MediaArtifactEgress` accept the optional `audit` hook (and expose the
  `audit_hook` property; events listed in §8a), but `lifecycle.py` does not yet
  pass an adapter that maps `media.ingested`/`media.ingest_failed`,
  `media.swept` and `media.egress.*` to `audit_logs`. Exact seam:
  `lifecycle.py::_open_media_store()` constructs `FileMediaStore` before
  `_start_audit()` starts the sink, so the wiring must either set
  `store.audit_hook` after the sink exists (or pass a late-bound callable);
  `_ensure_media_egress()` constructs `MediaArtifactEgress` after `_start_audit()`
  and can pass `audit=` directly. `WorkspaceFileIngress` needs no new argument
  because it uses the store's hook. Without wiring the events are simply not
  emitted anywhere; the structured logs and the gateway's own `SendReceipt`
  audit remain unchanged. `OpenEgressHandle.__exit__` still swallows a close
  error after logging is left to the caller (no audit parameter is part of the
  frozen media protocols).
- **GIF/CP437 ZIP names.** `zipfile` decodes stored names; the raw byte
  mismatch check uses `orig_filename` and rejects altered representations.
- **No `queued`/background outbox in media egress.** Upload is synchronous
  within `deadline_s`; failures return `ok=False` + code (retryable codes carry
  `retry_after_s`). `queued` is returned only when an existing dedupe row is in
  that state.
- **Symlink/reparse checks are platform best-effort.** POSIX uses `lstat` and
  `O_NOFOLLOW`; Windows additionally checks `st_file_attributes` reparse flag.
  Tests skip symlink creation when the OS/user forbids it. `resolve_contained`
  also rejects tampered `rel_path` values that escape the root.

## 10. Tests

Fixtures are synthetic/inert and generated in memory by
`tests/fixtures/media/fixture_builders.py` (PNG/JPEG/GIF/WEBP/PDF/WAV/MP4/Ogg/
text/JSON/ZIP/OOXML, corrupt headers, traversal/symlink/encrypted/ratio-bomb/
nested ZIPs, executable/script/HTML/SVG). No network, Telegram or credentials.

Suites:

- `tests/unit/media/test_validators.py` — detection matrix, wrong magic,
  executables/HTML/SVG/denied extensions, size/text caps, corrupt files, PNG
  pixel bomb, ZIP traversal (including raw backslash central-directory entry),
  symlink/encryption/ratio/nesting/lied-size/JAR/macro, entry-count and total
  uncompressed limits, filename sanitisation, allowlists.
- `tests/unit/media/test_storage.py` — layout, generated paths, id validation,
  containment escapes, symlink refusal, exclusive temp creation, SHA-256
  stability, atomic write/no overwrite/no leftover temp, directory usage.
- `tests/unit/media/test_store.py` — ingest metadata/path/owner scoping,
  no bytes in SQLite, wrong magic/oversize/quota cleanup, async stream,
  SHA-256 stability, outgoing `save_artifact`, egress handle verification
  (no `path`, checksum tamper, truncation, missing, symlink, tampered
  `rel_path`), malformed id zero-FS assertion, quarantine, TTL sweep, referenced
  skip, temp TTL, quota LRU, symlink-safe sweep.
- `tests/unit/media/test_egress.py` — valid send, invalid/path-shaped id with
  zero store access, missing/foreign, oversized, checksum mismatch, quarantined,
  dedupe same `send_id`/one upload, failed retry reuses `send_id`, Telegram
  rejection/exception receipts, no-repository path, disallowed stored MIME,
  upload-limit combination, media does not import telegram/execute input.
- `tests/unit/media/test_workspace.py` — P5-10 resolver: absolute/relative
  paths, multiple/nested roots, root usability (missing root, file-as-root,
  symlink/junction/broken-link root, all-unusable roots, one usable + one
  unusable root, root re-checked before open), ambiguity, traversal/outside
  root including `.. ` trimmed forms, illegal shapes (NUL, UNC/device, ADS,
  drive-relative, reserved device names), missing/directory target, symlink
  file/directory, Windows junction, hardlink, oversize upload and gateway cap,
  magic-byte MIME (wrong magic, PE, denied extension, corrupt PNG), untrusted
  declared metadata, quota, single descriptor with `O_NOFOLLOW`, no path/body
  in logs or errors, SHA/size.
- `tests/integration/media/test_media_integration.py` — SQLite repository +
  `FileMediaStore` + `MediaArtifactEgress` + fake uploader end-to-end,
  dedupe surviving database reopen, ZIP bomb leaves no rows/files, owner
  isolation, TTL with reference hold.
- `tests/integration/media/test_workspace_integration.py` — workspace ingest →
  egress send end-to-end with fake uploader, owner scoping, bytes/filename/MIME
  round-trip.
- `tests/unit/media/test_media_audit.py` — audit hook: ingest success exact
  fields, rejected ingest (wrong magic and declared-size precheck) error-code
  only, sweep counts/outcome, egress delivered/queued/failed events, malformed
  id not echoed, caption/path/filename/body absent, failing hook ignored,
  `CancelledError` propagation and cancelled-stream silence, workspace ingest
  success/rejection audit without path/filename, late `audit_hook` property.
- `tests/integration/media/test_media_audit_integration.py` — ingest → egress →
  sweep emits the ordered audit event sequence with ids/enums/digests only and
  no caption/path/filename/PNG body.

Commands and recorded results are in the task report / `docs/TASK_REGISTRY.md`
(updated by the orchestrator).
