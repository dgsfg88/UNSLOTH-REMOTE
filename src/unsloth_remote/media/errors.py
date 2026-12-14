"""Media-layer errors built from the shared §4.4.2 taxonomy.

Every helper returns an :class:`~unsloth_remote.errors.UnslothRemoteError` with a
frozen code. Messages are short internal descriptions: they never contain a
user filename, a file path, file bytes or a caption (MC-03, MC-10, §3.16).
Owner/model-facing wording always comes from ``errors.py``.
"""

from __future__ import annotations

from unsloth_remote.errors import UnslothRemoteError

__all__ = [
    "artifact_checksum_mismatch",
    "artifact_missing",
    "artifact_not_ready",
    "artifact_too_large",
    "invalid_artifact_id",
    "media_disk_full",
    "media_quarantined",
    "media_quota_exceeded",
    "media_too_large",
    "media_type_rejected",
    "workspace_path_ambiguous",
    "workspace_path_not_found",
    "workspace_path_not_regular",
    "workspace_path_outside_root",
    "workspace_path_symlink",
    "workspace_root_not_configured",
]


def media_too_large(size: int, limit: int) -> UnslothRemoteError:
    """Build ``media_too_large`` with the observed size and the configured cap."""
    return UnslothRemoteError(
        "media_too_large",
        message="file exceeds the configured media size limit",
        context={"size": str(size), "limit": str(limit)},
    )


def media_type_rejected(message: str = "media type is not accepted") -> UnslothRemoteError:
    """Build the terminal ``media_type_rejected`` error (never echoes a filename)."""
    return UnslothRemoteError("media_type_rejected", message=message)


def media_quarantined(message: str = "media failed validation") -> UnslothRemoteError:
    """Build the terminal ``media_quarantined`` error for a rejected container."""
    return UnslothRemoteError("media_quarantined", message=message)


def media_quota_exceeded() -> UnslothRemoteError:
    """Build the retryable ``media_quota_exceeded`` error."""
    return UnslothRemoteError("media_quota_exceeded", message="media store quota would be exceeded")


def media_disk_full(message: str = "media storage could not be written") -> UnslothRemoteError:
    """Build the retryable ``media_disk_full`` error."""
    return UnslothRemoteError("media_disk_full", message=message)


def artifact_missing() -> UnslothRemoteError:
    """Build ``artifact_missing`` for an unknown, foreign or unusable artifact."""
    return UnslothRemoteError("artifact_missing", message="artifact is not available")


def artifact_not_ready(retry_after_s: int = 2) -> UnslothRemoteError:
    """Build the retryable ``artifact_not_ready`` error."""
    return UnslothRemoteError(
        "artifact_not_ready",
        message="artifact is still ingesting",
        retry_after_s=retry_after_s,
    )


def artifact_too_large(size: int, limit: int) -> UnslothRemoteError:
    """Build ``artifact_too_large`` with both numbers for the owner sentence."""
    return UnslothRemoteError(
        "artifact_too_large",
        message="artifact exceeds the egress size limit",
        context={"size": str(size), "limit": str(limit)},
    )


def artifact_checksum_mismatch() -> UnslothRemoteError:
    """Build ``artifact_checksum_mismatch`` when bytes disagree with stored metadata."""
    return UnslothRemoteError(
        "artifact_checksum_mismatch", message="stored artifact failed its integrity check"
    )


def invalid_artifact_id() -> UnslothRemoteError:
    """Build ``invalid_argument`` for an artifact id failing the §3.6.2 schema."""
    return UnslothRemoteError(
        "invalid_argument",
        message="artifact_id does not match the frozen schema",
        field="artifact_id",
        context={"constraint": "must be an art_ identifier"},
    )


def workspace_root_not_configured() -> UnslothRemoteError:
    """Build the terminal ``workspace_root_not_configured`` error (P5-10)."""
    return UnslothRemoteError(
        "workspace_root_not_configured",
        message="no workspace roots are configured",
    )


def workspace_path_not_found() -> UnslothRemoteError:
    """Build the terminal ``workspace_path_not_found`` error (never echoes a path)."""
    return UnslothRemoteError(
        "workspace_path_not_found",
        message="workspace file is missing or unreadable",
    )


def workspace_path_outside_root() -> UnslothRemoteError:
    """Build the terminal ``workspace_path_outside_root`` error (never echoes a path)."""
    return UnslothRemoteError(
        "workspace_path_outside_root",
        message="workspace path is outside the configured roots or not permitted",
    )


def workspace_path_ambiguous() -> UnslothRemoteError:
    """Build the terminal ``workspace_path_ambiguous`` error for relative multi-root paths."""
    return UnslothRemoteError(
        "workspace_path_ambiguous",
        message="relative workspace path needs exactly one configured root",
    )


def workspace_path_not_regular() -> UnslothRemoteError:
    """Build the terminal ``workspace_path_not_regular`` error (directory/device/hardlink)."""
    return UnslothRemoteError(
        "workspace_path_not_regular",
        message="workspace path is not a single-link regular file",
    )


def workspace_path_symlink() -> UnslothRemoteError:
    """Build the terminal ``workspace_path_symlink`` error for a symlink/junction/reparse point."""
    return UnslothRemoteError(
        "workspace_path_symlink",
        message="workspace path traverses or names a symlink, junction or reparse point",
    )
