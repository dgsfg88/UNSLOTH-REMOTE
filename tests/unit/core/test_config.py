"""Unit tests for the frozen configuration contract (task P2-1).

Every test is hermetic: no real ``config.yaml``, no ``os.environ`` dependency unless
the test is specifically about the process environment, and no global cache leaks
because :func:`clear_settings_cache` runs before and after each test.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from unsloth_remote.config import (
    CONFIG_INVALID,
    CONFIG_LOOPBACK_REFUSED,
    CONFIG_SECRET_MISSING,
    ENV_PREFIX,
    ConfigError,
    EnvSecretProvider,
    Settings,
    clear_settings_cache,
    get_settings,
    load_settings,
    reload_settings,
)

pytestmark = pytest.mark.unit

STUDIO_KEY = "sk-unsloth-" + "a" * 32
GATEWAY_TOKEN = "urg_" + "b" * 43
GATEWAY_TOKEN_NEXT = "urg_" + "c" * 43
# synthetic test fixture; not a credential
TELEGRAM_TOKEN = "123456789:" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
LOG_NAME = "unsloth_remote.config"


@pytest.fixture(autouse=True)
def _clean_config_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Remove project env vars and the settings cache so tests cannot leak into each other."""
    for name in [key for key in os.environ if key.upper().startswith(ENV_PREFIX)]:
        monkeypatch.delenv(name, raising=False)
    clear_settings_cache()
    yield
    clear_settings_cache()


def base_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    """Build a valid environment mapping whose paths all live under ``tmp_path``."""
    env = {
        "UNSLOTH_REMOTE_CONFIG": str(tmp_path / "config.yaml"),
        "UNSLOTH_REMOTE_STUDIO_API_KEY": STUDIO_KEY,
        "UNSLOTH_REMOTE_GATEWAY_TOKEN": GATEWAY_TOKEN,
        "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN": TELEGRAM_TOKEN,
        "UNSLOTH_REMOTE_TELEGRAM__OWNER_USER_ID": "111",
        "UNSLOTH_REMOTE_TELEGRAM__OWNER_CHAT_ID": "222",
        "UNSLOTH_REMOTE_APP__DATA_DIR": str(tmp_path / "data"),
        "UNSLOTH_REMOTE_APP__LOG_DIR": str(tmp_path / "logs"),
        "UNSLOTH_REMOTE_APP__SECRETS_DIR": str(tmp_path / "secrets"),
        "UNSLOTH_REMOTE_DATABASE__PATH": str(tmp_path / "data" / "unsloth_remote.db"),
        "UNSLOTH_REMOTE_MEDIA__ROOT": str(tmp_path / "data" / "media"),
        "UNSLOTH_REMOTE_MEDIA__TMP_ROOT": str(tmp_path / "data" / "tmp"),
        "UNSLOTH_REMOTE_LOGGING__FILE": str(tmp_path / "logs" / "app.jsonl"),
        "UNSLOTH_REMOTE_SECURITY__SECRET_FILE": str(tmp_path / "secrets" / "secrets.env"),
        "UNSLOTH_REMOTE_SECURITY__AUDIT_DIR": str(tmp_path / "logs"),
    }
    env.update(overrides)
    return env


def write_yaml(tmp_path: Path, text: str) -> Path:
    """Write ``config.yaml`` under ``tmp_path`` and return it."""
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def without(env: dict[str, str], *names: str) -> dict[str, str]:
    """Return a copy of ``env`` with the named variables removed."""
    return {key: value for key, value in env.items() if key not in names}


class FakeSecretProvider:
    """Minimal P2-1b stand-in: returns secrets from an in-memory mapping."""

    def __init__(self, values: dict[str, str]) -> None:
        self._values = {name: SecretStr(value) for name, value in values.items()}

    def get(self, name: str) -> SecretStr | None:
        return self._values.get(name)


# --------------------------------------------------------------------------- #
# Defaults
# --------------------------------------------------------------------------- #


