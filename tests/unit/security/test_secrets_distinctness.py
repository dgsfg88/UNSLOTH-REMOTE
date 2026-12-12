"""Pairwise-distinctness tests (task P2-1b, requirement 4, SR-06).

``docs/SECURITY.md`` §1: S-1…S-3 must be pairwise distinct, the previous gateway token
counts, and a collision refuses to start. The comparison is on SHA-256 digests, and the
error names the two secrets — never a value.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import SecretStr
from secret_support import (
    GATEWAY,
    GATEWAY_PREVIOUS,
    GATEWAY_TOKEN,
    GATEWAY_TOKEN_PREVIOUS,
    STUDIO,
    STUDIO_KEY,
    TELEGRAM,
    TELEGRAM_TOKEN,
    standard_body,
    write_secret_file,
)

from unsloth_remote.config import (
    CONFIG_SECRET_COLLISION,
    SECRET_GATEWAY_TOKEN,
    SECRET_GATEWAY_TOKEN_PREVIOUS,
    SECRET_STUDIO_API_KEY,
    SECRET_TELEGRAM_BOT_TOKEN,
    ConfigError,
    SecretProvider,
    Settings,
)
from unsloth_remote.security import (
    SecretFileProvider,
    find_secret_collision,
    require_pairwise_distinct,
    secrets_from_settings,
    verify_effective_secrets,
)

pytestmark = pytest.mark.unit


def assert_collision(error: ConfigError, first: str, second: str) -> None:
    """Assert the typed collision error names the pair and leaks no value."""
    assert error.code == CONFIG_SECRET_COLLISION
    assert error.field == second
    rendered = f"{error!s}{error!r}{error.user_message}"
    assert first in rendered
    assert second in rendered
    for value in (STUDIO_KEY, GATEWAY_TOKEN, TELEGRAM_TOKEN, GATEWAY_TOKEN_PREVIOUS):
        assert value not in rendered


# --------------------------------------------------------------------------- #
# The pure check
# --------------------------------------------------------------------------- #


def test_distinct_secrets_have_no_collision() -> None:
    values = {
        SECRET_STUDIO_API_KEY: SecretStr(STUDIO_KEY),
        SECRET_GATEWAY_TOKEN: SecretStr(GATEWAY_TOKEN),
        SECRET_TELEGRAM_BOT_TOKEN: SecretStr(TELEGRAM_TOKEN),
        SECRET_GATEWAY_TOKEN_PREVIOUS: SecretStr(GATEWAY_TOKEN_PREVIOUS),
    }

    assert find_secret_collision(values) is None
    require_pairwise_distinct(values)  # must not raise


def test_two_equal_secrets_collide_in_canonical_order() -> None:
    values = {
        SECRET_STUDIO_API_KEY: SecretStr(STUDIO_KEY),
        SECRET_GATEWAY_TOKEN: SecretStr(STUDIO_KEY),
    }

    assert find_secret_collision(values) == (SECRET_STUDIO_API_KEY, SECRET_GATEWAY_TOKEN)


def test_previous_token_colliding_with_current_is_refused() -> None:
    values = {
        SECRET_GATEWAY_TOKEN: SecretStr(GATEWAY_TOKEN),
        SECRET_GATEWAY_TOKEN_PREVIOUS: SecretStr(GATEWAY_TOKEN),
    }

    assert find_secret_collision(values) == (
        SECRET_GATEWAY_TOKEN,
        SECRET_GATEWAY_TOKEN_PREVIOUS,
    )


def test_missing_and_blank_secrets_never_collide() -> None:
    values: dict[str, SecretStr | str | None] = {
        SECRET_STUDIO_API_KEY: None,
        SECRET_GATEWAY_TOKEN: "   ",
        SECRET_TELEGRAM_BOT_TOKEN: "",
        SECRET_GATEWAY_TOKEN_PREVIOUS: None,
    }

    assert find_secret_collision(values) is None


def test_raw_strings_and_secret_strs_are_compared_alike() -> None:
    values: dict[str, SecretStr | str | None] = {
        SECRET_STUDIO_API_KEY: STUDIO_KEY,
        SECRET_GATEWAY_TOKEN: SecretStr(STUDIO_KEY),
    }

    assert find_secret_collision(values) == (SECRET_STUDIO_API_KEY, SECRET_GATEWAY_TOKEN)


def test_unknown_names_are_ignored() -> None:
    values = {
        "SOMETHING_ELSE": SecretStr(STUDIO_KEY),
        SECRET_STUDIO_API_KEY: SecretStr(STUDIO_KEY),
    }

    assert find_secret_collision(values) is None


# --------------------------------------------------------------------------- #
# The provider refuses a colliding file
# --------------------------------------------------------------------------- #


def test_provider_refuses_a_file_with_two_equal_secrets(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, standard_body(studio=STUDIO_KEY, gateway=STUDIO_KEY))

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path, require_owner_only_acl=False)

    assert_collision(excinfo.value, STUDIO, GATEWAY)


def test_provider_refuses_previous_equal_to_current(tmp_path: Path) -> None:
    path = write_secret_file(
        tmp_path,
        f"{GATEWAY}={GATEWAY_TOKEN}\n{GATEWAY_PREVIOUS}={GATEWAY_TOKEN}\n",
    )

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path, require_owner_only_acl=False)

    assert_collision(excinfo.value, GATEWAY, GATEWAY_PREVIOUS)


def test_previous_token_may_differ(tmp_path: Path) -> None:
    path = write_secret_file(
        tmp_path,
        f"{GATEWAY}={GATEWAY_TOKEN}\n{GATEWAY_PREVIOUS}={GATEWAY_TOKEN_PREVIOUS}\n",
    )

    loaded = SecretFileProvider(path, require_owner_only_acl=False)

    assert loaded.get(GATEWAY).get_secret_value() == GATEWAY_TOKEN
    assert loaded.get(GATEWAY_PREVIOUS).get_secret_value() == GATEWAY_TOKEN_PREVIOUS


# --------------------------------------------------------------------------- #
# Environment ↔ file collisions (the case a provider alone cannot see)
# --------------------------------------------------------------------------- #


def test_environment_value_colliding_with_a_file_value_is_refused(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, f"{GATEWAY}={GATEWAY_TOKEN}\n")
    env = {STUDIO: GATEWAY_TOKEN}

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path, require_owner_only_acl=False, env=env)

    assert_collision(excinfo.value, STUDIO, GATEWAY)


def test_environment_values_colliding_with_each_other_are_refused(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, "")
    env = {STUDIO: STUDIO_KEY, TELEGRAM: STUDIO_KEY}

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path, require_owner_only_acl=False, env=env)

    assert_collision(excinfo.value, STUDIO, TELEGRAM)


# --------------------------------------------------------------------------- #
# The settings bridge (P2-5 entry point)
# --------------------------------------------------------------------------- #


def test_secrets_from_settings_maps_the_four_canonical_names() -> None:
    settings = Settings(
        studio={"api_key": SecretStr(STUDIO_KEY)},
        gateway={"token": SecretStr(GATEWAY_TOKEN)},
        telegram={"bot_token": SecretStr(TELEGRAM_TOKEN)},
    )

    collected = secrets_from_settings(settings)

    assert set(collected) == set(
        (
            SECRET_STUDIO_API_KEY,
            SECRET_GATEWAY_TOKEN,
            SECRET_TELEGRAM_BOT_TOKEN,
            SECRET_GATEWAY_TOKEN_PREVIOUS,
        )
    )
    assert collected[SECRET_GATEWAY_TOKEN_PREVIOUS] is None
    assert isinstance(collected[SECRET_STUDIO_API_KEY], SecretStr)


def test_verify_effective_secrets_catches_settings_level_collision() -> None:
    settings = Settings(
        studio={"api_key": SecretStr(TELEGRAM_TOKEN)},
        telegram={"bot_token": SecretStr(TELEGRAM_TOKEN)},
    )

    with pytest.raises(ConfigError) as excinfo:
        verify_effective_secrets(settings)

    assert_collision(excinfo.value, SECRET_STUDIO_API_KEY, SECRET_TELEGRAM_BOT_TOKEN)


def test_canonical_names_match_the_config_secret_table() -> None:
    """Drift guard: this module's settings mapping must equal ``config``'s table."""
    from unsloth_remote.config import _SECRET_FIELDS
    from unsloth_remote.security.secrets import _SETTINGS_SECRET_FIELDS

    mapped = {(section, key): name for section, key, name in _SETTINGS_SECRET_FIELDS}
    assert mapped == _SECRET_FIELDS


def test_secret_file_provider_satisfies_the_protocol(tmp_path: Path) -> None:
    provider: SecretProvider = SecretFileProvider(
        write_secret_file(tmp_path, standard_body()), require_owner_only_acl=False
    )

    gateway = provider.get(SECRET_GATEWAY_TOKEN)
    assert gateway is not None
    assert gateway.get_secret_value() == GATEWAY_TOKEN
    assert provider.get("UNSLOTH_REMOTE_UNKNOWN") is None
