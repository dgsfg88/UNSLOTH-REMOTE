"""Offline tests for the P8-4 operations helper (scripts/ops_helper.py).

Every test works on temporary directories only: no live database, no real
secrets, no network server beyond loopback ephemeral sockets, and no destructive
operation against the repository. Synthetic tokens use the documented shape.
"""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import re
import socket
import sqlite3
import stat
import threading
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
HELPER_SCRIPT = REPO_ROOT / "scripts" / "ops_helper.py"

TOKEN_RE = re.compile(r"urg_[A-Za-z0-9_-]{43}")
PLACEHOLDER_TOKEN = "urg_REPLACE_ME"
OLD_TOKEN = "urg_" + "A" * 43
FAKE_SECRET = "sk-unsloth-" + "9" * 32


@pytest.fixture(scope="module")
def helper() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ops_helper", HELPER_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def call(helper: ModuleType, argv: list[str]) -> tuple[int, str, str]:
    out = StringIO()
    err = StringIO()
    code = helper.main(argv, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def read_token(path: Path) -> str | None:
    if not path.exists():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("UNSLOTH_REMOTE_GATEWAY_TOKEN="):
            return line.split("=", 1)[1]
    return None


def read_secret_value(path: Path, key: str) -> str | None:
    if not path.exists():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1]
    return None


def create_wal_database(path: Path) -> sqlite3.Connection:
    """Create a WAL-mode database and keep the writer connection open."""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, value TEXT)")
    connection.execute("INSERT INTO items (value) VALUES ('from-wal')")
    connection.commit()
    return connection


def read_rows(path: Path) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(path)
    try:
        return sorted(connection.execute("SELECT id, value FROM items").fetchall())
    finally:
        connection.close()


def make_workspace(tmp_path: Path) -> dict[str, Any]:
    db_path = tmp_path / "data" / "unsloth_remote.db"
    media_dir = tmp_path / "data" / "media"
    media_dir.mkdir(parents=True)
    (media_dir / "note.txt").write_text("media-content", encoding="utf-8")
    nested = media_dir / "2026"
    nested.mkdir()
    (nested / "pic.bin").write_bytes(b"\x00\x01binary")
    config_path = tmp_path / "config.yaml"
    config_path.write_bytes(b"app:\n  env: prod\n")
    secret_dir = tmp_path / "secrets"
    secret_dir.mkdir()
    (secret_dir / "secrets.env").write_text(
        f"UNSLOTH_REMOTE_STUDIO_API_KEY={FAKE_SECRET}\n", encoding="utf-8"
    )
    connection = create_wal_database(db_path)
    connection.close()
    # Re-open so the WAL file exists while the backup runs.
    connection = sqlite3.connect(db_path)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("INSERT INTO items (value) VALUES ('only-in-wal')")
    connection.commit()
    return {
        "db": db_path,
        "media": media_dir,
        "config": config_path,
        "secrets": secret_dir,
        "writer": connection,
    }


# --------------------------------------------------------------------------- #
# Gateway token
# --------------------------------------------------------------------------- #


def test_generate_gateway_token_shape(helper: ModuleType) -> None:
    token = helper.generate_gateway_token()
    assert TOKEN_RE.fullmatch(token)
    assert len(token) == 47
    assert helper.generate_gateway_token() != token


def test_gateway_token_creates_owner_only_file(helper: ModuleType, tmp_path: Path) -> None:
    code, out, err = call(
        helper, ["gateway-token", "--root", str(tmp_path), "--secret-file", "secrets/secrets.env"]
    )
    assert code == 0, err
    target = tmp_path / "secrets" / "secrets.env"
    token = read_token(target)
    assert token is not None and TOKEN_RE.fullmatch(token)
    assert token not in out and token not in err
    assert "value not shown" in out
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_gateway_token_refuses_overwrite_without_force(helper: ModuleType, tmp_path: Path) -> None:
    target = tmp_path / "secrets" / "secrets.env"
    target.parent.mkdir(parents=True)
    original = f"# comment\nUNSLOTH_REMOTE_GATEWAY_TOKEN={OLD_TOKEN}\nOTHER=value\n"
    target.write_text(original, encoding="utf-8")

    code, out, err = call(
        helper, ["gateway-token", "--root", str(tmp_path), "--secret-file", "secrets/secrets.env"]
    )
    assert code == 2
    assert target.read_text(encoding="utf-8") == original
    assert OLD_TOKEN not in out and OLD_TOKEN not in err
    assert "--force" in err


