# Task P5-1/P5-3/P5-8 — Media foundation, validation and artifact egress

- ID: P5-1 / P5-3 / P5-8
- Phase: 5 (Media)
- Owner: `media-engineer`
- Depends on: P2-1 (config), P2-2 (storage), P2-4 (logging/redaction)
- Status: in_progress
- Output: `src/unsloth_remote/media/**`, tests, `docs/MEDIA_PIPELINE.md`.

## Goal

Build the media foundation needed for `send_file` and safe inbound files:
filesystem store + metadata, magic-byte/size/ZIP validation, and the
`ArtifactEgressPort` implementation over an injected Telegram uploader. No
audio/video/image processing yet (P5-4..P5-7).

## Owned paths

- `src/unsloth_remote/media/**`
- `tests/unit/media/**`
- `tests/integration/media/**`
- `tests/fixtures/media/**`
- `docs/MEDIA_PIPELINE.md`

Do not edit lifecycle/mcp/telegram/security/config, other modules, docs,
pyproject or `.opencode`.

## Requirements

1. **Storage** — configurable `media.root` with `incoming/`, `outgoing/`,
   `temporary/`, `thumbnails/`; generated `art_<22-40 base64url>` ids (never
   user filenames as paths); atomic write (`O_EXCL`/temp+rename), SHA-256,
   size/MIME metadata via storage `media_files`, owner-scoped lookup; quota,
   TTL/retention, cleanup sweeper, reference-aware deletion; no binary blobs in
   SQLite.
2. **Validators** — magic-byte MIME detection; size caps from settings;
   allowlist/denylist (executables/scripts/HTML/SVG refused); filename
   sanitisation (Windows reserved names, trailing dots, bidi, traversal, NUL);
   ZIP central-directory inspection only, **never extract**: entry count,
   uncompressed size, ratio, nesting, traversal, encrypted/symlink rejected; no
   execution; never trust extension or Telegram MIME.
3. **Egress** — `MediaArtifactEgress` implementing `ports.ArtifactEgressPort.send`:
   artifact id only (no path), owner-scoped lookup, MIME/size/SHA re-check, open
   once + identity check, injected `TelegramFileUploader` (no real Telegram),
   `SendReceipt`; fail closed on missing/oversized/invalid; dedupe
   `(artifact_id, chat)` via `media_sends` when available.
4. **Docs** — `docs/MEDIA_PIPELINE.md`: supported formats, limits, storage layout,
   validators, egress, cleanup, unsupported/optional (audio/video/vision).
5. **Tests** — programmatic tiny fixtures (PNG/JPEG/PDF/plain/JSON/ZIP/WAV/MP4
   minimal), wrong magic bytes, oversized, corrupt, zip bomb indicators, path
   traversal names, symlink/outside root, SHA-256 stability, atomic write,
   cleanup/retention, send_file valid/invalid/oversized/dedupe. No network/credentials.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/media tests/integration/media -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/media tests/unit/media tests/integration/media tests/fixtures/media
.\.venv\Scripts\python.exe -m ruff format --check <same>
.\.venv\Scripts\python.exe -m mypy src
```

## Acceptance criteria

- [ ] Storage layout/IDs/SHA-256/metadata/cleanup implemented.
- [ ] Magic-byte MIME, size caps, sanitisation, ZIP safety, no execution.
- [ ] ArtifactEgressPort artifact-id-only, injected uploader, fail closed.
- [ ] Tests/ruff/mypy green; no other module changed.
- [ ] No secrets; no binary blobs in SQLite.

## Out of scope

- Image/audio/video processing/vision (P5-4..P5-7).
- Telegram transport wiring (P5-8b/P7-4b).
- Media downloader from Telegram (P5-2).

## Report format

Storage/validator/egress API, supported matrix, tests/results, limits, files.
