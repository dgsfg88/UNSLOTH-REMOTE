# Configuration — Unsloth Remote

The configuration surface is frozen in `docs/INTERFACES.md` §4.5 and §3.17; this
page is the practical guide for the person installing the addon. Where the two
disagree, the frozen contract wins.

Two files exist:

| File | Committed? | Purpose |
| --- | --- | --- |
| `config.example.yaml` | yes | Documented template for every **non-secret** setting. |
| `config.yaml` | **no** (git-ignored) | Your effective configuration. Created once by the installer, then yours to edit. |
| `.env.example` | yes | Template for the secret file / environment (placeholders only). |
| `secrets/secrets.env` | **no** (git-ignored) | Your actual secrets, owner-only. |

## 1. Precedence

```
environment variable  >  secret file (secrets/secrets.env)  >  config.yaml  >  built-in default
```

- The whole tree is validated **once** at startup; a single invalid value stops
  startup with one typed error naming one field. Unknown keys are errors, so a
  typo cannot silently disable a control (for example a rate limit).
- Settings are immutable at runtime. A reload only applies the whitelist in §7.
- The configuration file is `./config.yaml` relative to the **working directory**,
  or the path in `UNSLOTH_REMOTE_CONFIG`. A missing file is not an error (defaults
  apply) — but required secrets still are, so an installation always needs them.

## 2. Secrets

| Setting | Environment / secret-file name | Never |
| --- | --- | --- |
| `studio.api_key` | `UNSLOTH_REMOTE_STUDIO_API_KEY` | in `config.yaml`, logs, git, SQLite, MCP payloads |
| `gateway.token` | `UNSLOTH_REMOTE_GATEWAY_TOKEN` | same, plus `/healthz` and the audit log |
| `gateway.token_previous` | `UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS` | same |
| `telegram.bot_token` | `UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN` | same |

Rules enforced at startup:

- **No secret in YAML.** Any key whose name ends in `token`, `secret`, `password`,
  `api_key` or `key`, at any depth, is a startup error (`config_invalid`) — not a
  warning, and not an empty placeholder either.
- **No default and no prompt.** A missing required secret is
  `config_secret_missing`, naming the variable.
- **Owner-only secret file.** `secrets/secrets.env` (or whatever
  `security.secret_file` points at, inside `app.secrets_dir`) must be a regular
  file, at most 64 KiB, with a mode of `0600` or stricter on POSIX and only
  `SYSTEM`, `Administrators` and the owner on Windows. Otherwise startup fails with
  `config_secret_file_permissions` before any content is read (graceful repairs in
  `INSTALLATION.md` §5.1).
- **Pairwise distinct.** The configured secrets are hashed and compared; two equal
  values refuse startup (`config_secret_collision`). This includes the previous
  gateway token equalling the current one.
- **Masked.** Values are held as masked strings; `repr`, `str`, dumps and logs show
  `***`. Nothing writes them to disk, a child environment or an exception.
- **File grammar.** `KEY=VALUE` lines, blank lines and whole-line `#` comments. No
  `export`, no expansion, no inline comments, no duplicate keys, max 4096 characters
  per value. An unknown key is a startup error naming the key and line.

`.env` is **not** loaded automatically: there is no dotenv dependency. Copy
`.env.example` to `secrets/secrets.env` (or export the variables) — the format is
the same.

## 3. Environment overrides (non-secret)

```
UNSLOTH_REMOTE_<SECTION>__<KEY>
```

- Prefix `UNSLOTH_REMOTE_`, section and key upper-cased, nested with a **double**
  underscore, at most three levels (`SECURITY__RATE_LIMITS__MEDIA_INGEST_PER_MIN`).
- List/JSON fields take a JSON value: `UNSLOTH_REMOTE_TELEGRAM__ALLOWED_USER_IDS=[111,222]`.
- Blank values are treated as unset.
- An unknown or malformed name is `config_invalid` naming the variable.
- Names are matched case-insensitively (Windows semantics everywhere).
- `UNSLOTH_REMOTE_CONFIG` selects the YAML file; it is a bootstrap path, not a
  setting.

Examples:

```powershell
# Windows PowerShell — temporary, this shell only
$env:UNSLOTH_REMOTE_LOGGING__LEVEL = "DEBUG"
$env:UNSLOTH_REMOTE_TELEGRAM__OWNER_CHAT_ID = "123456789"
```

