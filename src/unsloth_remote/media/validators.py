"""Media validation: magic-byte MIME detection, filename sanitisation, ZIP safety.

Implements ``docs/SECURITY.md`` §8 (MC-01…MC-09, MC-15, MC-20) with the Python
standard library only. No external ``python-magic`` style dependency is used
(MC-02 prefers a small signature table).

Rules encoded here:

* **Magic bytes are authoritative** (MC-02). Extension and Telegram's declared
  MIME are untrusted metadata and never decide acceptance. A wrong extension on
  a valid file is recorded as ``declared_mime`` and ignored; a refused content
  signature is rejected even when it arrives named ``.png``.
* **Unknown and ambiguous content is refused** (``media_type_rejected``), never
  accepted as ``application/octet-stream``.
* **ZIP/OOXML central-directory inspection only** (MC-08): ``zipfile`` is used to
  read :class:`zipfile.ZipInfo` metadata and nothing is ever extracted or
  inflated. Entry count, total/per-entry uncompressed size, compression ratio,
  nesting, traversal names, encryption and symlink/special attributes are
  checked before any content is touched.
* **Text** is validated as UTF-8, size-capped by ``media.max_text_bytes`` and
  rejected when it looks like HTML or SVG (active content, MC-03). JSON is
  detected by a parse of the capped bytes. Markdown and CSV are accepted as
  UTF-8 text and detected as ``text/plain``; no extension is consulted.
* **No execution** (MC-09): this module performs no subprocess, shell, eval,
  import or dynamic loading of input bytes.
"""

from __future__ import annotations

import io
import json
import re
import stat
import unicodedata
import zipfile
from dataclasses import dataclass
from typing import BinaryIO, Final

from unsloth_remote.config import MediaSettings
from unsloth_remote.media.errors import (
    media_quarantined,
    media_too_large,
    media_type_rejected,
)
from unsloth_remote.ports import MediaKind

__all__ = [
    "ALLOWED_INGEST_MIME",
    "DENIED_EXTENSIONS",
    "EGRESS_ALLOWED_MIME",
    "MAX_FILENAME_CHARS",
    "ZIP_MAX_ENTRY_UNCOMPRESSED",
    "DetectedType",
    "ZipInspection",
    "detect_media_type",
    "detect_mime_bytes",
    "extension_for_mime",
    "inspect_zip",
    "is_denied_extension",
    "kind_for_mime",
    "sanitize_filename",
    "validate_egress_mime",
]

#: Maximum length of the sanitised display name (MC-04).
MAX_FILENAME_CHARS: Final[int] = 120

#: MC-08: per-entry declared uncompressed ceiling (50 MiB). No settings key
#: exists for this single-number cap; it is fixed by the security control.
ZIP_MAX_ENTRY_UNCOMPRESSED: Final[int] = 50 * 1024 * 1024

#: Bytes inspected for magic bytes (MC-02).
_SNIFF_BYTES: Final[int] = 4096

#: MC-03 ingest/egress allowlist of detected MIME types.
ALLOWED_INGEST_MIME: Final[frozenset[str]] = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/webp",
        "image/gif",
        "application/pdf",
        "text/plain",
        "text/markdown",
        "text/csv",
        "application/json",
        "audio/ogg",
        "audio/mpeg",
        "audio/wav",
        "video/mp4",
        "application/zip",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
)

#: MC-12 egress uses the same allowlist: nothing we refuse on ingest is ever sent.
EGRESS_ALLOWED_MIME: Final[frozenset[str]] = ALLOWED_INGEST_MIME

#: MC-03 refused filename extensions (belt alongside magic-byte detection).
DENIED_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {
        "exe",
        "dll",
        "com",
        "bat",
        "cmd",
        "ps1",
        "psm1",
        "sh",
        "bash",
        "zsh",
        "js",
        "mjs",
        "cjs",
        "vbs",
        "vbe",
        "jse",
        "wsf",
        "wsh",
        "scr",
        "lnk",
        "jar",
        "msi",
        "msp",
        "hta",
        "reg",
        "pif",
        "msc",
        "cpl",
        "inf",
        "py",
        "pyw",
        "pl",
        "rb",
        "php",
    }
)

_MIME_EXTENSIONS: Final[dict[str, str]] = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "application/pdf": "pdf",
    "text/plain": "txt",
    "text/markdown": "md",
    "text/csv": "csv",
    "application/json": "json",
    "audio/ogg": "ogg",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "video/mp4": "mp4",
    "application/zip": "zip",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
}

