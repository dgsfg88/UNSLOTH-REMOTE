# ADR-002 — MCP-first: Studio agents drive Telegram through an upstream gateway

- Status: **Accepted** (2026-12-12)
- Deciders: user (product direction) → `project-orchestrator`
- Supersedes in part: ADR-001's assumption that Unsloth Remote is mainly an MCP
  **client** of Studio. ADR-001's HTTP-only, no-internals, owner-key and
  loopback-only rules remain binding.
- Related: `docs/REQUIREMENTS_REVISED.md`, `docs/STUDIO_API.md`,
  `docs/INTEGRATION.md`, `docs/tasks/P1-3.md`

## Context

The first draft assumed Unsloth Remote would contain its own multi-agent runtime,
its own scheduler and its own proactive notification logic, with Studio used as a
model backend and MCP tool provider. The user clarified the intended product:

- The user usually starts work **at the PC in Unsloth Studio**.
- The user wants to **receive updates on Telegram** when away from the PC.
- A Studio agent should be able to **pause and wait** for a Telegram answer or
  approval.
- The product should be **simple**, not a duplicate of Studio's agent runtime.

The installed Studio `v0.1.933-beta` supports external MCP servers:

- `POST /api/mcp/servers/` accepts `display_name`, `url`, `headers`, `is_enabled`.
- HTTP streamable transport and stdio are supported; custom `Authorization`
  headers are supported.
- Enabled external servers' tools are offered to the model in chat, named
  `mcp__<server_id>__<tool>`.
- Tool calls follow Studio's permission/approval modes.

## Decision

1. **Studio is the primary agent runtime.** Unsloth Remote does not duplicate
   Studio's agent loop, model loading, training control or tool execution.
2. **Unsloth Remote exposes an upstream MCP server** (streamable HTTP, loopback
   only, dedicated bearer token) that Studio registers as an external MCP server.
   This is the channel by which Studio agents contact the user.
3. **Gateway tools are communication-only**, at minimum:
   - `notify_user(message, level?, task_id?)` — fire-and-forget notification;
   - `request_approval(action, summary, details?, timeout_s?)` — sends Approve/
     Reject to Telegram and waits for the decision;
   - `wait_for_approval(approval_id, timeout_s?)` — resumes a pending approval;
   - `ask_user(question, options?, timeout_s?)` — asks a free-text/choice question
     and waits;
   - `send_file(artifact_id, caption?, kind?)` — sends an artifact already stored
     by the media layer, never an arbitrary path;
   - `get_status()` — bot/Studio health, optional.
4. **Approvals may block the agent.** A tool call may stay open while the user
   decides. The gateway must respect Studio's MCP client timeout, return a
   `pending` result with an approval ID when the budget expires, and let the agent
   call `wait_for_approval`. Every approval is single-use, bound to the exact
   action and arguments, expiring, and audited.
5. **Telegram remains the human interface**: notifications, approvals and a chat
   fallback. Phone-initiated chat uses Studio's REST chat API; it does not require
   the gateway.
6. **No internal autonomous agent engine.** Multi-agent support is reduced to a
   lightweight mapping of Telegram conversations to Studio models/personas and
   system prompts. Studio supplies the intelligence; Unsloth Remote supplies
   transport, identity, approvals, media and audit.
7. **Studio's own MCP server (`/mcp/`) is optional.** It is useful if the user
   wants to call Studio tools from the phone, but it is not required for the
   primary flow and must not block the product.
8. **All existing security rules apply**: loopback only, dedicated revocable
   gateway token, Telegram allowlist, tool allowlist, rate limits, audit, no
   arbitrary shell/file access, no public exposure. The gateway token is also
   stored in Studio's MCP server configuration, so it must be separate from the
   Telegram token and rotatable.

## Consequences

**Positive**

- Much smaller surface: no duplicate agent runtime, scheduler or memory engine.
- The user's actual workflow (start at PC, leave, get updates) is first-class.
- Studio's native tool calling, model loading and training remain authoritative.
- Approvals can naturally pause the agent instead of racing an external poller.

**Negative / accepted**

- The product depends on Studio's external MCP support and its timeout/approval
  behavior; these must be verified against the installed build.
- The gateway token is stored in Studio's database as an MCP header; rotation must
  update both sides.
- A blocked approval tool call occupies a Studio tool slot until answered or
  timed out; the pending-ID fallback is mandatory.
- Multiple concurrent Studio chats are not automatically distinguishable unless
  Studio passes session context or the model supplies `task_id`; default routing
  is to the owner's Telegram chat.

## Alternatives rejected

| Alternative | Why rejected |
| --- | --- |
| Internal multi-agent engine with its own scheduler | Duplicates Studio, more code, more failure modes, not what the user wants. |
| Only downstream MCP client (our agents call Studio tools) | Does not let Studio agents contact the user; misses the primary use case. |
| Telegram bot polls Studio and guesses when to notify | Fragile, redundant messages, no exact task context, cannot pause an agent for approval. |
| Public webhook / public MCP server | Violates the no-public-exposure constraint. |

## Follow-ups

- Reframe P1-3 to analyze Studio's **external MCP client** behavior (registration,
  transport, timeout, tool visibility, approval interaction, session context).
- Add P1-8: freeze the gateway tool contract, auth, timeout and approval semantics.
- Add P4-8: implement the gateway server; P7-7: register it in Studio and verify a
  Studio chat calls `notify_user` and `request_approval` end to end.
- Add the gateway token, tool allowlist and approval replay rules to the threat
  model.
