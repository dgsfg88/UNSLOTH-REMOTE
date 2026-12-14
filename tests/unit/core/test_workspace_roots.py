"""Unit tests for ``media.workspace_roots`` (task P7-7, ADR-004).

Hermetic: no real ``config.yaml``, no process environment dependency, and the
settings cache is cleared around every test.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from unsloth_remote.config import (
    CONFIG_INVALID,
    ENV_PREFIX,
    HOT_RELOAD_PATHS,
    ConfigError,
    Settings,
    clear_settings_cache,
    load_settings,
)

pytestmark = pytest.mark.unit

STUDIO_KEY = "sk-unsloth-" + "a" * 32
GATEWAY_TOKEN = "urg_" + "b" * 43
# synthetic test fixture; not a credential
TELEGRAM_TOKEN = "123456789:" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"

WORKSPACE_ENV = "UNSLOTH_REMOTE_MEDIA__WORKSPACE_ROOTS"


@pytest.fixture(autouse=True)
def _clean_config_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Remove project env vars and the settings cache so tests cannot leak into each other."""
    for name in [key for key in os.environ if key.upper().startswith(ENV_PREFIX)]:
        monkeypatch.delenv(name, raising=False)
    clear_settings_cache()
    yield
    clear_settings_cache()


def base_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    """Build a valid environment mapping whose process paths live under ``tmp_path``."""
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


# --------------------------------------------------------------------------- #
# Defaults
# --------------------------------------------------------------------------- #


def test_default_is_generic_home_sandbox() -> None:
    roots = Settings().media.workspace_roots

    assert roots == [Path.home() / ".unsloth" / "studio" / "sandbox"]
    assert all(root.is_absolute() for root in roots)
    assert roots[0].parts[-3:] == (".unsloth", "studio", "sandbox")


def test_default_is_not_hot_reloadable() -> None:
    assert "media.workspace_roots" not in HOT_RELOAD_PATHS


def test_load_settings_default_allows_missing_sandbox(tmp_path: Path) -> None:
    settings = load_settings(env=base_env(tmp_path))

    assert settings.media.workspace_roots == [Path.home() / ".unsloth" / "studio" / "sandbox"]
    assert all(root.is_absolute() for root in settings.media.workspace_roots)


# --------------------------------------------------------------------------- #
# Multiple roots, expansion and precedence
# --------------------------------------------------------------------------- #


def test_multiple_roots_from_yaml_are_preserved(tmp_path: Path) -> None:
    first = tmp_path / "alpha"
    second = tmp_path / "beta"
    write_yaml(
        tmp_path,
        f"media:\n  workspace_roots:\n    - {json.dumps(str(first))}\n"
        f"    - {json.dumps(str(second))}\n",
    )

    settings = load_settings(env=base_env(tmp_path))

    assert settings.media.workspace_roots == [first, second]
    assert all(root.is_absolute() for root in settings.media.workspace_roots)


def test_env_json_list_overrides_yaml(tmp_path: Path) -> None:
    yaml_root = tmp_path / "from-yaml"
    env_root = tmp_path / "from-env-a"
    env_root_b = tmp_path / "from-env-b"
    write_yaml(tmp_path, f"media:\n  workspace_roots: [{json.dumps(str(yaml_root))}]\n")
    env = base_env(
        tmp_path,
        **{WORKSPACE_ENV: json.dumps([str(env_root), str(env_root_b)])},
    )

    settings = load_settings(env=env)

    assert settings.media.workspace_roots == [env_root, env_root_b]


def test_missing_root_directory_is_allowed(tmp_path: Path) -> None:
    missing_a = tmp_path / "does-not-exist-a"
    missing_b = tmp_path / "does-not-exist-b"
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps([str(missing_a), str(missing_b)])})

    settings = load_settings(env=env)

    assert settings.media.workspace_roots == [missing_a, missing_b]
    assert not missing_a.exists()


def test_empty_list_disables_workspace_ingress(tmp_path: Path) -> None:
    settings = load_settings(env=base_env(tmp_path, **{WORKSPACE_ENV: "[]"}))

    assert settings.media.workspace_roots == []


def test_tilde_expands_and_becomes_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps(["~/ws-a", "~/ws-b"])})

    settings = load_settings(env=env)

    assert settings.media.workspace_roots == [tmp_path / "ws-a", tmp_path / "ws-b"]
    assert all(root.is_absolute() for root in settings.media.workspace_roots)