def test_gateway_token_replaces_placeholder_without_force(
    helper: ModuleType, tmp_path: Path
) -> None:
    target = tmp_path / "secrets" / "secrets.env"
    target.parent.mkdir(parents=True)
    target.write_text(
        f"# template\nUNSLOTH_REMOTE_GATEWAY_TOKEN={PLACEHOLDER_TOKEN}\nKEEP=me\n",
        encoding="utf-8",
    )
    code, out, err = call(
        helper, ["gateway-token", "--root", str(tmp_path), "--secret-file", "secrets/secrets.env"]
    )
    assert code == 0, err
    token = read_token(target)
    assert token is not None and TOKEN_RE.fullmatch(token) and token != PLACEHOLDER_TOKEN
    assert "KEEP=me" in target.read_text(encoding="utf-8")
    assert token not in out and token not in err


def test_gateway_token_force_keep_previous_and_drop_previous(
    helper: ModuleType, tmp_path: Path
) -> None:
    target = tmp_path / "secrets" / "secrets.env"
    target.parent.mkdir(parents=True)
    target.write_text(
        "# keep this comment\n"
        f"UNSLOTH_REMOTE_GATEWAY_TOKEN={OLD_TOKEN}\n"
        "#UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS=\n"
        "OTHER=unchanged\n",
        encoding="utf-8",
    )
    code, out, err = call(
        helper,
        [
            "gateway-token",
            "--root",
            str(tmp_path),
            "--secret-file",
            "secrets/secrets.env",
            "--force",
            "--keep-previous",
        ],
    )
    assert code == 0, err
    new_token = read_token(target)
    assert new_token is not None and TOKEN_RE.fullmatch(new_token) and new_token != OLD_TOKEN
    assert read_secret_value(target, "UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS") == OLD_TOKEN
    text = target.read_text(encoding="utf-8")
    assert "# keep this comment" in text and "OTHER=unchanged" in text
    assert new_token not in out and OLD_TOKEN not in out
    assert new_token not in err and OLD_TOKEN not in err

    code, out, err = call(
        helper,
        [
            "gateway-token",
            "--root",
            str(tmp_path),
            "--secret-file",
            "secrets/secrets.env",
            "--force",
            "--drop-previous",
        ],
    )
    assert code == 0, err
    assert read_secret_value(target, "UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS") is None
    latest = read_token(target)
    assert latest is not None and TOKEN_RE.fullmatch(latest) and latest != new_token
    assert latest not in out and latest not in err


def test_gateway_token_dry_run_never_writes(helper: ModuleType, tmp_path: Path) -> None:
    target = tmp_path / "secrets" / "secrets.env"
    target.parent.mkdir(parents=True)
    original = f"UNSLOTH_REMOTE_GATEWAY_TOKEN={OLD_TOKEN}\n"
    target.write_text(original, encoding="utf-8")
    code, out, err = call(
        helper,
        [
            "gateway-token",
            "--root",
            str(tmp_path),
            "--secret-file",
            "secrets/secrets.env",
            "--force",
            "--dry-run",
        ],
    )
    assert code == 0, err
    assert target.read_text(encoding="utf-8") == original
    assert "dry-run" in out
    assert OLD_TOKEN not in out and OLD_TOKEN not in err


def test_gateway_token_mutually_exclusive_flags(helper: ModuleType, tmp_path: Path) -> None:
    code, _out, err = call(
        helper,
        [
            "gateway-token",
            "--root",
            str(tmp_path),
            "--secret-file",
            "secrets/secrets.env",
            "--keep-previous",
            "--drop-previous",
        ],
    )
    assert code == 2
    assert "mutually exclusive" in err
    assert not (tmp_path / "secrets" / "secrets.env").exists()


