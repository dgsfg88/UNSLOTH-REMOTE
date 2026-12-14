# Task P5-8b — TelegramFileUploader (artifact upload over Bot API)

- ID: P5-8b
- Phase: 5
- Owner: `telegram-engineer`
- Depends on: P5-8 (MediaArtifactEgress), P3-1/P3-5 (Telegram transport, rate limits)
- Status: in_progress
- Output: `src/unsloth_remote/telegram/files.py` + tests.

## Goal

Implement `ports.TelegramFileUploader` so `MediaArtifactEgress` can hand an already
verified `EgressHandle` to Telegram. No lifecycle wiring (P5-8c).

## Owned paths

- `src/unsloth_remote/telegram/**`
- `tests/unit/telegram/**`
- `tests/integration/telegram/**`

Do not edit `media/**`, `lifecycle.py`, `mcp/**`, `security/**`, other modules,
docs, pyproject or `.opencode`.

## Contract (`docs/INTERFACES.md` §4.2.5, Q-4.3)

`TelegramFileUploader.upload(chat_id, handle, *, caption, filename, mime, deadline_s)
-> UploadReceipt(ok, telegram_message_id, error_code, retry_after_s)`

- Inputs: target owner chat, an `EgressHandle` (never a path; `handle.stream`,
  `handle.filename`, `handle.detected_mime`, `handle.size_bytes`), optional
  already-sanitised caption, generated filename, detected MIME, monotonic deadline.
- Upload the exact verified bytes (do not read a path, do not re-encode, do not
  truncate). Use `send_document` so Telegram does not recompress images; pass
  `filename` and `caption` only when provided.
- Honour `deadline_s`: compute remaining monotonic budget, cap PTB timeouts accordingly,
  never retry past the deadline. At most one bounded `RetryAfter` retry when it fits
  the remaining budget (same policy as `messages.py`).
- Failure modes: never raise for delivery failure — return
  `UploadReceipt(ok=False, error_code=...)`:
  - `telegram_too_large` for too-big errors (terminal; message fits the
    `telegram_too_large` code),
  - `telegram_rejected` for terminal chat/parse rejections (Forbidden, non-size
    BadRequest),
  - `telegram_unavailable` for NetworkError/TimedOut/RetryAfter beyond budget/other;
  - propagate `asyncio.CancelledError`.
- Success: `UploadReceipt(ok=True, telegram_message_id=<int>, error_code=None,
  retry_after_s=None)`.
- Never log caption, file bytes, token or file path; ids, sizes, codes only.
- Resolve the bot lazily (the `Application` is built later, same issue as
  `TelegramCardSender`): accept an injected bot object or a zero-arg provider
  returning the bot; if unavailable return `telegram_unavailable`, never raise.
- Spend the same per-chat `RateLimiter` policy as outbound messages when a limiter is
  injected (one token; refusal returns `telegram_unavailable`/`retry_after_s`, never
  blocks forever).

## Tests

Fake bot with `send_document` capturing args: success returns message id; uses
`handle.stream` and filename/mime, not any path; caption passed verbatim; deadline
caps timeouts; RetryAfter retry once within budget; RetryAfter outside budget returns
unavailable with retry_after; Forbidden → telegram_rejected; BadRequest too-large →
telegram_too_large; NetworkError/TimedOut → telegram_unavailable; bot provider None →
unavailable; cancels cleanly; limiter refusal; no caption/token/bytes in logs. No real
Telegram.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/telegram -q
.\.venv\Scripts\python.exe -m pytest tests/integration/telegram -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/telegram tests/unit/telegram tests/integration/telegram
.\.venv\Scripts\python.exe -m ruff format --check <same>
.\.venv\Scripts\python.exe -m mypy src
```

## Acceptance criteria

- [ ] `TelegramFileUploader` implements the frozen protocol without path access.
- [ ] Bounded by `deadline_s`; error codes mapped; no raise for delivery failure.
- [ ] Lazy bot resolution + shared limiter policy.
- [ ] Tests/ruff/format/mypy green; no file outside owned paths changed.
- [ ] No secrets; no real Telegram.

## Out of scope

- Lifecycle wiring / MediaArtifactEgress construction (P5-8c).
- Media downloader (P5-2); transcription/vision.