#: Nested archive extensions rejected by the MC-08 nesting rule.
_NESTED_ARCHIVE_EXTENSIONS: Final[tuple[str, ...]] = (
    ".zip",
    ".jar",
    ".docx",
    ".xlsx",
    ".docm",
    ".xlsm",
    ".pptx",
    ".odt",
    ".ods",
    ".odp",
    ".rar",
    ".7z",
    ".gz",
    ".tgz",
    ".tar",
    ".bz2",
    ".xz",
)

#: Characters stripped/replaced from display names (MC-04).
_FORBIDDEN_FILENAME_CHARS: Final[re.Pattern[str]] = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f-\x9f]')

#: Unicode bidi control characters stripped from display names (MC-04).
_BIDI_CONTROLS: Final[re.Pattern[str]] = re.compile(r"[\u202a-\u202e\u2066-\u2069\u200e\u200f]")

_WHITESPACE: Final[re.Pattern[str]] = re.compile(r"\s+")

_WINDOWS_RESERVED: Final[frozenset[str]] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_DRIVE_PREFIX: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z]:")

_HTML_PREFIX: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:<!doctype\s+html|<html\b|<head\b|<script\b|<body\b)", re.IGNORECASE
)

_SVG_PREFIX: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:<svg\b|<!doctype\s+svg|<\?xml[^>]*\?>\s*<svg\b)", re.IGNORECASE
)

_TEXT_FORBIDDEN_CONTROL: Final[re.Pattern[str]] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass(frozen=True, slots=True)
class DetectedType:
    """Detection result: authoritative MIME plus the media family and extension."""

    mime: str
    kind: MediaKind
    extension: str


@dataclass(frozen=True, slots=True)
class ZipInspection:
    """Central-directory summary of a validated ZIP/OOXML container (never extracted)."""

    mime: str
    entry_count: int
    total_uncompressed: int
    names: tuple[str, ...]


def extension_for_mime(mime: str) -> str:
    """Return the generated extension for a detected MIME type.

    Args:
        mime: a detected MIME type from the allowlist.

    Returns:
        A short lower-case ASCII extension (no dot).

    Raises:
        ValueError: the MIME has no mapped extension (a programming error).
    """
    try:
        return _MIME_EXTENSIONS[mime]
    except KeyError:
        raise ValueError(f"no extension mapped for MIME {mime!r}") from None


def kind_for_mime(mime: str) -> MediaKind:
    """Map a detected MIME type to its :class:`MediaKind` family."""
    if mime.startswith("image/"):
        return MediaKind.image
    if mime.startswith("audio/"):
        return MediaKind.audio
    if mime.startswith("video/"):
        return MediaKind.video
    if (
        mime == "application/pdf"
        or mime.startswith("text/")
        or mime == "application/json"
        or mime == "application/zip"
        or mime.startswith("application/vnd.openxmlformats-officedocument.")
    ):
        return MediaKind.document
    return MediaKind.other


def validate_egress_mime(mime: str) -> bool:
    """Report whether a stored ``detected_mime`` is allowed on the egress path."""
    return mime in EGRESS_ALLOWED_MIME


def sanitize_filename(name: str | None, *, max_len: int = MAX_FILENAME_CHARS) -> str | None:
    """Produce a safe **display-only** name from untrusted input (MC-04).

    The result is metadata only and is never used to build a filesystem path.
    Rules: NFC-normalise, strip bidi overrides and control/NUL characters,
    replace path separators and Windows-forbidden punctuation with ``_``,
    collapse whitespace, collapse/trim dots (including trailing dots/spaces and
    traversal sequences), normalise Windows reserved device names by prefixing
    ``_``, and cap at ``max_len`` characters.
    """
    if name is None:
        return None
    if not isinstance(name, str):
        return None
    cleaned = unicodedata.normalize("NFC", name)
    cleaned = _BIDI_CONTROLS.sub("", cleaned)
    cleaned = cleaned.replace("\x00", "")
    cleaned = _FORBIDDEN_FILENAME_CHARS.sub("_", cleaned)
    # A colon becomes "_" so alternate data streams cannot survive even as text.
    cleaned = cleaned.replace(":", "_")
    cleaned = _WHITESPACE.sub(" ", cleaned)
    # Trim leading/trailing dots and spaces, collapse dot runs ("..", "...").
    cleaned = cleaned.strip(" .")
    if not cleaned:
        return None
    cleaned = re.sub(r"\.{2,}", "_", cleaned)
    cleaned = cleaned.strip(" .")
    if not cleaned:
        return None
    # Windows reserved names are checked on the stem before the first dot.
    stem = cleaned.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED:
        cleaned = f"_{cleaned}"
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    if not cleaned:
        return None
    return cleaned


