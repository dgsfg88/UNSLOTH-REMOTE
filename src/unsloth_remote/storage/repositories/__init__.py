"""Storage repositories — one class per table group, all bound to one ``Database``.

Every repository is a thin typed view over the frozen schema: it knows column names
and the frozen transition rules, never a connection, never an id format
(Q-4.5: ids are minted by the injected ``IdGenerator``), and it never reads the
environment. Import this package only through
:class:`unsloth_remote.storage.database.Database`, which constructs the instances.
"""

from __future__ import annotations

from .approvals import ApprovalRepository
from .audit import AuditRepository
from .base import Repository, canonical_json
from .events import EventJournalRepository
from .media import MediaRepository
from .notifications import NotificationRepository
from .personas import PersonaRepository
from .questions import QuestionRepository
from .sessions import SessionRepository
from .settings import SettingsRepository
from .tokens import GatewayTokenRepository
from .users import UserRepository

__all__ = [
    "ApprovalRepository",
    "AuditRepository",
    "EventJournalRepository",
    "GatewayTokenRepository",
    "MediaRepository",
    "NotificationRepository",
    "PersonaRepository",
    "QuestionRepository",
    "Repository",
    "SessionRepository",
    "SettingsRepository",
    "UserRepository",
    "canonical_json",
]
