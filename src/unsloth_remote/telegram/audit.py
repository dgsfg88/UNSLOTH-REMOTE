"""The injected audit hook shared by the Telegram transport and notifier (P8-2-B1c-T).

The composition root owns the tier-1 audit sink; the Telegram package never opens
SQLite and never imports ``security``. It only calls a synchronous
``(event, fields) -> None`` hook with ids and enums. A hook failure is swallowed so
auditing can never break routing or sending; :class:`asyncio.CancelledError`
propagates unchanged.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from typing import Any, Final

from unsloth_remote.monitoring.logging import ComponentLogger, get_logger

__all__ = ["AuditHook", "emit_audit"]

#: Synchronous audit hook: one dotted event name plus a mapping of ids/enums.
AuditHook = Callable[[str, Mapping[str, Any]], None]

_LOG: Final[ComponentLogger] = get_logger("telegram")


def emit_audit(hook: AuditHook | None, event: str, fields: Mapping[str, Any]) -> None:
    """Deliver one audit event to the injected hook, swallowing hook failures.

    Args:
        hook: the optional synchronous audit hook; ``None`` is a no-op.
        event: the stable dotted event name.
        fields: ids and enums only — never message text, a user/chat id, a file
            path or a body. Copied to a plain dict so a hook cannot mutate ours.

    Returns: ``None``. Failure modes: none surfaced; every hook exception is
    swallowed (logged at DEBUG by event name only), while
    :class:`asyncio.CancelledError` propagates.
    """
    if hook is None:
        return
    try:
        hook(event, dict(fields))
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - a hook failure must never break the caller
        _LOG.debug("telegram.audit_hook_failed", audit_event=event)