def test_defaults_match_frozen_table() -> None:
    settings = Settings()

    assert settings.app.env == "prod"
    assert settings.app.timezone == "UTC"
    assert (settings.app.shutdown_grace_s, settings.app.startup_budget_s) == (10, 30)

    assert settings.database.journal_mode == "WAL"
    assert settings.database.synchronous == "NORMAL"
    assert settings.database.integrity_check == "quick"
    assert settings.database.backup_on_start is True
    assert settings.database.backup_keep == 7
    assert settings.database.min_free_disk_mb == 512
    assert settings.database.write_executor_workers == 1
    assert settings.database.busy_timeout_ms == 5000

    telegram = settings.telegram
    assert telegram.enabled is True
    assert telegram.allowed_user_ids == []
    assert telegram.allow_multiple_users is False
    assert telegram.poll_timeout_s == 25
    assert telegram.poll_limit == 100
    assert telegram.message_chunk_chars == 4000
    assert telegram.edit_interval_ms == 1000
    assert telegram.typing_refresh_s == 4
    assert telegram.outbox_retry_window_s == 120
    assert telegram.update_dedupe_ttl_s == 600
    assert telegram.webhook_url is None

    studio = settings.studio
    assert studio.base_url == "http://127.0.0.1:8888"
    assert studio.allow_remote_studio is False
    assert studio.connect_timeout_s == 2
    assert studio.read_timeout_s == 30
    assert studio.catalog_read_timeout_s == 600
    assert studio.chat_first_token_timeout_s == 600
    assert studio.chat_total_timeout_s == 900
    assert studio.health_interval_s == 15
    assert studio.catalog_refresh_interval_s == 300
    assert studio.max_retries == 1
    assert studio.thread_id_prefix == "ur"
    assert studio.mcp_enabled_in_chat is False

    gateway = settings.gateway
    assert gateway.enabled is True
    assert gateway.host == "127.0.0.1"
    assert gateway.port == 8790
    assert gateway.path == "/mcp"
    assert gateway.rotation_grace_s == 600
    assert gateway.block_default_s == 60
    assert gateway.block_max_s == 240
    assert gateway.pending_margin_s == 5
    assert gateway.max_concurrent_waits == 4
    assert gateway.max_pending_approvals == 32
    assert gateway.max_joiners_per_approval == 8
    assert gateway.max_pending_questions == 32
    assert gateway.approval_ttl_s == 900
    assert gateway.approval_replay_window_s == 300
    assert gateway.approval_cards_per_hour == 30
    assert gateway.card_max_chars == 3500
    assert gateway.question_ttl_s == 900
    assert gateway.notify_dedupe_window_s == 600
    assert gateway.artifact_dedupe_window_s == 600
    assert gateway.max_sessions == 16
    assert gateway.session_idle_s == 900
    assert gateway.max_body_bytes == 262144
    assert gateway.send_file_budget_s == 60
    assert gateway.max_artifact_bytes == 52428800
    assert gateway.max_message_chars == 4000
    assert gateway.retention_s == 86400
    assert gateway.log_message_bodies is False
    assert gateway.secret_scan_enabled is True
    assert gateway.secret_scan_min_length == 32
    assert gateway.secret_scan_entropy_bits_per_char == 4.0
    assert gateway.secret_scan_extra_patterns == []
    assert gateway.rate_limits.global_ == 120
    assert gateway.rate_limits.notify_user == 30
    assert gateway.rate_limits.request_approval == 10
    assert gateway.rate_limits.wait_for_approval == 60
    assert gateway.rate_limits.ask_user == 10
    assert gateway.rate_limits.send_file == 10
    assert gateway.rate_limits.get_status == 60

    media = settings.media
    assert media.max_download_bytes == 20971520
    assert media.max_upload_bytes == 52428800
    assert media.max_text_bytes == 1048576
    assert media.artifact_ttl_h == 168
    assert media.quota_bytes == 5368709120
    assert media.cleanup_interval_s == 900
    assert media.tmp_ttl_s == 3600
    assert media.dedupe_window_s == 600
    assert media.probe_timeout_s == 10
    assert media.max_image_pixels == 40000000
    assert media.zip_max_entries == 1000
    assert media.zip_max_total_uncompressed == 209715200
    assert media.zip_max_ratio == 100
    assert media.ffmpeg_path is None

    security = settings.security
    assert security.secret_file == Path("secrets/secrets.env")
    assert security.require_owner_only_acl is True
    assert security.audit_dir == Path("logs")
    assert security.audit_retention_days == 30
    assert security.audit_export_batch == 200
    assert security.audit_fsync_on_rotate is True
    assert security.skew_tolerance_s == 2
    assert security.redaction_extra_patterns == []
    assert security.rate_limits.telegram_messages_per_min == 20
    assert security.rate_limits.telegram_commands_per_min == 30
    assert security.rate_limits.media_ingest_per_min == 10

    logging_settings = settings.logging
    assert logging_settings.level == "INFO"
    assert logging_settings.format == "json"
    assert logging_settings.file == Path("logs/app.jsonl")
    assert logging_settings.rotate_max_bytes == 20971520
    assert logging_settings.rotate_keep == 10
    assert logging_settings.console is True
    assert logging_settings.slow_operation_ms == 500

    assert settings.events.queue_size == 1024
    assert settings.events.subscriber_timeout_s == 2
    assert settings.events.journal_enabled is True
    assert settings.events.journal_ttl_s == 86400
    assert settings.events.journal_max_rows == 200000
    assert settings.events.drop_warn_threshold == 100

    assert settings.monitoring.health_interval_s == 15
    assert settings.monitoring.health_ttl_s == 30
    assert settings.monitoring.disk_warn_free_mb == 1024
    assert settings.monitoring.db_busy_warn_ms == 200

    assert settings.agents.default_persona == "assistant"
    assert settings.agents.history_retention_days == 30
    assert settings.agents.context_max_messages == 20
    assert settings.agents.context_max_chars == 12000
    assert settings.agents.system_prompt_max_chars == 8000


