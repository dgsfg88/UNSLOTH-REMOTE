# MCP Tools — Studio external MCP client behaviour and the proposed upstream gateway contract

Version: **v1 (P1-3)** + **v1.1 addendum (P7-8, 2026-12-14)** · Date: **2026-12-12** · Owner: `unsloth-integration-engineer`
Task: `docs/tasks/P1-3.md` · Phase 1 (analysis only — no application code, no Studio setting changed).
**v1.1 addendum:** the frozen seven-tool catalogue, workspace-ingress path rules, error table,
artifact retry and shared limits are recorded in **§12** (ADR-004; `INTERFACES.md` v1.1).
Companions: `docs/STUDIO_API.md` (HTTP surface, P1-2), `docs/INTEGRATION.md` (environment facts),
`docs/decisions/ADR-001-local-integration-surface.md`, `docs/decisions/ADR-002-mcp-first-upstream-gateway.md`.

This document answers one question: **how does the installed Unsloth Studio register and call an
external HTTP MCP server, and what contract must our loopback gateway satisfy so Studio agents can
notify, ask and get approval on Telegram?**

Claims are labelled:

| Label | Meaning |
| --- | --- |
| **RUNTIME-VERIFIED** | Observed against the running Studio during this task (probe id `P*`, §11). |
| **DOCUMENTED-SOURCE** | Read from the installed package source/docs of **this exact build** (`v0.1.933-beta` / `unsloth 2026.12.7`); line references in §11. Not executed. |
| **INFERRED** | Consequence reasoned from source + protocol, not directly observed. Marked where it matters. |
| **UNVERIFIED** | Declared or plausible but not established; a named next test exists. |

No secret appears in this document. The gateway token, the Studio API key and the Telegram token are
three different secrets (§8.6) and none of them is written here.

> **Runtime state at the end of this task (unchanged):** Studio `v0.1.933-beta` is running on
> `127.0.0.1:8888`; one chat model is resident from P1-2; **Studio's own MCP server `/mcp/` is OFF**
> (`404`, `P2`); `/mcp/decisions/` is ON and key-gated (`401`, `P3`). No MCP server was registered, no
> setting was changed, no MCP tool was called, no `auth.db`/`studio.db` was opened.

---

## 1. Scope, method, and what this build actually is

### 1.1 Versions that govern this contract

| Component | Version | Why it matters here | Evidence |
| --- | --- | --- | --- |
| Unsloth Studio | `v0.1.933-beta` | The installed app | `GET /api/health` (P1-1/P1-2), `P1` |
| `unsloth` package / OpenAPI `info.version` | `2026.12.7` | Route set of this build | `P1` (`/openapi.json`) |
| MCP Python SDK | **`mcp` 2.3.0** | Client transport behaviour (`Accept`, session id, GET stream, DELETE) | `docs/INTEGRATION.md` §1; source of the venv |
| FastMCP | **`fastmcp` 4.2.9** | `Client`, `StreamableHttpTransport`, `StdioTransport`, auto-pagination | `docs/INTEGRATION.md` §1 |

The relevant code lives inside the Studio venv:
`…\unsloth_studio\Lib\site-packages\studio\backend\{routes,models,core\inference,storage}\…` and
`…\site-packages\{mcp,fastmcp}\…`. Studio is upgraded independently of us (ADR-001), so every item
below is **a contract to probe at startup**, not an assumption.

### 1.2 Method

1. Read the six briefed Studio modules plus the MCP/FastMCP client code they call (§11 maps every
   claim to a file and line).
2. Verified the route set on the **running** server from `/openapi.json` (`P1`) — read-only, public.
3. Three read-only live probes (`P2`–`P4`): `/api/health`, `/mcp/`, `/mcp/decisions/`.
4. **Not done, by design:** no server registration, no `/refresh`, no `/test`, no MCP `tools/call`, no
   enable of `/mcp/`, no restart, no read of `auth.db`/`studio.db`, no import of `studio.*`.

The controlled end-to-end registration + call test belongs to **P7-4** (ADR-002 follow-ups); this task
stops at the contract.

### 1.3 The three MCP surfaces, disambiguated

| Surface | Path | Who is client | Status this task |
| --- | --- | --- | --- |
| **Our upstream gateway** (what this doc specifies) | *our* `http://127.0.0.1:<port>/mcp` | **Studio** (`fastmcp.Client`) | not built yet (P4-8/P4-9) |
| Studio's own MCP **server** (downstream, optional) | `http://127.0.0.1:8888/mcp/` | external agents (Claude Code, Codex) | **BLOCKED / OFF** — `404` (`P2`) |
| Studio internal MCP servers | `/mcp/decisions` (`routes/systemone.py:47`), `/mcp/studio-tools` (`studio_tools_mcp.py:28`) | Studio itself, in-process | Decisions ON (`401`, `P3`); studio-tools is a per-account in-process server |

> **Reserved path hazard (DOCUMENTED-SOURCE, high value).** `is_studio_decisions()` and
> `is_studio_tools()` match on **scheme + loopback host + path only — port is ignored**
> (`mcp_client.py:955-980`). A gateway at `http://127.0.0.1:8765/mcp/decisions` (any port) is silently
> answered by Studio's **in-process** Decisions server instead of being called over HTTP, and
> `/mcp/studio-tools` likewise. **Our gateway path must never be `/mcp/decisions` or
> `/mcp/studio-tools`.** Use `/mcp` (see §3.1).

---

## 2. Registration contract

### 2.1 The endpoints (RUNTIME-VERIFIED route set, P1)

Confirmed present in the **running** server's `/openapi.json` (OpenAPI `info.version` `2026.12.7`) —
**17 paths / 19 operations** under `/api/mcp/`:

```
GET,POST  /api/mcp/servers/                        (list / create, 201 on create)
PUT,DELETE/api/mcp/servers/{server_id}
GET       /api/mcp/servers/{server_id}/tools
POST      /api/mcp/servers/{server_id}/refresh
POST      /api/mcp/servers/test
POST      /api/mcp/servers/import
GET       /api/mcp/servers/{server_id}/ui-resource    (MCP-Apps widget)
POST      /api/mcp/servers/{server_id}/ui-tool-call   (MCP-Apps widget)
GET       /api/mcp/servers/builtins, /api/mcp/servers/research-tools
POST      /api/mcp/servers/stdio/decode, /api/mcp/servers/stdio/encode
PUT,POST  /api/mcp/servers/builtins/{...}             (managed Blender/Unity/Unreal/Godot/Figma/Roblox)
```

Every route on that router requires a credential — `router = APIRouter(dependencies = [Depends(get_current_subject)])` (`mcp_servers.py:86`) — so an unauthenticated `/api/mcp/servers/` falls
into the generic `/api/*` `401 {"detail":"Not authenticated"}` envelope documented in
`docs/STUDIO_API.md` §2.2 (**DOCUMENTED-SOURCE**, not re-probed for this exact path).

### 2.2 `McpServerCreate` — the exact fields (DOCUMENTED-SOURCE, `models/mcp_servers.py:32-41`)

| Field | Type | Default | Validation actually applied |
| --- | --- | --- | --- |
| `display_name` | `str` | required | `.strip()` must be non-empty → else `400 "display_name must not be empty"` (`mcp_servers.py:580-582`). **No max length, no uniqueness check.** |
| `url` | `str` | required | `_validate_url()` (`:131-151`): trimmed; must parse with scheme `http`/`https` **and** a host, else `400`. Stored **trimmed, otherwise verbatim** — no trailing-slash change, no port default, no normalisation. |
| `headers` | `dict[str,str] \| None` | `None` | `_normalize_headers()` (`:167-187`): keys `.strip()`ed, empty keys dropped, values `str()`-coerced, NUL rejected (`400`), `=` in a key rejected (`400`). Empty result → stored as `NULL`. **Header names/values are otherwise unvalidated.** |
| `is_enabled` | `bool` | **`True`** | Stored as int. Creation does **not** contact the server (§2.5). |
| `use_oauth` | `bool` | `False` | Forced `False` for stdio. With `True`, Studio runs an OAuth flow (`oauth_callback_host` `127.0.0.1` or `localhost`, `mcp_client.py:771-772`). **We do not need OAuth** — a static bearer header is supported. |
| `oauth_client_id` / `oauth_client_secret` / `oauth_callback_host` | | `None` | `oauth_client_secret` without `oauth_client_id` → `400` (`:216-219`). Irrelevant to us. |
| `image_input_mappings` | `list[McpImageInputMapping]` (≤64, one field per tool) | `[]` | Only for pushing an approved image into a tool argument. Not used by the gateway. |

Response `McpServerResponse` (`:57-72`) returns `id`, `display_name`, `url`, **`headers`**,
`is_enabled`, `use_oauth`, `has_oauth_client_secret`, `image_input_mappings`,
`image_mappings_active`, `created_at`, `updated_at`.

### 2.3 Can an API key register an HTTP server? — **Yes** (DOCUMENTED-SOURCE)

The create handler gates only two cases away from API keys:

| Case | Gate | Result with an API key |
| --- | --- | --- |
| `http(s)://` URL | none | **allowed** (`create_mcp_server`, `:573-610`) |
| stdio command (whitespace, `is_stdio`) | `require_ui_session_for_local_commands(via_api_key)` (`:584-585`) | `403` — a UI session is required |
| URL equal to Studio's own studio-tools server | `_require_ui_for_studio_tools()` (`:586-587`) | `403` "can only be added from the Unsloth Studio UI" |

Also API-key-allowed: `GET /` list (stdio rows hidden, `:552-556`), `PUT` (non-stdio rows; a repoint
*to* stdio is gated, `:692-693`), `DELETE` (non-stdio), `POST /{id}/refresh`, `POST /test`,
`POST /import` (per-entry; stdio entries are reported as errors, http entries created).

> Consequence for us: **P7-4 can register the gateway with the owner API key**, no browser session
> needed. Recommended anyway: register from the UI once, because that is where the owner can see and
> revoke it (ADR-002 follow-up). Both paths use the same validation.

> Note (DOCUMENTED-SOURCE): `GET /api/mcp/servers/` returns stored headers **including
> `Authorization`** to any API-key caller (`_row_to_response(..., include_headers = not no_credential)`,
> `:556`, `:739`). Our gateway token is therefore readable by anything holding the Studio API key —
> see the rotation/impact analysis in §8.6.

### 2.4 Creation side effects (DOCUMENTED-SOURCE, `:597-610`)

1. `server_id = uuid.uuid4().hex[:16]` — **16 lowercase hex chars**, our handle inside tool names (§4.4).
2. Row inserted into `mcp_servers` (`storage/mcp_servers_db.py:82-132`), `headers_json` = plain JSON.
3. **Nothing else.** No probe, no `tools/list`, no reachability check, no duplicate detection (two rows
   may share a URL). A dead URL is accepted silently; the failure appears at the first chat send or at
   `POST /{id}/refresh`.
