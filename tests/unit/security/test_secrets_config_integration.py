"""Config-seam integration tests (task P2-1b, requirement 7).

The provider must work as ``load_settings(secret_provider=...)`` expects: it supplies
the secrets the environment does not define, it never overrides an environment value,
and a secret-file failure surfaces as the same typed ``ConfigError`` the rest of the
configuration raises. Nothing here touches a real credential or a real Telegram/Studio
endpoint.

Most cases disable the provider's own ACL switch so the test focuses on precedence and
typing; ``docs/SECURITY.md`` §1.1 keeps ``security.require_owner_only_acl`` at its prod
default here, and :func:`test_owner_only_acl_is_enforced_by_the_composition_path`
exercises the control through the same wiring.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from secret_support import (
    GATEWAY,
    GATEWAY_TOKEN,
    STUDIO,
    STUDIO_KEY,
    TELEGRAM_TOKEN,
    owner_only_acl,
    permissive_acl,
    standard_body,
    write_secret_file,
)

from unsloth_remote.config import (
    CONFIG_INVALID,
    CONFIG_SECRET_COLLISION,
    CONFIG_SECRET_FILE_PERMISSIONS,
    CONFIG_SECRET_MISSING,
    ENV_PREFIX,
    ConfigError,
    Settings,
    clear_settings_cache,
    load_settings,
)
from unsloth_remote.security import SecretFileProvider, verify_effective_secrets

pytestmark = pytest.mark.unit

TELEGRAM = "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN"


@pytest.fixture(autouse=True)
def _clean_config_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Remove project variables and the settings cache so tests cannot leak."""
    for name in [key for key in os.environ if key.upper().startswith(ENV_PREFIX)]:
        monkeypatch.delenv(name, raising=False)
    clear_settings_cache()
    yield
    clear_settings_cache()


def base_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    """Build a valid environment with every path under ``tmp_path`` and no secrets."""
    env = {
        "UNSLOTH_REMOTE_CONFIG": str(tmp_path / "config.yaml"),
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


def provider_for(
    tmp_path: Path, text: str, env: dict[str, str], *, require_acl: bool = False
) -> SecretFileProvider:
    """Build the provider exactly as a composition root would for ``env``."""
    return SecretFileProvider(
        write_secret_file(tmp_path, text),
        require_owner_only_acl=require_acl,
        root=tmp_path / "secrets",
        env=env,
    )


def test_file_only_secrets_satisfy_the_required_checks(tmp_path: Path) -> None:
    env = base_env(tmp_path)
    provider = provider_for(tmp_path, standard_body(), env)

    settings = load_settings(env=env, secret_provider=provider)

    assert isinstance(settings, Settings)
    assert settings.studio.api_key is not None
    assert settings.studio.api_key.get_secret_value() == STUDIO_KEY
    assert settings.gateway.token is not None
    assert settings.gateway.token.get_secret_value() == GATEWAY_TOKEN
    assert settings.telegram.bot_token is not None
    assert settings.telegram.bot_token.get_secret_value() == TELEGRAM_TOKEN


def test_environment_still_wins_over_the_file(tmp_path: Path) -> None:
    alternate = "urg_" + "f" * 43
    env = base_env(tmp_path, **{GATEWAY: alternate})
    provider = provider_for(tmp_path, standard_body(), env)

    settings = load_settings(env=env, secret_provider=provider)

    assert settings.gateway.token is not None
    assert settings.gateway.token.get_secret_value() == alternate


def test_missing_file_leaves_the_missing_secret_to_config(tmp_path: Path) -> None:
    env = base_env(tmp_path)
    provider = SecretFileProvider(
        tmp_path / "secrets" / "secrets.env", require_owner_only_acl=False, env=env
    )

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env, secret_provider=provider)

    assert excinfo.value.code == CONFIG_SECRET_MISSING
    # ``_finalize`` checks telegram first, so the bot token is the secret it reports.
    assert excinfo.value.field == TELEGRAM


def test_partial_file_reports_the_first_missing_secret(tmp_path: Path) -> None:
    env = base_env(tmp_path)
    body = f"{STUDIO}={STUDIO_KEY}\n{TELEGRAM}={TELEGRAM_TOKEN}\n"
    provider = provider_for(tmp_path, body, env)

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env, secret_provider=provider)

    assert excinfo.value.code == CONFIG_SECRET_MISSING
    assert excinfo.value.field == GATEWAY


def test_previous_gateway_token_from_the_file_is_accepted(tmp_path: Path) -> None:
    previous = "urg_" + "c" * 43
    env = base_env(tmp_path)
    body = standard_body() + f"UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS={previous}\n"
    provider = provider_for(tmp_path, body, env)

    settings = load_settings(env=env, secret_provider=provider)

    assert settings.gateway.token_previous is not None
    assert settings.gateway.token_previous.get_secret_value() == previous


def test_colliding_file_fails_before_load_settings(tmp_path: Path) -> None:
    env = base_env(tmp_path)

    with pytest.raises(ConfigError) as excinfo:
        provider_for(tmp_path, standard_body(studio=STUDIO_KEY, gateway=STUDIO_KEY), env)

    assert excinfo.value.code == CONFIG_SECRET_COLLISION
    assert STUDIO_KEY not in str(excinfo.value)


