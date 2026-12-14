"""Programmatic, inert media fixtures for the media test suites (MC-20).

No binary files are checked into the repository: every image/PDF/ZIP/WAV/MP4 is
built in memory from tiny synthetic bytes and is deliberately corrupt or
oversized only where the test name says so. No real credentials or malware.
"""

from __future__ import annotations

import binascii
import io
import struct
import zipfile
import zlib
from collections.abc import Mapping
from typing import Any


def png_chunk(kind: bytes, payload: bytes) -> bytes:
    """Build one PNG chunk with a valid CRC."""
    crc = binascii.crc32(kind + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)


def tiny_png() -> bytes:
    """A valid 1x1 RGB PNG."""
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00")
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", idat)
        + png_chunk(b"IEND", b"")
    )


def png_with_dimensions(width: int, height: int) -> bytes:
    """A PNG signature + IHDR declaring arbitrary dimensions (decompression bomb)."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", ihdr) + png_chunk(b"IEND", b"")


def corrupt_png() -> bytes:
    """PNG signature followed by garbage and a broken IHDR chunk."""
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x00JUNK" + b"\x00" * 64


def tiny_jpeg() -> bytes:
    """A minimal JPEG SOI/APP0/EOI byte sequence."""
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


def tiny_gif() -> bytes:
    """A minimal 1x1 GIF89a (header + logical screen descriptor + trailer)."""
    return b"GIF89a" + b"\x01\x00\x01\x00\x80\x00\x00" + b"\x00\x00\x00\xff\xff\xff" + b";"


def tiny_webp() -> bytes:
    """A minimal RIFF/WEBP container with a tiny VP8L chunk marker."""
    payload = b"VP8L" + struct.pack("<I", 5) + b"\x2f\x00\x00\x00\x00"
    riff_size = 4 + len(payload)
    return b"RIFF" + struct.pack("<I", riff_size) + b"WEBP" + payload


def tiny_pdf() -> bytes:
    """A minimal valid PDF skeleton ending with %%EOF."""
    return b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<<>>\n%%EOF\n"


def corrupt_pdf() -> bytes:
    """PDF magic with no %%EOF trailer."""
    return b"%PDF-1.4\nthis file is truncated"


def tiny_wav() -> bytes:
    """A 44-byte PCM WAV with one silent 8-bit mono sample."""
    rate = 8000
    data = b"\x80"
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(data),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        rate,
        rate,
        1,
        8,
        b"data",
        len(data),
    )
    return header + data


def tiny_mp4() -> bytes:
    """A minimal ISO-BMFF ftyp box (video/mp4 magic bytes)."""
    box = struct.pack(">I", 20) + b"ftyp" + b"isom" + struct.pack(">I", 0) + b"isom"
    return box


def tiny_ogg() -> bytes:
    """A minimal Ogg page header (audio/ogg magic bytes)."""
    return b"OggS" + b"\x00" + b"\x00" * 22


def text_bytes(text: str = "hello world\n") -> bytes:
    """UTF-8 plain text fixture."""
    return text.encode("utf-8")


def json_bytes(value: Any = None) -> bytes:
    """UTF-8 JSON fixture."""
    import json

    if value is None:
        value = {"ok": True, "items": [1, 2, 3]}
    return json.dumps(value).encode("utf-8")


def wrong_magic_binary() -> bytes:
    """Unknown binary bytes (NUL-filled) that must be refused."""
    return b"\x00\x01\x02\x03garbage-binary-bytes\x00\xff"


def pe_magic() -> bytes:
    """MZ/PE executable header."""
    return b"MZ" + b"\x90\x00" + b"\x00" * 64


def elf_magic() -> bytes:
    """ELF executable header."""
    return b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 56


def shebang_script() -> bytes:
    """Unix shebang script header."""
    return b"#!/bin/sh\necho hi\n"


def html_bytes() -> bytes:
    """HTML active content."""
    return b"<!DOCTYPE html><html><body><script>alert(1)</script></body></html>"


def svg_bytes() -> bytes:
    """SVG active content."""
    return b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"></svg>'


def make_zip(
    entries: Mapping[str, bytes],
    *,
    compression: int = zipfile.ZIP_DEFLATED,
) -> bytes:
    """Build a ZIP in memory with deterministic metadata."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        for name, data in entries.items():
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = compression
            if name.endswith("/"):
                info.external_attr = 0o040755 << 16
            else:
                info.external_attr = 0o100600 << 16
            archive.writestr(info, data)
    return buffer.getvalue()