```bash
# Linux / macOS
export UNSLOTH_REMOTE_LOGGING__LEVEL=DEBUG
export UNSLOTH_REMOTE_TELEGRAM__OWNER_CHAT_ID=123456789
```

## 4. Loopback constraints (not negotiable)

| Listener / peer | Rule | Override |
| --- | --- | --- |
| `gateway.host` | must be the IPv4 literal `127.0.0.1` | **none** |
| `gateway.path` | must be `/mcp` (streamable HTTP in Studio) | **none** |
| `gateway.port` | 1024–65535, must not be `8888` | change the port |
| `studio.base_url` | loopback host, explicit port, no path/query/credentials | `studio.allow_remote_studio: true`, hand-edited, logs a WARNING |
| `telegram.webhook_url` | must be `null` | **none** — long polling only |

The addon never binds a public interface and never opens an inbound port. Telegram
traffic is outbound HTTPS only.

## 5. Key reference

Defaults and accepted ranges. `docs/INTERFACES.md` §4.5.3 (and §3.17 for
`gateway.*`) is authoritative; `config.example.yaml` carries the same values with
inline comments.

### `app`

| Key | Default | Range / values |
| --- | --- | --- |
| `app.env` | `prod` | `dev` \| `prod` |
| `app.data_dir` | `data` | existing or creatable directory |
| `app.log_dir` | `logs` | existing or creatable directory |
| `app.secrets_dir` | `secrets` | existing or creatable directory |
| `app.timezone` | `UTC` | IANA name (display only; storage is UTC) |
| `app.shutdown_grace_s` | `10` | 1–60 |
| `app.startup_budget_s` | `30` | 5–300 (a warning, never an abort) |

`app.env: dev` only relaxes validation that `prod` pins: it allows
`logging.format: text` and `require_owner_only_acl: false`. It never weakens
authentication, the allowlist or the loopback rule.

### `database`

| Key | Default | Range / values |
| --- | --- | --- |
| `database.path` | `data/unsloth_remote.db` | must be inside `app.data_dir` |
| `database.busy_timeout_ms` | `5000` | 500–30000 |
| `database.journal_mode` | `WAL` | must be `WAL` |
| `database.synchronous` | `NORMAL` | `NORMAL` \| `FULL` |
| `database.integrity_check` | `quick` | `off` \| `quick` \| `full` (`full` blocks startup) |
| `database.backup_on_start` | `true` | bool |
| `database.backup_keep` | `7` | 1–90 |
| `database.min_free_disk_mb` | `512` | 64–102400 |
| `database.write_executor_workers` | `1` | must be `1` |

### `telegram`

| Key | Default | Range / values |
| --- | --- | --- |
| `telegram.enabled` | `true` | bool |
| `telegram.owner_user_id` | — | int > 0, **required** when enabled |
| `telegram.owner_chat_id` | — | int ≠ 0, **required** when enabled |
| `telegram.allowed_user_ids` | `[owner_user_id]` | list[int]; more than one entry needs `allow_multiple_users` |
| `telegram.allow_multiple_users` | `false` | bool |
| `telegram.poll_timeout_s` | `25` | 5–60 |
| `telegram.poll_limit` | `100` | 1–100 |
| `telegram.drop_pending_updates` | `false` | bool |
| `telegram.message_chunk_chars` | `4000` | 100–4000 |
| `telegram.edit_interval_ms` | `1000` | 500–5000 |
| `telegram.typing_refresh_s` | `4` | 1–10 |
| `telegram.outbox_retry_window_s` | `120` | 0–600 |
| `telegram.update_dedupe_ttl_s` | `600` | 60–86400 |
| `telegram.webhook_url` | `null` | must be `null` |
| `telegram.bot_token` | — | **secret**, see §2 |

### `studio`

