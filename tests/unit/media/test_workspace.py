"""Workspace file resolver/ingest tests (P5-10; no network, no real Telegram)."""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path

import fixture_builders as fb
import pytest
from media_support import OWNER_CHAT_ID, MediaEnv, media_env

from unsloth_remote.config import GatewaySettings
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.media.storage import iter_regular_files
from unsloth_remote.media.workspace import WorkspaceFileIngress
from unsloth_remote.ports import ArtifactState, MediaKind

pytestmark = pytest.mark.unit


def _ingress(
    env: MediaEnv,
    roots: list[Path],
    *,
    owner_chat_id: int = OWNER_CHAT_ID,
) -> WorkspaceFileIngress:
    return WorkspaceFileIngress(
        roots=roots,
        store=env.store,
        settings=env.settings,
        owner_chat_id=owner_chat_id,
    )


def _write(root: Path, relative: str, data: bytes) -> Path:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


async def _expect_code(code: str, coro: object) -> UnslothRemoteError:
    with pytest.raises(UnslothRemoteError) as excinfo:
        await coro  # type: ignore[misc]
    assert excinfo.value.code == code
    return excinfo.value


def _norm(path: str) -> str:
    """Normalise a path for identity comparison outside async functions."""
    return os.path.normcase(os.path.abspath(path))


def _make_symlink(target: Path, link: Path, *, directory: bool = False) -> bool:
    try:
        os.symlink(target, link, target_is_directory=directory)
    except (OSError, NotImplementedError):
        return False
    return True


async def test_ingest_absolute_png_stores_sha_size_and_metadata(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    data = fb.tiny_png()
    source = _write(root, "renders/final.png", data)

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [root])
        record = await ingress.ingest(str(source), declared_mime="image/png")

        assert record.state is ArtifactState.ready
        assert record.detected_mime == "image/png"
        assert record.kind is MediaKind.image
        assert record.size_bytes == len(data)
        assert record.sha256 == hashlib.sha256(data).hexdigest()
        assert record.declared_mime == "image/png"
        assert record.display_name == "final.png"
        assert record.expires_at is not None

        row = await env.database.media.get(record.artifact_id)
        assert row is not None
        assert row.direction == "egress"
        assert row.rel_path.startswith("outgoing/")
        assert row.rel_path.endswith(".png")
        stored_path = env.store.layout.path_for_rel(row.rel_path)
        assert stored_path.read_bytes() == data
        assert list(iter_regular_files(env.store.layout.tmp_root)) == []


async def test_relative_path_requires_exactly_one_root(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    data = fb.text_bytes("hello\n")
    _write(root, "notes/hello.txt", data)

    async with media_env(tmp_path) as env:
        single = _ingress(env, [root])
        record = await single.ingest("notes/hello.txt")
        assert record.detected_mime == "text/plain"
        assert record.kind is MediaKind.document
        assert record.display_name == "hello.txt"
        assert record.sha256 == hashlib.sha256(data).hexdigest()

        other = tmp_path / "other"
        other.mkdir()
        multiple = _ingress(env, [root, other])
        await _expect_code("workspace_path_ambiguous", multiple.ingest("notes/hello.txt"))


async def test_multiple_roots_absolute_paths_select_containing_root(tmp_path: Path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    png = fb.tiny_png()
    a = _write(first, "a.png", png)
    b = _write(second, "nested/b.png", png)

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [first, second])
        record_a = await ingress.ingest(str(a))
        record_b = await ingress.ingest(str(b))
        assert record_a.sha256 == record_b.sha256 == hashlib.sha256(png).hexdigest()
        assert record_a.artifact_id != record_b.artifact_id
        assert record_a.display_name == "a.png"
        assert record_b.display_name == "b.png"

        outside = tmp_path / "outside.png"
        outside.write_bytes(png)
        await _expect_code("workspace_path_outside_root", ingress.ingest(str(outside)))


async def test_nested_roots_most_specific_root_hosts_file(tmp_path: Path):
    outer = tmp_path / "outer"
    inner = outer / "inner"
    inner.mkdir(parents=True)
    data = fb.text_bytes("nested\n")
    source = _write(inner, "file.txt", data)

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [outer, inner])
        record = await ingress.ingest(str(source))
        assert record.detected_mime == "text/plain"
        assert record.size_bytes == len(data)


async def test_no_roots_configured(tmp_path: Path):
    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [])
        await _expect_code("workspace_root_not_configured", ingress.ingest("file.txt"))