def test_permissions_failure_is_typed_and_value_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = base_env(tmp_path)
    path = write_secret_file(tmp_path, standard_body())
    permissive_acl(monkeypatch, path)

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path, require_owner_only_acl=True, root=tmp_path / "secrets", env=env)

    assert excinfo.value.code == CONFIG_SECRET_FILE_PERMISSIONS
    assert STUDIO_KEY not in str(excinfo.value)


def test_owner_only_acl_is_enforced_by_the_composition_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = base_env(tmp_path)
    path = write_secret_file(tmp_path, standard_body())
    owner_only_acl(monkeypatch, path)

    provider = SecretFileProvider(
        path, require_owner_only_acl=True, root=tmp_path / "secrets", env=env
    )
    settings = load_settings(env=env, secret_provider=provider)

    assert settings.security.require_owner_only_acl is True
    assert settings.security.secret_file == tmp_path / "secrets" / "secrets.env"


def test_existing_file_with_a_provider_is_not_the_unloaded_guard_error(tmp_path: Path) -> None:
    """A provider must be accepted as the secret source (P2-1's temporary guard)."""
    env = base_env(tmp_path)
    provider = SecretFileProvider(
        tmp_path / "secrets" / "secrets.env",
        require_owner_only_acl=False,
        root=tmp_path / "secrets",
    )
    assert write_secret_file(tmp_path, standard_body()).exists()

    # The provider was built before the file existed. ``load_settings`` must not report
    # "secret-file loading is not implemented"; it reports the ordinary missing secret.
    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env, secret_provider=provider)
    assert excinfo.value.code == CONFIG_SECRET_MISSING


def test_invalid_file_line_is_typed_through_the_provider(tmp_path: Path) -> None:
    env = base_env(tmp_path)

    with pytest.raises(ConfigError) as excinfo:
        provider_for(tmp_path, f"{GATEWAY_TOKEN}\n", env)

    assert excinfo.value.code == CONFIG_INVALID
    assert GATEWAY_TOKEN not in str(excinfo.value)


def test_verify_effective_secrets_accepts_a_real_snapshot(tmp_path: Path) -> None:
    env = base_env(tmp_path)
    provider = provider_for(tmp_path, standard_body(), env)

    settings = load_settings(env=env, secret_provider=provider)

    verify_effective_secrets(settings)  # must not raise


def test_environment_only_secrets_still_load_without_a_provider(tmp_path: Path) -> None:
    """The P2-1 environment path must keep working (no file, no provider)."""
    env = base_env(
        tmp_path,
        **{
            "UNSLOTH_REMOTE_STUDIO_API_KEY": STUDIO_KEY,
            "UNSLOTH_REMOTE_GATEWAY_TOKEN": GATEWAY_TOKEN,
            "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN": TELEGRAM_TOKEN,
        },
    )

    settings = load_settings(env=env)

    assert settings.studio.api_key is not None
    assert settings.studio.api_key.get_secret_value() == STUDIO_KEY
    verify_effective_secrets(settings)


def test_access_control_module_keeps_the_prod_default(tmp_path: Path) -> None:
    env = base_env(tmp_path)
    provider = provider_for(tmp_path, standard_body(), env)

    settings = load_settings(env=env, secret_provider=provider)

    assert settings.app.env == "prod"
    assert settings.security.require_owner_only_acl is True


# --------------------------------------------------------------------------- #
# Path identity across the seam (P2-5b gap)
# --------------------------------------------------------------------------- #


def without(env: dict[str, str], *names: str) -> dict[str, str]:
    """Return a copy of ``env`` without the named variables."""
    return {key: value for key, value in env.items() if key not in names}


def test_provider_path_matches_a_yaml_declared_secret_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``security.secret_file`` may come from ``config.yaml``; the identities must agree."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text(
        "security:\n  secret_file: secrets/secrets.env\n", encoding="utf-8"
    )
    write_secret_file(tmp_path, standard_body())
    env = without(base_env(tmp_path), "UNSLOTH_REMOTE_SECURITY__SECRET_FILE")

    provider = SecretFileProvider(
        Path("secrets/secrets.env"),
        require_owner_only_acl=False,
        root=tmp_path / "secrets",
        env=env,
    )
    settings = load_settings(env=env, secret_provider=provider)

    assert settings.security.secret_file == Path("secrets/secrets.env")
    assert provider.path == settings.security.secret_file.resolve()
    assert provider.path == (tmp_path / "secrets" / "secrets.env").resolve()


def test_a_disagreeing_secret_file_path_is_detectable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The composition root must be able to see that the two paths differ (P2-5b)."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text(
        "security:\n  secret_file: secrets/other.env\n", encoding="utf-8"
    )
    write_secret_file(tmp_path, standard_body())
    env = without(base_env(tmp_path), "UNSLOTH_REMOTE_SECURITY__SECRET_FILE")

    provider = SecretFileProvider(
        Path("secrets/secrets.env"),
        require_owner_only_acl=False,
        root=tmp_path / "secrets",
        env=env,
    )
    settings = load_settings(env=env, secret_provider=provider)

    assert provider.path is not None
    assert provider.path != settings.security.secret_file.resolve()
    # The mismatch is decidable from names only: no content is needed to fail closed.
    assert provider.path.name != settings.security.secret_file.name