# --------------------------------------------------------------------------- #
# Backup
# --------------------------------------------------------------------------- #


def test_backup_captures_wal_data_media_config_and_manifest(
    helper: ModuleType, tmp_path: Path
) -> None:
    workspace = make_workspace(tmp_path)
    writer = workspace["writer"]
    assert isinstance(writer, sqlite3.Connection)
    try:
        wal_path = Path(f"{workspace['db']}-wal")
        assert wal_path.exists() and wal_path.stat().st_size > 0
        code, out, err = call(helper, ["backup", "--root", str(tmp_path)])
    finally:
        writer.close()
    assert code == 0, err
    assert "secrets not included" in out

    backup_root = tmp_path / "data" / "backups" / "ops"
    backups = sorted(backup_root.glob("ops-*"))
    assert len(backups) == 1
    backup_dir = backups[0]

    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["format"] == helper.BACKUP_FORMAT
    assert manifest["database"]["integrity_check"] == "ok"
    snapshot = backup_dir / manifest["database"]["backup_path"]
    assert snapshot.is_file()
    # Data that was only in the WAL is present in the consistent snapshot.
    assert [row[1] for row in read_rows(snapshot)] == ["from-wal", "only-in-wal"]

    config_backup = backup_dir / manifest["config"]["backup_path"]
    assert config_backup.read_text(encoding="utf-8") == "app:\n  env: prod\n"
    media_paths = {entry["path"] for entry in manifest["media"]["files"]}
    assert media_paths == {"media/note.txt", "media/2026/pic.bin"}
    assert manifest["media"]["files"][1]["sha256"] == helper.sha256_file(
        backup_dir / "media" / "2026" / "pic.bin"
    )

    manifest_text = (backup_dir / "manifest.json").read_text(encoding="utf-8")
    assert FAKE_SECRET not in manifest_text
    assert not (backup_dir / "secrets").exists()
    assert not any(path.name == "secrets.env" for path in backup_dir.rglob("*"))
    assert list(backup_dir.rglob("*.db")) == [snapshot]


def test_backup_dry_run_creates_nothing(helper: ModuleType, tmp_path: Path) -> None:
    workspace = make_workspace(tmp_path)
    workspace["writer"].close()
    code, out, err = call(helper, ["backup", "--root", str(tmp_path), "--dry-run"])
    assert code == 0, err
    assert "dry-run" in out
    assert not (tmp_path / "data" / "backups").exists()


def test_backup_missing_database_fails(helper: ModuleType, tmp_path: Path) -> None:
    code, _out, err = call(helper, ["backup", "--root", str(tmp_path)])
    assert code == 1
    assert "database file not found" in err
    assert not (tmp_path / "data").exists()


# --------------------------------------------------------------------------- #
# Restore
# --------------------------------------------------------------------------- #


def _make_backup_and_mutate(helper: ModuleType, tmp_path: Path) -> Path:
    workspace = make_workspace(tmp_path)
    workspace["writer"].close()
    code, _out, err = call(helper, ["backup", "--root", str(tmp_path)])
    assert code == 0, err
    backup_dir = sorted((tmp_path / "data" / "backups" / "ops").glob("ops-*"))[0]

    connection = sqlite3.connect(workspace["db"])
    connection.execute("INSERT INTO items (value) VALUES ('after-backup')")
    connection.commit()
    connection.close()
    workspace["config"].write_bytes(b"app:\n  env: dev\n")
    (workspace["media"] / "note.txt").write_text("changed", encoding="utf-8")
    (workspace["media"] / "extra.txt").write_text("keep-extra", encoding="utf-8")
    return backup_dir


def test_restore_refuses_without_yes(helper: ModuleType, tmp_path: Path) -> None:
    backup_dir = _make_backup_and_mutate(helper, tmp_path)
    db_before = (tmp_path / "data" / "unsloth_remote.db").read_bytes()
    code, _out, err = call(helper, ["restore", str(backup_dir), "--root", str(tmp_path)])
    assert code == 2
    assert "--yes" in err
    assert (tmp_path / "data" / "unsloth_remote.db").read_bytes() == db_before


