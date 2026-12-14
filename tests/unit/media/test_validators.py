"""Validator tests: magic bytes, size caps, filename sanitisation, ZIP safety."""

from __future__ import annotations

import zipfile

import fixture_builders as fb
import pytest
from media_support import media_settings

from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.media import validators
from unsloth_remote.media.validators import (
    EGRESS_ALLOWED_MIME,
    MAX_FILENAME_CHARS,
    detect_mime_bytes,
    extension_for_mime,
    is_denied_extension,
    kind_for_mime,
    sanitize_filename,
    validate_egress_mime,
)
from unsloth_remote.ports import MediaKind

pytestmark = pytest.mark.unit


def _settings(tmp_path, **overrides):
    return media_settings(tmp_path, **overrides)


@pytest.mark.parametrize(
    ("builder", "expected_mime", "expected_kind", "expected_ext"),
    [
        (fb.tiny_png, "image/png", MediaKind.image, "png"),
        (fb.tiny_jpeg, "image/jpeg", MediaKind.image, "jpg"),
        (fb.tiny_gif, "image/gif", MediaKind.image, "gif"),
        (fb.tiny_webp, "image/webp", MediaKind.image, "webp"),
        (fb.tiny_pdf, "application/pdf", MediaKind.document, "pdf"),
        (fb.tiny_wav, "audio/wav", MediaKind.audio, "wav"),
        (fb.tiny_mp4, "video/mp4", MediaKind.video, "mp4"),
        (fb.tiny_ogg, "audio/ogg", MediaKind.audio, "ogg"),
        (fb.tiny_zip, "application/zip", MediaKind.document, "zip"),
        (
            fb.zip_docx,
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            MediaKind.document,
            "docx",
        ),
        (
            fb.zip_xlsx,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            MediaKind.document,
            "xlsx",
        ),
    ],
)
def test_magic_detection_matrix(tmp_path, builder, expected_mime, expected_kind, expected_ext):
    data = builder()
    detected = detect_mime_bytes(data, settings=_settings(tmp_path))
    assert detected.mime == expected_mime
    assert detected.kind is expected_kind
    assert detected.extension == expected_ext


def test_text_and_json_detection(tmp_path):
    settings = _settings(tmp_path)
    plain = detect_mime_bytes(fb.text_bytes("just some notes\n"), settings=settings)
    assert plain.mime == "text/plain"
    assert plain.kind is MediaKind.document
    assert plain.extension == "txt"

    as_json = detect_mime_bytes(fb.json_bytes({"a": [1, 2]}), settings=settings)
    assert as_json.mime == "application/json"
    assert as_json.extension == "json"


def test_detection_ignores_extension_and_declared_type(tmp_path):
    settings = _settings(tmp_path)
    # A text file named .png is still text (magic bytes are authoritative).
    detected = detect_mime_bytes(
        fb.text_bytes("hello\n"), settings=settings, declared_name="image.png"
    )
    assert detected.mime == "text/plain"
    # A PNG named notes.json is still an image.
    detected = detect_mime_bytes(fb.tiny_png(), settings=settings, declared_name="notes.json")
    assert detected.mime == "image/png"


def test_wrong_magic_and_unknown_binary_rejected(tmp_path):
    settings = _settings(tmp_path)
    with pytest.raises(UnslothRemoteError) as excinfo:
        detect_mime_bytes(fb.wrong_magic_binary(), settings=settings, declared_name="photo.png")
    assert excinfo.value.code == "media_type_rejected"


@pytest.mark.parametrize("builder", [fb.pe_magic, fb.elf_magic, fb.shebang_script])
def test_executables_and_scripts_rejected(tmp_path, builder):
    with pytest.raises(UnslothRemoteError) as excinfo:
        detect_mime_bytes(builder(), settings=_settings(tmp_path))
    assert excinfo.value.code == "media_type_rejected"


@pytest.mark.parametrize("builder", [fb.html_bytes, fb.svg_bytes])
def test_active_content_rejected(tmp_path, builder):
    with pytest.raises(UnslothRemoteError) as excinfo:
        detect_mime_bytes(builder(), settings=_settings(tmp_path))
    assert excinfo.value.code == "media_type_rejected"


@pytest.mark.parametrize("name", ["evil.bat", "script.js", "run.ps1", "x.jar", "thing.exe"])
def test_denied_declared_extension_rejected(tmp_path, name):
    assert is_denied_extension(name)
    with pytest.raises(UnslothRemoteError) as excinfo:
        detect_mime_bytes(
            fb.text_bytes("hello\n"), settings=_settings(tmp_path), declared_name=name
        )
    assert excinfo.value.code == "media_type_rejected"


def test_oversized_input_and_text_cap(tmp_path):
    big_settings = _settings(tmp_path, max_download_bytes=10)
    with pytest.raises(UnslothRemoteError) as excinfo:
        detect_mime_bytes(fb.tiny_png(), settings=big_settings)
    assert excinfo.value.code == "media_too_large"

    # max_text_bytes minimum is 1024; a 2 KB text file exceeds it.
    text_settings = _settings(tmp_path, max_text_bytes=1024)
    with pytest.raises(UnslothRemoteError) as excinfo:
        detect_mime_bytes(fb.text_bytes("a" * 2048), settings=text_settings)
    assert excinfo.value.code == "media_too_large"