def is_denied_extension(name: str | None) -> bool:
    """Report whether a declared filename carries a refused extension (MC-03)."""
    if not name:
        return False
    leaf = name.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    if "." not in leaf:
        return False
    extension = leaf.rsplit(".", 1)[-1]
    return extension in DENIED_EXTENSIONS


def _looks_textual(prefix: bytes) -> bool:
    """Cheap pre-check: no NUL/forbidden controls and mostly printable."""
    if not prefix:
        return False
    if b"\x00" in prefix:
        return False
    sample = prefix[:1024]
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError:
        # An incomplete multibyte sequence at the cut is fine; decode the rest.
        sample = sample[:-3]
        try:
            sample.decode("utf-8")
        except UnicodeDecodeError:
            return False
    printable = sum(1 for byte in sample if byte >= 0x20 or byte in (9, 10, 13))
    return printable >= max(1, int(len(sample) * 0.9))


def _sniff_binary_mime(prefix: bytes, *, settings: MediaSettings) -> str | None:
    """Detect a binary container from its first bytes; raise for refused content."""
    if not prefix:
        return None
    if prefix.startswith(b"MZ"):
        raise media_type_rejected("executable content is not accepted")
    if prefix.startswith(b"\x7fELF"):
        raise media_type_rejected("executable content is not accepted")
    if prefix.startswith(
        (
            b"\xfe\xed\xfa\xce",
            b"\xce\xfa\xed\xfe",
            b"\xfe\xed\xfa\xcf",
            b"\xcf\xfa\xed\xfe",
            b"\xca\xfe\xba\xbe",
        )
    ):
        raise media_type_rejected("executable content is not accepted")
    if prefix.startswith(b"#!"):
        raise media_type_rejected("script content is not accepted")

    if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
        # Minimal header sanity: signature alone is not a valid PNG.
        if len(prefix) < 24 or prefix[12:16] != b"IHDR":
            raise media_quarantined("truncated or malformed PNG header")
        width = int.from_bytes(prefix[16:20], "big")
        height = int.from_bytes(prefix[20:24], "big")
        if width <= 0 or height <= 0:
            raise media_quarantined("PNG declares invalid dimensions")
        if width * height > settings.max_image_pixels:
            raise media_quarantined("PNG dimensions exceed the pixel cap")
        return "image/png"

    if prefix.startswith(b"\xff\xd8\xff"):
        if len(prefix) < 4:
            raise media_quarantined("truncated JPEG header")
        return "image/jpeg"

    if prefix[:4] == b"RIFF" and len(prefix) >= 12:
        form = prefix[8:12]
        if form == b"WEBP":
            if len(prefix) < 16 or prefix[12:16] not in (b"VP8 ", b"VP8L", b"VP8X"):
                raise media_quarantined("malformed WEBP header")
            return "image/webp"
        if form == b"WAVE":
            if len(prefix) < 12 or b"fmt " not in prefix[:_SNIFF_BYTES]:
                raise media_quarantined("malformed WAV header")
            return "audio/wav"

    if prefix.startswith((b"GIF87a", b"GIF89a")):
        if len(prefix) < 13:
            raise media_quarantined("truncated GIF header")
        width = int.from_bytes(prefix[6:8], "little")
        height = int.from_bytes(prefix[8:10], "little")
        if width <= 0 or height <= 0:
            raise media_quarantined("GIF declares invalid dimensions")
        if width * height > settings.max_image_pixels:
            raise media_quarantined("GIF dimensions exceed the pixel cap")
        return "image/gif"

    if prefix.startswith(b"%PDF-"):
        if len(prefix) < 8 or not prefix[5:6].isdigit():
            raise media_quarantined("malformed PDF header")
        return "application/pdf"

    if prefix.startswith(b"OggS"):
        if len(prefix) < 27 or prefix[4] != 0:
            raise media_quarantined("malformed Ogg header")
        probe = prefix.lower()
        if b"theora" in probe or b"\x80theora" in probe:
            raise media_type_rejected("Ogg video is not accepted")
        return "audio/ogg"

    if prefix.startswith(b"ID3"):
        return "audio/mpeg"
    if len(prefix) >= 2 and prefix[0] == 0xFF and (prefix[1] & 0xE0) == 0xE0:
        if (prefix[1] & 0x18) != 0x08 and (prefix[1] & 0x06) != 0:
            return "audio/mpeg"

    if len(prefix) >= 12 and prefix[4:8] == b"ftyp":
        box_size = int.from_bytes(prefix[0:4], "big")
        if box_size != 0 and box_size < 8:
            raise media_quarantined("malformed MP4 ftyp box")
        return "video/mp4"

    if prefix.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "application/zip"

    return None


