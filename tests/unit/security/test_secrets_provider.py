"""Provider behaviour, precedence, path safety and leak tests (P2-1b, requirements 5–6).

Covers: a missing file yields no values; environment precedence; symlink and
out-of-root refusal; the bootstrap helper; and the rule that no value reaches an error,
a ``repr`` or a log record.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest
from pydantic import SecretStr
from secret_support import (
    GATEWAY,
    GATEWAY_TOKEN,
    SECRET_FILE_NAME,
    SECRETS_DIR_NAME,
    STUDIO,
    STUDIO_KEY,
    TELEGRAM,
    TELEGRAM_TOKEN,
    secret_of,
    secrets_dir,
    standard_body,
    write_secret_file,
)

from unsloth_remote.config import CONFIG_INVALID, ConfigError, EnvSecretProvider
from unsloth_remote.security import (
    ENV_REQUIRE_OWNER_ONLY_ACL,
    ENV_SECRET_FILE,
    ENV_SECRETS_DIR,
    SECRET_NAMES,
    SecretFileProvider,
)

pytestmark = pytest.mark.unit

LOG_NAME = "unsloth_remote.security.secrets"
ALL_VALUES = (STUDIO_KEY, GATEWAY_TOKEN, TELEGRAM_TOKEN)


def load(tmp_path: Path, text: str) -> SecretFileProvider:
    """Build a provider over a fresh file with the ACL control disabled."""
    return SecretFileProvider(write_secret_file(tmp_path, text), require_owner_only_acl=False)


# --------------------------------------------------------------------------- #
# Missing file and empty sources
# --------------------------------------------------------------------------- #


def test_missing_file_returns_no_values(tmp_path: Path) -> None:
    missing = tmp_path / SECRETS_DIR_NAME / SECRET_FILE_NAME
    assert not missing.exists()

    loaded = SecretFileProvider(missing, require_owner_only_acl=True)

    assert all(loaded.get(name) is None for name in SECRET_NAMES)
    assert loaded.names == ()
    assert loaded.defined == 0


def test_missing_directory_returns_no_values(tmp_path: Path) -> None:
    loaded = SecretFileProvider(tmp_path / "absent" / "deep" / SECRET_FILE_NAME)

    assert loaded.defined == 0


def test_empty_file_returns_no_values(tmp_path: Path) -> None:
    assert load(tmp_path, "\n\n# only comments\n").defined == 0


def test_provider_agrees_with_the_environment_provider_for_the_same_values(
    tmp_path: Path,
) -> None:
    loaded = load(tmp_path, standard_body())
    env_provider = EnvSecretProvider(
        {STUDIO: STUDIO_KEY, GATEWAY: GATEWAY_TOKEN, TELEGRAM: TELEGRAM_TOKEN}
    )

    for name in (STUDIO, GATEWAY, TELEGRAM):
        assert secret_of(loaded, name) == secret_of(env_provider, name)


# --------------------------------------------------------------------------- #
# Precedence: environment wins, the provider only fills the gaps
# --------------------------------------------------------------------------- #


def test_environment_value_wins_over_the_file(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, standard_body())
    alternate = "urg_" + "f" * 43

    loaded = SecretFileProvider(path, require_owner_only_acl=False, env={GATEWAY: alternate})

    assert secret_of(loaded, GATEWAY) == alternate
    assert secret_of(loaded, STUDIO) == STUDIO_KEY
    assert loaded.names == (STUDIO, GATEWAY, TELEGRAM)  # the file still defines all three


def test_environment_lookup_is_case_insensitive(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, standard_body())
    alternate = "urg_" + "f" * 43

    loaded = SecretFileProvider(
        path, require_owner_only_acl=False, env={GATEWAY.lower(): alternate}
    )

    assert secret_of(loaded, GATEWAY) == alternate


def test_blank_environment_value_does_not_shadow_the_file(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, standard_body())

    loaded = SecretFileProvider(path, require_owner_only_acl=False, env={GATEWAY: "   "})

    assert secret_of(loaded, GATEWAY) == GATEWAY_TOKEN


def test_provider_fills_only_missing_names(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, f"{STUDIO}={STUDIO_KEY}\n")

    loaded = SecretFileProvider(path, require_owner_only_acl=False, env={GATEWAY: GATEWAY_TOKEN})

    assert secret_of(loaded, STUDIO) == STUDIO_KEY
    assert secret_of(loaded, GATEWAY) == GATEWAY_TOKEN
    assert loaded.get(TELEGRAM) is None
    assert loaded.names == (STUDIO,)
    assert loaded.defined == 2


# --------------------------------------------------------------------------- #
# Path safety
# --------------------------------------------------------------------------- #


def test_symlink_is_refused(tmp_path: Path) -> None:
    target = write_secret_file(tmp_path, standard_body())
    link = tmp_path / SECRETS_DIR_NAME / "link.env"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):  # pragma: no cover - needs a privilege
        pytest.skip("symlinks are not permitted for this account")

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(link, require_owner_only_acl=False)

    assert excinfo.value.code == CONFIG_INVALID
    assert "symbolic link" in excinfo.value.message
    assert STUDIO_KEY not in str(excinfo.value)


def test_file_outside_the_secrets_directory_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere" / SECRET_FILE_NAME
    outside.parent.mkdir(parents=True)
    outside.write_text(standard_body(), encoding="utf-8")
    root = secrets_dir(tmp_path)

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(outside, require_owner_only_acl=False, root=root)

    assert excinfo.value.code == CONFIG_INVALID
    assert "app.secrets_dir" in excinfo.value.message


def test_file_inside_the_secrets_directory_is_accepted(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, standard_body())

    loaded = SecretFileProvider(path, require_owner_only_acl=False, root=secrets_dir(tmp_path))

    assert loaded.defined == 3


# --------------------------------------------------------------------------- #
# Bootstrap helper (P2-5 wiring)
# --------------------------------------------------------------------------- #


def bootstrap_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    """Build the three bootstrap variables pointing at a file under ``tmp_path``."""
    env = {
        ENV_SECRET_FILE: str(tmp_path / SECRETS_DIR_NAME / SECRET_FILE_NAME),
        ENV_SECRETS_DIR: str(tmp_path / SECRETS_DIR_NAME),
        ENV_REQUIRE_OWNER_ONLY_ACL: "false",
    }
    env.update(overrides)
    return env


def test_from_environment_reads_the_configured_path(tmp_path: Path) -> None:
    write_secret_file(tmp_path, standard_body())

    loaded = SecretFileProvider.from_environment(bootstrap_env(tmp_path))

    assert loaded.acl_required is False
    assert secret_of(loaded, STUDIO) == STUDIO_KEY


def test_from_environment_defaults_to_owner_only_acl(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, standard_body())
    env = bootstrap_env(tmp_path)
    del env[ENV_REQUIRE_OWNER_ONLY_ACL]
    if os.name != "nt":  # pragma: no cover - platform-specific mode
        path.chmod(0o600)

    assert SecretFileProvider.from_environment(env).acl_required is True


@pytest.mark.parametrize("value", ["0", "false", "FALSE", "no", "off"])
def test_from_environment_parses_the_acl_switch(tmp_path: Path, value: str) -> None:
    write_secret_file(tmp_path, standard_body())

    loaded = SecretFileProvider.from_environment(
        bootstrap_env(tmp_path, **{ENV_REQUIRE_OWNER_ONLY_ACL: value})
    )

    assert loaded.acl_required is False


def test_from_environment_applies_environment_precedence(tmp_path: Path) -> None:
    write_secret_file(tmp_path, standard_body())
    alternate = "urg_" + "f" * 43

    loaded = SecretFileProvider.from_environment(bootstrap_env(tmp_path, **{GATEWAY: alternate}))

    assert secret_of(loaded, GATEWAY) == alternate


def test_inspection_failure_is_typed_and_value_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_secret_file(tmp_path, standard_body())

    def deny(_self: Path) -> object:
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(Path, "lstat", deny)

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path, require_owner_only_acl=False)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "security.secret_file"
    assert str(path) not in str(excinfo.value)


def test_from_environment_accepts_an_explicit_acl_switch(tmp_path: Path) -> None:
    write_secret_file(tmp_path, standard_body())
    env = bootstrap_env(tmp_path, **{ENV_REQUIRE_OWNER_ONLY_ACL: "true"})

    loaded = SecretFileProvider.from_environment(env, require_owner_only_acl=False)

    assert loaded.acl_required is False


def test_from_environment_without_variables_uses_the_default_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    loaded = SecretFileProvider.from_environment({})

    assert loaded.acl_required is True
    assert loaded.defined == 0  # no ./secrets/secrets.env in the temporary cwd


# --------------------------------------------------------------------------- #
# No secret in repr, str, errors or logs
# --------------------------------------------------------------------------- #


def test_repr_carries_no_path_and_no_value(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, standard_body())
    loaded = SecretFileProvider(path, require_owner_only_acl=False)

    rendered = f"{loaded!r}{loaded!s}"
    for value in ALL_VALUES:
        assert value not in rendered
    assert str(path) not in rendered
    assert path.name not in rendered
    assert "keys=3" in rendered


def test_get_returns_masked_secret_str(tmp_path: Path) -> None:
    loaded = load(tmp_path, standard_body())

    value = loaded.get(STUDIO)

    assert isinstance(value, SecretStr)
    assert STUDIO_KEY not in repr(value)
    assert STUDIO_KEY not in str(value)
    assert value.get_secret_value() == STUDIO_KEY
    assert loaded.get("UNSLOTH_REMOTE_NOT_THERE") is None


def test_no_value_reaches_a_log_record(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=LOG_NAME)

    load(tmp_path, standard_body())

    assert "secret file snapshot" in caplog.text
    assert caplog.records
    for record in caplog.records:
        rendered = f"{record.getMessage()}{record.args!r}{record.__dict__!r}"
        for value in ALL_VALUES:
            assert value not in rendered


def test_acl_error_carries_no_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from secret_support import permissive_acl

    path = write_secret_file(tmp_path, standard_body())
    permissive_acl(monkeypatch, path)

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path)

    rendered = f"{excinfo.value!s}{excinfo.value!r}{excinfo.value.user_message}"
    assert str(path) not in rendered
    assert path.name not in rendered
    for value in ALL_VALUES:
        assert value not in rendered