4. `validate_mcp_address()` runs first (`mcp_servers_db.py:98`). For the **owner** it returns
   immediately (`mcp_client.py:108-120` → `_managed_mcp_restricted()` is false for the owner), so a
   plain-`http` loopback URL is accepted. Non-owner/managed accounts get the public-address resolver
   (`_public_mcp_addresses`, `:70-105`), which would reject loopback — **documents why our gateway is
   owner-scoped only**.

### 2.5 Enable flag, and what invalidates the tool cache (DOCUMENTED-SOURCE)

`TOOL_CACHE_INVALIDATING_FIELDS = {url, headers_json, use_oauth, oauth_client_id, oauth_client_secret, oauth_callback_host, is_enabled}` (`mcp_client.py:2015-2025`).

| Change | Effect (`update_mcp_server`, `:656-739`) |
| --- | --- |
| `display_name` | No invalidation. Cosmetic (it only prefixes tool descriptions: `[<display>] …`). |
| `url`, `headers`, OAuth fields, `is_enabled` | `invalidate_tool_cache(server_id)` (`:735`) **and** `close_mcp_sessions(old_url, old_headers)` (`:738`) → open MCP sessions are torn down (client sends `DELETE`). |
| `url` repoint to a different origin without resending headers | `headers_json = NULL` — **the token is dropped** (`:704-712`). |
| `url` repoint at all, when `use_oauth` | persisted OAuth tokens cleared (`:713-722`). |
| Any edit while a chat is mid-call | the call is refused: `config_check` re-reads the row and fails → `"MCP server was updated or removed during the call"` (`:2640-2642`, `16079-16090`). |

**Rotation procedure implied:** `PUT /api/mcp/servers/{id}` with `{ "headers": {"Authorization": "Bearer <new>"} }`
→ cache evicted + sessions closed → next chat send re-discovers (§4). A `display_name`-only edit would
*not* rotate anything.

### 2.6 UI wording (DOCUMENTED-SOURCE, `studio/MCP.md`)

| Where | What the owner sees |
| --- | --- |
| Settings → Agents → *Allow agent connections* | the switch that turns **Studio's own** `/mcp/` server on (`MCP.md:181-188`). **Never touch for us.** |
| Chat MCP menu / Settings → Agents → add custom server | the UI path that posts `McpServerCreate`. Test = `POST /test`, refresh = `POST /{id}/refresh`, enable = `PUT {is_enabled}`. |
| *Choose tools* | per-tool off switch for **Studio's own** server only (`MCP.md:412-425`), not for external servers. |

---

## 3. Transport

### 3.1 Which transport Studio picks, and the URL rules (DOCUMENTED-SOURCE)

`mcp_client.py:1024-1041`:

```python
transport_cls = (
    SSETransport if infer_transport_type_from_url(url) == "sse" else StreamableHttpTransport
)
```

`fastmcp/mcp_config.py:56-71` runs `re.search(r"/sse(/|\?|&|$)", path)`: only a URL whose path contains a
`sse` **segment** (`/sse`, `/sse/…`, `/sse?…`) uses the legacy SSE transport; everything else is
**streamable HTTP**. Therefore:

| URL we register | Transport Studio actually uses |
| --- | --- |
| `http://127.0.0.1:<port>/mcp` | **streamable HTTP** ← what we want |
| `http://127.0.0.1:<port>/mcp/` | streamable HTTP, and the trailing slash is **kept verbatim** (`fastmcp/client/transports/http.py:74-77`: "Don't modify the URL path — respect the exact URL provided") |
| `http://127.0.0.1:<port>/sse` | legacy SSE transport — **avoid** |
| `http://127.0.0.1:8765/mcp/decisions` | **never used over HTTP**: hijacked by Studio's in-process Decisions server (§1.3) |

Also fixed at construction: `headers` are passed straight through (`headers or None`,
`mcp_client.py:1034-1040`) and the client factory is `_tool_http_client_factory(loopback=True)`.

### 3.2 Loopback is allowed, and proxied away (DOCUMENTED-SOURCE)

`_is_loopback_url()` (`:167-174`) covers `localhost` and any IP literal with `is_loopback`. For such a
URL the client is rebuilt with **`trust_env=False`** (`:186-193`), so `HTTP_PROXY`/`HTTPS_PROXY` cannot
route our gateway (or its bearer token) through a proxy. No special flag, no TLS, no certificate work is
needed for `http://127.0.0.1:<port>`.

