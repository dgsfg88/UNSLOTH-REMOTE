"""Config integration: YAML/env precedence, safe defaults and fail-closed startup.

Acceptance criterion 7 of task P2-6 and ``INTERFACES.md`` §4.5.1/§4.5.4: the precedence
is environment > secret file (seam) > ``config.yaml`` > default, the safe defaults are the
ones a real ``Runtime`` uses, and a missing or unsafe value stops startup instead of
being silently ignored.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from core_support import build_settings, event_tasks, read_jsonl

import unsloth_remote.lifecycle as lifecycle_module
from unsloth_remote.config import (
    SECRET_GATEWAY_TOKEN,
    SECRET_STUDIO_API_KEY,
    SECRET_TELEGRAM_BOT_TOKEN,
    ConfigError,
    GatewaySettings,
    Settings,
    load_settings,
)
from unsloth_remote.lifecycle import Runtime, RuntimePhase
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.storage import SCHEMA_VERSION

pytestmark = pytest.mark.integration

STUDIO_KEY = "sk-unsloth-" + "s" * 32
GATEWAY_TOKEN = "urg_" + "g" * 40
TELEGRAM_TOKEN = "123456789:" + "t" * 35


def _yaml(path: Path, document: dict[str, Any]) -> Path:
    """Write one YAML configuration document and return its path."""
    path.write_text(yaml.safe_dump(document, sort_keys=True), encoding="utf-8")
    return path


def _base_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    """Build an isolated environment mapping for ``load_settings`` (no real secret)."""
    env = {
        SECRET_STUDIO_API_KEY: STUDIO_KEY,
        "UNSLOTH_REMOTE_TELEGRAM__ENABLED": "false",
        "UNSLOTH_REMOTE_APP__SECRETS_DIR": str(tmp_path / "secrets"),
        "UNSLOTH_REMOTE_SECURITY__SECRET_FILE": str(tmp_path / "secrets" / "secrets.env"),
    }
    env.update(overrides)
    return env


async def test_yaml_values_are_loaded_and_environment_wins(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    config_path = _yaml(
        tmp_path / "config.yaml",
        {
            "app": {
                "data_dir": str(data_dir),
                "log_dir": str(tmp_path / "logs"),
                "secrets_dir": str(tmp_path / "secrets"),
            },
            "database": {
                "path": str(data_dir / "unsloth_remote.db"),
                "backup_on_start": False,
            },
            "gateway": {"enabled": False},
            "logging": {
                "level": "WARNING",
                "console": False,
                "file": str(tmp_path / "logs" / "precedence.jsonl"),
            },
            "events": {"journal_max_rows": 5000},
            "media": {
                "root": str(data_dir / "media"),
                "tmp_root": str(data_dir / "tmp"),
            },
            "telegram": {"enabled": False},
            "security": {"secret_file": str(tmp_path / "secrets" / "secrets.env")},
        },
    )
    env = _base_env(
        tmp_path,
        **{
            "UNSLOTH_REMOTE_LOGGING__LEVEL": "DEBUG",
            "UNSLOTH_REMOTE_EVENTS__JOURNAL_MAX_ROWS": "9000",
            "UNSLOTH_REMOTE_LOGGING__CONSOLE": "false",
        },
    )

    settings = load_settings(config_path=config_path, env=env)

    # Environment wins over YAML; YAML wins over the built-in default.
    assert settings.logging.level == "DEBUG"
    assert settings.events.journal_max_rows == 9000
    assert settings.app.data_dir == data_dir
    assert settings.database.backup_on_start is False
    # Safe defaults that did not appear in either layer.
    assert settings.gateway.host == "127.0.0.1"
    assert settings.gateway.port == 8790
    assert settings.gateway.path == "/mcp"
    assert settings.studio.allow_remote_studio is False
    assert settings.telegram.webhook_url is None
    assert settings.database.write_executor_workers == 1
    assert settings.logging.format == "json"

    runtime = Runtime(settings, clock=ManualClock(), ids=SequenceIdGenerator(), cwd=tmp_path)
    await runtime.start()
    try:
        assert runtime.phase is RuntimePhase.RUNNING
        assert runtime.db is not None
        assert runtime.db.path == data_dir / "unsloth_remote.db"
        assert runtime.db.schema_version == SCHEMA_VERSION
        assert runtime.settings.logging.level == "DEBUG"
        assert runtime.settings.events.journal_max_rows == 9000
        assert runtime.log_setup is not None
        assert runtime.log_setup.file_path == tmp_path / "logs" / "precedence.jsonl"
    finally:
        await runtime.stop()

    records = read_jsonl(tmp_path / "logs" / "precedence.jsonl")
    assert any(record.get("event") == "app.starting" for record in records)
    assert event_tasks() == set()


async def test_safe_defaults_are_loopback_and_secrets_are_masked(tmp_path: Path) -> None:
    env = _base_env(
        tmp_path,
        **{
            SECRET_GATEWAY_TOKEN: GATEWAY_TOKEN,
            "UNSLOTH_REMOTE_APP__DATA_DIR": str(tmp_path / "data"),
            "UNSLOTH_REMOTE_APP__LOG_DIR": str(tmp_path / "logs"),
            "UNSLOTH_REMOTE_DATABASE__PATH": str(tmp_path / "data" / "unsloth_remote.db"),
            "UNSLOTH_REMOTE_LOGGING__FILE": str(tmp_path / "logs" / "app.jsonl"),
            "UNSLOTH_REMOTE_MEDIA__ROOT": str(tmp_path / "data" / "media"),
            "UNSLOTH_REMOTE_MEDIA__TMP_ROOT": str(tmp_path / "data" / "tmp"),
        },
    )
    settings = load_settings(env=env)

    assert settings.gateway.enabled is True
    assert settings.gateway.host == "127.0.0.1"
    assert settings.gateway.port != 8888
    assert settings.studio.base_url == "http://127.0.0.1:8888"
    assert settings.telegram.enabled is False
    assert settings.telegram.webhook_url is None
    assert settings.gateway.log_message_bodies is False
    assert settings.database.journal_mode == "WAL"
    assert settings.database.synchronous == "NORMAL"

    dumped = settings.redacted_dump()
    assert dumped["gateway"]["token"] == "***"
    assert dumped["studio"]["api_key"] == "***"
    text = json.dumps(dumped)
    assert GATEWAY_TOKEN not in text
    assert STUDIO_KEY not in text
    assert GATEWAY_TOKEN not in repr(settings)
    assert STUDIO_KEY not in repr(settings)


@pytest.mark.parametrize(
    ("env_overrides", "expected_code", "expected_field"),
    [
        (
            {
                "UNSLOTH_REMOTE_TELEGRAM__ENABLED": "true",
                "UNSLOTH_REMOTE_TELEGRAM__OWNER_USER_ID": "555",
                "UNSLOTH_REMOTE_TELEGRAM__OWNER_CHAT_ID": "555",
            },
            "config_secret_missing",
            SECRET_TELEGRAM_BOT_TOKEN,
        ),
        (
            {"UNSLOTH_REMOTE_GATEWAY__ENABLED": "true"},
            "config_secret_missing",
            SECRET_GATEWAY_TOKEN,
        ),
        (
            {
                SECRET_GATEWAY_TOKEN: GATEWAY_TOKEN,
                "UNSLOTH_REMOTE_GATEWAY__HOST": "0.0.0.0",
            },
            "config_loopback_refused",
            "gateway.host",
        ),
        (
            {"UNSLOTH_REMOTE_STUDIO__BASE_URL": "http://192.168.1.20:8888"},
            "config_loopback_refused",
            "studio.base_url",
        ),
        (
            {"UNSLOTH_REMOTE_TYPO__ENABLED": "true"},
            "config_invalid",
            "UNSLOTH_REMOTE_TYPO__ENABLED",
        ),
        (
            {"UNSLOTH_REMOTE_TELEGRAM__OWNER_CHAT_ID": "0"},
            "config_invalid",
            "telegram.owner_chat_id",
        ),
    ],
    ids=[
        "telegram-token-missing",
        "gateway-token-missing",
        "gateway-host-public",
        "studio-host-public",
        "unknown-env-key",
        "owner-chat-zero",
    ],
)
def test_missing_or_unsafe_values_fail_closed(
    tmp_path: Path,
    env_overrides: dict[str, str],
    expected_code: str,
    expected_field: str,
) -> None:
    env = _base_env(tmp_path, **env_overrides)

    with pytest.raises(ConfigError) as info:
        load_settings(env=env)

    error = info.value
    assert error.code == expected_code
    assert error.field == expected_field
    assert error.retryable is False
    message = f"{error} {error.user_message}"
    assert STUDIO_KEY not in message
    assert GATEWAY_TOKEN not in message
    assert TELEGRAM_TOKEN not in message


def test_a_secret_like_yaml_key_is_refused_without_echoing_the_value(tmp_path: Path) -> None:
    config_path = _yaml(
        tmp_path / "config.yaml",
        {
            "gateway": {"enabled": False},
            "telegram": {"bot_token": TELEGRAM_TOKEN},
        },
    )
    env = _base_env(tmp_path)

    with pytest.raises(ConfigError) as info:
        load_settings(config_path=config_path, env=env)

    assert info.value.code == "config_invalid"
    assert "telegram.bot_token" in info.value.field
    assert TELEGRAM_TOKEN not in f"{info.value} {info.value.user_message}"


def test_invalid_yaml_fails_without_echoing_content(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text("gateway: [unclosed\n", encoding="utf-8")

    with pytest.raises(ConfigError) as info:
        load_settings(config_path=config_path, env=_base_env(tmp_path))

    assert info.value.code == "config_invalid"
    assert "unclosed" not in f"{info.value} {info.value.user_message}"


async def test_the_runtime_refuses_non_loopback_settings_before_opening_storage(
    tmp_path: Path,
) -> None:
    settings = Settings(
        gateway=GatewaySettings(enabled=False, host="0.0.0.0"),
    )
    runtime = Runtime(settings, clock=ManualClock(), ids=SequenceIdGenerator(), cwd=tmp_path)

    with pytest.raises(ConfigError) as info:
        await runtime.start()

    assert info.value.code == "config_loopback_refused"
    assert runtime.phase is RuntimePhase.FAILED
    assert runtime.db is None
    assert runtime.log_setup is None
    assert not (tmp_path / "data").exists()
    assert event_tasks() == set()


async def test_a_failing_loader_prevents_any_runtime_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The real loader may be called with env=/secret_provider=; the fake accepts and
    # ignores them so the fail-closed path stays the same.
    def _refuse(*_args: object, **_kwargs: object) -> Settings:
        raise ConfigError(
            "config_secret_missing",
            field=SECRET_TELEGRAM_BOT_TOKEN,
            message="required secret is not set",
        )

    monkeypatch.setattr(lifecycle_module, "load_settings", _refuse)
    baseline = {task.get_name() for task in asyncio.all_tasks()}

    with pytest.raises(ConfigError):
        Runtime(None, clock=ManualClock(), ids=SequenceIdGenerator(), cwd=tmp_path)

    assert {task.get_name() for task in asyncio.all_tasks()} == baseline
    assert not (tmp_path / "data").exists()


def test_build_settings_helper_matches_the_loader_contract(tmp_path: Path) -> None:
    """The area fixture must satisfy the same invariants a loaded snapshot has."""
    settings = build_settings(tmp_path)
    assert settings.gateway.host == "127.0.0.1"
    assert settings.telegram.enabled is False
    assert settings.database.backup_on_start is False
    assert settings.app.data_dir == tmp_path / "data"