async def test_traversal_and_outside_roots_rejected(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    _write(root, "inside.txt", b"ok\n")

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [root])
        error = await _expect_code("workspace_path_outside_root", ingress.ingest("../secret.txt"))
        assert "secret" not in error.user_message
        assert "secret" not in str(error)
        await _expect_code(
            "workspace_path_outside_root", ingress.ingest(str(root / ".." / "secret.txt"))
        )
        await _expect_code("workspace_path_outside_root", ingress.ingest(str(outside)))
        await _expect_code("workspace_path_outside_root", ingress.ingest("sub/../../secret.txt"))
        # Empty and non-string inputs.
        await _expect_code("workspace_path_outside_root", ingress.ingest(""))
        await _expect_code("workspace_path_outside_root", ingress.ingest(None))  # type: ignore[arg-type]


async def test_illegal_path_shapes_rejected_before_fs(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    _write(root, "file.txt", b"ok\n")

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [root])
        bad_paths = [
            str(root / "file.txt") + "\x00.png",
            "C:relative.txt",
            r"\\server\share\file.txt",
            r"\\?\C:\Windows\win.ini",
            r"\root-relative.txt",
            "file.txt:stream",
            str(root / "file.txt:stream"),
            "CON",
            "aux.txt",
            str(root / "NUL"),
        ]
        for bad in bad_paths:
            error = await _expect_code("workspace_path_outside_root", ingress.ingest(bad))
            assert str(root) not in error.user_message
            assert bad not in str(error)
        if os.name == "nt":
            await _expect_code(
                "workspace_path_outside_root", ingress.ingest(str(root) + r"\..\file.txt")
            )
        # Windows trims trailing spaces/dots: reject parent-like components
        # lexically before any filesystem call (defense in depth).
        for traversal in (
            ".. /file.txt",
            ".. ./file.txt",
            "sub/.. /file.txt",
            "sub/.. ./file.txt",
            ".../file.txt",
            str(root / ".. /file.txt"),
        ):
            await _expect_code("workspace_path_outside_root", ingress.ingest(traversal))


async def test_missing_and_directory_and_root_missing(tmp_path: Path):
    root = tmp_path / "workspace"
    sub = root / "sub"
    sub.mkdir(parents=True)

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [root])
        await _expect_code("workspace_path_not_found", ingress.ingest(str(root / "nope.txt")))
        await _expect_code("workspace_path_not_found", ingress.ingest("nope.txt"))
        await _expect_code("workspace_path_not_regular", ingress.ingest(str(sub)))
        await _expect_code("workspace_path_not_regular", ingress.ingest("sub"))

        missing_root = tmp_path / "missing-root"
        missing_ingress = _ingress(env, [missing_root])
        error = await _expect_code(
            "workspace_root_not_configured", missing_ingress.ingest("anything.txt")
        )
        assert str(missing_root) not in error.user_message
        assert str(missing_root) not in str(error)


async def test_root_symlink_is_unusable_and_missing_target_stays_not_found(tmp_path: Path):
    real_root = tmp_path / "real-root"
    real_root.mkdir()
    _write(real_root, "file.png", fb.tiny_png())
    root_link = tmp_path / "root-link"
    if not _make_symlink(real_root, root_link, directory=True):
        pytest.skip("directory symlink creation is not permitted on this host")

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [root_link])
        error = await _expect_code("workspace_root_not_configured", ingress.ingest("file.png"))
        assert str(root_link) not in error.user_message
        assert str(root_link) not in str(error)
        await _expect_code(
            "workspace_root_not_configured", ingress.ingest(str(real_root / "file.png"))
        )
        # With a valid root, a missing target still reports not-found (not root).
        valid = _ingress(env, [real_root])
        await _expect_code("workspace_path_not_found", valid.ingest("missing.png"))


async def test_root_broken_symlink_is_unusable(tmp_path: Path):
    missing_target = tmp_path / "does-not-exist"
    root_link = tmp_path / "broken-root-link"
    if not _make_symlink(missing_target, root_link, directory=True):
        pytest.skip("directory symlink creation is not permitted on this host")

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [root_link])
        await _expect_code("workspace_root_not_configured", ingress.ingest("anything.txt"))


async def test_root_that_is_a_file_is_unusable(tmp_path: Path):
    file_root = tmp_path / "root-file"
    file_root.write_text("not a directory", encoding="utf-8")

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [file_root])
        await _expect_code("workspace_root_not_configured", ingress.ingest("anything.txt"))


