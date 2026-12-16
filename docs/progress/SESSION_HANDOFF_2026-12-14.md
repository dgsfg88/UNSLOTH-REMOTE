# Session handoff — 2026-12-14 (workspace ingress + live verification)

HEAD at handoff: `0397782` (after this doc commit, see `git log`).
Working tree: clean. All accepted work is committed. Everything is local; no push.

## Verified live (owner-run, real Studio + Telegram)

- Studio on `127.0.0.1:8888`, external MCP server registered:
  id `ce28143deb6644c2`, URL `http://127.0.0.1:8790/mcp`, **7 tools** after refresh.
- `notify_user`: `ntf_90c60a89d49d3442` delivered.
- `request_approval`: `apr_3bee967bd42b0149` approved, card edited, audit once.
- `ask_user`: `qst_2cf8c060ab2dcb3c` answered `Beta`.
- `send_file`: `snd_3619f717b91c7554`, `art_W9FKLAr1Qy_vjnB5MusGKA` (68 B, 1x1 PNG).
- `send_workspace_file` on `moss_still_life_00001_.png` (735730 B):
  `snd_020cc46df41f3a1e`, `art_jDgDu9VGaYKYSDuJLk9U4g`,
  sha256 `943963277a28bdb40b62a357bb5cd6d8306d8c3af080ed60043a122e352bba79`,
  Telegram message id 10; audit row has artifact/send/sha/size, no path.
- Outside-root (`C:\Windows\win.ini`): `is_error=true`,
  `structured_content.error.code=workspace_path_outside_root`, retryable false,
  next_action set, no upload.
- Logs scanned clean (no token/API key); Telegram token was rotated after the
  earlier httpx stderr leak (P8-2a fixed the logging boundary).

## Completed highlights

- P7-7/P7-7b/P7-7d/P7-8/P7-9: ADR-004 accepted, INTERFACES v1.1 accepted,
  `media.workspace_roots` (C1/C2/C5/C7 closed), seventh tool
  `send_workspace_file` (C3/C4/C6 closed), 93 lifecycle + 5 journey tests.
- P8-1 full gate: 2608 passed, 3 skipped, coverage 91%, ruff/format/mypy green.
- P8-2 security review: PASS with 2 audit blockers; B1a/B1b/B2/B2b implemented
  and committed (audit exporter + gateway sink + artifact fields).
- P8-4 operations, P8-3b cli/packaging, P8-2a third-party logger guard.
- P7-5b/P7-6/P7-6a/b/c: approval expiry audit, question revoke wake, startup
  revocation audit, E-1 isolation.

## In progress / remaining

- **B1c-T** Telegram audit hooks **done** (`history-redacted`); **B1c-M** media audit
  hooks **done** (`history-redacted`). **B1c-W** next: wire both hooks into Runtime and
  map Telegram/media events in the audit sink; then full gate, P8-5, P8-6.
- **B1c-W** (next): wire Telegram/media audit hooks into Runtime and map their
  events in the audit sink.
- Config-change audit: no hot-reload path exists; document or confirm with
  security (P8-2-B1c).
- Re-run full gate after B1c, then **P8-5** (final docs/release/acceptance
  report) and **P8-6** (acceptance audit vs REQUIREMENTS_REVISED).
- Deferred/full scope: P5-2 inbound downloader + P5-4..P5-7 extraction, P5-9;
  P6-1..P6-4 personas; P4-2b/P4-4/P4-5/P4-7.
- `origin/trunk` not pushed; tags only `phase-1`, `phase-2`.

## Running app / shutdown

- App may be running from `logs/live.pid` (gateway 8790, Telegram polling).
  Stop with `$p=[int](Get-Content logs/live.pid); Stop-Process -Id $p -Force`
  (or let PC shutdown). DB is SQLite WAL and recovers.
- To restart: `.\.venv\Scripts\unsloth-remote.exe` (or `python -m
  unsloth_remote.main`), then `scripts/register_studio_gateway.py --register
  --refresh`.
- `secrets/secrets.env` and `config.yaml` are local/git-ignored; do not commit.

## Resume commands

```powershell
git status --porcelain=v1 --untracked-files=all
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
.\.venv\Scripts\python.exe -m mypy src
```
