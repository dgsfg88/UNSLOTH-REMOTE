"""Security-owned trust boundary (``docs/TEAM.md``: ``security-engineer``).

The package may import ``config``, ``monitoring``, ``events``, ``storage``, ``errors``
and ``ports`` and **must never** import ``telegram``, ``mcp``, ``studio`` or ``media``
(``docs/INTERFACES.md`` §4.1.2): approval authority has to be testable without a
transport and must not be able to send anything.

What is here
------------

* :mod:`.secrets` — :class:`~unsloth_remote.security.secrets.SecretFileProvider`, the
  ``config.SecretProvider`` implementation for ``secrets/secrets.env`` (P2-1b): a
  deliberately small ``KEY=VALUE`` grammar, symlink/traversal refusal, owner-only ACL
  verification on Windows and POSIX, and the pairwise-distinctness check of
  ``docs/SECURITY.md`` §1 (SR-06). Every error, ``repr`` and log line is value-free.
  :func:`~unsloth_remote.security.secrets.verify_effective_secrets` re-runs the
  distinctness check over a loaded settings tree, so a collision between an environment
  value and a file value is caught too.
* :mod:`._win_acl` — the Win32 DACL reader used by the ACL check. Imported lazily, on
  Windows only; it applies no policy itself.
* :mod:`.approvals` — :class:`~unsloth_remote.security.approvals.ApprovalService`, the
  storage-backed §3.9 approval state machine behind the frozen ``ApprovalPort`` (P7-2):
  exact-action fingerprint reuse, one card per action, owner-only decisions,
  single-use/double-click guards, the one-window rule (H-1), revocation (H-3) and
  restart rehydration.
* :mod:`.questions` — :class:`~unsloth_remote.security.questions.QuestionService`, the
  §3.10 question state machine (first answer wins, resume, expiry, revocation).
* :mod:`.cards` — the :class:`~unsloth_remote.security.cards.CardSender` seam that P7-3
  implements, plus the card-digest/budget and deadline checks both services share.
* :mod:`.audit` — :class:`~unsloth_remote.security.audit.AuditTrail`, the tier-1 audit
  row builder for the approval/question lifecycle (ids, digests, enums — never a body).

Deliberately not here yet (later tasks, one module each): ``auth.py`` (Telegram
allowlist), ``allowlist.py``, ``gateway_auth.py`` and ``gateway_policy.py``, and the
full ``AuditSink`` with rotation/export/health (P2-4 follow-up).
"""

from __future__ import annotations

from .approvals import (
    ApprovalDraft,
    ApprovalOpened,
    ApprovalRehydrated,
    ApprovalService,
    ApprovalText,
    approval_resolvable_until,
)
from .audit import (
    APPROVAL_DECIDED,
    APPROVAL_EXPIRED,
    APPROVAL_REJECTED,
    APPROVAL_REQUESTED,
    QUESTION_ANSWERED,
    QUESTION_EXPIRED,
    QUESTION_REJECTED,
    QUESTION_REQUESTED,
    AuditTrail,
    AuditWriter,
)
from .cards import CardSender, card_digest, require_card, ttl_seconds
from .questions import (
    QuestionDraft,
    QuestionOpened,
    QuestionRehydrated,
    QuestionService,
    QuestionText,
    question_resolvable_until,
)
from .secrets import (
    ENV_REQUIRE_OWNER_ONLY_ACL,
    ENV_SECRET_FILE,
    ENV_SECRETS_DIR,
    MAX_SECRET_FILE_BYTES,
    MAX_SECRET_VALUE_CHARS,
    REQUIRED_SECRET_NAMES,
    SECRET_NAMES,
    AclVerdict,
    SecretFileProvider,
    find_secret_collision,
    mode_policy_violation,
    parse_secret_text,
    require_pairwise_distinct,
    secrets_from_settings,
    sid_policy_violation,
    verify_effective_secrets,
    verify_secret_file_permissions,
)

__all__ = [
    "APPROVAL_DECIDED",
    "APPROVAL_EXPIRED",
    "APPROVAL_REJECTED",
    "APPROVAL_REQUESTED",
    "ENV_REQUIRE_OWNER_ONLY_ACL",
    "ENV_SECRETS_DIR",
    "ENV_SECRET_FILE",
    "MAX_SECRET_FILE_BYTES",
    "MAX_SECRET_VALUE_CHARS",
    "QUESTION_ANSWERED",
    "QUESTION_EXPIRED",
    "QUESTION_REJECTED",
    "QUESTION_REQUESTED",
    "REQUIRED_SECRET_NAMES",
    "SECRET_NAMES",
    "AclVerdict",
    "ApprovalDraft",
    "ApprovalOpened",
    "ApprovalRehydrated",
    "ApprovalService",
    "ApprovalText",
    "AuditTrail",
    "AuditWriter",
    "CardSender",
    "QuestionDraft",
    "QuestionOpened",
    "QuestionRehydrated",
    "QuestionService",
    "QuestionText",
    "SecretFileProvider",
    "approval_resolvable_until",
    "card_digest",
    "find_secret_collision",
    "mode_policy_violation",
    "parse_secret_text",
    "question_resolvable_until",
    "require_card",
    "require_pairwise_distinct",
    "secrets_from_settings",
    "sid_policy_violation",
    "ttl_seconds",
    "verify_effective_secrets",
    "verify_secret_file_permissions",
]
