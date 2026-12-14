# Task P7-4e — Expired approval fingerprint must not replay

- ID: P7-4e
- Phase: 7
- Owner: `architecture-engineer`
- Depends on: P7-4c (storage-backed gateway tools), P7-2
- Status: in_progress
- Output: fix in `storage/repositories/approvals.py` + tests.

## Problem

`ApprovalRepository._recent_terminal` matches `state IN ('approved','denied') OR
state == 'expired'` inside `approval_replay_window_s`. The frozen contract
(`docs/INTERFACES.md` §3.7.2, TM-37A) says an `expired` approval (any age, including
`timeout` / `undeliverable` / `token_rotated`) is history, not a reusable grant: an
identical request must mint a new `approval_id` and send a new card. Replaying an
expired record would return `expired` forever inside the window and block retry
after an undeliverable/rotated card.

## Owned paths

- `src/unsloth_remote/storage/repositories/approvals.py`
- `tests/unit/storage/**`

Do not edit `security/**`, `mcp/**`, `lifecycle.py`, other modules, docs, pyproject
or `.opencode`. Report if a security-side test expectation needs owner action.

## Required change

1. `_recent_terminal` (or equivalent admission query) returns only **decided**
   records (`approved`/`denied`) inside `terminal_at + replay_window_s`. `expired`
   rows never satisfy replay; the admission path creates a new pending row with a
   new id and returns `ADMISSION_CREATED`.
2. Keep `joined` for an existing pending fingerprint and `replayed` for a fresh
   decided record inside the window (approved/denied only, anchored on
   `terminal_at`).
3. Verify lazy expiry (`get`) still reports `expired` inside the window for the
   existing id; only fingerprint reuse changes.
4. Tests in `tests/unit/storage`:
   - expired (`timeout`, `undeliverable`, `token_rotated`) same fingerprint →
     `ADMISSION_CREATED` with a new id; a new card can be sent;
   - approved/denied inside window → `ADMISSION_REPLAYED`; outside window →
     `ADMISSION_CREATED`;
   - pending same fingerprint → `ADMISSION_JOINED`.
5. Run the integration MCP storage-backed tests and report any expectation that
   still assumes expired→replayed (do not edit `tests/integration/mcp`).

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/storage -q
.\.venv\Scripts\python.exe -m pytest tests/integration/mcp/test_storage_backed_tools.py -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/storage/repositories/approvals.py tests/unit/storage
.\.venv\Scripts\python.exe -m ruff format --check src/unsloth_remote/storage/repositories/approvals.py tests/unit/storage
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/storage
```

## Acceptance criteria

- [ ] Expired fingerprints always admit a new record/card.
- [ ] Pending join and decided replay semantics preserved.
- [ ] Storage tests/ruff/format/mypy green; no file outside owned paths changed.
- [ ] No secrets.