def _read_all_capped(stream: BinaryIO, limit: int) -> bytes:
    """Read at most ``limit + 1`` bytes from the start of ``stream``."""
    stream.seek(0)
    data = stream.read(limit + 1)
    return bytes(data)


def _sniff_text(data: bytes, *, settings: MediaSettings) -> str:
    """Classify validated UTF-8 bytes as JSON or plain text; refuse active content."""
    if len(data) > settings.max_text_bytes:
        raise media_too_large(len(data), settings.max_text_bytes)
    if b"\x00" in data:
        raise media_type_rejected("binary content is not accepted")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise media_type_rejected("content is not valid UTF-8 text") from None
    if text.startswith("\ufeff"):
        text = text[1:]
    if _TEXT_FORBIDDEN_CONTROL.search(text):
        raise media_type_rejected("text contains control characters")
    head = text[:4096]
    if _HTML_PREFIX.match(head):
        raise media_type_rejected("HTML content is not accepted")
    if _SVG_PREFIX.match(head):
        raise media_type_rejected("SVG content is not accepted")
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            json.loads(stripped)
        except (ValueError, TypeError):
            return "text/plain"
        return "application/json"
    return "text/plain"


def inspect_zip(stream: BinaryIO, *, settings: MediaSettings) -> ZipInspection:
    """Inspect a ZIP/OOXML container from its central directory only (MC-08).

    Nothing is extracted, inflated or written; ``zipfile`` is used solely to
    read :class:`zipfile.ZipInfo` records. Any safety violation raises
    ``media_quarantined``.
    """
    stream.seek(0)
    try:
        with zipfile.ZipFile(stream, mode="r") as archive:
            infos = archive.infolist()
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, ValueError):
        raise media_quarantined("ZIP central directory is missing or malformed") from None

    if len(infos) > settings.zip_max_entries:
        raise media_quarantined("ZIP entry count exceeds the configured limit")

    total_uncompressed = 0
    names: list[str] = []
    for info in infos:
        raw_name = getattr(info, "orig_filename", info.filename)
        name = info.filename
        if not isinstance(name, str) or not name:
            raise media_quarantined("ZIP entry has an empty name")
        if raw_name != name:
            raise media_quarantined("ZIP entry name is not representable")
        if "\x00" in name:
            raise media_quarantined("ZIP entry name contains NUL")
        if "\\" in name:
            raise media_quarantined("ZIP entry name contains a backslash")
        if name.startswith("/"):
            raise media_quarantined("ZIP entry name is absolute")
        if _DRIVE_PREFIX.match(name) or ":" in name:
            raise media_quarantined("ZIP entry name contains a drive or stream separator")
        if "//" in name:
            raise media_quarantined("ZIP entry name contains an empty path component")
        components = name.rstrip("/").split("/")
        if any(part in ("", ".", "..") for part in components):
            raise media_quarantined("ZIP entry name contains a traversal component")

        if info.flag_bits & 0x1:
            raise media_quarantined("encrypted ZIP entries are not accepted")
        if info.flag_bits & 0x40:
            raise media_quarantined("strong-encrypted ZIP entries are not accepted")

        unix_mode = (info.external_attr >> 16) & 0xFFFF
        file_type = stat.S_IFMT(unix_mode) if unix_mode else 0
        if file_type in (
            stat.S_IFLNK,
            stat.S_IFCHR,
            stat.S_IFBLK,
            stat.S_IFIFO,
            stat.S_IFSOCK,
        ):
            raise media_quarantined("ZIP entry is a symlink or special file")
        if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise media_quarantined("ZIP entry has an unsupported file type")
        is_dir = name.endswith("/")
        if is_dir and file_type == stat.S_IFREG:
            raise media_quarantined("ZIP directory entry contradicts its attributes")
        if not is_dir and file_type == stat.S_IFDIR:
            raise media_quarantined("ZIP file entry contradicts its attributes")

        file_size = int(info.file_size)
        compress_size = int(info.compress_size)
        if file_size < 0 or compress_size < 0:
            raise media_quarantined("ZIP entry declares a negative size")
        if is_dir:
            if file_size != 0:
                raise media_quarantined("ZIP directory entry declares data")
            names.append(name)
            continue
        if file_size > ZIP_MAX_ENTRY_UNCOMPRESSED:
            raise media_quarantined("ZIP entry exceeds the per-entry uncompressed limit")
        if file_size > 0:
            if compress_size == 0:
                raise media_quarantined("ZIP entry declares data with no compressed bytes")
            if file_size / compress_size > settings.zip_max_ratio:
                raise media_quarantined("ZIP entry compression ratio exceeds the limit")
        total_uncompressed += file_size
        if total_uncompressed > settings.zip_max_total_uncompressed:
            raise media_quarantined("ZIP total uncompressed size exceeds the limit")

        lowered = name.lower()
        if any(lowered.endswith(ext) for ext in _NESTED_ARCHIVE_EXTENSIONS):
            raise media_quarantined("nested archive entries are not accepted")
        leaf = lowered.rsplit("/", 1)[-1]
        if lowered == "meta-inf/manifest.mf":
            raise media_type_rejected("JAR content is not accepted")
        if leaf == "vbaproject.bin":
            raise media_type_rejected("macro-enabled documents are not accepted")
        names.append(name)

    lowered_names = {entry.lower() for entry in names}
    mime = "application/zip"
    if "[content_types].xml" in lowered_names:
        if "word/document.xml" in lowered_names:
            mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        elif "xl/workbook.xml" in lowered_names:
            mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return ZipInspection(
        mime=mime,
        entry_count=len(infos),
        total_uncompressed=total_uncompressed,
        names=tuple(names),
    )