def test_relative_root_becomes_absolute_under_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps(["workspace", "other/ws"])})

    settings = load_settings(env=env)

    assert settings.media.workspace_roots == [tmp_path / "workspace", tmp_path / "other" / "ws"]
    assert all(root.is_absolute() for root in settings.media.workspace_roots)


def test_roots_are_never_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    secretish = tmp_path / "do-not-log-this-root"
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps([str(secretish)])})

    settings = load_settings(env=env)

    assert settings.media.workspace_roots == [secretish]
    assert "do-not-log-this-root" not in caplog.text


# --------------------------------------------------------------------------- #
# Invalid values
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        ".",
        "../escape",
        "a/../b",
        "bad\x00name",
        r"\\server\share",
        "//server/share",
        r"\\?\C:\ws",
        r"\\.\PhysicalDrive0",
        r"\root-relative",
        r"C:relative",
        r"C:\ws:ads",
        "C:\\ws\\CON",
        "~/ws/NUL.txt",
    ],
)
def test_invalid_root_entries_are_rejected(tmp_path: Path, bad: str) -> None:
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps([bad])})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert "workspace_roots" in excinfo.value.field or "workspace_roots" in str(excinfo.value)


def test_validation_error_does_not_echo_the_path(tmp_path: Path) -> None:
    bad = f"{tmp_path}{os.sep}secret-marker{os.sep}..{os.sep}file.txt"
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps([bad])})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    rendered = str(excinfo.value)
    assert excinfo.value.code == CONFIG_INVALID
    assert "secret-marker" not in rendered
    assert str(tmp_path) not in rendered


def test_non_list_value_is_rejected(tmp_path: Path) -> None:
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps(str(tmp_path / "one"))})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert "workspace_roots" in str(excinfo.value)


def test_malformed_env_json_is_rejected(tmp_path: Path) -> None:
    env = base_env(tmp_path, **{WORKSPACE_ENV: "not-json"})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert WORKSPACE_ENV in excinfo.value.field


def test_non_string_entry_is_rejected(tmp_path: Path) -> None:
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps([123])})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert "workspace_roots" in str(excinfo.value)


def test_unknown_key_still_rejected(tmp_path: Path) -> None:
    write_yaml(tmp_path, "media:\n  workspace_rooots: []\n")

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=base_env(tmp_path))

    assert excinfo.value.code == CONFIG_INVALID
    assert "workspace_rooots" in str(excinfo.value)


# --------------------------------------------------------------------------- #
# Security guardrails (P7-7b)
# --------------------------------------------------------------------------- #


def test_at_most_16_roots_are_accepted(tmp_path: Path) -> None:
    roots = [str(tmp_path / f"root-{index:02d}") for index in range(16)]
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps(roots)})

    settings = load_settings(env=env)

    assert len(settings.media.workspace_roots) == 16


def test_more_than_16_roots_are_rejected(tmp_path: Path) -> None:
    roots = [str(tmp_path / f"root-{index:02d}") for index in range(17)]
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps(roots)})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert "workspace_roots" in str(excinfo.value)
    assert "16" in str(excinfo.value)


def test_filesystem_or_drive_root_is_rejected(tmp_path: Path) -> None:
    anchor = Path(tmp_path.anchor)
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps([str(anchor)])})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert "workspace_roots" in str(excinfo.value)
    assert "filesystem root" in str(excinfo.value)


@pytest.mark.parametrize("raw", ["~", "{home}"])
def test_home_directory_itself_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    configured = raw.format(home=str(tmp_path))
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps([configured])})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert "workspace_roots" in str(excinfo.value)
    assert "home directory" in str(excinfo.value)


@pytest.mark.parametrize("overlap", ["data", "secrets", "logs"])
def test_root_equal_to_protected_directory_is_rejected(tmp_path: Path, overlap: str) -> None:
    root = tmp_path / overlap
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps([str(root)])})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "media.workspace_roots"
    assert "overlap" in str(excinfo.value)
    assert str(tmp_path) not in str(excinfo.value)


def test_root_containing_app_data_dir_is_rejected(tmp_path: Path) -> None:
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps([str(tmp_path)])})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "media.workspace_roots"
    assert "app.data_dir" in str(excinfo.value)
    assert str(tmp_path) not in str(excinfo.value)


def test_root_inside_app_data_dir_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "data" / "workspace"
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps([str(root)])})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "media.workspace_roots"
    assert "app.data_dir" in str(excinfo.value)