def tiny_zip() -> bytes:
    """A simple two-entry ZIP."""
    return make_zip({"notes.txt": b"hello zip\n", "data/inner.json": b'{"a": 1}'})


def zip_with_entry_name(name: str) -> bytes:
    """A ZIP whose single entry has the supplied (possibly hostile) name."""
    return make_zip({name: b"payload"})


def zip_docx() -> bytes:
    """A minimal OOXML docx container (ZIP with word/document.xml)."""
    return make_zip(
        {
            "[Content_Types].xml": b"<Types/>",
            "word/document.xml": b"<w:document/>",
        }
    )


def zip_xlsx() -> bytes:
    """A minimal OOXML xlsx container (ZIP with xl/workbook.xml)."""
    return make_zip(
        {
            "[Content_Types].xml": b"<Types/>",
            "xl/workbook.xml": b"<workbook/>",
        }
    )


def zip_jar() -> bytes:
    """A ZIP containing a JAR manifest (refused)."""
    return make_zip(
        {
            "META-INF/MANIFEST.MF": b"Manifest-Version: 1.0\n",
            "Main.class": b"\xca\xfe\xba\xbe",
        }
    )


def zip_macro() -> bytes:
    """An OOXML ZIP containing a VBA macro project (refused)."""
    return make_zip(
        {
            "[Content_Types].xml": b"<Types/>",
            "word/document.xml": b"<w:document/>",
            "word/vbaProject.bin": b"macro",
        }
    )


def zip_symlink() -> bytes:
    """A ZIP entry carrying Unix symlink attributes."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        info = zipfile.ZipInfo("link.txt", date_time=(2026, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = 0o120777 << 16
        archive.writestr(info, b"/etc/passwd")
    return buffer.getvalue()


def zip_ratio_bomb() -> bytes:
    """A ZIP entry whose compression ratio far exceeds 100:1."""
    return make_zip({"zeros.bin": b"\x00" * 200_000})


def zip_nested_archive() -> bytes:
    """A ZIP containing a nested .zip entry (MC-08 nesting rule)."""
    return make_zip({"inner.zip": tiny_zip()})


def zip_encrypted_flag() -> bytes:
    """A ZIP whose first central-directory entry has the encrypted flag set."""
    return patch_first_central_entry(tiny_zip(), flag_bits=0x1)


def zip_lied_uncompressed_size(size: int = 51 * 1024 * 1024) -> bytes:
    """A ZIP whose central directory lies about one entry's uncompressed size."""
    return patch_first_central_entry(tiny_zip(), uncompressed_size=size)


def corrupt_zip() -> bytes:
    """ZIP magic followed by garbage with no central directory."""
    return b"PK\x03\x04" + b"\x00" * 12


def patch_first_central_entry(
    archive: bytes,
    *,
    flag_bits: int | None = None,
    uncompressed_size: int | None = None,
    compressed_size: int | None = None,
) -> bytes:
    """Patch fields of the first central-directory entry (test-only helper)."""
    signature = b"PK\x01\x02"
    data = bytearray(archive)
    offset = data.find(signature)
    if offset < 0:
        raise ValueError("no central directory entry found")
    if flag_bits is not None:
        struct.pack_into("<H", data, offset + 8, flag_bits)
    if compressed_size is not None:
        struct.pack_into("<I", data, offset + 20, compressed_size)
    if uncompressed_size is not None:
        struct.pack_into("<I", data, offset + 24, uncompressed_size)
    return bytes(data)
