# Phase 1 Acceptance — Analysis and Interfaces

Date: 2026-12-12
Gate: **PASSED**
Decision: Phase 2 (core platform) may start.

## Accepted deliverables

| Document | Status | Evidence |
| --- | --- | --- |
| `docs/INTEGRATION.md` | accepted | P1-1/P1-2; installed Studio v0.1.933-beta / unsloth 2026.12.7 |
| `docs/STUDIO_API.md` | accepted | 700 path OpenAPI inventory, chat/stream verified |
| `docs/MCP_TOOLS.md` | accepted | external MCP client behavior, budgets, no session context |
| `docs/ARCHITECTURE.md` | accepted | v0.2; components, flows, failure matrix |
| `docs/INTERFACES.md` | accepted | §3 FROZEN-1.2a, §4 FROZEN-2.0 |
| `docs/CAPABILITIES.md` | accepted | 182-row capability matrix, 20 “do not promise” items |
| `docs/SECURITY.md` | accepted | v1.1 operational controls, MC-01…MC-20 |
| `docs/THREAT_MODEL.md` | accepted | v0.1, 46 threats, AR-1…AR-9 accepted |
| ADR-001 | accepted | HTTP-only, owner key, no Studio internals |
| ADR-002 | accepted | MCP-first upstream gateway |
| ADR-003 | accepted | approval delivery/replay/restart semantics |

## Gate checks

- [x] Installed Studio version, paths, ports and auth verified with evidence.
- [x] REST/OpenAI-compatible chat and streaming verified.
- [x] External MCP client behavior analyzed; gateway contract frozen.
- [x] Security review completed; blockers/high findings applied; residual risks accepted.
- [x] Capability matrix states verified/unverified/planned/out-of-scope.
- [x] Interface contracts frozen; no code was written before the freeze.
- [x] No secret in the repository; no Studio internals modified.
- [x] Task registry and work plan updated.

## Frozen contracts

- Gateway: `http://127.0.0.1:8790/mcp`, `urg_` bearer token, six communication-only tools.
- Discovery static/I/O-free (<1 s vs 8 s Studio budget).
- Blocking approvals: 60 s default / 240 s max; `pending` at least 5 s before Studio’s 300 s call budget.
- Approval replay window: 300 s from `terminal_at`; audit-only retention; `unknown_approval` after.
- Card text = fingerprinted text; max 3500 chars; secret-shape scan mandatory.
- Phone chat: `mcp_enabled_in_chat: false`; persona = prompt + sampling params; model advisory.
- Media: magic-byte MIME, size caps, no extraction/execution, artifact-ID-only egress.

## Transferred to later phases

- T-CAP-01…T-CAP-22 (capability tests) mapped to P4/P5/P7.
- P7-4 critical: real Studio chat discovers six tools within 8 s and calls `notify_user`.
- P5-4: resolve the vision signal contradiction; refuse images until then.
- P4-2: explicit load/unload and local-folder unload behavior.
- P3-5/P5-8: real Telegram limits and keyboard survival after restart.
- P4-3/P7-4: permission/`400` matrix and no-auto-card behavior.

## Notes

- Studio’s own MCP `/mcp/` remains off; it is optional downstream, not a dependency.
- The P1-2 chat test left `HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive` loaded; unload it from Studio when convenient.
- No application code exists yet: `src/` and `tests/` are absent by design.

## Commit and tag

Phase 1 evidence is committed atomically; the acceptance commit is tagged
`phase-1`. See `docs/GIT_WORKFLOW.md`.