def test_minimal_environment_builds_settings(tmp_path: Path) -> None:
    settings = load_settings(env=base_env(tmp_path))

    assert settings.gateway.port == 8790
    assert settings.gateway.path == "/mcp"
    assert settings.studio.base_url == "http://127.0.0.1:8888"
    assert settings.telegram.allowed_user_ids == [111]
    assert settings.app.data_dir == tmp_path / "data"
    assert settings.database.path == tmp_path / "data" / "unsloth_remote.db"
    assert settings.logging.file == tmp_path / "logs" / "app.jsonl"
    assert settings.security.secret_file == tmp_path / "secrets" / "secrets.env"
    assert settings.studio.api_key is not None
    assert settings.studio.api_key.get_secret_value() == STUDIO_KEY


def test_missing_config_file_is_not_an_error(tmp_path: Path) -> None:
    env = base_env(tmp_path)
    assert not Path(env["UNSLOTH_REMOTE_CONFIG"]).exists()

    settings = load_settings(env=env)

    assert settings.app.env == "prod"


# --------------------------------------------------------------------------- #
# Precedence: default < YAML < environment
# --------------------------------------------------------------------------- #


def test_yaml_overrides_defaults_and_env_overrides_yaml(tmp_path: Path) -> None:
    write_yaml(
        tmp_path,
        """
        events:
          queue_size: 200
        gateway:
          block_default_s: 90
        """,
    )
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_EVENTS__QUEUE_SIZE": "300"})

    settings = load_settings(env=env)

    assert settings.events.queue_size == 300  # environment wins
    assert settings.gateway.block_default_s == 90  # YAML wins over the default
    assert settings.events.drop_warn_threshold == 100  # untouched default


def test_nested_environment_delimiter(tmp_path: Path) -> None:
    env = base_env(
        tmp_path,
        **{
            "UNSLOTH_REMOTE_GATEWAY__RATE_LIMITS__NOTIFY_USER": "42",
            "UNSLOTH_REMOTE_SECURITY__RATE_LIMITS__MEDIA_INGEST_PER_MIN": "7",
            "UNSLOTH_REMOTE_TELEGRAM__ALLOWED_USER_IDS": "[111, 222]",
            "UNSLOTH_REMOTE_TELEGRAM__ALLOW_MULTIPLE_USERS": "true",
        },
    )

    settings = load_settings(env=env)

    assert settings.gateway.rate_limits.notify_user == 42
    assert settings.security.rate_limits.media_ingest_per_min == 7
    assert settings.telegram.allowed_user_ids == [111, 222]
    assert settings.telegram.allow_multiple_users is True


def test_global_rate_limit_alias_is_honoured(tmp_path: Path) -> None:
    write_yaml(
        tmp_path,
        """
        gateway:
          rate_limits:
            global: 50
        """,
    )
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_GATEWAY__RATE_LIMITS__GLOBAL": "70"})

    settings = load_settings(env=env)

    assert settings.gateway.rate_limits.global_ == 70
    assert settings.redacted_dump()["gateway"]["rate_limits"]["global"] == 70


def test_yaml_only_global_rate_limit(tmp_path: Path) -> None:
    write_yaml(
        tmp_path,
        """
        gateway:
          rate_limits:
            global: 50
        """,
    )

    settings = load_settings(env=base_env(tmp_path))

    assert settings.gateway.rate_limits.global_ == 50


def test_config_path_from_environment(tmp_path: Path) -> None:
    config = tmp_path / "custom.yaml"
    config.write_text("agents:\n  context_max_messages: 7\n", encoding="utf-8")
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_CONFIG": str(config)})

    settings = load_settings(env=env)

    assert settings.agents.context_max_messages == 7


def test_process_environment_is_used_when_not_injected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in base_env(tmp_path).items():
        monkeypatch.setenv(key, value)

    settings = load_settings()

    assert settings.telegram.owner_user_id == 111


# --------------------------------------------------------------------------- #
# Unknown and secret-like keys
# --------------------------------------------------------------------------- #


