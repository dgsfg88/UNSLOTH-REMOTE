"""Mandatory secret redaction (task P2-4, contract ``docs/INTERFACES.md`` §4.8.5).

Redaction is not a formatting nicety here: ``SECURITY.md`` §1.3 lists the sinks a
secret may never reach (logs at any level, exception text and tracebacks, tool
results, ``/healthz``, the audit, SQLite bodies) and §9.2 requires it "mandatory,
tested by TM-68". Every log record therefore passes through :class:`Redactor`
before it is emitted, and callers may use the same object for the other sinks.

What is masked
--------------

1. The four §4.8.5 secret shapes, by pattern:

   ====================== ==============================================
   Shape                  Example mask target
   ====================== ==============================================
   gateway token          ``urg_`` + 20…128 URL-safe characters
   Studio API key         ``sk-unsloth-`` + 20…128 URL-safe characters
   Telegram bot token     ``<6-12 digits>:<30…128 URL-safe characters>``
   HTTP credential        ``Bearer <token>`` (any case, `/`i)
   private key            ``-----BEGIN … PRIVATE KEY-----`` … ``END``
   assignment             ``password=…``, ``token=…``, ``secret=…``, …
   ====================== ==============================================

2. Any configured secret value passed to the constructor (``urg_…``, the Studio
   key, the bot token, …). The values are held in a private tuple, never logged,
   never returned and never compared in a way that could surface them. A value
   shorter than :data:`MIN_MASKABLE_SECRET_CHARS` cannot be told apart from an
   ordinary word, so it is **not** masked; :attr:`Redactor.short_secret_count`
   reports how many were refused so startup can warn (§4.8.5 G-9).
3. ``security.redaction_extra_patterns`` (§4.5.3), compiled once at construction.
4. A mapping **key** that names a credential (``password``, ``token``,
   ``bot_token``, ``authorization``, …) masks its whole value, whatever it
   contains. Id-like keys (``token_id``, ``mcp_session_id``, ``args_digest``) are
   deliberately exempt: §4.8.3/§4.8.4 allow the id, never the token.

Bounded and idempotent
----------------------

* Every pattern uses bounded repetition and character classes with no nested
  quantifier, so backtracking stays linear (`family == "regex"` in tests).
* At most :data:`MAX_SCAN_CHARS` characters are scanned and the result is capped
  at ``max_text_chars``: a 10 MiB payload cannot turn a log call into a stall, and
  the text that is cut off is never emitted.
* ``redact(redact(x)) == redact(x)`` for text and for nested values: masking the
  mask is a no-op because ``***`` matches no pattern and is not a secret value.

Never raises
------------

An exception while redacting must not stop a log line (`SECURITY.md` §9 is a
"must", a crash on the error path is worse). ``str()`` of a hostile object is
guarded; an unknown object type is rendered as ``<ClassName>`` instead of its
``repr``, because a ``repr`` is exactly where a token hides.
"""

from __future__ import annotations

import itertools
import re
import traceback
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any, Final

__all__ = [
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_ITEMS",
    "DEFAULT_MAX_TEXT_CHARS",
    "MASK",
    "MAX_SCAN_CHARS",
    "MIN_MASKABLE_SECRET_CHARS",
    "Redactor",
    "default_redactor",
    "redact_exception",
    "redact_text",
    "redact_value",
]

#: Replacement written in place of a masked value. Fixed so a test can assert it
#: and so a second pass over an already-redacted text is a no-op.
MASK: Final[str] = "***"

#: Shortest configured value that can be masked without destroying ordinary text.
MIN_MASKABLE_SECRET_CHARS: Final[int] = 8

#: Default cap on one redacted string (well above any field of §4.8.3).
DEFAULT_MAX_TEXT_CHARS: Final[int] = 4096

#: Default nesting bound for :meth:`Redactor.value`.
DEFAULT_MAX_DEPTH: Final[int] = 8

#: Default item bound for one mapping/sequence inside :meth:`Redactor.value`.
DEFAULT_MAX_ITEMS: Final[int] = 128