def test_corrupt_files_rejected(tmp_path):
    settings = _settings(tmp_path)
    for data, expected in (
        (fb.corrupt_png(), "media_quarantined"),
        (fb.corrupt_pdf(), "media_quarantined"),
        (fb.corrupt_zip(), "media_quarantined"),
    ):
        with pytest.raises(UnslothRemoteError) as excinfo:
            detect_mime_bytes(data, settings=settings)
        assert excinfo.value.code == expected


def test_png_pixel_bomb_header_rejected(tmp_path):
    settings = _settings(tmp_path, max_image_pixels=1_000_000)
    bomb = fb.png_with_dimensions(100_000, 100_000)
    with pytest.raises(UnslothRemoteError) as excinfo:
        detect_mime_bytes(bomb, settings=settings)
    assert excinfo.value.code == "media_quarantined"


def test_zip_central_directory_traversal_names_rejected(tmp_path):
    settings = _settings(tmp_path)
    hostile_names = [
        "../evil.txt",
        "dir/../../evil.txt",
        "/abs/path.txt",
        "C:\\windows\\x.txt",
        "C:/drive.txt",
        "file:stream",
        "./dot.txt",
    ]
    for name in hostile_names:
        with pytest.raises(UnslothRemoteError) as excinfo:
            detect_mime_bytes(fb.zip_with_entry_name(name), settings=settings)
        assert excinfo.value.code == "media_quarantined", name

    # zipfile normalises '\' on write, so patch the raw central-directory name
    # to cover a container whose directory really contains a backslash.
    raw = fb.make_zip({"dir/evil.txt": b"x"})
    patched = raw.replace(b"dir/evil.txt", b"dir\\evil.txt")
    with pytest.raises(UnslothRemoteError) as excinfo:
        detect_mime_bytes(patched, settings=settings)
    assert excinfo.value.code == "media_quarantined"


def test_zip_symlink_encryption_ratio_nesting_and_lied_sizes(tmp_path):
    settings = _settings(tmp_path)
    cases = [
        fb.zip_symlink(),
        fb.zip_encrypted_flag(),
        fb.zip_ratio_bomb(),
        fb.zip_nested_archive(),
        fb.zip_lied_uncompressed_size(51 * 1024 * 1024),
        fb.zip_jar(),
        fb.zip_macro(),
    ]
    for data in cases:
        with pytest.raises(UnslothRemoteError) as excinfo:
            detect_mime_bytes(data, settings=settings)
        assert excinfo.value.code in ("media_quarantined", "media_type_rejected")


def test_zip_entry_count_and_total_uncompressed_limits(tmp_path):
    count_settings = _settings(tmp_path, zip_max_entries=1)
    with pytest.raises(UnslothRemoteError) as excinfo:
        detect_mime_bytes(fb.tiny_zip(), settings=count_settings)
    assert excinfo.value.code == "media_quarantined"

    # Two stored ~768 KB entries exceed the 1 MiB minimum total cap without
    # triggering the ratio rule (stored compression ratio is ~1:1).
    chunk = bytes(range(256)) * 3000
    archive = fb.make_zip({"a.bin": chunk, "b.bin": chunk}, compression=zipfile.ZIP_STORED)
    total_settings = _settings(tmp_path, zip_max_total_uncompressed=1048576)
    with pytest.raises(UnslothRemoteError) as excinfo:
        detect_mime_bytes(archive, settings=total_settings)
    assert excinfo.value.code == "media_quarantined"


def test_sanitize_filename_rules():
    assert sanitize_filename(None) is None
    assert sanitize_filename("") is None
    assert sanitize_filename("...") is None
    assert sanitize_filename("  . . ") is None

    traversal = sanitize_filename("../../etc/passwd")
    assert traversal is not None
    assert "/" not in traversal and "\\" not in traversal
    assert ".." not in traversal

    reserved = sanitize_filename("CON.txt")
    assert reserved is not None and not reserved.upper().startswith("CON.")
    assert sanitize_filename("aux") == "_aux"
    assert sanitize_filename("COM1.log") == "_COM1.log"

    trailing = sanitize_filename("report. . ")
    assert trailing == "report"

    bidi = sanitize_filename("invoice\u202egnp.exe")
    assert bidi is not None
    assert "\u202e" not in bidi

    nul_and_control = sanitize_filename("bad\x00name\x07.txt")
    assert nul_and_control is not None
    assert "\x00" not in nul_and_control and "\x07" not in nul_and_control

    ads = sanitize_filename("file.txt:evil")
    assert ads is not None and ":" not in ads

    long_name = sanitize_filename("a" * 300 + ".txt")
    assert long_name is not None and len(long_name) <= MAX_FILENAME_CHARS


def test_mime_helpers_and_allowlists():
    for mime in (
        "image/png",
        "application/pdf",
        "text/plain",
        "application/json",
        "audio/ogg",
        "video/mp4",
        "application/zip",
    ):
        assert validate_egress_mime(mime)
        assert mime in EGRESS_ALLOWED_MIME
        assert extension_for_mime(mime)
        assert kind_for_mime(mime) is not MediaKind.other
    assert not validate_egress_mime("application/octet-stream")
    assert not validate_egress_mime("text/html")
    assert not validate_egress_mime("image/svg+xml")
    with pytest.raises(ValueError):
        extension_for_mime("application/octet-stream")
    # No duplicate entries in the deny set (sanity on the frozen table).
    assert isinstance(validators.DENIED_EXTENSIONS, frozenset)
    assert "exe" in validators.DENIED_EXTENSIONS