def test_unknown_yaml_key_is_rejected(tmp_path: Path) -> None:
    write_yaml(tmp_path, "gateway:\n  prot: 8790\n")

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=base_env(tmp_path))

    assert excinfo.value.code == CONFIG_INVALID
    assert "gateway.prot" in str(excinfo.value)


def test_unknown_top_level_yaml_key_is_rejected(tmp_path: Path) -> None:
    write_yaml(tmp_path, "gatewayy:\n  port: 8790\n")

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=base_env(tmp_path))

    assert excinfo.value.code == CONFIG_INVALID
    assert "gatewayy" in str(excinfo.value)


@pytest.mark.parametrize(
    "key",
    ["token", "api_key", "bot_token", "password", "secret", "gateway_token"],
)
def test_secret_like_yaml_key_is_rejected(tmp_path: Path, key: str) -> None:
    write_yaml(tmp_path, f"studio:\n  {key}: placeholder\n")

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=base_env(tmp_path))

    assert excinfo.value.code == CONFIG_INVALID
    assert key in excinfo.value.field
    assert "placeholder" not in str(excinfo.value)


def test_token_previous_in_yaml_is_rejected(tmp_path: Path) -> None:
    write_yaml(tmp_path, f"gateway:\n  token_previous: '{GATEWAY_TOKEN_NEXT}'\n")

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=base_env(tmp_path))

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "gateway.token_previous"
    assert GATEWAY_TOKEN_NEXT not in str(excinfo.value)


def test_misspelled_environment_variable_is_rejected(tmp_path: Path) -> None:
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_TELEGRAM__OWNER_CHATID": "222"})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert "UNSLOTH_REMOTE_TELEGRAM__OWNER_CHATID" in excinfo.value.field


def test_section_name_as_environment_leaf_is_rejected(tmp_path: Path) -> None:
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_GATEWAY__RATE_LIMITS": "30"})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert "section" in excinfo.value.message


def test_malformed_yaml_reports_location_only(tmp_path: Path) -> None:
    write_yaml(tmp_path, "studio: [unclosed\n")

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=base_env(tmp_path))

    assert excinfo.value.code == CONFIG_INVALID
    assert "line" in excinfo.value.message


# --------------------------------------------------------------------------- #
# Loopback rules (§4.5.4)
# --------------------------------------------------------------------------- #


def test_non_loopback_studio_is_rejected(tmp_path: Path) -> None:
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_STUDIO__BASE_URL": "http://192.168.1.20:8888"})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_LOOPBACK_REFUSED
    assert excinfo.value.field == "studio.base_url"


def test_non_loopback_studio_allowed_only_with_override(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=LOG_NAME)
    env = base_env(
        tmp_path,
        **{
            "UNSLOTH_REMOTE_STUDIO__BASE_URL": "http://192.168.1.20:8888",
            "UNSLOTH_REMOTE_STUDIO__ALLOW_REMOTE_STUDIO": "true",
        },
    )

    settings = load_settings(env=env)

    assert settings.studio.base_url == "http://192.168.1.20:8888"
    assert "allow_remote_studio" in caplog.text


@pytest.mark.parametrize("host", ["0.0.0.0", "localhost", "::1", "192.168.0.5"])
def test_gateway_host_must_be_the_ipv4_loopback_literal(tmp_path: Path, host: str) -> None:
    env = base_env(
        tmp_path,
        **{
            "UNSLOTH_REMOTE_GATEWAY__HOST": host,
            "UNSLOTH_REMOTE_STUDIO__ALLOW_REMOTE_STUDIO": "true",
        },
    )

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_LOOPBACK_REFUSED
    assert excinfo.value.field == "gateway.host"


def test_loopback_hosts_are_accepted(tmp_path: Path) -> None:
    for url in ("http://127.0.0.1:8888", "http://localhost:8888", "http://[::1]:8888"):
        env = base_env(tmp_path, **{"UNSLOTH_REMOTE_STUDIO__BASE_URL": url})
        assert load_settings(env=env).studio.base_url == url


@pytest.mark.parametrize(
    "url",
    [
        "ftp://127.0.0.1:8888",
        "http://127.0.0.1:8888/api",
        "http://127.0.0.1:8888/?x=1",
        "http://user:pass@127.0.0.1:8888",
        "http://127.0.0.1",
        "http://127.0.0.1:99999",
    ],
)
def test_studio_base_url_shape_is_validated(tmp_path: Path, url: str) -> None:
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_STUDIO__BASE_URL": url})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "studio.base_url"


# --------------------------------------------------------------------------- #
# Gateway path, port and token
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "path",
    ["/mcp/decisions", "/mcp/studio-tools", "/sse/mcp", "/mcp/", "mcp", "/"],
)
def test_gateway_path_must_be_exact(tmp_path: Path, path: str) -> None:
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_GATEWAY__PATH": path})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "gateway.path"