> **Recommendation:** register `http://127.0.0.1:<port>/mcp` with the literal `127.0.0.1`, not
> `localhost`. `_public_http_client_factory` (not our path, but Studio's own note at `:140`) records
> that "localhost answers `::1` first while most local servers bind `127.0.0.1` only".

### 3.3 Wire behaviour of the streamable-HTTP client (DOCUMENTED-SOURCE, `mcp` 2.3.0)

| Aspect | Value | Ref |
| --- | --- | --- |
| Request headers on every POST | `accept: application/json, text/event-stream`, `content-type: application/json`; plus `mcp-session-id` once known and `MCP-Protocol-Version` when negotiated | `mcp/client/streamable_http.py:149-157` |
| Configured headers | merged on top; Studio's `Authorization` is a plain header (not `auth=`) | `fastmcp/client/transports/http.py:183`, `:214-218` |
| Response body | the server may answer **`application/json`** (single JSON-RPC response) **or** **`text/event-stream`**; both are accepted. Anything else → JSON-RPC error `-32600 "Unexpected content type: …"` | `streamable_http.py:437-446` |
| Session id | server returns `mcp-session-id` on the `initialize` response; the client echoes it on every later request and re-captures it | `:167-172`, `fastmcp/.../http.py:103-112` |
| Server-initiated messages | after `notifications/initialized` the client opens **`GET <url>`** with `Accept: text/event-stream` and session id; it auto-reconnects (2 attempts, 1 s default) | `streamable_http.py:225-273`, `:59-60`, `:774-785` |
| `202 Accepted` | accepted for notifications; for a *request* it is turned into a JSON-RPC error (`"server answered a request with 202 Accepted"`) | `:377-388` |
| Non-2xx | if the body is JSON-RPC error it is surfaced as-is; `404` with a session id → `-32600 "Session terminated"`; other statuses → `-32603 "Server returned an error response"` | `:398-429` |
| Close | `DELETE <url>` with session id; `405` tolerated ("server does not allow session termination"), `200/204` expected | `:695-709`, `:712-717` |
| SSE limits | `max_sse_event_size` 1 MiB per event (`DEFAULT_MAX_SSE_EVENT_SIZE`), `:61` |
| Redirects | followed only within the same origin (or `http`→`https` default ports); otherwise the request fails with an error naming the location | `:727-733` |
| Client-level timeouts | `fastmcp` `client_init_timeout` default `None` (handshake unbounded), `client_disconnect_timeout` 5 s | `fastmcp/settings.py:181-193` |
| HTTP timeouts for tool calls | Studio sets `read = None` on purpose (`mcp_client.py:177-199`): "`_race_tool_call` enforces each call's budget, which the SDK's 300 s read timeout would cut short". Connect timeout is the httpx default (30 s). | `mcp_client.py:194-195` |

**Gateway obligations that follow (INFERRED but mechanical):** accept `POST` with both JSON and SSE
answers; tolerate `GET` (serve an idle SSE stream *or* answer `405` — both are survivable); accept
`DELETE` (return `204` or `405`); always set `Mcp-Session-Id` if we want a stable session; never answer
a `tools/call` with `202`.

### 3.4 Where the token lives in Studio, and what that implies (DOCUMENTED-SOURCE)

| Fact | Detail |
| --- | --- |
| Storage | `mcp_servers.headers_json` — a plain JSON `TEXT` column in **`studio.db`** (`WAL`), no encryption (`storage/mcp_servers_db.py:17-32`, `:104-129`). |
| Readability | any process running as the same Windows/Linux user can read it; it is **also** returned by `GET /api/mcp/servers/` to any API-key holder (§2.3). |
| Scoping | headers belong to one **origin** (scheme+host+port, `_http_origin`, `:154-164`); repointing the URL elsewhere drops them unless resent (`:704-712`). |
| Transport safety | plain HTTP on loopback; nothing leaves the machine (no proxy, §3.2). |
| Our side | ADR-001 forbids us reading `studio.db`; our copy of the token lives in our own secret store (§8.6). Rotation must update **both** sides or the next chat send fails with `401`/discovery error. |

---

## 4. Discovery, naming, visibility

### 4.1 When discovery happens (DOCUMENTED-SOURCE)

Discovery = `initialize` + `tools/list` (+ optional `resources/list`) on a **throw-away** FastMCP
client, `list_tools_async()` (`mcp_client.py:1947-1983`), wrapped in one `asyncio.wait_for(timeout=…)`
where the timeout is `probe_timeout()` = **8.0 s for HTTP**, 60 s stdio, 305 s OAuth (`:505-513`).

Triggers, in order of likelihood for us:

| Trigger | Path | Budget |
| --- | --- | --- |
| Chat send (the common case) | `get_enabled_mcp_tools()` → `_discover_mcp_tools()` → `list_tools_async`, only when `needs_discovery(server)` (cache empty/incomplete and not cooling off) | **8 s** (`tools.py:15539-15605`, `:15570-15583`) |
| `POST /api/mcp/servers/{id}/refresh` | same, then `cache_tools()` | **8 s** (`routes:791-844`) |
| `POST /api/mcp/servers/test` | same, but **never cached** (probe only) | **8 s** (`:907-962`) |
| Widget mount (`ui-resource`, `ui-tool-call`) | `_warm_tool_cache()` once per server, under a per-server lock | **8 s** (`:1001-1025`) |

A failure is **not cached**, but a failure **does** start a cool-off: `FAILED_PROBE_COOLOFF_SECONDS = 60`
(`:51`), 300 s with OAuth (`:52`). During cool-off the server's tools are simply **absent** from the
catalogue (`needs_discovery` returns `False`, `:2053-2057`), i.e. the model cannot see or call them.

> **Our number-one availability requirement:** `initialize` → `tools/list` must complete in **well under
> 8 s** (target ≤ 300 ms warm). If our gateway is down at the moment of a chat send, the owner's Studio
> session silently loses the notify/approval tools for **60 s** and the agent cannot tell the user
> anything. §4.2 therefore recommends a *static, filesystem-free* tool list.

### 4.2 Pagination and resources (DOCUMENTED-SOURCE)

- Tools: `client.list_tools()` in FastMCP **auto-paginates** (`fastmcp/client/mixins/tools.py:91-143`):
  all pages, up to `AUTO_PAGINATION_MAX_PAGES` (default **250**), duplicate cursors abort the loop, limit
  → `RuntimeError "Reached auto-pagination limit"`. We will serve one page (`nextCursor` absent).
- Resources: Studio only calls `resources/list` **if the server advertises the capability**
  (`_list_resources` returns early when `capabilities.resources is None`, `mcp_client.py:1921-1944`),
  caps at `MAX_MCP_RESOURCES = 200` (`:1881`), and a failing/slow resources listing is tolerated (the
  tools still load; `complete=False`, `:1979-1983`).
- **Recommendation:** advertise **no `resources` capability, no `prompts` capability**. It removes a
  round trip from the 8 s window and removes a needless code path. Marked INFERRED-benefit, mechanical
  from the source above.

### 4.3 Caching (DOCUMENTED-SOURCE)

| Fact | Detail |
| --- | --- |
| Cache | `_tool_cache: dict[str|tuple, list[dict]]` — **in-process memory only** (`:1987`). Nothing persisted. A Studio restart empties it → the next chat send re-probes. |
| Lifetime | a "complete" probe is cached **forever** in that process; incomplete probes are retried (`needs_discovery`, `:2053`). |
| Invalidation | the 7 fields in §2.5, `invalidate_tool_cache()`, delete, and session-close paths. |
| Warm-cache route | `GET /api/mcp/servers/{id}/tools` returns cached `{name, inputSchema}` for **model-visible** tools, or **`409 "Refresh this server's tools first"** when the cache is cold (`routes:766-788`). |

### 4.4 Tool naming: `mcp__<server>__<tool>` (DOCUMENTED-SOURCE)

```
mcp__<server_key>__<tool_name>
server_key = builtin_id  (blender/unity/unreal/godot/figma/roblox)
           | server_id   (uuid4().hex[:16]  -> 16 hex chars)      tools.py:15266-15269
```

- Compose then validate against `^[a-zA-Z0-9_-]{1,64}$` (`_OPENAI_FN_NAME_MAX = 64`, `:14536-14537`).
- If the composed name is invalid **or** a collision, Studio mints an alias
  `mcp__<id>__<sanitised_stem>_<sha256[:8]>` and keeps a raw-name map (`_mcp_tool_names`,
  `:15272-15292`; `_MCP_TOOL_ALIASES`, `:15296-15300`). The description of an aliased tool is prefixed
  with the real name: `"(<raw_name>) <description>"` (`:15431-15434`).
- Duplicate/empty names are skipped with a warning (`:15408-15425`).

**Budget for our names:** prefix is `mcp__` (5) + 16 hex + `__` (2) = **23 chars**, leaving **41** for
the tool name before aliasing. Proposed names are 8–17 chars — no aliasing, no digest, predictable
names in the model's prompt (important: `_MCP_TOOL_ALIASES` is process state, and an alias name is not
guessable by the model).

**Recommendation:** keep every gateway tool name ≤ 40 chars, `[a-z0-9_]` only, snake_case, and **do not
prefix with a mutating verb** (§6.3 shows why that changes Studio's approval behaviour).

### 4.5 Visibility (`tool_visible_to`) (DOCUMENTED-SOURCE)

`tool_visible_to(tool, audience)` reads `_meta.ui.visibility` (or the flat `_meta["ui/visibility"]`) and
treats **absent as "both"** (`:2078-2100`):

| Audience | Used by | Effect of `visibility: ["model"]` |
| --- | --- | --- |
| `"model"` | chat catalogue, `GET /{id}/tools`, `mcp_tool_search` | included |
| `"app"` | `POST /{id}/ui-tool-call` (MCP-Apps widgets) | **excluded** → `403 "Tool 'x' is not callable by an MCP app"` (`routes:1114-1117`) |

> **Hardening recommendation (INFERRED from the two call sites above):** declare
> `_meta: {"ui": {"visibility": ["model"]}}` on every gateway tool. It keeps the seven gateway tools
> off the widget REST ingress (`api_key`-callable, `routes:1083-1144`) with no cost to the chat path.
> Verify at P7-4 with `GET /{id}/tools` (must list them) and `ui-tool-call` (must 403).

### 4.6 Large catalogues and context budget (DOCUMENTED-SOURCE)

| Constant | Value | Effect |
| --- | --- | --- |
| `_MCP_TOOL_SEARCH_SHARE` | `0.10` | full schemas are listed while they fit in 10 % of the model's context window (`tools.py:14545`, `:14859`) |
| `_MCP_TOOL_PRELOAD_SHARE` / `_MATCH_SHARE` / `_LOAD_SHARE` | `0.33` / `0.15` / `0.5` | preload set, per-message matches, per-turn load budget (`:14550-14553`) |
| `mcp_tool_search` | tool name `mcp_tool_search` (`:14560`) | once over budget, the model gets a search tool + one-line summaries and loads schemas on demand; `UNSLOTH_STUDIO_MCP_SEARCH_ONLY=1` forces this mode (`MCP.md:132-159`) |
| `_mcp_summary` | 240 chars | descriptions are truncated only in the *summary* path (`:14543`, `:14679`) |

Six tools with ~4 short parameters each is ~1–2 k tokens: far under 10 % of even a 24 k window, so the
full listing is used and `mcp_tool_search` never activates for our server. Keep descriptions terse and
flat (no `$ref`/`oneOf` — Studio forwards `inputSchema` verbatim to llama.cpp, `:15445-15447`).

---

## 5. Timeouts and failure behaviour

### 5.1 The numbers (DOCUMENTED-SOURCE — all from this build)

| Phase | Value | Ref |
| --- | --- | --- |
| Discovery / probe (HTTP) | **8.0 s** hard (`asyncio.wait_for`) | `mcp_client.py:505-513`, `:1976-1983` |
| Discovery (stdio / OAuth) | 60 s / 305 s | `:506-507` |
| Failed-probe cool-off | **60 s** (300 s OAuth) | `:51-52`, `:2044-2050` |
| Tool call budget | `tool_call_timeout` request field, **default 300 s**, `≥9999` = unlimited | `models/inference.py:3557-3561`, `routes/inference.py:34299`, `:51677` |
| Tool call default when the field is absent | `_EXEC_TIMEOUT = 300` | `tools.py:150`, `:15880-15882` |
| Session wedge margin | 15 s beyond the call budget before the session is declared wedged | `:1059`, `:1375-1380` |
| Cancel unwind | 2 s (cached session only), 0 s for ephemeral | `:1061`, `:2683` |
| Session liveness probe | 5 s, only for idle HTTP sessions (idle recheck ≥ 30 s) | `:1060`, `:1066`, `:1203-1210` |
| Session idle TTL / reaper | 300 s idle → closed; reaper every 30 s | `:1055-1056`, `:1854-1868` |
| Max sessions | 32 (`UNSLOTH_STUDIO_MAX_MCP_SESSIONS`) | `:1067-1083` |
| Widget call timeout (`/ui-tool-call`) | 60 s (`_UI_TIMEOUT`) | `routes:965` |
| Studio's own approval card | 3600 s attended; unattended park default 300 s (`UNSLOTH_STUDIO_TOOL_APPROVAL_TIMEOUT_S`) | `state/tool_approvals.py:14`, `:17-42` |

**No connect timeout for HTTP.** `_connect_window()` caps **stdio only** (`:1086-1090`); the HTTP
connect uses httpx's default 30 s connect timeout while the read timeout is `None` (§3.3). So a hung
gateway consumes the caller's whole budget.

### 5.2 Retry behaviour (DOCUMENTED-SOURCE)

| Situation | Studio's behaviour |
| --- | --- |
| Cached session found dead **before** dispatch (or defunct/wedged/dirty) | evict, reconnect, retry **once** (`_call_session_tool`, attempt 0 → 1, `:2603-2667`) |
| `404`/"Session terminated" from the server | treated as "the request never ran" → reconnect + replay **once** (`:2707-2710`, `:1128-1140`) |
| Transport error after dispatch | session evicted, **no replay** (`:2711-2716`) — "we do not know whether it ran" |
| JSON-RPC/protocol error | session kept (the server answered), marked dirty → liveness probe before next use (`:2712-2714`) |
| Tool-level error (`isError`) | session kept, result returned to the model as-is (`:1102-1109`) |
| `-32020` HeaderMismatch (SEP-2243 modern servers) | re-lists tools and resends **once** (`:1145-1177`) |
| Discovery failure | not cached; cool-off 60 s; tools absent |

**Consequence for `request_approval`:** a replay after a `404`/session-loss can deliver the **same**
approval request twice. Studio will not protect us from that. Idempotency must be ours (§8.4).

### 5.3 What the model actually receives on failure (DOCUMENTED-SOURCE)

`call_tool_sync` never raises; it returns a string that becomes the tool result (`:2733-2795`):

| Condition | Tool result text |
| --- | --- |
| Budget expired | `Error: MCP tool '<name>' timed out after 300s` (the number is the caller budget) |
| Connect window expired | `Error: MCP tool '<name>' timed out connecting after <n>s` |
| Cancelled by Stop | `Error: MCP tool '<name>' cancelled` |
| Connection refused / nothing answered | `Error: MCP tool '<name>' did not run: the MCP server is not reachable (nothing answered the connection). It is probably not running. Tell the user to start it; waiting or calling it again will not help until it runs.` (`:2786-2791`, `:2798-2799`) |
| Row edited/disabled mid-call | `Error: MCP tool '<name>' failed: MCP server was updated or removed during the call` |
| Server replied with an error result | body prefixed `Error: …` (`:2494-2496`) so Studio's parser treats it as failure |
| Server disabled between two calls | `Error: MCP server '<display>' is disabled` (`tools.py:16011-16012`) |
| Server not selected for this project/run | `Error: MCP server '<display>' is not enabled for this project` / `… outside this run's selection` (`:16013-16017`) |

Result length: `_fit_result_to_room()` truncates an MCP result to the room actually available in the
conversation (`tools.py:23892-23927`); the widget path caps at `MAX_UI_TOOL_RESULT_CHARS = 4 000 000`
(`mcp_client.py:2822`). `\n__MCP_UI__:` and `\n__MCP_IMAGES__` sentinels in our text are stripped/handled
(`:2157-2161`) — **our tool results must not contain those markers**.

> **Practical rule for the gateway:** the model sees only that one string. Every non-success must be an
> *explicit, actionable sentence* ("no answer within 60 s, the owner may still decide; call
> `wait_for_approval` with this id"), and the first token should be `Error:` only when nothing was
> delivered.

### 5.4 What happens when our server is down or disabled mid-chat

| Moment | Observed/derived outcome |
| --- | --- |
| Down at discovery time | tools absent for 60 s; the agent has no notify path; nothing reaches Telegram (DOCUMENTED-SOURCE, §4.1) |
| Down between discovery and call | the call returns the "not reachable" sentence above; **not retried** |
| Server disabled in Studio mid-chat | next call → `Error: MCP server '<display>' is disabled` |
| Gateway restart mid-call | the POST dies; httpx raises `ConnectError`/read error → transport error → no replay → "not reachable" (INFERRED) |
| Our gateway answers `503` | `-32603 "Server returned an error response"` unless we return a JSON-RPC error body, which is surfaced instead (`:398-416`) |

### 5.5 Safe blocking budget for `request_approval` / `ask_user` — derived number

| Constraint | Value |
| --- | --- |
| Studio's default per-tool budget | 300 s (`tool_call_timeout`) |
| Session wedge margin | +15 s |
| Client `read` timeout | **none** (so the wall clock is the only stop) |
| Studio's own approval card, for reference | 3600 s attended / 300 s unattended |

**Recommendation (INFERRED, to be confirmed at P7-4):**

- gateway default wait **60 s**, per-call maximum **240 s**, and the handler must return **at least 5 s
  before** its own deadline with `status: "pending"`.
- never return later than `tool_call_timeout − 10 s`; if the model asks for more, clamp and say so in the
  result text.
- the pending path must be **cheap and idempotent**, because the agent's recovery is
  `wait_for_approval(approval_id)` — which is another 60–240 s window, unlimited times, until expiry.

---

## 6. Approval interaction with Studio (double-approval risk)

### 6.1 Studio's permission modes (DOCUMENTED-SOURCE)

`permission_mode ∈ {off, auto, ask, full}`; absent means **`auto`** in the tool loop
(`normalize_tool_permissions`, `state/tool_policy.py:61-71`) and the loop is built with
`permission_mode = payload.permission_mode or "auto"` (`routes/inference.py:34300`).

| Mode | Card for an MCP call? |
| --- | --- |
| `off` | no card — only computer-use tools and non-isolated python/terminal keep gating (`off_mode_still_gates`, `:100-116`) |
| `auto` (default) | card **only if the call is classified risky** — see §6.3 |
| `ask` | **card for every tool call** (`needs_tool_confirmation` returns `True` unconditionally, `:170`) |
| `full` / `bypass_permissions` | no card, and the sandbox is disabled; refused for API keys unless the server sets `UNSLOTH_STUDIO_ALLOW_API_FULL_ACCESS=1` (`require_tool_access`, `:25-58`) |

### 6.2 There is a hard 400 without an event channel (DOCUMENTED-SOURCE — critical)

`_reject_confirm_gate_without_channel()` (`routes/inference.py:5429-5450`, called on the local GGUF
path at `:37420-37433`, the external-provider path at `:33758` and `:33298`):

> `400` `{"error":{"message":"confirm_tool_calls requires stream=true and the X-Unsloth-Events: 1 header for local tool execution; set permission_mode to \"off\" to run tools without confirmation.", …}}`

Derivation of when it fires (`_confirm_gate_has_no_channel`, `:5383-5410`; `_permission_mode_confirm`,
`:5287-5297`; `_confirm_gate_needs_stream`, `:5322-5353`):

| Request shape | Result |
| --- | --- |
| `stream:false`, `mcp_enabled:true`, `permission_mode` **omitted** | **admitted** — `_permission_mode_confirm` falls back to `bool(stream) = False`, so `confirm_calls=False`: MCP tools run **ungated, no card** |
| `stream:false`, `mcp_enabled:true`, `permission_mode:"auto"` or `"ask"` | **`400`** (the gate could prompt but cannot ask) |
| `stream:false`, `permission_mode:"off"` or `"full"` | admitted, no card (the model validator forces `confirm_tool_calls=false` for `off`, `models/inference.py:3954-3959`) |
| `stream:true` **without** `X-Unsloth-Events: 1`, `mcp_enabled:true`, mode omitted | **`400`** (mode is read as `auto`, catalog is not all-always-safe) |
| `stream:true` **with** `X-Unsloth-Events: 1` | admitted; cards per §6.1/§6.3 |
| `stream:true` + `X-Unsloth-Events: 1` + our six tools + mode `auto` | no cards for our names (§6.3) |

`UI_EVENTS_HEADER = "X-Unsloth-Events"`, value must be exactly `"1"` (`sse_control_frames.py:81`,
`routes/inference.py:35589-35603`).

### 6.3 Would *our* tool names trigger Studio's auto-mode card? (DOCUMENTED-SOURCE, per-name analysis)

The chat path classifies with `is_high_risk_tool_call()` (`tools.py:9967-10016`), which for an MCP name
applies, in order: exec-compound regex, exec-tool regex, destructive verbs, privilege verbs,
high-impact verbs, privilege-noun+soft-verb, sensitive nouns, secret-naming, sensitive arguments,
mutating arguments, and finally **"an MCP name with no recognised verb asks"**
(`_mcp_verb_is_known`, `:3011-3022`). Known verbs are a large closed vocabulary (`:2788-2967`).

| Proposed tool | Verbs present | Matched by any risky pattern? | Auto-mode card |
| --- | --- | --- | --- |
| `notify_user` | `notify` (known, `:2879`) | no | **no** |
| `request_approval` | `request` (known, `:2885`) | no | **no** |
| `wait_for_approval` | `wait` (known, `:2911`) | no | **no** |
| `ask_user` | `ask` (known, `:2960`) | no | **no** |
| `send_file` | `send` (known, `:2856`) | not in the high-risk set (`send` appears only in the *widget* classifier, `:2722-2730`) | **no** |
| `get_status` | `get` (known) | no | **no** |
| `send_workspace_file` (v1.1) | `send` (known, same verb as `send_file`) | same as `send_file` (INFERRED; live check follows P7-9) | **no** (INFERRED) |

Two caveats, both real:

1. **`ask` mode still cards every call.** If the owner runs the chat in `ask`, each gateway call waits
   for a Studio card *and then* our Telegram card — the double approval.
2. **Arguments matter.** `_mcp_arguments_reference_sensitive` / `_mcp_arguments_mutate`
   (`:7308-7316`, `:10006-10015`) can escalate a call whose text contains credential-like paths or
   SQL-ish mutations. Our `message`/`summary` strings are free text typed by the agent — a summary
   quoting `C:\Users\x\.ssh\id_rsa` could produce a Studio card in `auto` mode. Marked INFERRED.

### 6.4 Recommendation on double approval

| Situation | Recommendation |
| --- | --- |
| Default deployment (owner, unattended-by-design) | Our bot's own Studio chat path calls `/v1/chat/completions` with **`mcp_enabled:true` and `permission_mode` omitted (non-streaming) or `"off"`** — no Studio card, exactly one Telegram approval. Document that this is what makes "approve from the phone" possible at all. |
| Owner uses the Studio UI in `auto` | Works: our seven names are not classified risky (§6.3). Keep the names as proposed; **do not rename to `approve_*`, `send_*`, `delete_*`, `write_*`, `run_*`, or anything with `token`/`secret`/`key`** — that would add a second card. |
| Owner uses `ask` | Documented as "two taps": card on the PC **then** the Telegram approval. Recommend a startup/health note and a FAQ entry; do not try to suppress Studio's card (we must not write Studio settings). |
| Always | `request_approval` must be safe to *decline twice*: Studio's local card refusal returns `TOOL_REJECTED_MESSAGE` (`state/tool_approvals.py:48`) as the tool result; our tool is never called, so no Telegram card is sent. No reconciliation needed. |
| Never | Do not use `permission_mode:"full"`, which needs `UNSLOTH_STUDIO_ALLOW_API_FULL_ACCESS=1` and disables the sandbox. |

---

## 7. Session context and routing

### 7.1 Does Studio tell the MCP server which chat/thread is calling? — **No** (DOCUMENTED-SOURCE)

Evidence, all in this build:

- The call is `client.call_tool(name, args, raise_on_error=False)` — arguments are the model's JSON and
  nothing else (`mcp_client.py:1157-1177`; dispatch at `tools.py:16108-16128`). No `_meta` is attached;
  no `progressToken`; no correlation id.
- Headers sent are exactly: the SDK's protocol headers plus the **configured** `headers` blob from the
  row (`:1034-1040`); Studio never injects `X-Thread-Id`/`X-Session-Id`.
- `thread_id`/`session_id` are used **only locally**: (a) `mcp_session_scope()` builds the *session cache
  key* `s=<session_id>:t=<thread_id>` (`tools.py:15682-15689`), (b) project gating (`mcp_project_excludes`,
  `:15467-15469`). Neither is transmitted.
- What the gateway *can* observe: `Mcp-Session-Id` (a session Studio opens per scope), the configured
  bearer header, the tool name, and the arguments.

**UNVERIFIED (next test, P7-4/P4-3):** whether a future Studio build adds context propagation. Treat
"no context" as the frozen assumption and design for it.

### 7.2 Consequence for routing

| Approach | Verdict |
| --- | --- |
| Route by `Mcp-Session-Id` | not useful for identity: one session covers a whole thread, and threads are Studio-internal. Useful only for **serialisation** (§7.3). |
| Route to the **owner's default Telegram chat** | **default** — matches ADR-002 ("default routing is to the owner's Telegram chat") and the one-user product. |
| Route by a model-supplied `task_id` / `label` | **recommended as a hint only**: display it, group pending items by it, never use it as an authorisation boundary. Model text is untrusted. |
| Multiple Telegram chats/topics | out of scope until a session identity exists; if ever needed, an explicit per-tool `channel` argument with an allowlist, not inference. |

**Frozen recommendation for P1-8:** every event records `origin = {server_id, mcp_session_id,
tool, task_id?, received_at}`; delivery target = the configured owner chat; `task_id` is a display and
de-duplication key only.

### 7.3 Concurrency and serialisation (DOCUMENTED-SOURCE)

| Fact | Detail |
| --- | --- |
| Sessions | one cached MCP session per `(url, headers, scope)`; `scope` exists only when the caller passed `thread_id` (`tools.py:15682-15689`); **without a `thread_id` the call is one-shot** — connect, initialize, call, close (`mcp_client.py:2598-2601`, `:2770-2775`) |
| Parallelism | `serialize_calls` is **False for HTTP** (`:1284`) — several tool calls from one session run concurrently, multiplexed by JSON-RPC id |
| Limits | ≤ 32 sessions, 300 s idle TTL, reaper every 30 s |
| API-key chat (`/v1/chat/completions`) | if the request sends `thread_id`, Studio keeps a session for it; `thread_id` is a documented `[x-unsloth]` field (`models/inference.py:3594-3597`) |
| Chat abort / Stop | `cancel_event` fires → the POST is abandoned (`_race_tool_call`, `:2514-2552`); the session is marked dirty and re-probed (5 s) before reuse; an abandoned reply is tracked and, past `_MAX_ABANDONED_REPLIES = 8` or 300 s, the session is closed (`:1063-1064`, `:1308-1320`) |

**Gateway obligations:** handle several concurrent sessions and several concurrent `tools/call` per
session; treat a dropped POST as "the agent went away" (persist the pending decision and let
`wait_for_approval` fetch it); never assume one call at a time.

> Set `thread_id` on our bot's chat requests: it converts every tool call from "full handshake" to
> "reuse one session", which is the difference between ~3 round trips per call and 1.

---

## 8. Proposed gateway contract (input for P1-8)

Everything in this section is a **proposal to be frozen by P1-8** (architecture + security), not an
implemented fact.

### 8.1 Endpoint and framing

| Item | Proposed value | Why |
| --- | --- | --- |
| Bind | `127.0.0.1:<port>` (default `8765`), plain HTTP, no TLS | ADR-001/ADR-002 loopback-only; Studio accepts `http://` loopback for the owner |
| Path | **`/mcp`** (no `sse` segment, never `/mcp/decisions` or `/mcp/studio-tools`) | §3.1, §1.3 |
| Transport | MCP **streamable HTTP**; answers as `application/json` for tool calls, SSE only if we need streaming | §3.3 |
| Methods | `POST` (all JSON-RPC), `GET` (accept and either stream or `405`), `DELETE` (session close → `204`) | §3.3 |
| Capabilities advertised | `tools` **only** (no `resources`, no `prompts`, no `logging` unless needed) | §4.2 budget |
| Session | we mint `Mcp-Session-Id`, keep it per connection, tolerate expiry (`404` → Studio reconnects and replays once) | §5.2 |
| Pagination | one `tools/list` page, no `nextCursor` | §4.2 |
| Body limit | own limit (e.g. 256 KiB) with a JSON-RPC error, not a socket reset | our own hardening; Studio's own server uses 4 MiB (`MCP.md:481`) |
| Concurrency | async, one task per request, no global lock; per-approval-id lock only | §7.3 |

### 8.2 Tool table

All results are a **single text content block** plus optional `structuredContent`; failures set
`isError: true` and start with `Error:`. `timeout_s` is clamped by the server (§5.5).

| # | Tool | Arguments (all required unless marked) | Returns (text + structured) | Blocking behaviour | Risk | Idempotency |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | **`notify_user`** | `message` (1–4000 chars), `level` ∈ `info\|progress\|warning\|error` (opt, default `info`), `task_id` (opt, ≤64), `dedupe_key` (opt, ≤128) | `queued` \| `delivered`, `notification_id`, `dedupe_key` echo | **never blocks**; returns after enqueue (<300 ms) | **low** — outbound message to the owner only | keyed by `dedupe_key` for 10 min (repeat = same `notification_id`, no second Telegram message); no key ⇒ always sent |
| 2 | **`request_approval`** | `action` (short verb phrase, ≤120), `summary` (≤2000), `details` (opt ≤8000), `risk` ∈ `low\|medium\|high` (opt), `timeout_s` (opt, default 60, max 240) | `status` ∈ `approved\|denied\|expired\|pending`; `approval_id`; `decided_at`; `reason` (opt) | **blocks** up to `timeout_s`; on expiry returns `pending` **with** `approval_id` | **high** — grants the agent permission to act | same `action_fingerprint` while pending joins the same record (no second card); after a decision, reuse is allowed only inside `approval_replay_window_s` (default 300 s, anchored on `terminal_at`) and returns `replay: true` with a do-not-act-twice warning; after the window, or after expiry/close, a new request and a new card are required. |
| 3 | **`wait_for_approval`** | `approval_id`, `timeout_s` (opt, default 60, max 240) | same shape as `request_approval`; `unknown_approval` when the id is not pending | **blocks** up to `timeout_s` | **medium** — read of a decision, no new grant | idempotent read; the first delivery is marked once (`delivery_count`, `delivered_at`); a decided record is resolvable only until `terminal_at + approval_replay_window_s` (default 300 s, anchored on `terminal_at`: `decided_at` for a decision, `expires_at` for expiry), and later reads inside that window return `delivery: "repeat"`; `request_approval` fingerprint reuse is bounded to the same window, after which a new card is required; every read after the window returns `unknown_approval`, byte-identical to an id that never existed (never before the window ends); the 24 h retention is audit-only and discloses no decision (supersedes the earlier strict-consumption token — ADR-003) |
| 4 | **`ask_user`** | `question` (≤2000), `options` (opt `string[]`, 2–10, each ≤200), `allow_free_text` (opt bool, default `true` when no options), `task_id` (opt), `timeout_s` (opt, default 60, max 240) | `status` ∈ `answered\|pending\|expired`; `answer` (text) or `choice_index`; `question_id` (pending only) | **blocks** up to `timeout_s`; expiry returns `pending` + `question_id` (re-ask with the same id, never a new card) | **medium** — the answer may steer the agent | first answer wins; repeated `ask_user` with the same `question_id` resumes, not re-asks |
| 5 | **`send_file`** | `artifact_id` (required, opaque id from the media store), `caption` (opt ≤1000), `kind` (opt, our enum, advisory) | `delivered`, `file_id`, `size_bytes`, `sha256`, `caption` echo | **short block** (upload time, ≤60 s; returns `queued` if the upload exceeds it) | **medium** — egress of a file to the owner | keyed by `(artifact_id, owner_chat)` for 10 min; a retry never sends the same file twice; **paths are never accepted** (for a local file inside a configured workspace root use `send_workspace_file`) |
| 6 | **`get_status`** | *(none)* | `{studio: {reachable, model_loaded, load_in_flight}, gateway: {version, uptime_s, pending_approvals, pending_questions}, telegram: {reachable, queued, last_error}, updated_at}` | **never blocks** (<1 s) | **low** — read-only | pure read |
| 7 | **`send_workspace_file`** (v1.1) | `path` (1–4096, absolute or relative with one root), `caption` (opt ≤1000), `kind` (opt, advisory) | `status` (`delivered`/`queued`), `send_id`, `artifact_id`, `size_bytes`, `sha256`, stored `kind`, `caption`, `server_time` | **short block** (ingest + upload budget ≤60 s, else `queued`) | **medium** — read-only contained ingress to owner's Telegram | each call ingests a new artifact; send dedupe `(artifact_id, owner_chat)` for 10 min; shares `gateway.rate_limits.send_file` 10/min |

Deliberate omissions (do **not** add without a new ADR): any shell/exec tool, any "read file"/"write
file" tool, any Telegram-send-directly tool, any model-chat tool (chat is the REST path, ADR-002 §6),
any scheduler/delegation tool. The v1.1 `send_workspace_file` is the sole path-accepting tool and it is
read-only, server-contained and owner-root bounded (§12).

### 8.3 Result-text conventions (what the model reads)

| Case | Text starts with | Followed by |
| --- | --- | --- |
| Success | `Approved.` / `Delivered.` / `Answered.` | one short line of facts (`approval_id`, `decided_at`) |
| Pending | `Pending.` | `No answer within Ns. The owner may still decide; call wait_for_approval with approval_id "<id>".` |
| Denied / expired | `Denied.` / `Expired.` | what the agent must **not** do, and what to do instead |
| Failure | `Error:` | one actionable sentence, e.g. `Error: Telegram is not reachable; the request was not delivered. Do not retry more than once.` |

Never emit `__MCP_UI__:`/`__MCP_IMAGES__` (§5.3). Keep every result < 2 KB: it is fitted to the room
anyway, and a truncated `approval_id` is useless.

### 8.4 Idempotency and replay rules (the part Studio cannot do for us)

1. `action_fingerprint` (SHA-256 over a canonical JSON) is the primary key of a pending approval.
2. `request_approval` on a **pending** fingerprint → same answer, same `approval_id`
   (survives a Studio replay after `404 Session terminated`, §5.2).
3. A decision is **single-use**: the first delivery of `approved`/`denied` marks the record consumed;
   any later `wait_for_approval` returns `unknown_or_consumed`.
   ADR-003 (`docs/decisions/ADR-003-approval-wait-semantics.md`) supersedes this strict-consumption
   proposal: the first delivery is marked once (`delivery_count`, `delivered_at`); a decided record is
   resolvable only until `terminal_at + approval_replay_window_s` (default 300 s, anchored on
   `terminal_at` — `decided_at` for a decision, `expires_at` for expiry) and later reads inside that
   window return `delivery: "repeat"`; after the window every read returns `unknown_approval`,
   byte-identical to an id that never existed; `request_approval` fingerprint reuse is bounded to the
   same window, after which a new card is required; the 24 h retention is audit-only and discloses no
   decision. Tool schemas are unchanged.
4. Expiry is server-side and monotonic: `expires_at = created_at + timeout_budget`; expiry survives a
   gateway restart (SQLite), and no expired approval can be resurrected.
5. Restart behaviour: pending records are reloaded; a pending approval's **Telegram card is not
   re-sent** (no duplicate taps); `wait_for_approval(id)` still resolves; `notify_user` dedupe keys are
   persisted for their window.
6. Bounded queues: max N concurrent blocking waits (proposal: 4) and max M pending approvals
   (proposal: 32); past that, `request_approval` returns an immediate `Error:` rather than queueing
   silently — a silent queue is an invisible deadlock from the model's point of view.

### 8.5 Failure modes the contract must name

| Failure | Tool result | Gateway action |
| --- | --- | --- |
| Telegram down | `Error: Telegram is not reachable; nothing was delivered.` | no record, or record marked `undelivered` |
| Owner never answers | `pending` + id, or `Expired.` after the budget | record stays resolvable |
| Studio's call is aborted (Stop) | *(the model sees `cancelled`, §5.3)* | keep the pending record; a later `wait_for_approval` still works |
| Duplicate delivery attempt | same `approval_id` | no second card |
| Approval expired before `wait_for_approval` | `Expired.` | refuse, do not re-open |
| Gateway restart | unchanged results | reload from SQLite |
| Studio restarts | tools rediscovered on the next send | nothing (our state is independent) |

### 8.6 Authentication, secret separation, rotation

| Item | Proposal |
| --- | --- |
| Scheme | `Authorization: Bearer <gateway_token>`, configured as the server's `headers` in Studio |
| Header name | exactly `Authorization`; Studio stores/forwards it verbatim (§2.2) |
| Verification | constant-time compare (`hmac.compare_digest`), checked on **every** request before JSON-RPC parsing; failure ⇒ `401` with `WWW-Authenticate: Bearer` **and no body detail** (never hint whether the token exists) |
| Token format | ≥32 bytes from `secrets.token_urlsafe(32)`, prefix `urg_` (unsloth-remote-gateway) so a leaked string is recognisable in a scan |
| Three separate secrets | `STUDIO_API_KEY` (`sk-unsloth-…`, Studio → our REST client) · `GATEWAY_TOKEN` (Studio → our gateway) · `TELEGRAM_BOT_TOKEN` (us → Telegram). **Never reuse one for another.** A gateway token leak must not grant Studio access, and vice-versa. |
| Exposure surface | the token is readable in `studio.db` and via `GET /api/mcp/servers/` for any Studio API-key holder (§2.3, §3.4) — **accepted**, mitigated by: loopback bind, dedicated audience, rotation, audit |
| Rotation | 1) mint new token in our secret store; 2) `PUT /api/mcp/servers/{id}` `{"headers":{"Authorization":"Bearer <new>"}}`; 3) Studio evicts the tool cache and closes sessions (§2.5); 4) keep the old token valid for a grace window (proposal 10 min) so an in-flight `wait_for_approval` is not orphaned; 5) revoke old. Both values are audited, never logged. |
| Rate limits | per tool: `notify_user` ≤ 30/min, `ask_user` ≤ 10/min, `request_approval` ≤ 10/min, `send_file` ≤ 10/min (shared with v1.1 `send_workspace_file`), `get_status` ≤ 60/min; global ≤ 120/min. Exceeding returns `Error: rate limited, retry in Ns` (never a silent drop). |
| Audit | one row per request: `ts, tool, mcp_session_id, args_hash, outcome, latency_ms, approval_id?`; never the token, never full message bodies beyond a configured cap |
| Bind guard | refuse to start if the configured host is not loopback (same rule as `studio.base_url`, ADR-001) |
| No MCP as chat transport | the gateway never proxies `/v1/chat/completions` (ADR-002 §6) |

