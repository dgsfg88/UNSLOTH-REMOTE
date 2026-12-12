"""Typed, redacted failures of the Studio bridge (task P4-1, contract §4.4.2).

Every error this module builds carries one **frozen** ``docs/INTERFACES.md`` §4.4.2
code — never an invented one. The bridge brief (``docs/tasks/P4-1.md``) names four
codes that the frozen taxonomy does not define (``studio_not_found``,
``studio_rate_limited``, ``studio_error``, ``studio_payload_invalid``); the mapping
below uses the frozen equivalents instead, which §4.2.4 spells out explicitly:

=========================== ================================ ================
HTTP / transport situation  §4.4.2 code                      Retryable
=========================== ================================ ================
``401``, ``403``            ``studio_auth_rejected``         no
``404``, ``405``, ``410``   ``studio_route_missing``         no
``400``, ``422``            ``studio_validation``            no
``409``                     ``studio_conflict``              yes
``429``, ``503``            ``studio_busy``                  yes
other ``5xx``               ``studio_unavailable``           yes
connect / write failure     ``studio_unavailable``           yes
timeout                     ``studio_timeout``               yes
malformed/oversized body    ``internal``                     yes (frozen row)
mid-stream break            ``studio_stream_error``          no
=========================== ================================ ================

Retryability is taken from the frozen row, not re-invented here: it is a hint for
the caller, while :class:`~unsloth_remote.studio.api_client.StudioClient` decides on
its own whether it may retry this attempt. That decision is **narrower** than the
column: only ``429``, ``502``, ``503`` and ``504`` are retried, and only for an
idempotent ``GET``/``HEAD`` (task P4-1 §4), so a ``500`` reaches the caller on the
first attempt even though its code is marked retryable.

What a :class:`StudioError` may carry, and what it must not
-----------------------------------------------------------

Carried: the code, the method, the **route** we requested (query removed, capped),
the status, the attempt number, the correlation id, a ``reason`` token and the
identifier-only view of Studio's error envelope (:class:`UpstreamError`).

Never carried: the API key or any header, the request/response body, Studio's error
*message* text, a raw exception or its ``repr``, a stack trace, a hostname. The
envelope parser keeps only ``error.type`` / ``error.code`` / ``error.param`` (or the
first ``loc`` entry of a FastAPI ``detail`` array), each restricted to
``[A-Za-z0-9_.:-]`` and 64 characters, so a hostile or verbose body cannot smuggle
text into a log line or a Telegram message (``SECURITY.md`` §1.3).

:func:`parse_upstream_error` is exported because P4-3 needs exactly one field from
it: ``upstream.code == "model_not_found"`` distinguishes a missing model from route
drift (``STUDIO_API`` §2.2, §4.1).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from json import JSONDecodeError
from json import loads as json_loads
from typing import Final

from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.monitoring.redaction import default_redactor

__all__ = [
    "AUTH_REJECTED",
    "BUSY",
    "CONFLICT",
    "INTERNAL",
    "MAX_RETRY_AFTER_S",
    "REASON_CONNECT",
    "REASON_PAYLOAD_INVALID",
    "REASON_PAYLOAD_OVERSIZE",
    "REASON_STREAM_INTERRUPTED",
    "REASON_STREAM_OVERSIZE",
    "REASON_TIMEOUT_CONNECT",
    "REASON_TIMEOUT_POOL",
    "REASON_TIMEOUT_READ",
    "REASON_TIMEOUT_WRITE",
    "REASON_TRANSPORT",
    "REASON_UNEXPECTED_STATUS",
    "ROUTE_MISSING",
    "STREAM_ERROR",
    "STUDIO_ERROR_CODES",
    "TIMEOUT",
    "UNAVAILABLE",
    "VALIDATION",
    "UpstreamError",
    "classify_status",
    "error_for_status",
    "parse_upstream_error",
    "StudioError",
]

# --------------------------------------------------------------------------- #
# Frozen §4.4.2 codes this module may raise
# --------------------------------------------------------------------------- #

AUTH_REJECTED: Final[str] = "studio_auth_rejected"
ROUTE_MISSING: Final[str] = "studio_route_missing"
VALIDATION: Final[str] = "studio_validation"
CONFLICT: Final[str] = "studio_conflict"
BUSY: Final[str] = "studio_busy"
UNAVAILABLE: Final[str] = "studio_unavailable"
TIMEOUT: Final[str] = "studio_timeout"
STREAM_ERROR: Final[str] = "studio_stream_error"
INTERNAL: Final[str] = "internal"

#: Closed set: :class:`StudioError` refuses anything else, so a typo cannot become a
#: new code at a call site (``docs/INTERFACES.md`` §4.4.2 is the only owner).
STUDIO_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        AUTH_REJECTED,
        BUSY,
        CONFLICT,
        INTERNAL,
        ROUTE_MISSING,
        STREAM_ERROR,
        TIMEOUT,
        UNAVAILABLE,
        VALIDATION,
    }
)

#: Upper bound on a reported ``Retry-After`` (the delay actually applied is capped
#: separately and more tightly by the client's retry budget).
MAX_RETRY_AFTER_S: Final[int] = 86400

# --------------------------------------------------------------------------- #
# Reason tokens (diagnostics only; never a body, never a secret)
# --------------------------------------------------------------------------- #

REASON_CONNECT: Final[str] = "connect_failed"
REASON_TRANSPORT: Final[str] = "transport_error"
REASON_TIMEOUT_CONNECT: Final[str] = "timeout_connect"
REASON_TIMEOUT_READ: Final[str] = "timeout_read"
REASON_TIMEOUT_WRITE: Final[str] = "timeout_write"
REASON_TIMEOUT_POOL: Final[str] = "timeout_pool"
REASON_PAYLOAD_INVALID: Final[str] = "payload_invalid"
REASON_PAYLOAD_OVERSIZE: Final[str] = "payload_oversize"
REASON_STREAM_INTERRUPTED: Final[str] = "stream_interrupted"
REASON_STREAM_OVERSIZE: Final[str] = "stream_too_large"
REASON_UNEXPECTED_STATUS: Final[str] = "unexpected_status"

#: An identifier taken from Studio's envelope: short, printable, no whitespace.
_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_.:\[\]-]{1,64}$")


# --------------------------------------------------------------------------- #
# Studio's error envelope, reduced to identifiers (STUDIO_API §2.2)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class UpstreamError:
    """The identifier-only view of one Studio error envelope.

    Attributes:
        kind: ``error.type`` of the OpenAI family (``not_found_error`` …), or ``None``.
        code: ``error.code`` (``model_not_found`` …), or ``None``. This is the field
            P4-3 branches on; it is not a message and never carries free text.
        param: ``error.param``, or the first ``loc`` entry of a FastAPI ``detail``
            array (``messages``, ``threadId`` …), or ``None``.

    Failure modes: none; the type is a frozen value.
    """

    kind: str | None = None
    code: str | None = None
    param: str | None = None


def _ident(value: object) -> str | None:
    """Keep a value only when it looks like an error identifier.

    Args:
        value: a candidate from an untrusted JSON body (usually a string).

    Returns:
        The stripped value when it matches :data:`_IDENT_RE` **and** the redaction
        patterns leave it unchanged, otherwise ``None``. The second condition is what
        stops Studio from echoing a credential into ``error.param``: a value a redactor
        would mask is not an identifier.

    Failure modes: none; anything unexpected is dropped instead of raising.
    """
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if _IDENT_RE.fullmatch(candidate) is None:
        return None
    redacted = default_redactor().text(candidate, max_chars=max(len(candidate), 16))
    return candidate if redacted == candidate else None


def parse_upstream_error(body: bytes) -> UpstreamError:
    """Extract the identifiers of one Studio error envelope and nothing else.

    Args:
        body: the raw (already size-capped) response body; may be empty or not JSON.

    Returns:
        An :class:`UpstreamError`; every field is ``None`` when the body is not a
        recognised envelope. The envelope's human ``message`` text is deliberately
        discarded (``SECURITY.md`` §1.3).

    Failure modes: none; malformed JSON, a non-object document and a hostile shape
    all yield an empty :class:`UpstreamError` instead of raising.
    """
    if not body or not body.strip():
        return UpstreamError()
    try:
        payload = json_loads(body)
    except (JSONDecodeError, UnicodeDecodeError, ValueError):
        return UpstreamError()
    if not isinstance(payload, dict):
        return UpstreamError()
    error = payload.get("error")
    if isinstance(error, dict):
        return UpstreamError(
            kind=_ident(error.get("type")),
            code=_ident(error.get("code")),
            param=_ident(error.get("param")),
        )
    detail = payload.get("detail")
    if isinstance(detail, list) and detail and isinstance(detail[0], dict):
        location = detail[0].get("loc")
        if isinstance(location, list) and location:
            return UpstreamError(param=_ident(location[0]))
    return UpstreamError()


def classify_status(status: int) -> str:
    """Map one HTTP status to the frozen §4.4.2 code (table in the module docstring).

    Args:
        status: the HTTP status Studio answered with.

    Returns:
        One of ``studio_auth_rejected``, ``studio_route_missing``,
        ``studio_validation``, ``studio_conflict``, ``studio_busy``,
        ``studio_unavailable`` or ``internal`` (an unexpected status, terminal).

    Failure modes: none; an out-of-range integer falls through to ``internal``.
    """
    if status in {401, 403}:
        return AUTH_REJECTED
    if status in {404, 405, 410}:
        return ROUTE_MISSING
    if status in {400, 413, 415, 422}:
        return VALIDATION
    if status == 409:
        return CONFLICT
    if status in {429, 503}:
        return BUSY
    if 500 <= status <= 599:
        return UNAVAILABLE
    return INTERNAL


# --------------------------------------------------------------------------- #
# The typed error
# --------------------------------------------------------------------------- #


class StudioError(UnslothRemoteError):
    """One Studio bridge failure carrying a frozen §4.4.2 code.

    Inputs:
        code: one of :data:`STUDIO_ERROR_CODES` (anything else raises
            :class:`ValueError` — a call site may not invent a code).
        method: the HTTP method of the attempt.
        route: the refused route, query string and fragment already removed.
        status: the HTTP status, or ``None`` for a transport failure.
        corr_id: the correlation id of the request (§4.4.3).
        attempts: how many attempts were made before giving up (1-based).
        reason: an optional token from the ``REASON_*`` set, for diagnosis.
        field: the offending request field, only for ``studio_validation``.
        message: an optional internal one-liner (never a body, never a secret);
            when omitted a fixed sentence naming method/route/status is used.
        retry_after_s: the hint Studio sent, clamped to
            :data:`MAX_RETRY_AFTER_S`.
        upstream: the identifier-only envelope view.

    Outputs: an :class:`~unsloth_remote.errors.UnslothRemoteError` whose ``code``,
    ``retryable``, ``retry_after_s``, ``corr_id``, ``context`` and ``user_message``
    follow the frozen taxonomy, plus the read-only attributes ``status``, ``method``,
    ``route``, ``attempts``, ``reason`` and ``upstream``.

    Failure modes: :class:`ValueError` for a code outside §4.4.2 or a negative
    attempt count (a programming error, §4.2.1). Nothing else raises, and no
    argument is ever formatted into ``user_message`` except its fixed placeholder.
    """

    def __init__(
        self,
        code: str,
        *,
        method: str,
        route: str,
        status: int | None = None,
        corr_id: str | None = None,
        attempts: int = 1,
        reason: str | None = None,
        field: str | None = None,
        message: str = "",
        retry_after_s: int | None = None,
        upstream: UpstreamError | None = None,
    ) -> None:
        if code not in STUDIO_ERROR_CODES:
            raise ValueError(f"{code!r} is not a Studio code of docs/INTERFACES.md 4.4.2")
        if attempts < 1:
            raise ValueError("attempts must be >= 1")
        resolved_method = method.strip().upper() or "GET"
        envelope = upstream if upstream is not None else UpstreamError()
        context: dict[str, str] = {"method": resolved_method, "route": route}
        if status is not None:
            context["status"] = str(int(status))
        if reason:
            context["reason"] = reason
        if envelope.code:
            # ``studio_conflict``'s frozen sentence renders ``{code}``; this is the
            # identifier Studio reported, never its message text.
            context["code"] = envelope.code
        clamped = (
            None if retry_after_s is None else max(0, min(int(retry_after_s), MAX_RETRY_AFTER_S))
        )
        super().__init__(
            code,
            message=message or _default_message(code, resolved_method, route, status, reason),
            field=field,
            retry_after_s=clamped,
            corr_id=corr_id,
            context=context,
        )
        self.status = None if status is None else int(status)
        self.method = resolved_method
        self.route = route
        self.reason = reason
        self.attempts = int(attempts)
        self.upstream = envelope


def _default_message(
    code: str, method: str, route: str, status: int | None, reason: str | None
) -> str:
    """Build the fixed internal sentence stored in ``StudioError.message``.

    Args:
        code: the frozen application code.
        method: the HTTP method.
        route: the route without query or fragment.
        status: the HTTP status, or ``None``.
        reason: the ``REASON_*`` token, or ``None``.

    Returns:
        A one-line sentence naming the code, method, route and status. It carries no
        header, body, token, exception or hostname.

    Failure modes: none.
    """
    where = f"{method} {route}"
    if status is None:
        detail = f"{code} at {where}"
    else:
        detail = f"{code} at {where} (status {status})"
    return f"{detail} reason={reason}" if reason else detail


def error_for_status(
    status: int,
    body: bytes,
    *,
    method: str,
    route: str,
    corr_id: str | None = None,
    attempts: int = 1,
    retry_after_s: int | None = None,
) -> StudioError:
    """Build the typed error for one non-2xx Studio answer.

    Args:
        status: the HTTP status.
        body: the raw, size-capped error body (only identifiers are kept).
        method: the HTTP method of the attempt.
        route: the route without query or fragment.
        corr_id: the request correlation id.
        attempts: how many attempts were made (1-based).
        retry_after_s: the parsed ``Retry-After`` value, or ``None``.

    Returns:
        A :class:`StudioError` whose ``code`` comes from :func:`classify_status`.
        ``field`` is set only for ``studio_validation``, from the envelope's
        ``param`` (or the first ``loc`` entry) — never from free text.

    Failure modes: none for any integer status; the envelope parser cannot raise.
    """
    code = classify_status(status)
    upstream = parse_upstream_error(body)
    return StudioError(
        code,
        method=method,
        route=route,
        status=status,
        corr_id=corr_id,
        attempts=attempts,
        retry_after_s=retry_after_s,
        upstream=upstream,
        field=upstream.param if code == VALIDATION else None,
    )
