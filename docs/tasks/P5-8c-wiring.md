# Task P5-8c — Wire MediaStore and MediaArtifactEgress into Runtime

- ID: P5-8c
- Phase: 5 (with Phase 7 wiring)
- Owner: `architecture-engineer`
- Depends on: P5-8 (media foundation), P5-8b (`TelegramFileUploader`), P7-4a (Runtime wiring)
- Status: in_progress
- Output: lifecycle constructs media store, uploader and real artifact egress; cleanup sweeper; tests.

## Goal

Replace the fail-closed `UnavailableArtifactEgressPort` in the Runtime with the real
`MediaArtifactEgress` over `FileMediaStore` and the Telegram uploader so the gateway
`send_file` tool can deliver stored artifacts. Add the media cleanup sweeper.

## Owned paths

- `src/unsloth_remote/lifecycle.py`
- `src/unsloth_remote/main.py`
- `tests/unit/core/test_lifecycle.py`

Do not edit `media/**`, `telegram/**`, `mcp/**`, `security/**`, other modules, docs,
pyproject or `.opencode`.

## Requirements

1. **Construct media services** (after storage/database is available):
   - `FileMediaStore(settings=settings, repository=database.media, clock=clock, ids=ids)`;
   - `TelegramFileUploader` bound lazily to the Telegram bot (same lazy-bot problem as
     `TelegramCardSender`; pass the bot or a zero-arg provider resolving after
     `TelegramBot.build()/start()`), sharing the bot limiter when available;
   - `MediaArtifactEgress(store=store, uploader=uploader, clock=clock, ids=ids,
     settings=settings, repository=database.media)`.
2. **Wire artifact egress** into `GatewayServices.artifact` instead of
   `UnavailableArtifactEgressPort`. If Telegram is disabled, the uploader provider
   returns `None` and `send_file` fails closed with `telegram_unavailable` (the port
   itself never raises). Keep/reuse `UnavailableArtifactEgressPort` only as needed
   for existing tests or a deliberately disabled media path; document the choice.
3. **Cleanup sweeper**: background task calling `store.sweep(clock.now())` at startup
   (best effort) and every `media.cleanup_interval_s`; cancellation-safe; failures
   logged without bodies/paths; no orphan task on shutdown or rollback. Stop it before
   storage close/drain.
4. **Lifecycle**: no new startup step required unless justified; if the store is only
   built in the gateway step, note that inbound media (P5-2) will need it regardless
   of `gateway.enabled`. Startup failure/rollback still closes everything; shutdown
   idempotent. No token/body/path in logs.
5. **Tests** (`tests/unit/core/test_lifecycle.py`): fake store/uploader or tiny temp
   artifacts; assert `GatewayServices.artifact` is `MediaArtifactEgress` and works
   through the fake uploader; lazy bot provider returns `None` before Telegram starts
   (fail closed) and the bot after start; sweeper runs at startup and is cancelled on
   shutdown/rollback; no orphan tasks; logs redacted; gateway-disabled path still
   sweeps or documented.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/core/test_lifecycle.py -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/lifecycle.py src/unsloth_remote/main.py tests/unit/core/test_lifecycle.py
.\.venv\Scripts\python.exe -m ruff format --check <same>
.\.venv\Scripts\python.exe -m mypy src
```

(If `mypy src` shows errors only in parallel in-progress `mcp/**`, report the
`lifecycle.py` result separately; do not edit outside owned paths.)

## Acceptance criteria

- [ ] Runtime constructs real media store/egress/uploader and passes egress to gateway.
- [ ] Uploader resolves lazily and fails closed when Telegram is absent.
- [ ] Cleanup sweeper starts/stops cleanly with no orphan tasks.
- [ ] Tests/ruff/format/mypy green on owned paths; no other module changed.
- [ ] No secrets; no real Telegram/Studio.

## Out of scope

- Telegram downloader and inbound media (P5-2); transcription/vision (P5-4..P5-7).
- Gateway tool refactor (P7-4c); Studio registration/E2E (P7-4b/P7-5).
