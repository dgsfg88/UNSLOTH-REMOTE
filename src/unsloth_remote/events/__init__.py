"""Typed event bus, event journal and resolution latch (§4.3, task P2-3).

``events`` is a shared foundation module (§4.1.1/§4.1.2): it may import ``config``,
``monitoring``, ``errors`` and ``ports``, and no feature module beyond that. It holds no
module-level state — the composition root (P2-5) creates one bus, one journal and one
latch and injects them.

What is here
------------

* :mod:`.types` — the 38 frozen payload dataclasses of §4.3.2 and the name registry.
  ``ports.Event`` stays the only envelope (§4.3.1 clarification v1.0b).
* :mod:`.factory` — :class:`EventFactory`, the one place an envelope is minted (ids,
  ``seq``, timestamps, ``corr_id``, ``causation_id``).
* :mod:`.bus` — :class:`EventBus`: bounded per-subscription queues, synchronous
  ``publish``, at-most-once delivery, handler isolation and timeouts, explicit drop
  accounting, graceful drain/stop.
* :mod:`.journal` — :class:`EventJournal` and :class:`JournalRow`: the bounded,
  best-effort, asynchronous 24 h/200k journal behind the ``JournalStore`` seam, with
  canonical body-free payload JSON.
* :mod:`.latch` — :class:`SingleResolutionLatch`: resolve-once waiters for approvals and
  questions, storage-first.
* :mod:`.handlers` — the typed registration seam; no business handler lives in this
  package.
* :mod:`.drops` — the one drop-counter/warning rule shared by the two queues.

There is no scheduler, no periodic task and no autonomous engine here: the bus reacts to
what a publisher sends, and nothing in this package publishes on its own.
"""

from __future__ import annotations

from .bus import BusStats, BusSubscription, EventBus
from .drops import DROP_WINDOW_S, DropCounter
from .factory import CORR_ID_RE, EventFactory
from .handlers import HandlerBinding, bind_handlers
from .journal import (
    MAX_PAYLOAD_JSON_CHARS,
    EventJournal,
    JournalRow,
    JournalStore,
    RepositoryJournalStore,
    payload_to_json,
)
from .latch import LATCH_KEY_RE, SingleResolutionLatch
from .types import (
    EVENT_NAMES,
    EVENT_PAYLOAD_TYPES,
    FORBIDDEN_PAYLOAD_KEYS,
    AppHealthChanged,
    AppStarted,
    AppStopping,
    ChatCancelled,
    ChatCompleted,
    ChatFailed,
    ChatRequested,
    ConfigReloaded,
    DeliveryFailed,
    DeliverySent,
    GatewayApprovalDecided,
    GatewayApprovalExpired,
    GatewayApprovalRequested,
    GatewayArtifactSendRequested,
    GatewayCallAudited,
    GatewayHealthChanged,
    GatewayNotifyRequested,
    GatewayQuestionAnswered,
    GatewayQuestionExpired,
    GatewayQuestionRequested,
    GatewayRecordRevoked,
    GatewayTokenRevoked,
    GatewayTokenRotated,
    MediaCleanupDeleted,
    MediaEgressCompleted,
    MediaEgressFailed,
    MediaIngested,
    MediaRejected,
    PersonaChanged,
    SecurityAuditAppendFailed,
    SecurityRateLimited,
    SecuritySecretScanHit,
    SessionBound,
    StorageDegraded,
    StudioCatalogRefreshed,
    StudioHealthChanged,
    TelegramCallbackRejected,
    TelegramUnknownUser,
    payload_type,
    validate_payload,
)

__all__ = [
    "CORR_ID_RE",
    "DROP_WINDOW_S",
    "EVENT_NAMES",
    "EVENT_PAYLOAD_TYPES",
    "FORBIDDEN_PAYLOAD_KEYS",
    "LATCH_KEY_RE",
    "MAX_PAYLOAD_JSON_CHARS",
    "AppHealthChanged",
    "AppStarted",
    "AppStopping",
    "BusStats",
    "BusSubscription",
    "ChatCancelled",
    "ChatCompleted",
    "ChatFailed",
    "ChatRequested",
    "ConfigReloaded",
    "DeliveryFailed",
    "DeliverySent",
    "DropCounter",
    "EventBus",
    "EventFactory",
    "EventJournal",
    "GatewayApprovalDecided",
    "GatewayApprovalExpired",
    "GatewayApprovalRequested",
    "GatewayArtifactSendRequested",
    "GatewayCallAudited",
    "GatewayHealthChanged",
    "GatewayNotifyRequested",
    "GatewayQuestionAnswered",
    "GatewayQuestionExpired",
    "GatewayQuestionRequested",
    "GatewayRecordRevoked",
    "GatewayTokenRevoked",
    "GatewayTokenRotated",
    "HandlerBinding",
    "JournalRow",
    "JournalStore",
    "MediaCleanupDeleted",
    "MediaEgressCompleted",
    "MediaEgressFailed",
    "MediaIngested",
    "MediaRejected",
    "PersonaChanged",
    "RepositoryJournalStore",
    "SecurityAuditAppendFailed",
    "SecurityRateLimited",
    "SecuritySecretScanHit",
    "SessionBound",
    "SingleResolutionLatch",
    "StorageDegraded",
    "StudioCatalogRefreshed",
    "StudioHealthChanged",
    "TelegramCallbackRejected",
    "TelegramUnknownUser",
    "bind_handlers",
    "payload_to_json",
    "payload_type",
    "validate_payload",
]
