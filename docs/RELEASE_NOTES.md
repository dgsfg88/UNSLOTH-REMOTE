# Release Notes — Unsloth Remote

## 0.1.0a0 — 2026-12-15 (local pre-release)

Version `0.1.0a0` (from `pyproject.toml`), date 2026-12-15. This is a **local
pre-release** for a personal Windows or Linux PC: the repository has not been
pushed to any remote, tags exist only for `phase-1` and `phase-2`, and live
verification was owner-run on one reference installation (public evidence in
[`ACCEPTANCE_REPORT.md`](ACCEPTANCE_REPORT.md) §2). See that report for the
requirement-by-requirement mapping and the exact list of deferred scope.

## Highlights

- **Upstream loopback MCP gateway** on `127.0.0.1:8790/mcp` (streamable HTTP,
  dedicated `urg_` bearer token, rotation grace/revocation, loopback/Host/Origin
  guards, uniform 401, idempotent sessions) with **seven tools**:
  `notify_user`, `request_approval`, `wait_for_approval`, `ask_user`, `send_file`,
  `get_status` and `send_workspace_file`.
- **Bounded workspace file ingress** (`send_workspace_file`, ADR-004): owner-
  configured `media.workspace_roots` (default narrow
  `~/.unsloth/studio/sandbox`, max 16 roots), content-detected MIME, SHA-256 and
  size metadata, no path/filename/body in logs or audit, outside-root refusal
  with `workspace_path_outside_root`, and `artifact_id` retry through `send_file`
  without re-ingestion. Roots are read-only and never include home, drive roots,
  system directories or protected application directories.
- **Approvals and questions** backed by SQLite: exact-action fingerprint, expiry,
  single use, replay window, joiners/caps, pending-id fallback, restart
  rehydration with no card re-send, and card fail-closed on undelivered cards.
- **Notifications** with dedupe, per-tool/global rate limits, secret-shape refusal
  and outbox retry; Telegram long polling only, allowlist gate before routing.
- **Media storage and egress**: validators, temporary storage, quota/cleanup,
  owner-scoped artifact egress and Telegram `send_document` uploader.
- **Audit tier-1 and tier-2**: append-only SQLite `audit_logs` (ids/digests/
  sizes only) plus daily `logs/audit-YYYY-MM-DD.jsonl` export with rotation,
  `fsync`, retention (minimum 30 days), owner-only permissions and export health.
  Producers are wired for gateway auth/rotation/tool calls, approvals/questions,
  Telegram unknown-user/notifications, media ingest/sweep/egress and workspace
  calls.
- **Studio health and lifecycle**: REST/OpenAI-compatible client with explicit
  timeouts and bounded retries, health snapshot with reconnect/backoff, capability
  catalog cache, clean shutdown and startup validation with actionable codes.
- **Telegram commands**: `/start`, `/help`, `/status`, `/settings`, `/chat`
  (phone chat via Studio REST, tool-free); approval/question inline cards and
  callbacks; chunking, Markdown fallback and reconnect/backoff.
- **Packaging and operations**: console entry point `unsloth-remote`
  (`--version` only, no config/secrets loaded), editable install, dependency
  audit, `config.example.yaml`/`.env.example`, and Windows PowerShell + Linux
  shell scripts for install, update, health check, backup/restore, gateway-token
  generation/rotation, register-in-Studio, autostart (Task Scheduler / systemd
  user unit) and uninstall. No service or autostart is installed implicitly.
- **Live owner-run verification** (reference installation, Studio
  `v0.1.933-beta` on `127.0.0.1:8888`): external MCP server id
  `ce28143deb6644c2` discovered **7 tools** after refresh; `notify_user`
  `ntf_90c60a89d49d3442`, `request_approval` `apr_3bee967bd42b0149`,
  `ask_user` `qst_2cf8c060ab2dcb3c` (answer `Beta`), `send_file`
  `snd_3619f717b91c7554`/`art_W9FKLAr1Qy_vjnB5MusGKA` (68 B) and
  `send_workspace_file` `snd_020cc46df41f3a1e`/`art_jDgDu9VGaYKYSDuJLk9U4g`
  (735730 B, SHA-256 `943963277a28bdb40b62a357bb5cd6d8306d8c3af080ed60043a122e352bba79`)
  delivered; an outside-root request returned the typed
  `workspace_path_outside_root` error with no upload.

## Fixes

- **Token logging leak (P8-2a, commit `history-redacted`).** The first live start wrote an
  `httpx` INFO line containing the Telegram bot token in a URL to stderr. Third-
  party loggers (`httpx`, `httpcore`, `telegram`, `telegram.ext`, `urllib3`) are
  now guarded at the logging boundary: no propagation, `WARNING` floor, redacting
  handlers/`NullHandler`, idempotent setup/close that restores state, and later
  `basicConfig()` cannot re-enable raw output. The Telegram token was rotated after
  the incident; logs were rescanned clean. Rule: [`SECURITY.md`](SECURITY.md) §9.2.