@pytest.mark.skipif(os.name != "nt", reason="Windows junction test")
async def test_windows_junction_root_is_unusable(tmp_path: Path):
    import _winapi

    create_junction = getattr(_winapi, "CreateJunction", None)
    if create_junction is None:  # pragma: no cover - platform dependent
        pytest.skip("CreateJunction unavailable")

    target = tmp_path / "junction-target"
    target.mkdir()
    _write(target, "file.png", fb.tiny_png())
    junction = tmp_path / "junction-root"
    try:
        create_junction(str(target), str(junction))
    except OSError:  # pragma: no cover - platform dependent
        pytest.skip("junction creation failed")

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [junction])
        await _expect_code("workspace_root_not_configured", ingress.ingest("file.png"))
        await _expect_code(
            "workspace_root_not_configured", ingress.ingest(str(target / "file.png"))
        )


async def test_all_unusable_roots_yield_root_not_configured(tmp_path: Path):
    missing = tmp_path / "missing-root"
    file_root = tmp_path / "root-file"
    file_root.write_text("not a directory", encoding="utf-8")

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [missing, file_root])
        await _expect_code("workspace_root_not_configured", ingress.ingest("file.png"))
        await _expect_code(
            "workspace_root_not_configured", ingress.ingest(str(file_root / "file.png"))
        )


async def test_one_usable_root_ignores_unusable_root(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    _write(root, "hello.txt", fb.text_bytes("ok\n"))
    missing = tmp_path / "missing-root"

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [missing, root])
        record = await ingress.ingest("hello.txt")
        assert record.detected_mime == "text/plain"
        # An absolute path under the unusable root is not accepted.
        await _expect_code(
            "workspace_path_outside_root", ingress.ingest(str(missing / "hello.txt"))
        )


async def test_root_rechecked_before_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "workspace"
    root.mkdir()
    source = _write(root, "file.png", fb.tiny_png())
    decoy = tmp_path / "decoy-root"
    decoy.mkdir()
    (decoy / "file.png").write_bytes(fb.tiny_png())

    # Replace the root with a symlink after the initial root check but before open.
    if not _make_symlink(decoy, tmp_path / "probe-link", directory=True):
        pytest.skip("directory symlink creation is not permitted on this host")
    (tmp_path / "probe-link").unlink()

    original_verify = WorkspaceFileIngress._verify_components

    def swap_root(self: WorkspaceFileIngress, selected_root: str, candidate: str) -> None:
        original_verify(self, selected_root, candidate)
        selected = Path(selected_root)
        selected.rename(tmp_path / "workspace-moved")
        os.symlink(decoy, selected, target_is_directory=True)

    monkeypatch.setattr(WorkspaceFileIngress, "_verify_components", swap_root)

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [root])
        await _expect_code("workspace_root_not_configured", ingress.ingest(str(source)))


async def test_symlink_file_and_directory_component_rejected(tmp_path: Path):
    root = tmp_path / "workspace"
    nested = root / "nested"
    nested.mkdir(parents=True)
    outside = tmp_path / "outside.png"
    outside.write_bytes(fb.tiny_png())

    file_link = root / "link.png"
    if not _make_symlink(outside, file_link):
        pytest.skip("symlink creation is not permitted on this host")

    dir_link = root / "linked-dir"
    if not _make_symlink(tmp_path, dir_link, directory=True):
        pytest.skip("directory symlink creation is not permitted on this host")

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [root])
        await _expect_code("workspace_path_symlink", ingress.ingest(str(file_link)))
        await _expect_code("workspace_path_symlink", ingress.ingest(str(dir_link / "outside.png")))
        await _expect_code("workspace_path_symlink", ingress.ingest("link.png"))


@pytest.mark.skipif(os.name != "nt", reason="Windows junction test")
async def test_windows_junction_rejected(tmp_path: Path):
    import _winapi

    create_junction = getattr(_winapi, "CreateJunction", None)
    if create_junction is None:  # pragma: no cover - platform dependent
        pytest.skip("CreateJunction unavailable")

    root = tmp_path / "workspace"
    root.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    (target / "file.png").write_bytes(fb.tiny_png())
    junction = root / "junction"
    try:
        create_junction(str(target), str(junction))
    except OSError:  # pragma: no cover - platform dependent
        pytest.skip("junction creation failed")

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [root])
        await _expect_code("workspace_path_symlink", ingress.ingest(str(junction)))
        await _expect_code("workspace_path_symlink", ingress.ingest(str(junction / "file.png")))


async def test_hardlink_rejected_when_supported(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    source = _write(root, "original.txt", b"hello\n")
    link = root / "hardlink.txt"
    try:
        os.link(source, link)
    except (OSError, NotImplementedError):
        pytest.skip("hard-link creation is not permitted on this host")

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [root])
        await _expect_code("workspace_path_not_regular", ingress.ingest(str(link)))


