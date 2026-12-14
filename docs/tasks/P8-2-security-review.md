# Task P8-2 — Security review and threat-model closure

- ID: P8-2
- Phase: 8
- Owner: `security-engineer`
- Depends on: P1-7, P7-2, P7-5, P7-5b, P7-6, P8-2a
- Status: in_progress
- Output: review evidence, docs closure, security defects fixed or listed.

## Goal

Perform the final security review of the integrated product and close the threat model
with evidence, including the live-start logging incident (P8-2a) and the Phase 7
approval/revocation fixes.

## Owned paths

- `src/unsloth_remote/security/**`
- `tests/unit/security/**`, `tests/integration/security/**`
- `docs/SECURITY.md`, `docs/THREAT_MODEL.md`
- `docs/progress/P8-2_SECURITY_REVIEW.md` (new evidence file)

Do not edit `mcp/**`, `monitoring/**`, `telegram/**`, `media/**`, `lifecycle.py`,
other docs, pyproject or `.opencode`. Report defects outside scope; fix only
security-owned code.

## Required review

1. **Trust boundaries** — verify with code/tests: loopback-only binds (`127.0.0.1`,
  no public port), gateway bearer auth/rotation/revocation and uniform 401, Telegram
  allowlist/callback validation/replay, approval exact-action binding/expiry/single-use,
  question revocation wake, media MIME/size/path/ZIP/egress rules, secrets loading/ACL
  and no-collision, no arbitrary shell/path, audit append-only and retention.
2. **P8-2a logging incident** — confirm third-party loggers (`httpx`, `httpcore`,
  `telegram`, `urllib3`) cannot leak URLs/headers; add the documented rule to
  `SECURITY.md` §9.2/change log (the P8-2a author was denied edit). Verify no real
  token in repo/logs and that token rotation + registration procedure is documented.
3. **Threat model closure** — walk AR-1..AR-9 and TM rows for approvals, media, MCP,
  Telegram, secrets/logging; mark closed/limited with evidence pointers. Any open
  residual risk must be explicit and accepted by the orchestrator.
4. **Scans** — run a staged/working-tree secret scan (sk-unsloth-, urg_, Telegram
  bot-token shape, private keys), check `.gitignore` for secrets/data/logs, and verify
  no live credentials in tests/docs.
5. **Tests/evidence** — run security unit/integration + the P7-5/P7-6 journey/rotation
  suites; record exact commands/results in `docs/progress/P8-2_SECURITY_REVIEW.md`.
6. **Sign-off** — a clear PASS or a blocker list with owner and severity. Do not claim
  a closed threat without evidence.

## Commands

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/security tests/integration/security -q
.\.venv\Scripts\python.exe -m pytest tests/e2e/journey tests/e2e/mcp/test_gateway_rotation.py -q
.\.venv\Scripts\python.exe -m ruff check src/unsloth_remote/security tests/unit/security tests/integration/security
.\.venv\Scripts\python.exe -m ruff format --check <same>
.\.venv\Scripts\python.exe -m mypy src/unsloth_remote/security
```

## Acceptance criteria

- [ ] Trust boundaries reviewed with code/test evidence.
- [ ] P8-2a logging rule documented and incident closed.
- [ ] AR-1..AR-9 and applicable TM rows closed/limited with evidence.
- [ ] Secret scans clean or findings actioned; no real credentials in repo.
- [ ] PASS or explicit blocker list; evidence file written.
- [ ] No file outside owned paths changed.