| Key | Default | Range / values |
| --- | --- | --- |
| `studio.base_url` | `http://127.0.0.1:8888` | loopback, explicit port |
| `studio.api_key` | — | **secret**, required |
| `studio.allow_remote_studio` | `false` | hand edit only, logs a WARNING |
| `studio.connect_timeout_s` | `2` | 1–30 |
| `studio.read_timeout_s` | `30` | 5–300 |
| `studio.catalog_read_timeout_s` | `600` | 180–1800 |
| `studio.chat_first_token_timeout_s` | `600` | 60–1800 |
| `studio.chat_total_timeout_s` | `900` | 60–3600 |
| `studio.health_interval_s` | `15` | 5–300 |
| `studio.catalog_refresh_interval_s` | `300` | 60–3600 |
| `studio.max_retries` | `1` | 0–3 |
| `studio.thread_id_prefix` | `ur` | 1–16 chars `[a-z0-9_-]`, alphanumeric first |
| `studio.mcp_enabled_in_chat` | `false` | frozen: the phone chat path is tool-free |

### `gateway`

| Key | Default | Range / values |
| --- | --- | --- |
| `gateway.enabled` | `true` | bool |
| `gateway.host` | `127.0.0.1` | immutable |
| `gateway.port` | `8790` | 1024–65535, not `8888` |
| `gateway.path` | `/mcp` | immutable |
| `gateway.rotation_grace_s` | `600` | 0–3600 (`0` = emergency revocation, forbids a previous token) |
| `gateway.block_default_s` | `60` | 5–240 |
| `gateway.block_max_s` | `240` | 5–240, ≥ `block_default_s` |
| `gateway.pending_margin_s` | `5` | 2–10 |
| `gateway.max_concurrent_waits` | `4` | 1–16 |
| `gateway.max_pending_approvals` | `32` | 1–256 |
| `gateway.max_joiners_per_approval` | `8` | 1–32 |
| `gateway.max_pending_questions` | `32` | 1–256 |
| `gateway.approval_ttl_s` | `900` | 60–86400 |
| `gateway.approval_replay_window_s` | `300` | 0–3600 |
| `gateway.approval_cards_per_hour` | `30` | 1–300 |
| `gateway.card_max_chars` | `3500` | 500–3500 |
| `gateway.question_ttl_s` | `900` | 60–86400 |
| `gateway.notify_dedupe_window_s` | `600` | 0–86400 |
| `gateway.artifact_dedupe_window_s` | `600` | 0–86400 |
| `gateway.max_sessions` | `16` | 1–64 |
| `gateway.session_idle_s` | `900` | 60–3600 |
| `gateway.max_body_bytes` | `262144` | 4096–4194304 |
| `gateway.send_file_budget_s` | `60` | 5–120 |
| `gateway.max_artifact_bytes` | `52428800` | ≤ 52428800 |
| `gateway.max_message_chars` | `4000` | 100–4000 |
| `gateway.rate_limits.*` | 30/10/60/10/10/60, `global` 120 | per 60 s, ≥ 1 |
| `gateway.retention_s` | `86400` | 3600–604800 |
| `gateway.log_message_bodies` | `false` | keep `false` |
| `gateway.secret_scan_enabled` | `true` | must stay `true` in prod |
| `gateway.secret_scan_min_length` | `32` | 16–128 |
| `gateway.secret_scan_entropy_bits_per_char` | `4.0` | 2.0–6.0 |
| `gateway.secret_scan_extra_patterns` | `[]` | regex list, compiled at startup |
| `gateway.token` / `gateway.token_previous` | — | **secrets**, never YAML |

### `media`

| Key | Default | Range / values |
| --- | --- | --- |
| `media.root` | `data/media` | inside `app.data_dir` |
| `media.tmp_root` | `data/tmp` | inside `app.data_dir`, never the system temp dir, ≠ `media.root` |
| `media.max_download_bytes` | `20971520` | ≤ 20971520 (Telegram bot ceiling) |
| `media.max_upload_bytes` | `52428800` | ≤ 52428800 |
| `media.max_text_bytes` | `1048576` | 1024–10485760 |
| `media.artifact_ttl_h` | `168` | 1–8760 |
| `media.quota_bytes` | `5368709120` | 104857600–107374182400 |
| `media.cleanup_interval_s` | `900` | 60–86400 |
| `media.tmp_ttl_s` | `3600` | 60–86400 |
| `media.dedupe_window_s` | `600` | 0–86400 |
| `media.probe_timeout_s` | `10` | 1–60 |
| `media.max_image_pixels` | `40000000` | 1000000–100000000 |
| `media.zip_max_entries` | `1000` | 1–10000 |
| `media.zip_max_total_uncompressed` | `209715200` | 1048576–1073741824 |
| `media.zip_max_ratio` | `100` | 1–1000 |
| `media.ffmpeg_path` | `null` | absolute path or `null` |
| `media.workspace_roots` | `[~/.unsloth/studio/sandbox]` | list of ≤16 directories; empty list disables workspace ingress |