def test_restore_dry_run_changes_nothing(helper: ModuleType, tmp_path: Path) -> None:
    backup_dir = _make_backup_and_mutate(helper, tmp_path)
    db_before = (tmp_path / "data" / "unsloth_remote.db").read_bytes()
    config_before = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    media_before = (tmp_path / "data" / "media" / "note.txt").read_text(encoding="utf-8")
    code, out, err = call(
        helper, ["restore", str(backup_dir), "--root", str(tmp_path), "--dry-run"]
    )
    assert code == 0, err
    assert "dry-run" in out and "no file changed" in out
    assert (tmp_path / "data" / "unsloth_remote.db").read_bytes() == db_before
    assert (tmp_path / "config.yaml").read_text(encoding="utf-8") == config_before
    assert (tmp_path / "data" / "media" / "note.txt").read_text(encoding="utf-8") == media_before
    assert not list((tmp_path / "data" / "backups").glob("pre-restore-*"))


def test_restore_yes_restores_and_keeps_safety_copies(helper: ModuleType, tmp_path: Path) -> None:
    backup_dir = _make_backup_and_mutate(helper, tmp_path)
    code, out, err = call(helper, ["restore", str(backup_dir), "--root", str(tmp_path), "--yes"])
    assert code == 0, err
    db_path = tmp_path / "data" / "unsloth_remote.db"
    assert [row[1] for row in read_rows(db_path)] == ["from-wal", "only-in-wal"]
    assert (tmp_path / "config.yaml").read_text(encoding="utf-8") == "app:\n  env: prod\n"
    assert (tmp_path / "data" / "media" / "note.txt").read_text(encoding="utf-8") == (
        "media-content"
    )
    # Media files added after the backup are preserved.
    assert (tmp_path / "data" / "media" / "extra.txt").read_text(encoding="utf-8") == ("keep-extra")

    safety_dbs = list((tmp_path / "data" / "backups").glob("pre-restore-*.db"))
    assert len(safety_dbs) == 1
    assert "after-backup" in [row[1] for row in read_rows(safety_dbs[0])]
    safety_configs = list(tmp_path.glob("config.pre-restore-*.yaml"))
    assert len(safety_configs) == 1
    assert safety_configs[0].read_text(encoding="utf-8") == "app:\n  env: dev\n"
    assert FAKE_SECRET not in out and FAKE_SECRET not in err


def test_restore_rejects_corrupt_backup_without_changing_target(
    helper: ModuleType, tmp_path: Path
) -> None:
    backup_dir = _make_backup_and_mutate(helper, tmp_path)
    db_before = (tmp_path / "data" / "unsloth_remote.db").read_bytes()
    config_before = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    original = (backup_dir / "config.yaml").read_bytes()
    tampered = b"x" * (len(original) - 1) + b"\n"
    assert len(tampered) == len(original) and tampered != original
    (backup_dir / "config.yaml").write_bytes(tampered)

    code, _out, err = call(helper, ["restore", str(backup_dir), "--root", str(tmp_path), "--yes"])
    assert code == 1
    assert "checksum mismatch" in err
    assert (tmp_path / "data" / "unsloth_remote.db").read_bytes() == db_before
    assert (tmp_path / "config.yaml").read_text(encoding="utf-8") == config_before
    assert not list((tmp_path / "data" / "backups").glob("pre-restore-*"))


def test_restore_rejects_manifest_path_traversal(helper: ModuleType, tmp_path: Path) -> None:
    backup_dir = _make_backup_and_mutate(helper, tmp_path)
    manifest_path = backup_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["media"]["files"][0]["path"] = "media/../escape.txt"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    code, _out, err = call(helper, ["restore", str(backup_dir), "--root", str(tmp_path), "--yes"])
    assert code == 1
    assert "invalid relative path" in err
    assert not (backup_dir / "escape.txt").exists()
    assert not (tmp_path / "escape.txt").exists()


def test_restore_missing_backup_dir_fails(helper: ModuleType, tmp_path: Path) -> None:
    code, _out, err = call(
        helper, ["restore", str(tmp_path / "missing"), "--root", str(tmp_path), "--yes"]
    )
    assert code == 1
    assert "backup directory not found" in err