### 8.7 P7-4c behavior clarification — storage-backed approval/question records

The tool schemas and result shapes above are unchanged. The implementation now uses the
P7-2 storage-backed `ApprovalService` / `QuestionService` (SQLite) as the authoritative
record store for `request_approval`, `wait_for_approval` and `ask_user`:

- **Create/open** — the gateway sanitises, secret-scans, renders and measures the card
  first, mints `apr_`/`qst_` before rendering, and calls the service's `open` with the
  binding fields and UTC deadline (`now + gateway.approval_ttl_s` / `question_ttl_s`).
  `created` blocks on the new record, `joined` blocks on the existing pending record
  with no second card (joiners bounded by `max_joiners_per_approval`; beyond it
  `rate_limited`), and `replayed` reports the terminal record inside the one window.
- **Fail-closed card** — when the card cannot be delivered the service expires the row
  as `undeliverable`; the tool returns the mapped `telegram_unavailable` /
  `telegram_rejected` error and leaves no answerable state.
- **Resume/wait** — `wait_for_approval` and `ask_user(question_id=…)` look the record
  up through `service.get(id)`: unknown/out-of-window is `unknown_approval` /
  `unknown_question` byte-identically, pending blocks through `service.wait(id,
  deadline)` with the shutdown race preserved, and a terminal record returns the
  stored decision/answer. Because the record lives in SQLite, a fresh gateway runtime
  resolves a pending id after a restart.