`media.workspace_roots` bounds `send_workspace_file` (ADR-004). When omitted, the
default is the single generic sandbox `~/.unsloth/studio/sandbox`, computed at
runtime from your home directory (no user-specific path is stored). `~` is
expanded and entries resolved to absolute paths; multiple roots are allowed and
order is preserved. Env override is a JSON list:

```powershell
$env:UNSLOTH_REMOTE_MEDIA__WORKSPACE_ROOTS = '["C:\\UnslothWorkspace"]'
```

```bash
export UNSLOTH_REMOTE_MEDIA__WORKSPACE_ROOTS='["~/unsloth-workspace"]'
```

Validation and behavior:

- **Max 16 roots.** More is `config_invalid`.
- **Dangerous ancestors rejected:** a root equal to or an ancestor of home,
  `~/.unsloth`, `~/.unsloth/studio`, the system temp dir, or (on Windows) the
  Windows directory, shared `Users` and `Users/Public` is refused. The default
  Studio sandbox and descendants remain allowed.
- **Protected-path overlap rejected:** a root must not equal, contain or be
  contained in `app.data_dir`, `app.secrets_dir`, `app.log_dir`,
  `security.secret_file`, `security.audit_dir` or the selected config file.
- **Empty list disables workspace ingress** (`workspace_root_not_configured`)
  without affecting the other gateway tools. Restart required to change (not
  hot-reloadable).
- **Missing roots are allowed at startup** and ignored until a tool call; a root
  that is missing, not a directory, a symlink/junction or a non-regular file is
  unusable at tool time. If no root is usable the tool returns
  `workspace_root_not_configured`.
- Workspace path values never appear in logs, audit rows, errors or validation
  messages.

> **Warning — keep roots narrow.** Any regular file under a configured root can
> be sent to your Telegram by a Studio agent **without a per-file approval**
> (accepted residual AR-10). Use dedicated directories that hold only files you
> are happy to move to Telegram — never your home folder, a drive root, a shared
> or system directory, or a project directory containing `.env`, `.git` or other
> secrets. Removing a root or setting `workspace_roots: []` is the kill switch.
> Changes require a restart (not hot-reloadable). See
> [`ACCEPTANCE_REPORT.md`](ACCEPTANCE_REPORT.md) §3 and
> [`OPERATIONS.md`](OPERATIONS.md) §0.

### `security`

| Key | Default | Range / values |
| --- | --- | --- |
| `security.secret_file` | `secrets/secrets.env` | inside `app.secrets_dir` |
| `security.require_owner_only_acl` | `true` | must stay `true` in prod |
| `security.audit_dir` | `logs` | existing or creatable directory |
| `security.audit_retention_days` | `30` | 30–3650 |
| `security.audit_export_batch` | `200` | 1–1000 |
| `security.audit_fsync_on_rotate` | `true` | bool |
| `security.skew_tolerance_s` | `2` | 0–10 |
| `security.redaction_extra_patterns` | `[]` | regex list, compiled at startup |
| `security.rate_limits.telegram_messages_per_min` | `20` | 1–120 |
| `security.rate_limits.telegram_commands_per_min` | `30` | 1–120 |
| `security.rate_limits.media_ingest_per_min` | `10` | 1–120 |

### `logging`

| Key | Default | Range / values |
| --- | --- | --- |
| `logging.level` | `INFO` | `DEBUG` \| `INFO` \| `WARNING` \| `ERROR` |
| `logging.format` | `json` | `json` (**mandatory in prod**), `text` in dev only |
| `logging.file` | `logs/app.jsonl` | inside `app.log_dir` |
| `logging.rotate_max_bytes` | `20971520` | 1048576–1073741824 |
| `logging.rotate_keep` | `10` | 1–100 |
| `logging.console` | `true` | bool |
| `logging.slow_operation_ms` | `500` | 50–60000 |

### `events`, `monitoring`, `agents`