@pytest.mark.parametrize("port", ["8888", "1023", "70000", "0"])
def test_gateway_port_is_validated(tmp_path: Path, port: str) -> None:
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_GATEWAY__PORT": port})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "gateway.port"


def test_missing_gateway_token_is_typed_and_value_free(tmp_path: Path) -> None:
    env = without(base_env(tmp_path), "UNSLOTH_REMOTE_GATEWAY_TOKEN")

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_SECRET_MISSING
    assert excinfo.value.field == "UNSLOTH_REMOTE_GATEWAY_TOKEN"
    assert "***" not in str(excinfo.value)
    assert excinfo.value.user_message.startswith("A required secret is not set")


def test_bad_gateway_token_does_not_echo_the_value(tmp_path: Path) -> None:
    weak = "urg_shortvalue"
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_GATEWAY_TOKEN": weak})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "gateway.token"
    assert weak not in str(excinfo.value)
    assert weak not in repr(excinfo.value)


def test_gateway_token_previous_requires_grace_window(tmp_path: Path) -> None:
    env = base_env(
        tmp_path,
        **{
            "UNSLOTH_REMOTE_GATEWAY__TOKEN_PREVIOUS": GATEWAY_TOKEN_NEXT,
            "UNSLOTH_REMOTE_GATEWAY__ROTATION_GRACE_S": "0",
        },
    )

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "gateway.token_previous"


def test_gateway_token_previous_is_accepted_with_grace(tmp_path: Path) -> None:
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_GATEWAY__TOKEN_PREVIOUS": GATEWAY_TOKEN_NEXT})

    settings = load_settings(env=env)

    assert settings.gateway.token_previous is not None
    assert settings.gateway.token_previous.get_secret_value() == GATEWAY_TOKEN_NEXT


def test_gateway_disabled_needs_no_token(tmp_path: Path) -> None:
    env = without(
        base_env(tmp_path, **{"UNSLOTH_REMOTE_GATEWAY__ENABLED": "false"}),
        "UNSLOTH_REMOTE_GATEWAY_TOKEN",
    )

    settings = load_settings(env=env)

    assert settings.gateway.enabled is False
    assert settings.gateway.token is None


# --------------------------------------------------------------------------- #
# Telegram rules
# --------------------------------------------------------------------------- #


def test_webhook_is_rejected(tmp_path: Path) -> None:
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_TELEGRAM__WEBHOOK_URL": "https://example.test/h"})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "telegram.webhook_url"


def test_owner_is_required_when_telegram_is_enabled(tmp_path: Path) -> None:
    env = without(base_env(tmp_path), "UNSLOTH_REMOTE_TELEGRAM__OWNER_USER_ID")

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "telegram.owner_user_id"


def test_bot_token_is_required_when_telegram_is_enabled(tmp_path: Path) -> None:
    env = without(base_env(tmp_path), "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN")

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_SECRET_MISSING
    assert excinfo.value.field == "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN"


def test_telegram_disabled_needs_no_owner_or_token(tmp_path: Path) -> None:
    env = without(
        base_env(tmp_path, **{"UNSLOTH_REMOTE_TELEGRAM__ENABLED": "false"}),
        "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN",
        "UNSLOTH_REMOTE_TELEGRAM__OWNER_USER_ID",
        "UNSLOTH_REMOTE_TELEGRAM__OWNER_CHAT_ID",
    )

    settings = load_settings(env=env)

    assert settings.telegram.enabled is False
    assert settings.telegram.bot_token is None
    assert settings.telegram.allowed_user_ids == []


def test_multiple_users_require_the_flag(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=LOG_NAME)
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_TELEGRAM__ALLOWED_USER_IDS": "[111, 222]"})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "telegram.allow_multiple_users"


def test_non_owner_allowlist_entry_warns(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=LOG_NAME)
    env = base_env(
        tmp_path,
        **{
            "UNSLOTH_REMOTE_TELEGRAM__ALLOWED_USER_IDS": "[111, 222]",
            "UNSLOTH_REMOTE_TELEGRAM__ALLOW_MULTIPLE_USERS": "true",
        },
    )

    settings = load_settings(env=env)

    assert settings.telegram.allowed_user_ids == [111, 222]
    assert "multiple_users_configured" in caplog.text


def test_zero_owner_chat_id_is_rejected(tmp_path: Path) -> None:
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_TELEGRAM__OWNER_CHAT_ID": "0"})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "telegram.owner_chat_id"


def test_negative_owner_chat_id_is_allowed(tmp_path: Path) -> None:
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_TELEGRAM__OWNER_CHAT_ID": "-1001234567"})

    assert load_settings(env=env).telegram.owner_chat_id == -1001234567


