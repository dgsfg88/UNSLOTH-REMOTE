"""Gateway bearer-token authority: verification, rotation and audit (§3.4, SECURITY §2-§3).

The gateway token is the only credential Studio presents to us. It is *semi-public* by
construction: Studio stores it in plaintext (``studio.db``) and returns it to any
Studio API-key holder (P1-3 §2.3, §3.4), which is accepted residual risk AR-2. What we
control is therefore narrow and this module is all of it:

* **Constant-time comparison of both generations, without short-circuit (L-2).** The
  two comparisons are always evaluated and combined with ``|`` on booleans, so the
  second comparison is not timing-observable and a match never returns early. When no
  previous token is configured the comparison still runs, against a dummy of the same
  length, so the code path is identical.
* **One failure body.** ``unauthorized`` is byte-identical for missing, malformed,
  wrong and retired-after-grace; there is no detail oracle (TM-01/TM-02).
* **No token in a log, an audit row or an error.** The only identity that leaves this
  module is ``token_id = "tok_" + sha256(token)[:12]`` (L-3, 48 bits), computed in
  memory. On a failure the *presented* value's id is reported, which is enough to
  diagnose "Studio still sends the old header" without recording a secret.
* **Rotation grace.** ``gateway.token_previous`` is accepted only while
  ``gateway.rotation_grace_s`` has not elapsed since startup; ``rotation_grace_s = 0``
  is the emergency-revocation mode and accepts exactly one token (H-3).
"""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Protocol

__all__ = [
    "AuthOutcome",
    "AuditHook",
    "GatewayTokenAuthority",
    "TOKEN_PREFIX",
    "token_id",
]

#: Every gateway token starts with this, so a leaked value is recognisable in a scan.
TOKEN_PREFIX: Final[str] = "urg_"

#: §3.17: ``gateway.token`` must be at least this long.
MIN_TOKEN_CHARS: Final[int] = 40


class AuditHook(Protocol):
    """Callable that records one gateway auth event.

    Inputs: a stable dotted event name (``gateway.auth_failed``) and a mapping of
    redacted fields — ``token_id``, ``peer``, ``reason``. Outputs: ``None``.
    Failure modes: a hook that raises must not break authentication; the authority
    guards every call.
    """

    def __call__(self, event: str, fields: Mapping[str, Any]) -> None: ...


def token_id(token: str) -> str:
    """Return the auditable identity of a token, never the token.

    Inputs: any string (a configured token or a presented one).
    Outputs: ``tok_`` + the first 12 hex characters of its SHA-256 (48 bits), which is
    enough to tell two generations apart over a long history (L-3).
    Failure modes: :class:`TypeError` for a non-string, which is a programming error on
    our side; a presented non-string never reaches here because the header is text.
    """
    return "tok_" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True, slots=True)
class AuthOutcome:
    """The result of one authentication attempt.

    Attributes:
        ok: whether the presented token is accepted.
        token_id: the id of the **presented** value (``None`` when absent), for the
            audit row of a failure and for correlation of a success.
        reason: ``missing``, ``malformed``, ``mismatch`` or ``ok`` — for the audit only,
            never for the response body (there is no oracle).

    Failure modes: none.
    """

    ok: bool
    token_id: str | None
    reason: str