| Key | Default | Range |
| --- | --- | --- |
| `events.queue_size` | `1024` | 16–65536 |
| `events.subscriber_timeout_s` | `2` | 1–60 |
| `events.journal_enabled` | `true` | bool |
| `events.journal_ttl_s` | `86400` | 0–604800 |
| `events.journal_max_rows` | `200000` | 1000–10000000 |
| `events.drop_warn_threshold` | `100` | 1–100000 |
| `monitoring.health_interval_s` | `15` | 5–300 |
| `monitoring.health_ttl_s` | `30` | 5–600 |
| `monitoring.disk_warn_free_mb` | `1024` | 64–1048576 |
| `monitoring.db_busy_warn_ms` | `200` | 10–60000 |
| `agents.default_persona` | `assistant` | slug `[a-z0-9_-]`, must resolve at startup |
| `agents.history_retention_days` | `30` | 1–3650 |
| `agents.context_max_messages` | `20` | 1–200 |
| `agents.context_max_chars` | `12000` | 1000–200000 |
| `agents.system_prompt_max_chars` | `8000` | 1000–64000 |

## 6. Errors and what they mean

Configuration failures happen **before** logging exists, so they are printed once
on stderr and the process exits with code `2`. The message is a fixed sentence that
names a field or an environment variable and never contains a value.

| Code | Cause |
| --- | --- |
| `config_invalid` | Out-of-range value, unknown key, malformed YAML, secret-like key in YAML, bad regex. |
| `config_secret_missing` | A required secret is unset or blank. |
| `config_secret_collision` | Two secrets are identical. |
| `config_secret_file_permissions` | The secret file is readable by someone else, is a symlink, or is too large. |
| `config_loopback_refused` | `studio.base_url` is not loopback, or `gateway.host` was changed. |

## 7. Reload policy

**No runtime config hot-reload path exists today.** The frozen contract defines a
hot-reload whitelist (§4.5.5) and the helper `config.reload_settings`, but nothing in
the runtime calls it; there is no file watcher, no `SIGHUP` handling (not portable on
Windows) and no `/reload` Telegram command. The `config.reloaded` event has no
producer, so no `config.reloaded` audit row is emitted. Treat every configuration
change as **restart required** until a reload path is wired and audited.

| Change | Current effect |
| --- | --- |
| `logging.level`, `logging.console`, `monitoring.health_interval_s`, `events.journal_ttl_s`, `media.cleanup_interval_s`, `security.rate_limits.*` | in the intended reload whitelist, but **no runtime reload path calls it today — restart required** |
| Gateway token / previous token | **not** a reload: use `scripts/gateway-token.ps1`/`.sh` (generation, `-KeepPrevious`/`--keep-previous`, `-DropPrevious`/`--drop-previous`), restart, and re-run `scripts/register_studio_gateway.py --register`; see `OPERATIONS.md` §4 and `SECURITY.md` §3 |
| `telegram.owner_user_id` / `owner_chat_id` | restart (removing them is the documented kill switch) |
| Everything else (host, port, path, database, media roots, secrets, timeouts) | restart required |

The programmatic helper, if called in future, logs a WARNING and ignores
restart-only keys; secrets are never hot-reloaded (use rotation). See
[`OPERATIONS.md`](OPERATIONS.md) §8 for restart guidance and
[`ACCEPTANCE_REPORT.md`](ACCEPTANCE_REPORT.md) §5 for the documented limitation.

## 8. Common mistakes

| Mistake | Result |
| --- | --- |
| Putting `bot_token:` into `config.yaml` | `config_invalid` — a secret-like key is a startup error by design |
| Adding an unknown key (typo in `logging.levl`) | `config_invalid` naming the key |
| `gateway.port: 8888` | `config_invalid` — Studio owns 8888 |
| `studio.base_url: http://127.0.0.1:8888/api` (a path, a query, credentials, or no explicit port) | `config_invalid` — pass the bare base URL with an explicit port |
| Two secrets with the same value (e.g. copied by accident) | `config_secret_collision` |
| `chmod 644 secrets/secrets.env` | `config_secret_file_permissions` |
| Running the process from another directory | `config.yaml`, `data/`, `logs/`, `secrets/` resolve elsewhere; always start it from the repository root or set `UNSLOTH_REMOTE_CONFIG` |
