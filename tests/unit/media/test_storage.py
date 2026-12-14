"""Storage primitive tests: layout, containment, atomic writes, hashing."""

from __future__ import annotations

import io
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.media.storage import (
    MediaLayout,
    atomic_copy_into_place,
    create_private_temp,
    directory_usage,
    hash_stream,
    is_link_or_reparse,
    iter_regular_files,
    remove_file_quietly,
    resolve_contained,
    validate_artifact_id,
)

pytestmark = pytest.mark.unit

ART_ID = "art_abcdefghijklmnopqrstuv"


def _layout(tmp_path: Path) -> MediaLayout:
    data_dir = tmp_path / "data"
    layout = MediaLayout.from_roots(data_dir / "media", data_dir / "tmp")
    layout.ensure()
    return layout


def test_layout_creates_fixed_subdirectories(tmp_path: Path):
    layout = _layout(tmp_path)
    for directory in (
        layout.root,
        layout.incoming,
        layout.outgoing,
        layout.temporary,
        layout.thumbnails,
        layout.tmp_root,
    ):
        assert directory.is_dir()


def test_generated_rel_path_uses_artifact_id_not_user_name(tmp_path: Path):
    layout = _layout(tmp_path)
    created = datetime(2026, 12, 14, 9, 30, tzinfo=UTC)
    rel = layout.rel_path_for(
        direction="ingress", artifact_id=ART_ID, extension="png", created_at=created
    )
    assert rel == f"incoming/2026/12/14/{ART_ID}.png"
    out = layout.rel_path_for(
        direction="egress", artifact_id=ART_ID, extension="pdf", created_at=created
    )
    assert out == f"outgoing/2026/12/14/{ART_ID}.pdf"
    with pytest.raises(ValueError):
        layout.rel_path_for(
            direction="sideways", artifact_id=ART_ID, extension="png", created_at=created
        )
    with pytest.raises(ValueError):
        layout.rel_path_for(
            direction="ingress", artifact_id="art_short", extension="png", created_at=created
        )
    with pytest.raises(ValueError):
        layout.rel_path_for(
            direction="ingress", artifact_id=ART_ID, extension="../x", created_at=created
        )


def test_artifact_id_validation():
    assert validate_artifact_id(ART_ID) == ART_ID
    for bad in ("art_short", "../art_abcdefghijklmnopqrstuv", "art_" + "a" * 41, "x"):
        with pytest.raises(ValueError):
            validate_artifact_id(bad)


@pytest.mark.parametrize(
    "bad",
    [
        "../outside.txt",
        "incoming/../../outside.txt",
        "/absolute/path.txt",
        "C:/windows/x.txt",
        "incoming\\x.txt",
        "incoming/x.txt:stream",
        "incoming//x.txt",
        "./incoming/x.txt",
        "incoming/\x00x.txt",
        "",
    ],
)
def test_resolve_contained_rejects_traversal_and_escapes(tmp_path: Path, bad: str):
    layout = _layout(tmp_path)
    with pytest.raises(ValueError):
        resolve_contained(layout.root, bad)


def test_resolve_contained_accepts_generated_path(tmp_path: Path):
    layout = _layout(tmp_path)
    rel = f"incoming/2026/12/14/{ART_ID}.png"
    target = layout.root_for_relative(rel)
    assert target == layout.root / "incoming" / "2026" / "12" / "14" / f"{ART_ID}.png"


def test_resolve_contained_refuses_symlink_inside_root(tmp_path: Path):
    layout = _layout(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_bytes(b"outside")
    link = layout.incoming / "linked.txt"
    try:
        os.symlink(secret, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is not permitted on this platform/user")
    assert is_link_or_reparse(link)
    with pytest.raises(ValueError):
        resolve_contained(layout.root, "incoming/linked.txt")


def test_create_private_temp_exclusive_and_hashed(tmp_path: Path):
    layout = _layout(tmp_path)
    first = create_private_temp(layout.tmp_root)
    second = create_private_temp(layout.tmp_root)
    try:
        assert first.path != second.path
        if os.name != "nt":
            assert (first.path.stat().st_mode & 0o777) == 0o600
    finally:
        first.close()
        second.close()
        remove_file_quietly(first.path)
        remove_file_quietly(second.path)
    assert list(iter_regular_files(layout.tmp_root)) == []


def test_hash_stream_is_stable(tmp_path: Path):
    payload = b"deterministic content for sha256" * 100
    size1, sha1 = hash_stream(io.BytesIO(payload))
    size2, sha2 = hash_stream(io.BytesIO(payload))
    assert (size1, sha1) == (size2, sha2)
    assert size1 == len(payload)
    assert len(sha1) == 64
    with pytest.raises(UnslothRemoteError) as excinfo:
        hash_stream(io.BytesIO(payload), max_bytes=10)
    assert excinfo.value.code == "media_too_large"


def test_atomic_copy_into_place_and_refuses_overwrite(tmp_path: Path):
    layout = _layout(tmp_path)
    final_path = layout.incoming / "2026" / "12" / "14" / f"{ART_ID}.txt"
    source = io.BytesIO(b"atomic payload")
    written = atomic_copy_into_place(source, final_path, expected_size=14, max_bytes=14)
    assert written == 14
    assert final_path.read_bytes() == b"atomic payload"
    # No temp files left beside the destination.
    leftovers = [p for p in final_path.parent.iterdir() if p != final_path]
    assert leftovers == []
    with pytest.raises(UnslothRemoteError) as excinfo:
        atomic_copy_into_place(io.BytesIO(b"other"), final_path, expected_size=5, max_bytes=5)
    assert excinfo.value.code == "media_disk_full"


def test_directory_usage_counts_regular_files(tmp_path: Path):
    layout = _layout(tmp_path)
    file_a = layout.incoming / "a.bin"
    file_b = layout.outgoing / "b.bin"
    file_a.write_bytes(b"12345")
    file_b.write_bytes(b"1234567890")
    assert directory_usage(layout.incoming, layout.outgoing) == 15