#: Hard bound on the characters scanned by one :meth:`Redactor.text` call.
MAX_SCAN_CHARS: Final[int] = 65536

#: Upper bound on ``security.redaction_extra_patterns`` (a huge list is a stall).
MAX_EXTRA_PATTERNS: Final[int] = 32

_TRUNCATION_MARKER: Final[str] = "..."

_MAX_DEPTH_MARKER: Final[str] = "<max-depth>"

_MAX_ITEMS_MARKER: Final[str] = "<items-truncated>"

_CYCLE_MARKER: Final[str] = "<cycle>"

_UNPRINTABLE_MARKER: Final[str] = "<unprintable>"

#: §4.8.5 shapes. Order matters only for diagnostics; every pattern is
#: independent and replacement is idempotent.
_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"urg_[A-Za-z0-9_-]{20,128}"),
    re.compile(r"sk-unsloth-[A-Za-z0-9_-]{20,128}"),
    re.compile(r"(?<![0-9])\d{6,12}:[A-Za-z0-9_-]{30,128}(?![A-Za-z0-9_-])"),
    re.compile(r"(?i)\bBearer\s+[^\s,;\"']{1,512}"),
)

#: A complete PEM private-key block. The body quantifier is lazy and bounded, so
#: a truncated block cannot make the scan quadratic.
_PRIVATE_KEY_BLOCK: Final[re.Pattern[str]] = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,48}PRIVATE KEY-----"
    r"[\s\S]{0,16384}?"
    r"-----END [A-Z0-9 ]{0,48}PRIVATE KEY-----"
)

#: An orphan ``BEGIN`` marker without its ``END`` (a truncated log line). The header
#: and a bounded run of what follows are masked: a bare base64 body is
#: indistinguishable from ordinary text, and leaving it would leak key material.
_PRIVATE_KEY_BEGIN: Final[re.Pattern[str]] = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,48}PRIVATE KEY-----[\s\S]{0,16384}"
)

#: ``password=…`` / ``token: …`` style pairs. The value alternatives are quoted
#: forms and a bounded run of non-separator characters; the key is kept so the
#: log line still says *which* credential was removed.
_ASSIGNMENT: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?P<key>"
    r"\b(?:password|passwd|pwd|passphrase|secret|token|api[_-]?key|access[_-]?key|"
    r"client[_-]?secret|private[_-]?key|authorization)"
    r"\b\s*[:=]\s*)"
    r"(?P<value>\"[^\"\r\n]{0,512}\"|'[^'\r\n]{0,512}'|[^\s,;&\"'\]\[}{]{1,512})"
)

#: Mapping keys whose whole value is a credential, compared after
#: ``lower()`` and ``-``→``_`` normalisation.
_SENSITIVE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "access_key",
        "api_key",
        "apikey",
        "auth",
        "authorization",
        "bot_token",
        "client_secret",
        "cookie",
        "gateway_token",
        "passphrase",
        "passwd",
        "password",
        "private_key",
        "pwd",
        "secret",
        "session_key",
        "set_cookie",
        "studio_api_key",
        "token",
        "token_previous",
    }
)

#: Key suffixes that also mean "this value is a credential".
_SENSITIVE_SUFFIXES: Final[tuple[str, ...]] = (
    "_api_key",
    "_password",
    "_secret",
    "_token",
)

#: Key suffixes that make a name an *identifier* (or a derived, non-secret
#: measurement) even when it contains a sensitive word: ``token_id``,
#: ``args_digest``, ``artifact_sha256`` and friends are allowed by §4.8.3/§4.8.4.
_SAFE_SUFFIXES: Final[tuple[str, ...]] = (
    "_at",
    "_chars",
    "_count",
    "_digest",
    "_enabled",
    "_hint",
    "_id",
    "_ids",
    "_kind",
    "_len",
    "_ms",
    "_name",
    "_s",
    "_sha256",
    "_source",
)


