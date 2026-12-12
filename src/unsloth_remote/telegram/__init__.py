"""Telegram transport (``src/unsloth_remote/telegram/``, phase 3).

The package owns the human channel and nothing else: long polling, the allowlist gate,
update deduplication, the command surface and — in later tasks — inline cards,
callbacks, the outbound sender and file upload. It never reaches into Studio, media or
the MCP gateway directly; those arrive through injected ports (``docs/INTERFACES.md``
§4.1.2, §4.2.6).

Phase 3 ships exactly:

* :class:`~.bot.TelegramBot` — build, start, gate, stop, error handler;
* :class:`~.access.AccessPolicy` / :class:`~.access.RefusalThrottle` — allowlist and
  one-refusal-per-window rule;
* :class:`~.dedupe.UpdateDeduper` — bounded TTL cache of ``update_id``;
* :class:`~.tasks.HandlerTasks` — in-flight handler tracking for shutdown;
* :class:`~.registry.CommandRegistry` / :class:`~.registry.CommandSpec` — the command
  table whose entries are rendered by ``/help`` and registered as handlers;
* ``/start``, ``/help``, ``/status``, ``/settings`` and the fixed unknown-command hint
  in :mod:`.commands`.
"""

from __future__ import annotations

from .access import AccessDecision, AccessPolicy, RefusalThrottle
from .bot import (
    ALLOWED_UPDATES,
    POLL_BOOTSTRAP_RETRIES,
    BotState,
    TelegramBot,
    build_application,
    error_code_for,
)
from .commands import (
    REFUSAL_TEXT,
    START_TEXT,
    UNKNOWN_COMMAND_TEXT,
    HealthProbe,
    reply,
    settings_text,
    status_text,
)
from .dedupe import UpdateDeduper
from .registry import CommandRegistry, CommandSpec
from .tasks import HandlerTasks

__all__ = [
    "ALLOWED_UPDATES",
    "POLL_BOOTSTRAP_RETRIES",
    "REFUSAL_TEXT",
    "START_TEXT",
    "UNKNOWN_COMMAND_TEXT",
    "AccessDecision",
    "AccessPolicy",
    "BotState",
    "CommandRegistry",
    "CommandSpec",
    "HandlerTasks",
    "HealthProbe",
    "RefusalThrottle",
    "TelegramBot",
    "UpdateDeduper",
    "build_application",
    "error_code_for",
    "reply",
    "settings_text",
    "status_text",
]