# --------------------------------------------------------------------------- #
# Numeric ranges and frozen invariants
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("key", "value", "field"),
    [
        ("UNSLOTH_REMOTE_TELEGRAM__POLL_TIMEOUT_S", "4", "telegram.poll_timeout_s"),
        ("UNSLOTH_REMOTE_TELEGRAM__MESSAGE_CHUNK_CHARS", "5000", "telegram.message_chunk_chars"),
        ("UNSLOTH_REMOTE_GATEWAY__CARD_MAX_CHARS", "4000", "gateway.card_max_chars"),
        ("UNSLOTH_REMOTE_GATEWAY__CARD_MAX_CHARS", "400", "gateway.card_max_chars"),
        ("UNSLOTH_REMOTE_GATEWAY__BLOCK_MAX_S", "30", "gateway.block_max_s"),
        (
            "UNSLOTH_REMOTE_GATEWAY__APPROVAL_REPLAY_WINDOW_S",
            "4000",
            "gateway.approval_replay_window_s",
        ),
        ("UNSLOTH_REMOTE_DATABASE__WRITE_EXECUTOR_WORKERS", "2", "database.write_executor_workers"),
        ("UNSLOTH_REMOTE_DATABASE__JOURNAL_MODE", "delete", "database.journal_mode"),
        ("UNSLOTH_REMOTE_DATABASE__MIN_FREE_DISK_MB", "10", "database.min_free_disk_mb"),
        ("UNSLOTH_REMOTE_MEDIA__ZIP_MAX_RATIO", "0", "media.zip_max_ratio"),
        ("UNSLOTH_REMOTE_APP__SHUTDOWN_GRACE_S", "61", "app.shutdown_grace_s"),
        ("UNSLOTH_REMOTE_EVENTS__QUEUE_SIZE", "8", "events.queue_size"),
        ("UNSLOTH_REMOTE_AGENTS__CONTEXT_MAX_MESSAGES", "500", "agents.context_max_messages"),
        (
            "UNSLOTH_REMOTE_GATEWAY__RATE_LIMITS__NOTIFY_USER",
            "0",
            "gateway.rate_limits.notify_user",
        ),
    ],
)
def test_ranges_are_enforced(tmp_path: Path, key: str, value: str, field: str) -> None:
    env = base_env(tmp_path, **{key: value})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert field in str(excinfo.value)


def test_card_cap_hard_limit_is_3500(tmp_path: Path) -> None:
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_GATEWAY__CARD_MAX_CHARS": "3500"})

    assert load_settings(env=env).gateway.card_max_chars == 3500


def test_prod_requires_json_logging(tmp_path: Path) -> None:
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_LOGGING__FORMAT": "text"})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "logging.format"


def test_dev_allows_text_logging(tmp_path: Path) -> None:
    env = base_env(
        tmp_path,
        **{"UNSLOTH_REMOTE_LOGGING__FORMAT": "text", "UNSLOTH_REMOTE_APP__ENV": "dev"},
    )

    assert load_settings(env=env).logging.format == "text"


def test_prod_requires_owner_only_acl(tmp_path: Path) -> None:
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_SECURITY__REQUIRE_OWNER_ONLY_ACL": "false"})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "security.require_owner_only_acl"


@pytest.mark.parametrize("variable", ["UNSLOTH_REMOTE_SECURITY__REDACTION_EXTRA_PATTERNS"])
def test_invalid_redaction_pattern_is_rejected(tmp_path: Path, variable: str) -> None:
    env = base_env(tmp_path, **{variable: '["("]'})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert "redaction_extra_patterns" in excinfo.value.field


def test_invalid_secret_scan_pattern_is_rejected(tmp_path: Path) -> None:
    env = base_env(tmp_path, **{"UNSLOTH_REMOTE_GATEWAY__SECRET_SCAN_EXTRA_PATTERNS": '["[a-"]'})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert "secret_scan_extra_patterns" in excinfo.value.field


# --------------------------------------------------------------------------- #
# Path safety
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("key", "value_name", "field"),
    [
        ("UNSLOTH_REMOTE_MEDIA__ROOT", "outside", "media.root"),
        ("UNSLOTH_REMOTE_MEDIA__TMP_ROOT", "outside", "media.tmp_root"),
        ("UNSLOTH_REMOTE_DATABASE__PATH", "outside/db.sqlite", "database.path"),
        ("UNSLOTH_REMOTE_LOGGING__FILE", "elsewhere/app.jsonl", "logging.file"),
        ("UNSLOTH_REMOTE_SECURITY__SECRET_FILE", "outside/secrets.env", "security.secret_file"),
    ],
)
def test_paths_must_stay_inside_their_root(
    tmp_path: Path, key: str, value_name: str, field: str
) -> None:
    env = base_env(tmp_path, **{key: str(tmp_path / value_name)})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == field