# --------------------------------------------------------------------------- #
# Log errors
# --------------------------------------------------------------------------- #


def test_count_recent_errors_filters_window_and_levels(helper: ModuleType, tmp_path: Path) -> None:
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    log_path = tmp_path / "app.jsonl"
    lines = [
        json.dumps({"ts": (now - timedelta(minutes=5)).isoformat(), "level": "ERROR"}),
        json.dumps({"ts": (now - timedelta(minutes=30)).isoformat(), "level": "CRITICAL"}),
        json.dumps({"ts": (now - timedelta(minutes=2)).isoformat(), "level": "INFO"}),
        json.dumps({"ts": (now - timedelta(minutes=120)).isoformat(), "level": "ERROR"}),
        json.dumps({"level": "ERROR"}),
        "not json",
        "",
    ]
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    present, errors, malformed = helper.count_recent_errors(log_path, window_minutes=60, now=now)
    assert present is True
    assert errors == 2
    assert malformed == 2


def test_count_errors_cli_missing_file(helper: ModuleType, tmp_path: Path) -> None:
    code, out, _err = call(
        helper, ["count-errors", "--root", str(tmp_path), "--log", "logs/app.jsonl"]
    )
    assert code == 1
    assert "state=absent" in out
    assert "errors=0" in out


def test_count_errors_cli_present(helper: ModuleType, tmp_path: Path) -> None:
    now = datetime.now(UTC)
    log_path = tmp_path / "logs" / "app.jsonl"
    log_path.parent.mkdir(parents=True)
    log_path.write_text(
        json.dumps({"ts": now.isoformat(), "level": "error"}) + "\n",
        encoding="utf-8",
    )
    code, out, _err = call(
        helper, ["count-errors", "--root", str(tmp_path), "--window-minutes", "60"]
    )
    assert code == 0
    assert "state=present" in out
    assert "errors=1" in out


# --------------------------------------------------------------------------- #
# Probes
# --------------------------------------------------------------------------- #


def test_probe_gateway_reachable_and_unreachable(helper: ModuleType) -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    try:
        out, err = StringIO(), StringIO()
        code = helper.run_probe_gateway(host="127.0.0.1", port=port, timeout=1.0, out=out, err=err)
        assert code == 0 and out.getvalue().strip() == "reachable"
    finally:
        server.close()

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    unused_port = probe.getsockname()[1]
    probe.close()
    out, err = StringIO(), StringIO()
    code = helper.run_probe_gateway(
        host="127.0.0.1", port=unused_port, timeout=0.5, out=out, err=err
    )
    assert code == 1 and out.getvalue().strip() == "unreachable"


class _StatusHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - stdlib handler naming
        code = 503 if self.path == "/bad" else 200
        body = b"SECRET-BODY-MARKER"
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def test_probe_http_reports_status_without_body(helper: ModuleType) -> None:
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StatusHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = httpd.server_address[1]
    try:
        out, err = StringIO(), StringIO()
        code = helper.run_probe_http(
            url=f"http://127.0.0.1:{port}/api/health",
            timeout=2.0,
            out=out,
            err=err,
        )
        assert code == 0 and out.getvalue().strip() == "ok status=200"
        assert (
            "SECRET-BODY-MARKER" not in out.getvalue()
            and "SECRET-BODY-MARKER" not in err.getvalue()
        )

        out, err = StringIO(), StringIO()
        code = helper.run_probe_http(
            url=f"http://127.0.0.1:{port}/bad", timeout=2.0, out=out, err=err
        )
        assert code == 1 and out.getvalue().strip() == "bad status=503"
        assert (
            "SECRET-BODY-MARKER" not in out.getvalue()
            and "SECRET-BODY-MARKER" not in err.getvalue()
        )
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

    out, err = StringIO(), StringIO()
    code = helper.run_probe_http(url="http://127.0.0.1:1/api/health", timeout=0.5, out=out, err=err)
    assert code == 1 and out.getvalue().strip() == "unreachable"
