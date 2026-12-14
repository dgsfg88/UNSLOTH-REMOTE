"""Optional injected audit hook for media events (task P8-2-B1c-M).

The media layer never writes :class:`~unsloth_remote.ports.AuditRecord` rows or
touches SQLite audit tables directly. Instead :class:`FileMediaStore` and
:class:`~unsloth_remote.media.egress.MediaArtifactEgress` accept an optional
synchronous hook::

    MediaAuditHook = Callable[[str, Mapping[str, Any]], None]

The composition root (or a test) supplies the hook; it receives a stable dotted
event name and a mapping of ids, enums and digests only. No filesystem path,
original filename, caption, message body or file bytes are ever passed, and the
hook itself is called through :func:`emit_media_audit`, which:

* swallows ordinary hook failures so an audit sink can never break ingest,
  sweep or send;
* lets :class:`asyncio.CancelledError` propagate (cancellation is never
  swallowed by media code);
* logs only the event name and error class on failure — never a field value.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any, Final, TypeAlias

__all__ = ["MediaAuditHook", "emit_media_audit"]

_LOG: Final[logging.Logger] = logging.getLogger(__name__)

#: Synchronous audit hook: ``(event, fields) -> None``. ``fields`` contains only
#: ids, enums/digests and numeric counts; it never contains a path, filename,
#: caption, body or raw bytes.
MediaAuditHook: TypeAlias = Callable[[str, Mapping[str, Any]], None]


def emit_media_audit(hook: MediaAuditHook | None, event: str, fields: Mapping[str, Any]) -> None:
    """Invoke ``hook(event, fields)`` when present; never fail the media operation.

    Args:
        hook: optional injected audit hook; ``None`` is a no-op.
        event: stable dotted event name (``media.ingested``, ``media.swept``,
            ``media.egress.delivered``, …).
        fields: ids/enums/digests/counts only.

    Failure modes:
        An ordinary exception raised by the hook is logged as
        ``media.audit_hook_failed`` with the event name and error class only and
        swallowed. :class:`asyncio.CancelledError` (a ``BaseException``) is not
        caught and propagates to the caller.
    """
    if hook is None:
        return
    try:
        hook(event, fields)
    except Exception as exc:  # noqa: BLE001 - a failing audit hook must not break media
        _LOG.warning(
            "media.audit_hook_failed",
            extra={"event": event, "error_class": type(exc).__name__},
        )