def test_path_traversal_is_rejected(tmp_path: Path) -> None:
    env = base_env(
        tmp_path,
        **{"UNSLOTH_REMOTE_MEDIA__ROOT": str(tmp_path / "data" / ".." / "escape")},
    )

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert "media.root" in str(excinfo.value)


def test_media_tmp_root_must_differ_from_root(tmp_path: Path) -> None:
    shared = str(tmp_path / "data" / "shared")
    env = base_env(
        tmp_path,
        **{"UNSLOTH_REMOTE_MEDIA__ROOT": shared, "UNSLOTH_REMOTE_MEDIA__TMP_ROOT": shared},
    )

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "media.tmp_root"


# --------------------------------------------------------------------------- #
# Secrets: masking, provider seam, unloaded secret file
# --------------------------------------------------------------------------- #


def test_secrets_are_masked_in_repr_str_and_dump(tmp_path: Path) -> None:
    settings = load_settings(env=base_env(tmp_path))

    for rendered in (repr(settings), str(settings), str(settings.model_dump())):
        assert STUDIO_KEY not in rendered
        assert GATEWAY_TOKEN not in rendered
        assert TELEGRAM_TOKEN not in rendered
        assert "**********" in rendered

    dumped = settings.redacted_dump()
    assert dumped["studio"]["api_key"] == "***"
    assert dumped["gateway"]["token"] == "***"
    assert dumped["gateway"]["token_previous"] is None
    assert dumped["telegram"]["bot_token"] == "***"

    encoded = json.dumps(dumped)
    assert STUDIO_KEY not in encoded
    assert GATEWAY_TOKEN not in encoded
    assert TELEGRAM_TOKEN not in encoded


def test_redacted_dump_is_serialisable_and_complete(tmp_path: Path) -> None:
    dumped = load_settings(env=base_env(tmp_path)).redacted_dump()

    assert set(dumped) == {
        "app",
        "database",
        "telegram",
        "studio",
        "gateway",
        "media",
        "security",
        "logging",
        "events",
        "monitoring",
        "agents",
    }
    assert dumped["gateway"]["rate_limits"]["global"] == 120
    assert isinstance(dumped["app"]["data_dir"], str)


def test_secret_provider_supplies_missing_secrets(tmp_path: Path) -> None:
    env = without(
        base_env(tmp_path),
        "UNSLOTH_REMOTE_STUDIO_API_KEY",
        "UNSLOTH_REMOTE_GATEWAY_TOKEN",
        "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN",
    )
    provider = FakeSecretProvider(
        {
            "UNSLOTH_REMOTE_STUDIO_API_KEY": "sk-unsloth-" + "d" * 32,
            "UNSLOTH_REMOTE_GATEWAY_TOKEN": "urg_" + "e" * 43,
            # synthetic test fixture; not a credential
            "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN": (
                "987654321:" + "ZyXwVuTsRqPoNmLkJiHgFeDcBa09876543"
            ),
        }
    )

    settings = load_settings(env=env, secret_provider=provider)

    assert settings.studio.api_key.get_secret_value() == "sk-unsloth-" + "d" * 32
    assert settings.gateway.token.get_secret_value() == "urg_" + "e" * 43


def test_environment_wins_over_secret_provider(tmp_path: Path) -> None:
    provider = FakeSecretProvider(
        {"UNSLOTH_REMOTE_GATEWAY_TOKEN": GATEWAY_TOKEN_NEXT},
    )

    settings = load_settings(env=base_env(tmp_path), secret_provider=provider)

    assert settings.gateway.token.get_secret_value() == GATEWAY_TOKEN


def test_existing_secret_file_without_provider_is_an_error(tmp_path: Path) -> None:
    secret_file = tmp_path / "secrets" / "secrets.env"
    secret_file.parent.mkdir(parents=True)
    secret_file.write_text(f"UNSLOTH_REMOTE_STUDIO_API_KEY={STUDIO_KEY}\n", encoding="utf-8")
    env = base_env(tmp_path)

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "security.secret_file"
    assert STUDIO_KEY not in str(excinfo.value)


def test_existing_secret_file_is_accepted_with_a_provider(tmp_path: Path) -> None:
    secret_file = tmp_path / "secrets" / "secrets.env"
    secret_file.parent.mkdir(parents=True)
    secret_file.write_text("placeholder\n", encoding="utf-8")

    settings = load_settings(env=base_env(tmp_path), secret_provider=FakeSecretProvider({}))

    assert settings.studio.api_key is not None


