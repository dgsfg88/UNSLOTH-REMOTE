"""Provider path-identity tests (P2-5b gap, task P2-1b follow-up).

``SecretFileProvider.from_environment`` locates the file from environment paths, while
``settings.security.secret_file`` may come from ``config.yaml``. The composition root
must compare the two and fail closed on a mismatch, so the provider exposes the
canonical absolute path it actually loaded as the read-only :attr:`path` property
(``None`` when no file was loaded).

These tests pin: the value for an environment-provided file, ``None`` when the file is
absent, resolution of relative and redundant path forms, read-only-ness, and the rule
that the property carries no content or secret value.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from secret_support import (
    GATEWAY,
    GATEWAY_TOKEN,
    SECRET_FILE_NAME,
    SECRETS_DIR_NAME,
    STUDIO,
    STUDIO_KEY,
    TELEGRAM,
    TELEGRAM_TOKEN,
    standard_body,
    write_secret_file,
)

from unsloth_remote.security import ENV_SECRET_FILE, ENV_SECRETS_DIR, SecretFileProvider

pytestmark = pytest.mark.unit

ALL_VALUES = (STUDIO_KEY, GATEWAY_TOKEN, TELEGRAM_TOKEN)


def bootstrap_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    """Bootstrap variables (as ``from_environment`` reads them) for ``tmp_path``."""
    env = {
        ENV_SECRET_FILE: str(tmp_path / SECRETS_DIR_NAME / SECRET_FILE_NAME),
        ENV_SECRETS_DIR: str(tmp_path / SECRETS_DIR_NAME),
    }
    env.update(overrides)
    return env


# --------------------------------------------------------------------------- #
# Identity of a loaded file
# --------------------------------------------------------------------------- #


def test_path_is_the_resolved_absolute_file_path(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, standard_body())

    loaded = SecretFileProvider(path, require_owner_only_acl=False)

    assert loaded.path == path.resolve()
    assert loaded.path is not None
    assert loaded.path.is_absolute()
    assert loaded.path.name == SECRET_FILE_NAME


def test_path_of_an_environment_provided_file(tmp_path: Path) -> None:
    write_secret_file(tmp_path, standard_body())

    loaded = SecretFileProvider.from_environment(bootstrap_env(tmp_path))

    expected = (tmp_path / SECRETS_DIR_NAME / SECRET_FILE_NAME).resolve()
    assert loaded.path == expected
    assert loaded.get(STUDIO) is not None
    assert loaded.names == (STUDIO, GATEWAY, TELEGRAM)


def test_path_is_normalised_from_a_relative_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_secret_file(tmp_path, standard_body())
    monkeypatch.chdir(tmp_path)

    loaded = SecretFileProvider(
        Path(SECRETS_DIR_NAME) / SECRET_FILE_NAME, require_owner_only_acl=False
    )

    assert loaded.path == (tmp_path / SECRETS_DIR_NAME / SECRET_FILE_NAME).resolve()


def test_path_is_normalised_from_a_redundant_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_secret_file(tmp_path, standard_body())
    monkeypatch.chdir(tmp_path)

    redundant = Path(".") / SECRETS_DIR_NAME / ".." / SECRETS_DIR_NAME / SECRET_FILE_NAME
    loaded = SecretFileProvider(redundant, require_owner_only_acl=False)

    assert loaded.path == (tmp_path / SECRETS_DIR_NAME / SECRET_FILE_NAME).resolve()
    assert ".." not in str(loaded.path)


def test_path_matches_the_settings_style_path(tmp_path: Path) -> None:
    """The comparison the composition root performs must succeed for the same file."""
    path = write_secret_file(tmp_path, standard_body())
    settings_style = Path(str(path))  # what a ``Settings`` tree would hold
    loaded = SecretFileProvider(path, require_owner_only_acl=False)

    assert loaded.path == settings_style.resolve()


def test_path_is_none_when_no_file_was_loaded(tmp_path: Path) -> None:
    missing = tmp_path / SECRETS_DIR_NAME / SECRET_FILE_NAME
    assert not missing.exists()

    loaded = SecretFileProvider(missing, require_owner_only_acl=True)

    assert loaded.path is None
    assert loaded.names == ()
    assert loaded.defined == 0


def test_path_is_none_even_when_the_environment_supplies_every_secret(tmp_path: Path) -> None:
    missing = tmp_path / SECRETS_DIR_NAME / SECRET_FILE_NAME
    env = {STUDIO: STUDIO_KEY, GATEWAY: GATEWAY_TOKEN}

    loaded = SecretFileProvider(missing, require_owner_only_acl=False, env=env)

    assert loaded.path is None  # nothing was read from disk
    assert loaded.defined == 2
    assert loaded.get(STUDIO) is not None


def test_path_is_none_when_the_secrets_directory_is_absent(tmp_path: Path) -> None:
    loaded = SecretFileProvider(tmp_path / "absent" / "deep" / SECRET_FILE_NAME)

    assert loaded.path is None


# --------------------------------------------------------------------------- #
# Read-only and leak-free
# --------------------------------------------------------------------------- #


def test_path_property_is_read_only(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, standard_body())
    loaded = SecretFileProvider(path, require_owner_only_acl=False)

    with pytest.raises(AttributeError):
        loaded.path = tmp_path / "other.env"  # type: ignore[misc]


def test_path_carries_no_secret_and_repr_stays_clean(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, standard_body())
    loaded = SecretFileProvider(path, require_owner_only_acl=False)

    identity = str(loaded.path)
    for value in ALL_VALUES:
        assert value not in identity
        assert value not in repr(loaded)

    # The location is available, but the loader's diagnostic form still omits it.
    assert str(path) not in repr(loaded)
    assert path.name not in repr(loaded)
    assert identity.endswith(SECRET_FILE_NAME)


def test_path_rendering_contains_only_the_location(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, standard_body())
    loaded = SecretFileProvider(path, require_owner_only_acl=False)

    assert str(loaded.path) == str(path.resolve())
    rendered = f"{loaded.path!r}{loaded.path!s}"
    assert "\n" not in rendered  # no line from the file can ride along
    assert "=" not in rendered.replace(":\\", ":\\")  # not a KEY=VALUE rendering
    for value in ALL_VALUES:
        assert value not in rendered
    assert "UNSLOTH_REMOTE_" not in rendered


# --------------------------------------------------------------------------- #
# Stability of the identity
# --------------------------------------------------------------------------- #


def test_two_providers_on_the_same_file_agree_on_identity(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, standard_body())

    first = SecretFileProvider(path, require_owner_only_acl=False)
    second = SecretFileProvider(path.resolve(), require_owner_only_acl=False)

    assert first.path == second.path
    assert first.path == path.resolve()


def test_identity_is_frozen_at_construction(tmp_path: Path) -> None:
    """The provider never re-reads the path, so a moved file cannot change the identity."""
    path = write_secret_file(tmp_path, standard_body())
    loaded = SecretFileProvider(path, require_owner_only_acl=False)
    original = loaded.path

    moved = path.with_name("moved.env")
    path.rename(moved)
    try:
        assert loaded.path == original
        assert loaded.get(STUDIO) is not None  # values are already in memory
    finally:
        moved.rename(path)