- **Delivery** — first/repeat reporting uses the service's persisted
  `claim_delivery` mark (`delivery_count`/`delivered_at`), never process memory.
- **Revocation** — pending rows are expired through the services'
  `revoke(reason="token_rotated")`; `GatewayRuntime.revoke_pending()` is now async
  (`await` it from lifecycle code).
- **Process-local state** — `GatewayState` retains only the per-tool/global request
  windows, blocking-wait permits, notification/send dedupe caches and best-effort
  pending counters. Since P7-4g the pending caps and the rolling-hour card budget are
  enforced from durable service counts (see §8.8); the pending counters are
  non-authoritative UI hints for `get_status` only and never override those counts.

### 8.8 P7-4g behavior clarification — durable pending caps and card budget

The tool schemas, result shapes and error codes above are unchanged. Enforcement of
the §3.13 volume limits now reads the services' durable counts
(`ApprovalService`/`QuestionService.pending_count()` and `created_since(since_epoch)`,
the same metadata queries P7-4f added) instead of process-local windows/counters:

- **Pending caps (§3.13)** — before creating an approval/question, the runtime calls
  `await service.pending_count()`; at `>= gateway.max_pending_approvals` /
  `gateway.max_pending_questions` it returns `pending_limit_reached` with
  `retry_after_s: 30`, and no card or record is created. Because the count is read
  from SQLite, a fresh runtime after a restart/crash loop sees the same pending rows,
  and an out-of-band Telegram decision frees the slot immediately.