def test_env_secret_provider_ignores_blank_values() -> None:
    provider = EnvSecretProvider({"UNSLOTH_REMOTE_STUDIO_API_KEY": "   "})

    assert provider.get("UNSLOTH_REMOTE_STUDIO_API_KEY") is None
    assert provider.get("unsloth_remote_studio_api_key") is None
    assert provider.get("UNSLOTH_REMOTE_NOT_THERE") is None


# --------------------------------------------------------------------------- #
# Immutability and cache behaviour
# --------------------------------------------------------------------------- #


def test_settings_are_frozen(tmp_path: Path) -> None:
    settings = load_settings(env=base_env(tmp_path))

    with pytest.raises(ValidationError):
        settings.app.env = "dev"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        settings.gateway.port = 9999  # type: ignore[misc]


def test_settings_cache_is_shared_and_clearable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in base_env(tmp_path).items():
        monkeypatch.setenv(key, value)

    first = get_settings()
    second = get_settings()
    assert first is second

    clear_settings_cache()
    third = get_settings()
    assert third is not first
    assert third.redacted_dump() == first.redacted_dump()


def test_independent_loads_do_not_share_state(tmp_path: Path) -> None:
    first = load_settings(env=base_env(tmp_path))
    second = load_settings(
        env=base_env(tmp_path, **{"UNSLOTH_REMOTE_TELEGRAM__POLL_TIMEOUT_S": "30"})
    )

    assert first.telegram.poll_timeout_s == 25
    assert second.telegram.poll_timeout_s == 30
    assert first is not second


# --------------------------------------------------------------------------- #
# Reload policy (§4.5.5)
# --------------------------------------------------------------------------- #


def test_reload_applies_a_whitelisted_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = base_env(tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    first = get_settings()

    monkeypatch.setenv("UNSLOTH_REMOTE_EVENTS__JOURNAL_TTL_S", "3600")
    result = reload_settings()

    assert result.applied is True
    assert result.hot_changed == ("events.journal_ttl_s",)
    assert result.restart_required == ()
    assert result.settings.events.journal_ttl_s == 3600
    assert get_settings() is not first


def test_reload_ignores_a_restart_only_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in base_env(tmp_path).items():
        monkeypatch.setenv(key, value)
    first = get_settings()

    monkeypatch.setenv("UNSLOTH_REMOTE_GATEWAY__PORT", "8899")
    result = reload_settings()

    assert result.applied is False
    assert "gateway.port" in result.restart_required
    assert result.settings is first
    assert first.gateway.port == 8790
    assert get_settings() is first


def test_reload_never_hot_reloads_a_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=LOG_NAME)
    for key, value in base_env(tmp_path).items():
        monkeypatch.setenv(key, value)
    first = get_settings()

    monkeypatch.setenv("UNSLOTH_REMOTE_GATEWAY_TOKEN", GATEWAY_TOKEN_NEXT)
    result = reload_settings()

    assert result.applied is False
    assert "gateway.token" in result.restart_required
    assert get_settings().gateway.token.get_secret_value() == GATEWAY_TOKEN
    assert GATEWAY_TOKEN_NEXT not in caplog.text
    assert GATEWAY_TOKEN not in caplog.text
    assert first is result.settings


def test_reload_without_changes_keeps_the_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in base_env(tmp_path).items():
        monkeypatch.setenv(key, value)
    first = get_settings()

    result = reload_settings()

    assert result.applied is True
    assert result.hot_changed == ()
    assert result.restart_required == ()
    assert result.settings is first


def test_reload_rejects_an_invalid_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in base_env(tmp_path).items():
        monkeypatch.setenv(key, value)
    first = get_settings()

    monkeypatch.setenv("UNSLOTH_REMOTE_GATEWAY__PATH", "/mcp/decisions")

    with pytest.raises(ConfigError):
        reload_settings()

    assert get_settings() is first


# --------------------------------------------------------------------------- #
# Error object contract
# --------------------------------------------------------------------------- #


def test_config_error_exposes_the_frozen_codes() -> None:
    error = ConfigError(CONFIG_INVALID, field="gateway.port", message="out of range")

    assert error.code == CONFIG_INVALID
    assert error.retryable is False
    assert error.field in error.user_message
    assert len(error.user_message) <= 300
    assert "out of range" in str(error)


def test_unknown_code_falls_back_to_a_safe_message() -> None:
    error = ConfigError("some_new_code", field="x", message="y")

    assert "x" in error.user_message
    assert len(error.user_message) <= 300


def test_validation_error_never_carries_input_values(tmp_path: Path) -> None:
    env: dict[str, Any] = base_env(tmp_path, **{"UNSLOTH_REMOTE_TELEGRAM__POLL_LIMIT": "abc"})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert "abc" not in str(excinfo.value)