- **Expiry audit (P7-5b, commit `history-redacted`).** A lazily expired approval first
  observed through `wait_for_approval` now writes exactly one
  `gateway.approval.expired` audit row on first claim (mirroring questions),
  including the blocking-wait path; repeats stay idempotent.
- **Revocation wake (P7-6b, commit `history-redacted`).** `QuestionService.revoke()` now
  wakes a blocked `ask_user` latch with `expired` instead of waiting for the call's
  own timeout; stale answers change nothing.
- **Startup revocation audit (P7-6a, commit `history-redacted`).** With
  `rotation_grace_s = 0`, startup expires every pending approval/question with
  `token_rotated` and writes one per-record expiry audit row plus the
  `gateway.token_revoked` audit/event, before the listener opens; old cards can no
  longer answer.
- **Fail-closed restart on unsent cards (P8-2).** Pending approval/question rows
  without a committed Telegram card message id expire as `undeliverable` on
  restart rehydration; a revocation racing a timeout no longer writes a duplicate
  expiry audit.
- **Audit wiring closure (P8-2-B1/B1a/B1b/B1c/B2).** Gateway auth/rotation/tool
  calls, Telegram unknown-user and notification events, and media/workspace
  ingest, sweep and egress now reach tier-1 `audit_logs`; tier-2 JSONL export,
  rotation, `fsync`, retention, ACL and health are implemented and wired.
- **Test isolation (P7-6c, commit `history-redacted`).** A local ignored
  `secrets/secrets.env` no longer changes a core startup-failure test; the clean
  checkout run is independent of local files. The monitoring sink timestamp flake
  was fixed with the injected clock.

## Known limits and deferred work

- **Media inbound is deferred:** Telegram downloader P5-2, image/vision P5-4,
  audio/voice P5-5, video frames P5-6, document extraction P5-7 and P5-9 tests are
  not implemented. Studio → Telegram artifact egress works and is live-verified;
  Telegram → Studio file ingestion is not available.
- **Personas (Phase 6) are deferred:** no mapping of Telegram conversations to
  named Studio personas or independent persona sessions yet. `agents.*` settings
  only validate the default persona and history limits.
- **Studio bridge items deferred:** P4-2b controlled model load/unload, P4-4 jobs/
  training read paths, P4-5 optional downstream Studio MCP client and P4-7 bridge
  tests. Phone chat `/chat` is implemented and offline-tested; a live Telegram →
  Studio conversation was not recorded as owner-run evidence.
- **No runtime config hot-reload:** `config.reload_settings` exists but is not
  called, there is no watcher/`SIGHUP`/`/reload` command and no `config.reloaded`
  producer. Restart after configuration changes; token rotation has its own
  procedure. See [`CONFIGURATION.md`](CONFIGURATION.md) §7.
- **Telegram uploads use `send_document`** through the Bot API; there is no
  photo/streaming-preview-specific upload path. A 1x1 transparent PNG preview
  rendered black in Telegram while its bytes, digest and size were intact.
- **Live operations remain owner-run:** real Task Scheduler/systemd unit
  registration, service restarts, restore against live data and a long disconnect
  soak were not executed in the offline gate. Installation of an actual service
  is always an explicit documented step, never hidden.
- **No public exposure, no push:** gateway and Studio stay loopback-only; Telegram
  is outbound long polling; the repository is local (`origin/trunk` not pushed).
- **Non-blocking review notes:** `audit_logs` has no `join_count`/`expired_reason`
  columns (data remains in the record); WebSocket ASGI scopes are forwarded rather
  than explicitly refused (no inner WebSocket route found); Studio's
  `_meta.ui.visibility` enforcement on widget ingress remains an owner-run check
  (TM-75); AR-10 workspace-ingress residual requires narrow roots.
- **Deferred upstream scope:** internal autonomous agent engine, scheduler,
  internal multi-agent delegation, public API/webhook/cloud deployment and an
  unverified video pipeline remain intentionally out of scope per
  [`REQUIREMENTS_REVISED.md`](REQUIREMENTS_REVISED.md).

## Verification and upgrade notes

- Final repository gate on commit `history-redacted` (2026-12-15): **2836 passed,
  3 skipped** (POSIX-only ACL tests on Windows), `ruff check .` and
  `ruff format --check .` green, `mypy src` clean. Coverage **91 %** is the last
  recorded P8-1 measurement; the final gate did not re-run `--cov`, so no new
  coverage total is claimed. See [`TEST_REPORT.md`](TEST_REPORT.md) and
  [`progress/P8-1_FULL_GATE.md`](progress/P8-1_FULL_GATE.md).
- Upgrading an existing checkout: pull/checkout the release, run
  `scripts/update.ps1` (Windows) or `scripts/update.sh` (Linux/macOS), restart the
  service, confirm the gateway exposes **7 tools** after refreshing the Studio MCP
  server, and run the health check. Existing `config.yaml`, `secrets/`, `data/`
  and `logs/` are preserved.
- Before using `send_workspace_file`, review `media.workspace_roots` and keep it
  narrow; restart after changing it.
- See [`OPERATIONS.md`](OPERATIONS.md) for update, health, backup/restore, token
  rotation, autostart and uninstall.