def test_root_containing_missing_config_file_is_rejected(tmp_path: Path) -> None:
    project = tmp_path / "project-area"
    env = base_env(
        tmp_path,
        **{
            "UNSLOTH_REMOTE_CONFIG": str(project / "config.yaml"),
            WORKSPACE_ENV: json.dumps([str(project)]),
        },
    )

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert excinfo.value.field == "media.workspace_roots"
    assert "config file" in str(excinfo.value)
    assert str(tmp_path) not in str(excinfo.value)


# --------------------------------------------------------------------------- #
# Broad-root guardrails (P7-7d C1)
# --------------------------------------------------------------------------- #


def _set_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    """Point ``Path.home()`` at ``home`` for a hermetic test."""
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))


def test_default_sandbox_and_nested_descendants_are_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "profiles" / "owner"
    _set_home(monkeypatch, home)
    sandbox = home / ".unsloth" / "studio" / "sandbox"
    nested = sandbox / "project" / "out"
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps([str(sandbox), str(nested)])})

    settings = load_settings(env=env)

    assert settings.media.workspace_roots == [sandbox, nested]


@pytest.mark.parametrize(
    "target",
    [
        "home",
        "home_parent",
        "unsloth_state",
        "studio_state",
        "system_temp",
        "system_temp_parent",
        "shared_ancestor",
    ],
)
def test_home_studio_and_temp_roots_or_ancestors_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    home = tmp_path / "profiles" / "owner"
    _set_home(monkeypatch, home)
    fake_temp = tmp_path / "faketemp" / "system"
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(fake_temp))
    candidates = {
        "home": home,
        "home_parent": home.parent,
        "unsloth_state": home / ".unsloth",
        "studio_state": home / ".unsloth" / "studio",
        "system_temp": fake_temp,
        "system_temp_parent": fake_temp.parent,
        "shared_ancestor": tmp_path,
    }
    root = candidates[target]
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps([str(root)])})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert "workspace_roots" in str(excinfo.value)
    assert str(tmp_path) not in str(excinfo.value)


@pytest.mark.skipif(os.name != "nt", reason="Windows shared-directory guardrails")
@pytest.mark.parametrize("target", ["windows_dir", "windows_temp", "users_dir", "public_dir"])
def test_windows_system_roots_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    home = tmp_path / "profiles" / "owner"
    _set_home(monkeypatch, home)
    system_root = tmp_path / "win"
    public = tmp_path / "profiles" / "Public"
    monkeypatch.setenv("SystemRoot", str(system_root))
    monkeypatch.setenv("WINDIR", str(system_root))
    monkeypatch.setenv("PUBLIC", str(public))
    candidates = {
        "windows_dir": system_root,
        "windows_temp": system_root / "Temp",
        "users_dir": public.parent,
        "public_dir": public,
    }
    root = candidates[target]
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps([str(root)])})

    with pytest.raises(ConfigError) as excinfo:
        load_settings(env=env)

    assert excinfo.value.code == CONFIG_INVALID
    assert "workspace_roots" in str(excinfo.value)
    assert str(tmp_path) not in str(excinfo.value)


def test_probe_paths_on_this_host_are_rejected(tmp_path: Path) -> None:
    home = Path.home()
    probes: list[Path] = [
        home.parent,
        home / ".unsloth",
        home / ".unsloth" / "studio",
        Path(tempfile.gettempdir()),
    ]
    if os.name == "nt":
        system_root_value = (
            os.environ.get("SystemRoot") or os.environ.get("WINDIR") or "C:\\Windows"
        )
        system_root = Path(system_root_value)
        public_value = os.environ.get("PUBLIC")
        public = Path(public_value) if public_value else home.parent / "Public"
        probes.extend([system_root, system_root / "Temp", home.parent / "Public", public])
    for root in probes:
        env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps([str(root)])})
        with pytest.raises(ConfigError) as excinfo:
            load_settings(env=env)
        assert excinfo.value.code == CONFIG_INVALID
        assert "workspace_roots" in str(excinfo.value)
        assert str(root) not in str(excinfo.value)


def test_custom_roots_emit_warning_without_path_values(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    root = tmp_path / "custom-workspace"
    env = base_env(tmp_path, **{WORKSPACE_ENV: json.dumps([str(root)])})

    load_settings(env=env)

    assert "media.workspace_roots uses owner-configured directories" in caplog.text
    assert "custom-workspace" not in caplog.text


def test_default_sandbox_emits_no_custom_root_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("WARNING")

    load_settings(env=base_env(tmp_path))

    assert "owner-configured directories" not in caplog.text