- **Rolling-hour card budget (M-2, SR-28)** — approvals and questions share one
  budget. Before creating either card the runtime computes
  `since = int(clock.now().timestamp()) - 3600` and sums
  `await approval.created_since(since) + await question.created_since(since)`
  (inclusive `created_at >= since`). At
  `>= gateway.approval_cards_per_hour` (default 30) it returns `rate_limited` with
  `retry_after_s: 60` and no card or record is created. The services expose no oldest
  `created_at`, so 60 s is a documented positive estimate, not the exact wait until
  the oldest card ages out. Rows older than one hour are excluded by the window, and
  neither a restart nor an out-of-band decision removes a stored row from the count.
- **Durable-count failure** — a query error maps like any other service/storage
  failure (`internal` unless the service error maps to a §3.14.2 code); no raw
  exception text or storage body reaches the tool result, and no card/record is
  created.
- **Non-authoritative hints** — `GatewayState.counters` still tracks the process's
  own pending approvals/questions for `get_status`/tests, but it is never consulted
  for a cap decision and may be stale or zero after a restart.

---

## 9. Optional Studio MCP server inventory — **BLOCKED (MCP off)**

Reference only. RUNTIME-VERIFIED today: `GET /mcp/` → `404` (`P2`), `/mcp/decisions/` → `401`
(`P3`). Nothing below is reachable in our deployment and **we must not enable it** (ADR-001 §3.4,
ADR-002 §7). Source: `studio/MCP.md:174-526` (**DOCUMENTED-SOURCE**).

Auth/mounting facts, for the record: `Authorization: Bearer sk-unsloth-…` only (session JWTs refused,
`MCP.md:196-208`); foreign `Origin` → `403` (`:210-212`); trailing slash required (`:190`); 4 MiB request
cap (`:481`); static token retired (`:216-221`); prompts `make_short_film`, `build_dataset_and_train`
(`:511-516`).