def _is_sensitive_key(key: object) -> bool:
    """Report whether a mapping key names a credential.

    Args:
        key: the mapping key; anything that is not a string is never sensitive
            (a non-string key is stringified by the caller).

    Returns:
        ``True`` when the whole value must be replaced by :data:`MASK`.

    Failure modes: none; the check is a bounded set/suffix comparison.
    """
    if not isinstance(key, str):
        return False
    normalised = key.strip().lower().replace("-", "_")
    if not normalised:
        return False
    if any(normalised.endswith(suffix) for suffix in _SAFE_SUFFIXES):
        return False
    if normalised in _SENSITIVE_KEYS:
        return True
    return any(normalised.endswith(suffix) for suffix in _SENSITIVE_SUFFIXES)


def _raw_secret(value: object) -> str:
    """Extract the plain value of a secret carrier without ever repr-ing it.

    Args:
        value: a ``str``, a ``pydantic.SecretStr`` or any object exposing
            ``get_secret_value()``.

    Returns:
        The plain text, or ``""`` when it cannot be extracted.

    Failure modes: none; a failing ``get_secret_value()`` or ``str()`` yields
    ``""`` instead of raising, and nothing is logged.
    """
    getter = getattr(value, "get_secret_value", None)
    try:
        if callable(getter):
            raw = getter()
        elif isinstance(value, str):
            raw = value
        else:
            raw = str(value)
    except Exception:  # noqa: BLE001 - a hostile secret carrier must not crash a log
        return ""
    return raw if isinstance(raw, str) else ""