async def test_oversized_workspace_file_rejected(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    data = fb.tiny_png()
    source = _write(root, "big.png", data)

    async with media_env(tmp_path, media_overrides={"max_upload_bytes": 32}) as env:
        ingress = _ingress(env, [root])
        error = await _expect_code("media_too_large", ingress.ingest(str(source)))
        assert str(source) not in error.user_message
        assert list(iter_regular_files(env.store.layout.outgoing)) == []
        assert list(iter_regular_files(env.store.layout.tmp_root)) == []

    async with media_env(
        tmp_path / "gw",
        gateway=GatewaySettings(max_artifact_bytes=16),
    ) as env:
        ingress = _ingress(env, [root])
        await _expect_code("media_too_large", ingress.ingest(str(source)))


async def test_magic_bytes_authoritative_and_denied_extension(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    _write(root, "actually-png.bin", fb.tiny_png())
    _write(root, "fake.png", fb.wrong_magic_binary())
    _write(root, "evil.txt", fb.pe_magic())
    _write(root, "script.py", fb.text_bytes("print('no')\n"))
    _write(root, "corrupt.png", fb.corrupt_png())

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [root])
        record = await ingress.ingest("actually-png.bin")
        assert record.detected_mime == "image/png"

        await _expect_code("media_type_rejected", ingress.ingest("fake.png"))
        await _expect_code("media_type_rejected", ingress.ingest("evil.txt"))
        await _expect_code("media_type_rejected", ingress.ingest("script.py"))
        await _expect_code("media_quarantined", ingress.ingest("corrupt.png"))


async def test_declared_name_and_mime_are_untrusted_metadata(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    data = fb.tiny_png()
    source = _write(root, "image.png", data)

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [root])
        record = await ingress.ingest(
            str(source),
            declared_name="../../evil/CON.png",
            declared_mime="text/html",
        )
        assert record.detected_mime == "image/png"
        assert record.declared_mime == "text/html"
        assert record.display_name is not None
        assert "/" not in record.display_name and "\\" not in record.display_name
        assert ".." not in record.display_name
        row = await env.database.media.get(record.artifact_id)
        assert row is not None
        assert "evil" not in row.rel_path
        assert row.rel_path.endswith(".png")


async def test_quota_exceeded_leaves_no_artifact(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    source = _write(root, "quota.png", fb.tiny_png())

    async with media_env(tmp_path, quota_bytes=1) as env:
        ingress = _ingress(env, [root])
        await _expect_code("media_quota_exceeded", ingress.ingest(str(source)))
        assert list(iter_regular_files(env.store.layout.outgoing)) == []
        assert list(iter_regular_files(env.store.layout.tmp_root)) == []


async def test_single_descriptor_open_and_no_follow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "workspace"
    root.mkdir()
    source = _write(root, "once.png", fb.tiny_png())

    opened: list[tuple[str, int]] = []
    real_open = os.open

    def counting_open(path: object, flags: int, *args: object, **kwargs: object) -> int:
        opened.append((os.fspath(path), flags))
        return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("unsloth_remote.media.workspace.os.open", counting_open)

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [root])
        record = await ingress.ingest(str(source))
        assert record.detected_mime == "image/png"

        target_key = _norm(str(source))
        matches = [flags for path, flags in opened if _norm(path) == target_key]
        assert len(matches) == 1
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        if nofollow:
            assert matches[0] & nofollow


async def test_no_path_or_body_in_logs_or_errors(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    root = tmp_path / "workspace"
    root.mkdir()
    filename = "secret-body-sentinel.txt"
    body = "BODY_SENTINEL_0123456789"
    source = _write(root, filename, fb.text_bytes(body))
    missing_name = "MISSING_PATH_SENTINEL_98765.txt"

    async with media_env(tmp_path) as env:
        ingress = _ingress(env, [root])
        with caplog.at_level(logging.DEBUG):
            record = await ingress.ingest(str(source))
            error = await _expect_code(
                "workspace_path_not_found", ingress.ingest(str(root / missing_name))
            )
        assert record.sha256 == hashlib.sha256(fb.text_bytes(body)).hexdigest()

        combined_logs = "\n".join(
            f"{record_.getMessage()} {record_.args!r} {record_.__dict__!r}"
            for record_ in caplog.records
        )
        for sentinel in (str(root), filename, missing_name, body):
            assert sentinel not in combined_logs
            assert sentinel not in str(error)
            assert sentinel not in error.user_message
            assert sentinel not in repr(error.context)