| Tool | What it does | Side-effect class |
| --- | --- | --- |
| `studio_status` | loaded/loading/running models, training, export, GPUs | **read** |
| `list_models` | list by kind / catalog with sizes and fit | **read** |
| `plan_load` | preview a load (variants, bytes, evictions) | **read** (no download) |
| `embed`, `transcribe`, `analyze_audio`, `system_one` | embeddings, ASR, audio analysis, Decision API | **compute** (GPU) |
| `chat` | ask the loaded model | **compute** + returns `cancel_id` |
| `generate_image`, `generate_audio`, `generate_video` | generation; writes into Studio galleries | **write** (artifacts) + **compute** |
| `load_model`, `unload_model`, `download_model` | model lifecycle; may download GBs and evict models | **state-changing** (VRAM/disk) |
| `get_job`, `list_media`, `list_training_runs`, `voices` | job/artifact/voice inventory | **read** (+ `voices` can save/rename/delete → **write**) |
| `run_recipe`, `datasets` | Data Recipes; dataset list/check/**upload/download** | **write** |
| `start_training`, `export_model`, `cancel` | training/export control | **state-changing**, long-running |
| *prompts* | `make_short_film`, `build_dataset_and_train` | **none** (prompt text) |

Documented limits that would matter if it were ever enabled: an API key cannot unload a chat model
loaded from a local folder; one Data Recipe job at a time; recipe job ids are not account-scoped;
`wait_s` ≤ 240 s for `get_job`/`load_model` (`MCP.md:405-410`, `:518-526`).

> **Verdict: reference only.** Our product never depends on it (ADR-002 §7). It is *not* the channel by
> which Studio reaches the owner — our upstream gateway is.

---

## 10. Blockers, open items and next dependencies

| ID | Item | Status | Next test / owner |
| --- | --- | --- | --- |
| M-1 | Register our gateway and confirm a real Studio chat sees `mcp__<id>__notify_user` and calls it | **UNVERIFIED** (needs registration — out of scope here) | **P7-4**, controlled test with the owner's key |
| M-2 | Is the 8 s discovery budget enough for our cold start (process already warm)? | **UNVERIFIED** | P7-4: time `POST /{id}/refresh` with our gateway up; target ≤ 300 ms |
| M-3 | Confirm the confirm-gate matrix in §6.2 against a live `/v1/chat/completions` (mode omitted vs `auto` vs `off`, non-stream vs stream) | **DOCUMENTED-SOURCE** | **P4-3** three-call matrix, expect `200/400/200` |
| M-4 | Confirm auto mode really produces **no** Studio card for our seven names | **INFERRED** from the classifier | P7-4: run one `request_approval` in the UI in `auto`, assert no card |
| M-5 | Effect of `_meta.ui.visibility: ["model"]` on the widget ingress (§4.5) | **INFERRED** | P7-4: `GET /{id}/tools` lists them; `ui-tool-call` → `403` |
| M-6 | `Mcp-Param-*` / `-32020` handling against a modern SDK server | **DOCUMENTED-SOURCE** (retry exists) | P7-4 with our own server on the installed `mcp` 2.3.0 |
| M-7 | Behaviour when our gateway answers `401` to a stale token | **UNVERIFIED** (likely `-32603` / "not reachable") | P7-4: revoke, observe what the model is told |
| M-8 | Whether the GET/SSE half of the transport is opened against external servers in practice | **DOCUMENTED-SOURCE** (after `notifications/initialized`) | P7-4: log `GET`/`DELETE` on the gateway |
| M-9 | Studio server-side `P1-3` follow-up: nothing left to probe without enabling MCP (out of scope) | closed for this phase | — |

**Hard blockers handed forward:** P1-8 must freeze §8 (tool names/schemas, budgets, idempotency,
token format) before P4-8/P4-9 code exists; P4-3 must use the §6.2 request shape; P7-4 must not enable
Studio's own `/mcp/`.

**Unsupported / refused capabilities (deliberate):** no session identity to route by (§7.1), no
server-side per-tool timeout knob, no way to suppress Studio's `ask`-mode card from outside, Studio's
own MCP server (off, out of scope), any OAuth path for our gateway (static bearer is enough).

---

## 11. Evidence appendix

### 11.1 Probes run in this task (read-only, loopback)

| ID | Command | Result |
| --- | --- | --- |
| **P1** | `Invoke-RestMethod http://127.0.0.1:8888/openapi.json` (public, no key) then filter `paths` on `/api/mcp*` | `info.version 2026.12.7`; **17 paths / 19 operations** under `/api/mcp/`, methods `get/post/put/delete` exactly as listed in §2.1 |
| **P2** | `curl.exe -s -i http://127.0.0.1:8888/mcp/` | `HTTP/1.1 404 Not Found`, `content-type: application/json`, `server: unsloth-studio` → Studio's own MCP server is **off** |
| **P3** | `curl.exe -s -i http://127.0.0.1:8888/mcp/decisions/` | `HTTP/1.1 401 Unauthorized`, `www-authenticate: Bearer` → Decisions MCP is on and key-gated |
| **P4** | `curl.exe -s -i http://127.0.0.1:8888/api/health` | `200`, `content-length: 539`, `vary: Origin` → Studio healthy; no mutation |

No other request was issued. No key was sent, no server was created, no tool was called, no setting was
touched, `auth.db`/`studio.db` were not opened, no `studio.*` module was imported.

### 11.2 Source map — every load-bearing claim

Roots: `STUDIO = …\unsloth_studio\Lib\site-packages\studio`, `SP = …\site-packages`.

| Ref | File | Lines | Establishes |
| --- | --- | --- | --- |
| S1 | `STUDIO\backend\routes\mcp_servers.py` | 86 | router-wide auth dependency |
| S2 | same | 131-151 | `_validate_url` (scheme/host, verbatim storage, stdio gate) |
| S3 | same | 167-187 | `_normalize_headers` |
| S4 | same | 546-556 | list route; stdio hidden from API keys; headers visible |
| S5 | same | 573-610 | create: 201, `uuid4().hex[:16]`, **no probe**, API-key allowed for http |
| S6 | same | 656-739 | update: builtin restrictions, origin-scoped headers, OAuth clearing, cache invalidation, session close |
| S7 | same | 742-763 | delete |
| S8 | same | 766-788 | `GET /{id}/tools`: cached only, `409` when cold, model-visible filter |
| S9 | same | 791-844 | refresh: `probe_timeout`, failure cool-off, cache on success |
| S10 | same | 907-962 | `/test`: probe without caching |
| S11 | same | 965-966 | `_UI_TIMEOUT = 60.0`, `"approval_required"` |
| S12 | same | 1045-1144 | widget resource / `ui-tool-call`, approval 409, `visibility: app` |
| S13 | `STUDIO\backend\models\mcp_servers.py` | 32-72 | `McpServerCreate` / `Update` / `Response` |
| S14 | `STUDIO\backend\storage\mcp_servers_db.py` | 17-56, 82-132, 191-197 | plaintext `headers_json` in `studio.db` (WAL); managed-id table; `get_server_for_tool` |
| S15 | `STUDIO\backend\core\inference\mcp_client.py` | 45-52 | `MCP_TOOL_PREFIX`, cool-offs |
| S16 | same | 70-120 | public-address resolver; owner short-circuit |
| S17 | same | 167-199 | loopback detection; `trust_env=False`; `read=None` |
| S18 | same | 505-513 | probe timeouts (8 / 60 / 305) |
| S19 | same | 955-980 | studio-decisions / studio-tools path match (port ignored) |
| S20 | same | 983-1041 | `_client`: transport inference, headers, loopback factory |
| S21 | same | 1055-1090 | session TTL, max sessions, wedge margin, `_connect_window` |
| S22 | same | 1128-1177 | session-gone codes, `-32020` re-list+resend |
| S23 | same | 1261-1320 | session object, `serialize_calls` (HTTP false), abandonment |
| S24 | same | 1545-1755 | session get/drop/reap/close |
| S25 | same | 1854-1983 | reaper, resources, `list_tools_async` (single `wait_for`) |
| S26 | same | 1987-2100 | caches, invalidation fields, `tool_visible_to` |
| S27 | same | 2514-2552 | `_race_tool_call` |
| S28 | same | 2566-2730 | cached-session call path, one retry, no replay after dispatch |
| S29 | same | 2733-2799 | `call_tool_sync` error strings, unreachable text |
| S30 | `STUDIO\backend\core\inference\tools.py` | 150 | `_EXEC_TIMEOUT = 300` |
| S31 | same | 2715-2776, 2788-2967, 3011-3022 | MCP risk regexes + known-verb vocabulary |
| S32 | same | 7237-7325, 9967-10016 | always-safe set; `is_high_risk_tool_call` (chat path) |
| S33 | same | 14536-14560, 14673-14689 | name length/alias constants, schema/summary helpers |
| S34 | same | 15266-15300 | name composition, alias map, raw-name resolution |
| S35 | same | 15400-15454 | OpenAI function specs, alias descriptions |
| S36 | same | 15539-15618 | discovery, cool-off, enabled-server filter, cache write |
| S37 | same | 15676-15695 | `mcp_tool_definition`, `mcp_session_scope`, thread-session close |
| S38 | same | 15994-16145 | chat dispatch: disabled/selection gates, `call_tool_sync`, result fitting |
| S39 | same | 23892-23927 | `_fit_result_to_room` |
| S40 | `STUDIO\backend\routes\inference.py` | 5287-5353 | `_permission_mode_confirm`, `_confirm_gate_needs_stream` |
| S41 | same | 5383-5450 | channel check + the exact `400` text |
| S42 | same | 34292-34313 | `ToolLoopPolicy(timeout = payload.tool_call_timeout or 300)` |
| S43 | same | 35589-35603 | `X-Unsloth-Events: 1` parsing |
| S44 | same | 37415-37435 | local GGUF confirm gate |
| S45 | same | 6866-6882 | MCP catalogue append when `mcp_enabled` |
| S46 | `STUDIO\backend\models\inference.py` | 3412-3434, 3450-3460, 3557-3561, 3582-3597 | `enable_tools`, `mcp_enabled`, `permission_mode`, `tool_call_timeout`, `session_id`, `thread_id` |
| S47 | `STUDIO\backend\state\tool_policy.py` | 61-71, 100-170 | mode normalisation, `needs_tool_confirmation` |
| S48 | `STUDIO\backend\state\tool_approvals.py` | 14-52, 168-228 | 3600 s / 300 s card budgets, refusal/expiry texts |
| S49 | `SP\mcp\client\streamable_http.py` | 59-61, 149-172, 225-273, 363-446, 695-717 | headers, session id, GET stream, POST/202/non-2xx, DELETE, `terminate_on_close` |
| S50 | `SP\fastmcp\client\transports\http.py` | 74-77, 103-112, 168-241 | URL kept verbatim, session-id capture, client construction |
| S51 | `SP\fastmcp\client\mixins\tools.py` | 91-143 | `list_tools` auto-pagination (250 pages) |
| S52 | `SP\fastmcp\mcp_config.py` | 56-71 | `/sse` → SSE transport, else streamable HTTP |
| S53 | `SP\fastmcp\settings.py` | 181-193 | `client_init_timeout=None`, disconnect 5 s |
| S54 | `STUDIO\MCP.md` | 125-159, 174-212, 377-410, 412-425, 518-526 | large catalogs, own-server docs/auth/limits, tool inventory |
| S55 | `STUDIO\backend\core\inference\sse_control_frames.py` | 81 | `UI_EVENTS_HEADER = "X-Unsloth-Events"` |
| S56 | `STUDIO\backend\routes\systemone.py` / `core\inference\studio_tools_mcp.py` | 47 / 28 | reserved in-process MCP paths |

### 11.3 Secret scan of this task

| Check | Command | Result |
| --- | --- | --- |
| Studio key shape | `Select-String -Path docs\MCP_TOOLS.md -Pattern 'sk-unsloth-[A-Za-z0-9_-]{20,}'` | **0 matches** |
| Telegram token shape | `Select-String -Path docs\MCP_TOOLS.md -Pattern '\d{8,10}:[A-Za-z0-9_-]{30,}'` | **0 matches** |
| Gateway token shape | `Select-String -Path docs\MCP_TOOLS.md -Pattern 'urg_[A-Za-z0-9_-]{20,}'` | **0 matches** |
| Generic bearer literal | `Select-String -Path docs\MCP_TOOLS.md -Pattern 'Bearer\s+[A-Za-z0-9._-]{20,}'` | **0 matches** (only `Bearer <new>` / `Bearer ${…}` placeholders) |
| Files changed by this task | `git status --porcelain` + `Get-ChildItem docs -Recurse \| sort LastWriteTime` | only `docs/MCP_TOOLS.md` carries a this-session mtime (11:14); every other `docs/**` file is older; the repo was already dirty before the task (`README.md` modified, `.gitignore`/`.opencode/`/`AGENTS.md`/`docs/` untracked) |

### 11.4 Contract summary to freeze in `docs/INTERFACES.md` (P1-5)

| Item | Value |
| --- | --- |
| Registration | `POST /api/mcp/servers/` `{display_name, url, headers{Authorization}, is_enabled:true}` → `201`, `id` = 16 hex; owner API key is enough; no probe at creation |
| Gateway URL | `http://127.0.0.1:<port>/mcp` — streamable HTTP; never `/mcp/decisions`, `/mcp/studio-tools`, and never a URL with an `/sse` path segment |
| Discovery budget | **8 s** end-to-end, one page, tools-only capabilities; failure ⇒ 60 s cool-off with no tools visible |
| Tool name | `mcp__<16hex>__<name>`, `[a-z0-9_]`, ≤ 40 chars, no alias |
| Call budget | `tool_call_timeout` 300 s default; gateway blocks ≤ 240 s and returns `pending` ≥ 5 s early |
| Retry semantics | reconnect+replay once before dispatch or after `404`; **no replay** after a transport error → approvals must be idempotent |
| Session/cache | one cached session per thread scope, 300 s idle, ≤ 32 sessions, parallel calls allowed |
| Approval | `auto` mode cards only risky names (ours are not); `ask` cards everything; non-stream + omitted mode = no card; `stream` without `X-Unsloth-Events: 1` + MCP = `400` |
| Session context | **none** is transmitted; route to the owner chat, treat `task_id` as a hint |
| Secrets | gateway token ≠ Studio key ≠ Telegram token; stored in Studio `mcp_servers.headers_json` (plaintext) **and** our secret store; rotate via `PUT` + grace window |
| Never call | `/api/mcp/servers/builtins/*` (managed Blender/editor), Studio's own `/mcp/`, `permission_mode:"full"` from our bot |

---

## 12. Gateway tool catalogue v1.1 — seven tools (P7-8, ADR-004)

Status: implemented in `src/unsloth_remote/mcp/` (P7-8) against the accepted
`docs/INTERFACES.md` v1.1 §3.5/§3.7.7/§3.14.2/§4.4.2 contract. Lifecycle wiring of
the real workspace resolver into the composition root is **P7-9**; until then
`GatewayServices.workspace` defaults to a fail-closed port answering
`workspace_root_not_configured`.
No Studio setting, route or database schema changed for this tool: discovery is the
same static `tools/list` and the tool name is `mcp__<server_id>__send_workspace_file`.

### 12.1 The seven-tool catalogue

| # | Tool | Purpose | Risk | Rate limit |
| --- | --- | --- | --- | --- |
| 1 | `notify_user` | one-way message to the owner | low | 30/min |
| 2 | `request_approval` | exact-action approval card, blocks or `pending` | high | 10/min + 30 cards/h |
| 3 | `wait_for_approval` | resume a pending approval | medium | 60/min |
| 4 | `ask_user` | question with optional choices, blocks or `pending` | medium | 10/min |
| 5 | `send_file` | send an artifact already in the media store by `artifact_id` | medium | 10/min |
| 6 | `get_status` | cached read-only gateway/Telegram/Studio snapshot | low | 60/min |
| 7 | `send_workspace_file` | ingest one regular file inside a configured workspace root and send it | medium | 10/min, **shares the `send_file` bucket** |

Global limit 120 req/min applies to all tools. `initialize`/`tools/list` are outside
every volume control. `send_file` accepts only opaque `artifact_id` values (never a path)
and its description now points local files to `send_workspace_file`. `/healthz` reports
`"tools": 7`; discovery returns the seven frozen schemas from constants.

### 12.2 `send_workspace_file(path, caption?, kind?)` contract

- **Schema** (flat, `additionalProperties: false`, required `path`):
  - `path`: string, 1..4096 chars — absolute, or relative only when exactly one workspace
    root is configured; no glob, URL, directory or `~` expansion;
  - `caption`: optional string ≤1000 — same sanitise → sentinel-neutralise → outbound
    secret-shape scan → plain-text pipeline as `send_file`; a secret-shaped caption
    refuses the whole call **before** ingestion;
  - `kind`: optional enum `image|document|audio|video|other` — advisory hint only; the
    stored detected kind wins.
- **Success** (`isError: false`, text `Delivered. send_id …` / `Queued. send_id …`):
  `status`, `send_id`, `artifact_id`, `size_bytes`, `sha256`, stored `kind`, `caption`
  echo (sanitised) and `server_time`. The raw path and original filename are never
  returned, stored, logged or audited.
- **Ordering:** every schema check completes before any filesystem access (zero FS on a
  schema failure); the caption scan completes before ingest; only then is the path
  forwarded to the media resolver. The gateway module never opens, resolves, lists,
  writes, deletes or executes anything itself.

### 12.3 Workspace roots and path containment (`media.workspace_roots`)

- Owner-configured `media.workspace_roots` (§4.5.3): default is the generic runtime
  sandbox `Path.home() / ".unsloth" / "studio" / "sandbox"` (computed at runtime; no
  user path committed); at most 16 entries; config-time validation rejects broad or
  protected roots without echoing the value; a missing directory is allowed at config
  time and checked at tool time; an empty list disables the tool with
  `workspace_root_not_configured`.
- A configured root is usable only if it exists, is a directory and is not a
  symlink/junction/reparse point. No usable root returns `workspace_root_not_configured`
  before the requested path is touched.
- A relative path is accepted only with exactly one usable root; multiple roots give
  `workspace_path_ambiguous`. An absolute path must be contained in a usable root
  (`commonpath`, case-normalised on Windows; most specific root wins for nested roots).
- Lexical rejections (zero filesystem access): NUL/control chars, `..` components
  (including trimmed forms such as `.. `), UNC/device namespaces, drive-relative paths,
  ADS/extra colons, Windows device names and overlong values → `workspace_path_outside_root`.
- Every component below the root is checked for symlink/junction/reparse points → 
  `workspace_path_symlink`; missing → `workspace_path_not_found`; directory/device/
  special file → `workspace_path_not_regular`.
- The resolver opens the file **once** with no-follow semantics, checks descriptor
  identity/size, reads bounded bytes, detects MIME by magic bytes, enforces quota and
  stores the artifact through `FileMediaStore.save_artifact` (bytes never in SQLite).

### 12.4 Error envelope and the 14 frozen codes (C3)

All errors for this tool put their fields inside `structuredContent.error` (never as
top-level extras): `code`, `message` (≤300 chars), `retryable`, `retry_after_s` (integer
or `null`), `next_action` (constant sentence ≤300 chars) and optional `artifact_id`
plus `sha256`/`size_bytes` **only after ingest**. No message/next_action contains a path,
filename, token, chat id, body, stack trace or exception class. `identity` of the tool
result is unchanged: `isError: true`, one text block starting `Error:`.

| Code | Retryable | `retry_after_s` | `artifact_id` | Message / `next_action` |
| --- | --- | --- | --- | --- |
| `workspace_root_not_configured` | no | `null` | never | `Error: no workspace root is configured or usable. Ask the owner to set media.workspace_roots; do not retry.` / Ask the owner to create a workspace root or configure `media.workspace_roots`. |
| `workspace_path_not_found` | no | `null` | never | `Error: the workspace file was not found. Check the path inside the configured root; do not retry.` / Check the path inside the configured workspace; do not guess. |
| `workspace_path_outside_root` | no | `null` | never | `Error: the path is outside the configured workspace roots. Use only files inside them; do not retry.` / Use only a regular file inside a configured workspace root; do not retry. |
| `workspace_path_ambiguous` | no | `null` | never | `Error: a relative path is ambiguous with multiple workspace roots. Pass an absolute path; do not retry.` / Pass an absolute path, or configure exactly one workspace root. |
| `workspace_path_not_regular` | no | `null` | never | `Error: the workspace path is not a regular file. Pass a file, not a directory or device.` / Pass a regular file path, not a directory or device. |
| `workspace_path_symlink` | no | `null` | never | `Error: the workspace path is a link or reparse point. Pass the real file path; do not retry.` / Pass the real file path; links, junctions and reparse points are refused. |
| `media_too_large` | no | `null` | never | `Error: the file is too large for media ingress. Use a smaller file; do not retry.` / Use a smaller file within `media.max_upload_bytes`. |
| `media_type_rejected` | no | `null` | never | `Error: that file type is not accepted. Use a supported media type.` / Use a supported media type detected by content. |
| `media_quota_exceeded` | yes | `60` | never | `Error: the media store quota is full. Retry after 60s or free space.` / Wait for cleanup or free media quota, then retry once. |
| `media_disk_full` | yes | `60` | never | `Error: not enough disk space; nothing was stored. Retry after 60s.` / Free disk space, then retry once. |
| `storage_busy` | yes | `5` | optional (if already ingested and `ready`) | `Error: storage is busy. Retry after 5s.` / Retry after 5s; if `artifact_id` is present call `send_file` instead. |
| `telegram_unavailable` | yes | `5` | present when ingested | `Error: Telegram is not reachable; nothing was delivered. Retry after 5s.` / Retry `send_file` with the returned `artifact_id` after 5s; do not re-ingest. |
| `telegram_rejected` | no | `null` | present when ingested | `Error: Telegram rejected the upload; the owner must restart the bot. Do not retry.` / Do not retry; tell the owner to restart the bot; the `artifact_id` may be sent later via `send_file`. |
| `telegram_too_large` | no | `null` | present when ingested | `Error: the file exceeds Telegram's upload limit. Do not retry; tell the owner.` / Do not retry this file; tell the owner it exceeds the upload limit. |

Generic gateway codes remain possible on this tool: `invalid_argument` (schema/type/
length/unknown field/secret-shaped caption — never echoing the path), `rate_limited`,
`gateway_shutting_down`, `internal`; they also carry a constant `next_action` and
`retry_after_s: null` when terminal. `media_too_large`, `media_type_rejected`,
`media_quota_exceeded`, `media_disk_full` and `storage_busy` are returned directly (not
aliased through `artifact_*` / `internal`).

### 12.5 `artifact_id` retry — never re-ingest

Each call that passes resolution ingests a new artifact. If ingestion succeeded and
egress failed (`storage_busy`, `telegram_unavailable`, `telegram_rejected`,
`telegram_too_large` or `internal`), the error object carries the stored `artifact_id`
plus `sha256` and `size_bytes`, and the `next_action` tells the agent to retry
`send_file(artifact_id=…)` once rather than calling `send_workspace_file` again. The
gateway itself never re-ingests inside the tool; the stored artifact survives even if
the workspace file is later deleted or changed. A successful send shares the
`send_file` dedupe key `(artifact_id, owner_chat)` for 600 s.

### 12.6 Shared limits and C6 memory bound

- **Rate limit:** 10/min sharing `gateway.rate_limits.send_file` (no new gateway
  rate-limit key, §3.17 unchanged); a `send_file` and a `send_workspace_file` call
  charge the same bucket in either direction.
- **Upload budget:** `gateway.send_file_budget_s` default 60 s; `delivered` or `queued`.
- **Memory bound (C6):** the resolver reads a file whole into memory once, capped by
  `min(media.max_upload_bytes, gateway.max_artifact_bytes, Telegram 50 MiB)` ≤ **50 MiB
  per call**. A bounded workspace-ingest gate admits **one** whole-file ingest at a time
  (`WORKSPACE_INGEST_CONCURRENCY = 1`, process-local); a concurrent call is refused with
  `storage_busy` (`retry_after_s: 5`) before touching any file, so the process-wide
  workspace read buffer is also ≤ 50 MiB. The whole-file read residual is documented as
  accepted (the staged bytes then go through the store's bounded write pipeline).
- **Audit (C4):** the existing `gateway.call.audited` event carries `tool`,
  `args_digest` (SHA-256 of canonical arguments), `artifact_id`, `sha256`, `size_bytes`,
  `outcome` and `error_code` (plus `send_id` on success). The raw path, filename, caption
  and file bytes never appear in any log, event, audit row, error or result.

### 12.7 No arbitrary path

There is no shell, no write/delete/rename/glob/directory-listing and no URL fetch.
`send_workspace_file` is the **only** tool that accepts a path, and the path is only
forwarded to the server-side resolver inside owner-configured roots; a schema failure on
`path` triggers zero filesystem access, and `send_file` continues to reject any
path-shaped `artifact_id`. `media.workspace_roots: []` disables the seventh tool without
affecting the other six.