class Redactor:
    """Mask secret shapes and configured values in text and nested structures.

    One instance is built at startup from the settings snapshot (the composition
    root owns it, P2-5) and injected into the logging pipeline and the other
    sinks. The object is immutable after construction, so sharing it between
    tasks and threads is safe; nothing here performs I/O.

    Inputs:
        secrets: configured secret values (``str``, ``SecretStr`` or any carrier
            with ``get_secret_value()``). Values shorter than
            :data:`MIN_MASKABLE_SECRET_CHARS` are counted, never stored.
        extra_patterns: ``security.redaction_extra_patterns``; each entry must be
            a valid regular expression. Compiled once and capped at
            :data:`MAX_EXTRA_PATTERNS`.
        max_text_chars: cap for one redacted string, at least ``16``.
        max_depth: nesting bound for :meth:`value`, at least ``1``.
        max_items: item bound per mapping/sequence for :meth:`value`, at least ``1``.

    Outputs: an immutable redactor; :meth:`text`, :meth:`value`,
    :meth:`exception` and :meth:`traceback` are pure.

    Failure modes: :class:`ValueError` from the constructor for an out-of-range
    bound, more than :data:`MAX_EXTRA_PATTERNS` patterns, or a pattern that does not
    compile. The offending pattern text is never echoed. Configuration is validated
    at startup (§4.5.3), so this only fires on a programming error.
    """

    __slots__ = (
        "_extra_patterns",
        "_max_depth",
        "_max_items",
        "_max_text_chars",
        "_secrets",
        "_short",
    )

    def __init__(
        self,
        *,
        secrets: Iterable[object] = (),
        extra_patterns: Iterable[str] = (),
        max_text_chars: int = DEFAULT_MAX_TEXT_CHARS,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_items: int = DEFAULT_MAX_ITEMS,
    ) -> None:
        """Build a redactor (see the class docstring for inputs and failure modes)."""
        if max_text_chars < 16:
            raise ValueError("max_text_chars must be at least 16")
        if max_depth < 1:
            raise ValueError("max_depth must be at least 1")
        if max_items < 1:
            raise ValueError("max_items must be at least 1")
        self._max_text_chars = max_text_chars
        self._max_depth = max_depth
        self._max_items = max_items

        maskable: list[str] = []
        short = 0
        for candidate in secrets:
            raw = _raw_secret(candidate)
            if not raw:
                continue
            if len(raw) < MIN_MASKABLE_SECRET_CHARS:
                short += 1
                continue
            maskable.append(raw)
        # Longest first: a shorter secret cannot leave a fragment of a longer one.
        self._secrets: tuple[str, ...] = tuple(sorted(set(maskable), key=len, reverse=True))
        self._short = short

        compiled: list[re.Pattern[str]] = []
        for pattern in extra_patterns:
            if len(compiled) >= MAX_EXTRA_PATTERNS:
                raise ValueError(
                    f"at most {MAX_EXTRA_PATTERNS} extra redaction patterns are allowed"
                )
            try:
                compiled.append(re.compile(str(pattern)))
            except re.error:
                # The pattern text is not echoed: a fat-fingered secret must never
                # reach a startup error (SECURITY.md §1.3).
                raise ValueError(
                    "an extra redaction pattern is not a valid regular expression"
                ) from None
        self._extra_patterns: tuple[re.Pattern[str], ...] = tuple(compiled)

    @property
    def short_secret_count(self) -> int:
        """Number of configured secrets that were too short to mask (never their values)."""
        return self._short

    @property
    def max_text_chars(self) -> int:
        """The per-string cap applied by :meth:`text`."""
        return self._max_text_chars

    def text(self, value: str, *, max_chars: int | None = None) -> str:
        """Mask every secret shape and configured value in one string.

        Args:
            value: the text to redact (a non-``str`` is ``str()``-ed defensively;
                use :meth:`value` for structured data).
            max_chars: override for the output cap; defaults to the instance cap.

        Returns:
            The redacted text, at most ``max_chars`` characters plus the trailing
            ``"..."`` truncation marker.

        Failure modes: none. Hostile input is truncated before scanning, no
        pattern backtracks exponentially, and no exception escapes.
        """
        cap = self._max_text_chars if max_chars is None else max(0, max_chars)
        try:
            raw = value if isinstance(value, str) else str(value)
        except Exception:  # noqa: BLE001 - an unprintable object must not crash a log
            return _UNPRINTABLE_MARKER
        scan = raw[:MAX_SCAN_CHARS]
        for secret in self._secrets:
            if secret in scan:
                scan = scan.replace(secret, MASK)
        for pattern in _PATTERNS:
            scan = pattern.sub(MASK, scan)
        scan = _PRIVATE_KEY_BLOCK.sub(MASK, scan)
        scan = _PRIVATE_KEY_BEGIN.sub(MASK, scan)
        scan = _ASSIGNMENT.sub(lambda match: f"{match.group('key')}{MASK}", scan)
        for pattern in self._extra_patterns:
            scan = pattern.sub(MASK, scan)
        if len(scan) > cap:
            scan = scan[:cap] + _TRUNCATION_MARKER
        return scan

    def value(self, node: Any) -> Any:
        """Redact one value into a JSON-serialisable structure.

        Args:
            node: any object. Mappings, lists, tuples, sets and ``Path`` values
                are rebuilt; strings are redacted with :meth:`text`; secret
                carriers become :data:`MASK`; primitives pass through unchanged.

        Returns:
            A structure of ``dict``/``list``/``str``/``int``/``float``/``bool``/
            ``None`` only, safe for ``json.dumps`` and free of secret shapes.

        Failure modes: none. Depth, item count and string length are bounded; a
        reference cycle yields ``"<cycle>"``; an unknown type yields
        ``"<ClassName>"`` rather than its ``repr``.
        """
        return self._convert(node, 0, set())

    def exception(self, exc: BaseException) -> str:
        """Render one exception as a redacted, single-line sentence.

        Args:
            exc: the exception to render.

        Returns:
            ``"<ClassName>: <redacted message>"`` capped at the instance limit.
            The traceback and the exception ``__notes__`` are never included.

        Failure modes: none; a hostile ``__str__`` yields ``"<unprintable>"``.
        """
        try:
            message = str(exc)
        except Exception:  # noqa: BLE001 - a hostile __str__ must not crash a log
            message = _UNPRINTABLE_MARKER
        return self.text(f"{type(exc).__name__}: {message}")

    def traceback(self, exc: BaseException, *, max_chars: int = 8000) -> str:
        """Render an exception's traceback, redacted and capped.

        Args:
            exc: the exception; its ``__traceback__`` is used when present.
            max_chars: output cap, at least ``1``.

        Returns:
            The redacted traceback text. Only used by an explicit diagnostic
            surface (never by automatic ERROR logging, which stays one line).

        Failure modes: none; a formatting failure falls back to
        :meth:`exception`.
        """
        try:
            rendered = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        except Exception:  # noqa: BLE001 - fall back to the one-line form
            return self.exception(exc)
        return self.text(rendered, max_chars=max(1, max_chars))

    # -- internals ---------------------------------------------------------- #

    def _convert(self, node: Any, depth: int, seen: set[int]) -> Any:
        """Recursive worker behind :meth:`value` (bounded, cycle-safe, never raises)."""
        if node is None or isinstance(node, bool):
            return node
        if isinstance(node, Enum):
            return self._convert(node.value, depth, seen)
        if isinstance(node, str):
            return self.text(node)
        if isinstance(node, (int, float)):
            return node
        if isinstance(node, (bytes, bytearray, memoryview)):
            # Binary is never useful in a log line and could be a raw key.
            return f"<bytes:{len(bytes(node))}>"
        getter = getattr(node, "get_secret_value", None)
        if callable(getter):
            return MASK
        if isinstance(node, datetime):
            return node.isoformat()
        if isinstance(node, date):
            return node.isoformat()
        if isinstance(node, Path):
            return self.text(str(node))
        if depth >= self._max_depth:
            return _MAX_DEPTH_MARKER
        identity = id(node)
        if isinstance(node, Mapping):
            if identity in seen:
                return _CYCLE_MARKER
            seen.add(identity)
            try:
                result: dict[str, Any] = {}
                for index, (key, item) in enumerate(node.items()):
                    if index >= self._max_items:
                        result["_truncated"] = _MAX_ITEMS_MARKER
                        break
                    key_text = key if isinstance(key, str) else str(key)
                    key_text = self.text(key_text)
                    if _is_sensitive_key(key):
                        result[key_text] = MASK
                    else:
                        result[key_text] = self._convert(item, depth + 1, seen)
                return result
            finally:
                seen.discard(identity)
        if isinstance(node, (list, tuple, set, frozenset)):
            if identity in seen:
                return _CYCLE_MARKER
            seen.add(identity)
            try:
                items: list[Any] = list(itertools.islice(node, self._max_items))
                truncated = len(node) > self._max_items
                converted = [self._convert(item, depth + 1, seen) for item in items]
                if isinstance(node, (set, frozenset)):
                    try:
                        converted.sort()
                    except TypeError:  # heterogeneous set: keep the iteration order
                        pass
                if truncated:
                    converted.append(_MAX_ITEMS_MARKER)
                return converted
            finally:
                seen.discard(identity)
        return f"<{type(node).__name__}>"