class GatewayTokenAuthority:
    """Verify ``Authorization: Bearer`` values against the configured generations.

    Args:
        current: the configured ``gateway.token`` (a plain string, already unwrapped
            from :class:`pydantic.SecretStr` by the composition root). It must start
            with ``urg_`` and be at least 40 characters; configuration validation
            enforces that, and the guard here exists so a hand-built authority in a
            script cannot silently accept a weak value.
        previous: the retiring token, accepted only inside the grace window.
        rotation_grace_s: seconds the previous token stays valid. ``0`` means a
            revocation accepts exactly one token.
        audit: optional audit hook; failures inside it are swallowed so authentication
            never depends on the audit sink.
        mono: injectable monotonic source (tests).

    Failure modes: :class:`ValueError` for an empty or too-short ``current`` token —
    the gateway refuses to serve rather than accept anything (``gateway.token`` is
    mandatory, §3.17).
    """

    __slots__ = ("_audit", "_current", "_dummy", "_grace_s", "_mono", "_previous", "_started")

    def __init__(
        self,
        current: str,
        *,
        previous: str | None = None,
        rotation_grace_s: int = 600,
        audit: AuditHook | None = None,
        mono: Callable[[], float] | None = None,
    ) -> None:
        """Build the authority (see the class docstring)."""
        if not isinstance(current, str) or len(current) < MIN_TOKEN_CHARS:
            raise ValueError(
                "gateway.token must be a string of at least 40 characters (INTERFACES 3.17)"
            )
        if not current.startswith(TOKEN_PREFIX):
            raise ValueError("gateway.token must start with 'urg_' (INTERFACES 3.4.1)")
        if previous is not None and (len(previous) < MIN_TOKEN_CHARS):
            raise ValueError(
                "gateway.token_previous must be at least 40 characters (INTERFACES 3.17)"
            )
        if rotation_grace_s < 0:
            raise ValueError("gateway.rotation_grace_s must be 0-3600")
        self._current: bytes = current.encode("utf-8")
        self._previous: bytes | None = None if previous is None else previous.encode("utf-8")
        self._grace_s = int(rotation_grace_s)
        # A dummy of the *current* length keeps the second comparison's cost identical
        # whether or not a previous generation exists (L-2).
        self._dummy: bytes = b"\x00" * len(self._current)
        self._audit = audit
        self._mono = mono or time.monotonic
        self._started = self._mono()

    @property
    def grace_elapsed(self) -> bool:
        """``True`` when the previous generation is no longer accepted.

        Inputs: none. Outputs: ``False`` inside the rotation window (or when there is no
        previous token), ``True`` after it, and always ``True`` for
        ``rotation_grace_s = 0``. Failure modes: none.
        """
        if self._previous is None:
            return True
        if self._grace_s <= 0:
            return True
        return (self._mono() - self._started) >= self._grace_s

    def rotate(self, *, current: str, previous: str | None, rotation_grace_s: int) -> None:
        """Install a new generation and demote the old one (planned rotation, §3.4.3).

        Inputs: the new token, the value to keep accepted (normally the old current) and
        the new grace window. Outputs: ``None``.
        Failure modes: :class:`ValueError` for a token that violates §3.17. The audit
        row carries both ids and never a value.
        """
        if not isinstance(current, str) or len(current) < MIN_TOKEN_CHARS:
            raise ValueError("a rotated gateway token must be at least 40 characters")
        if not current.startswith(TOKEN_PREFIX):
            raise ValueError("a rotated gateway token must start with 'urg_'")
        if previous is not None and len(previous) < MIN_TOKEN_CHARS:
            raise ValueError("a demoted gateway token must be at least 40 characters")
        if rotation_grace_s < 0:
            raise ValueError("gateway.rotation_grace_s must be 0-3600")
        old_id = token_id(self._current.decode("utf-8"))
        self._current = current.encode("utf-8")
        self._previous = None if previous is None else previous.encode("utf-8")
        self._dummy = b"\x00" * len(self._current)
        self._grace_s = int(rotation_grace_s)
        self._started = self._mono()
        self._emit(
            "gateway.token_rotated",
            {
                "old_token_id": old_id,
                "new_token_id": token_id(current),
                "rotation_grace_s": self._grace_s,
            },
        )

    def revoke(self) -> None:
        """Drop the previous generation immediately (emergency revocation, H-3).

        Inputs: none. Outputs: ``None``. After this call every request with the old
        token fails with the same ``401`` body as any other wrong token.
        Failure modes: none; the current token is untouched.
        """
        old = self._previous
        self._previous = None
        self._grace_s = 0
        self._started = self._mono()
        self._emit(
            "gateway.token_revoked",
            {
                "old_token_id": token_id(old.decode("utf-8")) if old is not None else None,
                "new_token_id": token_id(self._current.decode("utf-8")),
            },
        )

    def verify(self, authorization: str | None, *, peer: str | None = None) -> AuthOutcome:
        """Check one ``Authorization`` header value.

        Args:
            authorization: the raw header, or ``None`` when absent.
            peer: the socket peer address, for the audit row of a failure only.

        Returns:
            An :class:`AuthOutcome`; ``ok`` is the only field the HTTP layer may use, so
            every failure produces the same response body.
        Failure modes: none; never raises and never logs the presented value.
        """
        if not authorization:
            self._emit(
                "gateway.auth_failed",
                {"token_id": None, "peer": peer, "reason": "missing"},
            )
            return AuthOutcome(ok=False, token_id=None, reason="missing")
        scheme, _, presented = authorization.partition(" ")
        if scheme.lower() != "bearer" or not presented:
            self._emit(
                "gateway.auth_failed",
                {
                    "token_id": token_id(presented) if presented else None,
                    "peer": peer,
                    "reason": "malformed",
                },
            )
            return AuthOutcome(ok=False, token_id=None, reason="malformed")

        candidate = presented.strip().encode("utf-8")
        previous = self._previous if not self.grace_elapsed else None
        # Both comparisons are always evaluated (L-2), and neither can short-circuit the
        # other: `|` on booleans, never `or`.
        current_match = hmac.compare_digest(candidate, self._current)
        previous_match = hmac.compare_digest(candidate, previous if previous else self._dummy)
        accepted = bool(current_match) | bool(previous_match and previous is not None)
        presented_id = token_id(presented.strip())
        if accepted:
            self._emit(
                "gateway.auth_ok",
                {"token_id": presented_id, "peer": peer, "reason": "ok"},
            )
            return AuthOutcome(ok=True, token_id=presented_id, reason="ok")
        self._emit(
            "gateway.auth_failed",
            {"token_id": presented_id, "peer": peer, "reason": "mismatch"},
        )
        return AuthOutcome(ok=False, token_id=presented_id, reason="mismatch")

    def _emit(self, event: str, fields: Mapping[str, Any]) -> None:
        """Send one audit event, swallowing a hook failure.

        Inputs: the event name and redacted fields. Outputs: ``None``.
        Failure modes: none. Authentication must not fail because the audit sink did;
        the field values here never contain a token (ids only).
        """
        hook = self._audit
        if hook is None:
            return
        try:
            hook(event, fields)
        except Exception:
            return
