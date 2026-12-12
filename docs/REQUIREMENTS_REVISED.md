# Requirements — Revision 2 (MCP-first)

Date: 2026-12-12
Status: accepted direction; supersedes conflicting parts of the original brief.
See `docs/decisions/ADR-002-mcp-first-upstream-gateway.md`.

## Product in one sentence

Unsloth Remote lets a local Unsloth Studio agent talk to its owner on Telegram:
it exposes a loopback MCP gateway for notifications, questions and approvals, and
a Telegram bot that delivers them and carries the answer back.

## Primary use cases

1. **Start at the PC, leave, get updates.** The user starts a long task in Studio.
   The Studio agent calls `notify_user` at start/progress/completion or failure.
   Telegram receives concise, traceable messages.
2. **Approve from the phone.** A sensitive action calls `request_approval`. The
   agent waits; Telegram shows Approve/Reject; the decision returns to the same
   tool call or to a `wait_for_approval` call.
3. **Ask from the phone.** The user sends a Telegram message. Unsloth Remote
   creates/continues a Studio chat through the REST API and returns the answer.
4. **Exchange files.** Telegram files enter the media store and can be referenced
   in a Studio chat; Studio-produced artifacts can be sent with `send_file`.
5. **Multiple personas.** Telegram conversations map to a Studio model + system
   prompt/persona (Assistant, Developer, Researcher, Monitor, Media). No duplicate
   agent runtime.

## Must have

- Telegram long polling; no public inbound port.
- Allowlist of Telegram user IDs; reject everyone else before routing.
- Studio REST client: health, models, chat (stream/non-stream), status, jobs read.
- Upstream MCP server on loopback with a dedicated bearer token.
- Gateway tools: `notify_user`, `request_approval`, `wait_for_approval`,
  `ask_user`, `send_file`, `get_status`.
- Approval records: unique ID, exact action fingerprint, expiry, single use,
  audit trail, replay protection.
- Media: validate MIME/size, sanitize names, SHA-256, temporary storage, cleanup;
  images/documents/audio/video transport as supported by Studio.
- Persistence: SQLite for users, sessions, messages, tasks, approvals, media
  metadata, audit; no binary blobs.
- Structured logging with redaction; health check; graceful shutdown/reconnect.
- Windows and Linux install/update documentation and scripts.
- Tests with mocked Telegram and mocked Studio; no real credentials.

## Explicitly reduced or deferred

- **Internal autonomous agent engine and scheduler**: removed. Studio agents and
  tasks drive notifications. A watchdog for Studio job state can be added later
  only if the user asks.
- **Internal multi-agent delegation with permission intersection**: removed.
  Personas are configuration, not autonomous peers.
- **Downstream Studio MCP client**: optional. Used only if the user wants to invoke
  Studio tools from the phone; not required for the primary flow.
- **Video frame pipeline**: keep as an optional media capability; rely on Studio's
  own video/vision tools where possible. Do not promise a pipeline before
  verifying it.
- **Public API / webhook / cloud deployment**: out of scope.

## Acceptance criteria (revised)

- [ ] Studio can register the gateway as an external HTTP MCP server.
- [ ] A Studio chat can call `notify_user` and the owner receives it on Telegram.
- [ ] `request_approval` blocks/pauses the agent, delivers Approve/Reject, and
      returns the decision; expiry and replay are rejected.
- [ ] A Telegram message can create a Studio chat and return the answer.
- [ ] Telegram rejects unauthorized users.
- [ ] An image and a document can travel Telegram → Studio and a Studio artifact
      can travel Studio → Telegram.
- [ ] Gateway token is loopback-only, revocable, audited and absent from git/logs.
- [ ] The bot survives Telegram/Studio disconnects and restarts with persistence.
- [ ] Install and configuration are documented for Windows and Linux.

## Non-goals

- Reimplementing Studio's model loader, training UI or tool execution.
- Arbitrary shell execution from Telegram or from an MCP tool.
- Public exposure of Studio, MCP or internal services.
