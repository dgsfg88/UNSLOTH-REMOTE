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
  in :mod:`.commands`;
* ``/chat`` in :mod:`.chat`, registered only when a Studio chat client and a session
  store are injected — the phone-chat turn of P3-4a.
"""

from __future__ import annotations

from .access import AccessDecision, AccessPolicy, RefusalThrottle
from .approval_ports import ApprovalDecider, CardLookup, QuestionAsker
from .audit import AuditHook
from .bot import (
    ALLOWED_UPDATES,
    ALLOWED_UPDATES_WITH_CALLBACKS,
    POLL_BOOTSTRAP_RETRIES,
    BotState,
    TelegramBot,
    build_application,
    error_code_for,
)
from .callbacks import (
    ParsedCallback,
    make_callback_handler,
    make_question_reply_handler,
    parse_callback_data,
    sanitize_answer_text,
)
from .cards import CardTracker, TelegramCardSender
from .chat import (
    CHAT_DESCRIPTION,
    CHAT_USAGE_TEXT,
    DEFAULT_PERSONA_SLUG,
    EMPTY_ANSWER_TEXT,
    ERROR_TEXTS,
    ChatLimits,
    context_messages,
    make_chat_handler,
    resolve_model_id,
    split_text,
)
from .commands import (
    APPROVE_DESCRIPTION,
    REFUSAL_TEXT,
    REJECT_DESCRIPTION,
    START_TEXT,
    UNKNOWN_COMMAND_TEXT,
    HealthProbe,
    make_approval_command_handler,
    reply,
    settings_text,
    status_text,
)
from .dedupe import UpdateDeduper
from .messages import (
    FLOODED_TEXT,
    RETRY_AFTER_MAX_WAIT_S,
    TELEGRAM_MAX_MESSAGE_CHARS,
    THROTTLED_TEXT,
    DeliveryResult,
    chunk_text,
    deliver,
    deliver_text,
    retry_after_seconds,
)
from .notifier import (
    STATUS_DELIVERED,
    STATUS_FAILED,
    STATUS_QUEUED,
    CachedNotification,
    NotificationDedupe,
    TelegramNotificationPort,
)
from .rate_limit import RateLimiter
from .registry import CommandRegistry, CommandSpec
from .tasks import HandlerTasks

__all__ = [
    "ALLOWED_UPDATES",
    "ALLOWED_UPDATES_WITH_CALLBACKS",
    "APPROVE_DESCRIPTION",
    "CHAT_DESCRIPTION",
    "CHAT_USAGE_TEXT",
    "DEFAULT_PERSONA_SLUG",
    "EMPTY_ANSWER_TEXT",
    "ERROR_TEXTS",
    "FLOODED_TEXT",
    "POLL_BOOTSTRAP_RETRIES",
    "REFUSAL_TEXT",
    "REJECT_DESCRIPTION",
    "RETRY_AFTER_MAX_WAIT_S",
    "START_TEXT",
    "STATUS_DELIVERED",
    "STATUS_FAILED",
    "STATUS_QUEUED",
    "TELEGRAM_MAX_MESSAGE_CHARS",
    "THROTTLED_TEXT",
    "UNKNOWN_COMMAND_TEXT",
    "AccessDecision",
    "AccessPolicy",
    "ApprovalDecider",
    "AuditHook",
    "BotState",
    "CachedNotification",
    "CardLookup",
    "CardTracker",
    "ChatLimits",
    "CommandRegistry",
    "CommandSpec",
    "DeliveryResult",
    "HandlerTasks",
    "HealthProbe",
    "NotificationDedupe",
    "ParsedCallback",
    "QuestionAsker",
    "RateLimiter",
    "RefusalThrottle",
    "TelegramBot",
    "TelegramCardSender",
    "TelegramNotificationPort",
    "UpdateDeduper",
    "build_application",
    "chunk_text",
    "context_messages",
    "deliver",
    "deliver_text",
    "error_code_for",
    "make_approval_command_handler",
    "make_callback_handler",
    "make_chat_handler",
    "make_question_reply_handler",
    "parse_callback_data",
    "reply",
    "resolve_model_id",
    "retry_after_seconds",
    "sanitize_answer_text",
    "settings_text",
    "split_text",
    "status_text",
]