def detect_media_type(
    stream: BinaryIO,
    *,
    size_bytes: int,
    settings: MediaSettings,
    declared_name: str | None = None,
    size_limit: int | None = None,
) -> DetectedType:
    """Detect the authoritative MIME type of a seekable staged file (MC-02).

    Args:
        stream: seekable binary stream positioned anywhere; it is reset to 0.
        size_bytes: exact byte length already measured while streaming.
        settings: the media settings snapshot (caps and ZIP limits).
        declared_name: untrusted original filename, used only for the MC-03
            refused-extension belt (never for MIME detection).
        size_limit: hard cap for this direction; defaults to
            ``settings.max_download_bytes``.

    Returns:
        A :class:`DetectedType` with an allowlisted MIME type.

    Raises:
        UnslothRemoteError: ``media_too_large`` for an over-cap file,
            ``media_type_rejected`` for refused/unknown content and
            ``media_quarantined`` for a corrupt or unsafe container.
    """
    limit = settings.max_download_bytes if size_limit is None else int(size_limit)
    if size_bytes <= 0:
        raise media_type_rejected("empty files are not accepted")
    if size_bytes > limit:
        raise media_too_large(size_bytes, limit)
    if is_denied_extension(declared_name):
        raise media_type_rejected("declared file extension is not accepted")

    stream.seek(0)
    prefix = bytes(stream.read(_SNIFF_BYTES))
    if not prefix:
        raise media_type_rejected("empty files are not accepted")

    binary = _sniff_binary_mime(prefix, settings=settings)
    if binary == "application/zip":
        inspection = inspect_zip(stream, settings=settings)
        mime = inspection.mime
        return DetectedType(mime=mime, kind=kind_for_mime(mime), extension=extension_for_mime(mime))
    if binary is not None:
        if binary == "application/pdf":
            stream.seek(max(0, size_bytes - 2048))
            tail = bytes(stream.read(2048))
            if b"%%EOF" not in tail:
                raise media_quarantined("PDF is truncated (no %%EOF)")
        return DetectedType(
            mime=binary, kind=kind_for_mime(binary), extension=extension_for_mime(binary)
        )

    if not _looks_textual(prefix):
        raise media_type_rejected("unknown file signature is not accepted")
    if size_bytes > settings.max_text_bytes:
        raise media_too_large(size_bytes, settings.max_text_bytes)
    data = _read_all_capped(stream, settings.max_text_bytes)
    if len(data) != size_bytes:
        raise media_quarantined("staged file length changed during validation")
    text_mime = _sniff_text(data, settings=settings)
    return DetectedType(
        mime=text_mime, kind=kind_for_mime(text_mime), extension=extension_for_mime(text_mime)
    )


def detect_mime_bytes(
    data: bytes,
    *,
    settings: MediaSettings,
    declared_name: str | None = None,
    size_limit: int | None = None,
) -> DetectedType:
    """Convenience wrapper around :func:`detect_media_type` for in-memory tests."""
    return detect_media_type(
        io.BytesIO(data),
        size_bytes=len(data),
        settings=settings,
        declared_name=declared_name,
        size_limit=size_limit,
    )
