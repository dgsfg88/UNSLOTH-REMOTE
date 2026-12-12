# ADR-001 — Local integration surface with Unsloth Studio

- Status: **Accepted** — approved by `project-orchestrator` on 2026-12-12
- Deciders: `architecture-engineer` (proposal) → `project-orchestrator` (approval)
- Orchestrator decision: approved as written. The `agent_api_key.json` fallback is
  **not** a product dependency; it may be used only for a one-off, redacted
  verification, never shipped or read by runtime code.
- Related: `docs/INTEGRATION.md`, `docs/progress/P1-1_STUDIO_ENVIRONMENT.md`
- Reversal cost: **high** — it fixes what our process is allowed to touch.

## Context

Unsloth Studio `v0.1.933-beta` (package `unsloth 2026.12.7`) is installed from
PyPI at `%USERPROFILE%\.unsloth\studio` and runs as a headless CLI
(`unsloth studio -p 8888`) bound to `127.0.0.1:8888` and `[::1]:8888`.

Verified during P1-1:

- The HTTP surface is large (700 OpenAPI paths) and split into an
  OpenAI-compatible `/v1` family and an app-internal `/api` family.
- Every functional route requires `Authorization: Bearer sk-unsloth-…` (API key)
  or a session JWT. `/api/health`, `/api/liveness`, `/api/auth/status`,
  `/api/auth/identity` are public.
- API keys are created in the UI (Settings → API) and stored **hashed** in
  `auth.db`. The session JWT secret and the identity-HMAC secret also live in
  `auth.db`.
- The bundled CLI can mint itself a JWT by importing
  `studio.backend.auth.storage` + `create_access_token` **inside the Studio venv**,
  and it caches an auto-minted API key in `auth\agent_api_key.json`
  (undocumented cache, prunable).
- Studio's own MCP server at `/mcp/` is **off by default** and needs an explicit
  owner switch or `UNSLOTH_STUDIO_ENABLE_MCP=1`. A second MCP surface,
  `/mcp/decisions/`, is on and serves the Decision API tool.

Unsloth Studio is a third-party application we must not modify, and it is
upgraded independently of us (`install_source: pypi`, self-update endpoint
exists). Anything we build against internals can break on any upgrade.

## Decision

1. **Integrate over HTTP only.** `unsloth-remote` talks to Studio through
   `http://127.0.0.1:<port>` (REST/OpenAI-compatible `/v1`, app `/api`) and,
   when available, its MCP endpoint `/mcp/`.
   > **Revision 2 note:** decision 4 below refers to **Studio's own** `/mcp/`
   > server. ADR-002 makes Unsloth Remote's **upstream** gateway core; that is a
   > different MCP server, exposed by us to Studio. The two decisions are
   > compatible.
2. **Never import Studio Python modules and never open its databases.**
   No `import studio.*`, no reads/writes of `auth.db`, `studio.db`, `*.db-wal`.
   No re-implementation of its JWT signing or identity HMAC.
3. **Credential = one owner-created full-access API key**, created in
   **Settings → API**, handed to us out-of-band, stored only in our secret store
   (env var / git-ignored secret file). Bearer is the canonical header;
   `X-API-Key` is accepted by Studio but we standardise on `Authorization`.
4. **MCP is an optional enhancement, never a dependency.** The product starts,
   serves chat and status without MCP. When `/mcp/` answers 404, we report
   "MCP disabled in Studio settings", we do not retry aggressively and we do not
   attempt to enable it (no writes to `studio_mcp_enabled`).
5. **Loopback is mandatory.** Our configuration defaults and validation refuse a
   non-loopback Studio host unless an explicit, documented override is set, and
   we never start Studio with `-H 0.0.0.0` or `--cloudflare`.
6. **Capabilities are probed, not assumed.** On startup we call
   `GET /api/health`, `GET /v1/unsloth/capabilities` and `GET /api/system/hardware`,
   and we gate features on those answers plus the installed versions in
   `docs/INTEGRATION.md`.

## Consequences

**Positive**

- Upgrades of Studio cannot break us silently: we only use documented HTTP +
  the OpenAPI/MCP contract, and we already probe versions/capabilities.
- No secret duplication: we hold one key, not a copy of Studio's signing secret.
- Our token can be rotated/revoked in the Studio UI without touching our code.
- Security posture improves: no code path in our process can read Studio's
  password hashes, JWT secrets or the whole `studio.db`.

**Negative / accepted costs**

- The owner must perform a one-time manual step (create the key). This is the
  price of not touching internals, and it is documented in the install guide.
- MCP-dependent features (Studio's own tool surface) stay unavailable until the
  owner flips the switch; some Telegram features must degrade gracefully.
- We cannot use the CLI's "auto-mint at loopback" convenience.

**Neutral**

- If a future Studio version removes or renames a route, we detect it through the
  capability probe and a typed error, not through an `ImportError`.

## Alternatives considered and rejected

| Alternative | Why rejected |
| --- | --- |
| Import Studio modules / reuse `create_access_token` | Couples us to internal APIs and to the venv layout; needs `auth.db` read access; breaks on upgrade; violates "never modify/touch internals". |
| Read `auth\agent_api_key.json` as the credential source | Undocumented CLI cache, scoped to a URL, can be pruned or rotated by `unsloth studio`/`unsloth start`; also ties us to the CLI's minting behaviour. May be used **manually** for a one-off verification, not as a product dependency. |
| Read `auth.db` directly for keys/secrets | Plaintext-equivalent secret handling in our process, no upgrade guarantee, expands our blast radius to all accounts. |
| Use only MCP (skip REST) | MCP is off by default and refuses inference-only keys; chat throughput and streaming are REST concerns; the brief states chat and MCP are separate paths. |
| Bind Studio on the LAN and call it remotely | Contradicts the brief (no public exposure, loopback only) and Studio's keyless/secure modes change semantics. |

## Compliance checks for later phases

- `grep -r "auth.db\|studio.db\|import studio" src/` must return **no** hits.
- Config validation must reject non-loopback `studio.base_url` unless
  `allow_remote_studio: true` is set by hand.
- Startup must log the observed Studio versions and MCP availability at INFO.
- Any new route used in code must appear in `docs/STUDIO_API.md` with evidence.