_DEFAULT_REDACTOR: Final[Redactor] = Redactor()


def default_redactor() -> Redactor:
    """Return the shared pattern-only redactor (no configured values, no extra patterns).

    Returns:
        An immutable :class:`Redactor` masking the six §4.8.5 shapes. It is the
        fallback before ``configure_logging`` has installed the configured one.

    Failure modes: none.
    """
    return _DEFAULT_REDACTOR


def redact_text(value: str, *, max_chars: int | None = None) -> str:
    """Redact one string with :func:`default_redactor`.

    Args:
        value: the text to redact.
        max_chars: optional output cap.

    Returns:
        The redacted text. Failure modes: none.
    """
    return _DEFAULT_REDACTOR.text(value, max_chars=max_chars)


def redact_value(node: Any) -> Any:
    """Redact a nested value with :func:`default_redactor`.

    Args:
        node: any value.

    Returns:
        A JSON-serialisable, secret-free structure. Failure modes: none.
    """
    return _DEFAULT_REDACTOR.value(node)


def redact_exception(exc: BaseException) -> str:
    """Render one exception redacted with :func:`default_redactor`.

    Args:
        exc: the exception to render.

    Returns:
        The one-line redacted sentence. Failure modes: none.
    """
    return _DEFAULT_REDACTOR.exception(exc)
