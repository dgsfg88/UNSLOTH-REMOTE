"""Media foundation: storage, validation and ``send_file`` artifact egress.

P5-1/P5-3/P5-8 implement the media foundation only. Image/audio/video
processing, transcription and vision remain P5-4..P5-7; nothing here claims
those capabilities.

Public surface:

* :class:`~unsloth_remote.media.store.FileMediaStore` — ``MediaStore`` over
  ``media.root`` + the ``media_files`` repository.
* :class:`~unsloth_remote.media.egress.MediaArtifactEgress` —
  ``ArtifactEgressPort`` over the store and an injected uploader.
* :mod:`unsloth_remote.media.validators` — magic-byte MIME, size caps, filename
  sanitisation and central-directory-only ZIP safety.
* :mod:`unsloth_remote.media.storage` — layout, atomic writes, containment and
  hashing primitives.
* :class:`~unsloth_remote.media.workspace.WorkspaceFileIngress` — safe
  workspace-root resolver/ingest helper for the future ``send_workspace_file``
  tool (P5-10).
"""

from __future__ import annotations

from unsloth_remote.media.audit import MediaAuditHook, emit_media_audit
from unsloth_remote.media.egress import (
    TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES,
    MediaArtifactEgress,
)
from unsloth_remote.media.store import FileMediaStore, OpenEgressHandle
from unsloth_remote.media.validators import (
    ALLOWED_INGEST_MIME,
    DENIED_EXTENSIONS,
    EGRESS_ALLOWED_MIME,
    MAX_FILENAME_CHARS,
    ZIP_MAX_ENTRY_UNCOMPRESSED,
    DetectedType,
    ZipInspection,
    detect_media_type,
    detect_mime_bytes,
    extension_for_mime,
    inspect_zip,
    is_denied_extension,
    kind_for_mime,
    sanitize_filename,
    validate_egress_mime,
)
from unsloth_remote.media.workspace import WorkspaceFileIngress

__all__ = [
    "ALLOWED_INGEST_MIME",
    "DENIED_EXTENSIONS",
    "EGRESS_ALLOWED_MIME",
    "MAX_FILENAME_CHARS",
    "TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES",
    "ZIP_MAX_ENTRY_UNCOMPRESSED",
    "DetectedType",
    "FileMediaStore",
    "MediaArtifactEgress",
    "MediaAuditHook",
    "OpenEgressHandle",
    "WorkspaceFileIngress",
    "ZipInspection",
    "detect_media_type",
    "detect_mime_bytes",
    "emit_media_audit",
    "extension_for_mime",
    "inspect_zip",
    "is_denied_extension",
    "kind_for_mime",
    "sanitize_filename",
    "validate_egress_mime",
]
