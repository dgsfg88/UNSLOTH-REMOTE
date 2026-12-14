"""Offline tests for the ``unsloth-remote`` console wrapper (task P8-3b).

Every test monkeypatches ``unsloth_remote.main.main`` so no runtime, configuration,
secret file, network or real credential is touched.
"""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

import unsloth_remote.cli as cli
from unsloth_remote import __version__

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]

#: Synthetic, documented-shape placeholders - not credentials.
SECRETS = {
    "UNSLOTH_REMOTE_STUDIO_API_KEY": "sk-unsloth-" + "1" * 32,
    "UNSLOTH_REMOTE_GATEWAY_TOKEN": "urg_" + "2" * 43,
    "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN": "123456789:" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",
}


class FakeMain:
    """Async stand-in for ``unsloth_remote.main.main``."""

    def __init__(self, code: int = 0) -> None:
        self.code = code
        self.calls = 0

    async def __call__(self) -> int:
        self.calls += 1
        return self.code


def install_fake_main(monkeypatch: pytest.MonkeyPatch, fake: Any) -> None:
    monkeypatch.setattr("unsloth_remote.main.main", fake)


def test_delegates_to_main_and_propagates_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeMain(7)
    install_fake_main(monkeypatch, fake)
    with pytest.raises(SystemExit) as excinfo:
        cli.main([])
    assert excinfo.value.code == 7
    assert fake.calls == 1


@pytest.mark.parametrize("code", [0, 1, 2])
def test_propagates_documented_exit_codes(monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    fake = FakeMain(code)
    install_fake_main(monkeypatch, fake)
    with pytest.raises(SystemExit) as excinfo:
        cli.main([])
    assert excinfo.value.code == code


def test_keyboard_interrupt_exits_130_without_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def interrupted() -> int:
        raise KeyboardInterrupt

    install_fake_main(monkeypatch, interrupted)
    with pytest.raises(SystemExit) as excinfo:
        cli.main([])
    assert excinfo.value.code == cli.EXIT_INTERRUPTED == 130
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "interrupted" in captured.err
    assert "Traceback" not in captured.err


def test_version_prints_only_version_and_skips_runtime(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def should_not_run() -> int:
        raise AssertionError("runtime must not run for --version")

    install_fake_main(monkeypatch, should_not_run)
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "argv", ["unsloth-remote", "--version"])

    with pytest.raises(SystemExit) as excinfo:
        cli.main()

    assert excinfo.value.code == cli.EXIT_OK == 0
    captured = capsys.readouterr()
    assert captured.out == f"{__version__}\n"
    assert captured.err == ""
    for value in SECRETS.values():
        assert value not in captured.out
        assert value not in captured.err


@pytest.mark.parametrize("args", [["--help"], ["--version", "extra"], ["start"], ["-v"]])
def test_unknown_arguments_fail_with_usage(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
) -> None:
    async def should_not_run() -> int:
        raise AssertionError("runtime must not run for invalid arguments")

    install_fake_main(monkeypatch, should_not_run)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(args)
    assert excinfo.value.code == cli.EXIT_USAGE == 64
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage: unsloth-remote [--version]" in captured.err


def test_normal_run_prints_no_settings_or_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeMain(0)
    install_fake_main(monkeypatch, fake)
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("UNSLOTH_REMOTE_TELEGRAM__OWNER_USER_ID", "123456789")

    with pytest.raises(SystemExit) as excinfo:
        cli.main([])

    assert excinfo.value.code == cli.EXIT_OK == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    for value in (*SECRETS.values(), "123456789"):
        assert value not in captured.out
        assert value not in captured.err


def test_reads_sys_argv_when_argv_is_omitted(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeMain(3)
    install_fake_main(monkeypatch, fake)
    monkeypatch.setattr(sys, "argv", ["unsloth-remote"])
    with pytest.raises(SystemExit) as excinfo:
        cli.main()
    assert excinfo.value.code == 3
    assert fake.calls == 1


def test_pyproject_declares_console_script() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = pyproject["project"]["scripts"]
    assert scripts["unsloth-remote"] == "unsloth_remote.cli:main"


def test_importing_cli_does_not_import_runtime_stack() -> None:
    code = (
        "import sys; import unsloth_remote.cli; "
        "print('unsloth_remote.main' in sys.modules, 'unsloth_remote.config' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.stdout.strip() == "False False"


def test_module_exposes_only_documented_names() -> None:
    assert set(cli.__all__) == {"EXIT_INTERRUPTED", "EXIT_OK", "EXIT_USAGE", "main"}
