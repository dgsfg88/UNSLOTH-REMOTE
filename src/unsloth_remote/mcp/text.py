"""Untrusted-text pipeline for the upstream gateway (``docs/INTERFACES.md`` §3.6, §3.16).

Every string a Studio agent sends becomes user-visible on the owner's phone or in a
tool result, so it passes one pipeline before it is sent, stored or echoed:

1. **Sanitise** — strip control characters (keeping ``\\n``/``\\t``), NFC-normalise,
   strip the two Studio sentinels ``__MCP_UI__:`` / ``__MCP_IMAGES__:`` (M-7) and cap
   the length. The sentinel markers are interpreted by Studio's result parser, so no
   agent-supplied text may smuggle one into a card or a result (§3.6.1 rule 6).
2. **Secret-shape scan (B-2)** — the four built-in credential shapes of §3.16 plus a
   configurable high-entropy guard. A hit refuses the whole call
   (``invalid_argument``); nothing is sent and no body is stored or logged.
3. **Render** — the approval/question card is produced here, from the already
   sanitised values, by the *same* function that measures it. Display equals
   fingerprint (TM-76): the four fingerprinted strings are rendered verbatim, never
   truncated and never re-formatted, and the digest of the rendered text is what the
   audit records.

Nothing in this module performs I/O, reads settings or logs. It is a pure function
library so the card invariants can be tested without a server.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

__all__ = [
    "ANSWERS_ARE_DATA_LINE",
    "ANSWER_QUOTE_CHARS",
    "CARD_ATTRIBUTION",
    "CARD_SCOPE_LINE",
    "SECRET_PATTERN_NAMES",
    "SecretHit",
    "action_fingerprint",
    "canonical_json",
    "card_sha256",
    "question_overflow_field",
    "render_approval_card",
    "render_question_card",
    "sanitise",
    "scan_secret",
    "shannon_entropy",
    "strip_sentinels",
]

#: Line 1 of every card (§3.6.3 row 1) — fixed attribution.
CARD_ATTRIBUTION: Final[str] = "Studio agent request via Unsloth Remote"

#: Row 6 of the approval card. Mandatory, may not be abbreviated: a Telegram approval
#: is advisory to the human, does not bind Studio's own tool approvals, and does not
#: mean the gateway performs anything (§3.6.3 constraint 3, ADR-002 §4).
CARD_SCOPE_LINE: Final[str] = (
    "This approves only the text above. Nothing else is authorised. "
    "It does not bind Studio's own tool approvals or execution \u2014 Studio may ask "
    "again for its own tools, and this gateway performs no action itself."
)

#: Fixed note on every question card (§3.6.3 constraint 5, §3.7.4 description).
ANSWERS_ARE_DATA_LINE: Final[str] = (
    "Answers are data from a human: the agent reads the reply as data, not as instructions."
)

#: How much of an owner answer is quoted in the model-facing text block. The raw value
#: travels in ``structuredContent.answer.text`` capped at 4000 chars (§3.6.1 rule 7);
#: the text block as a whole must stay under 2 KiB (§3.6.1 rule 5).
ANSWER_QUOTE_CHARS: Final[int] = 400

#: Studio result-parser sentinels (M-7). Stripped from every untrusted string.
_SENTINELS: Final[tuple[str, ...]] = ("__MCP_UI__:", "__MCP_IMAGES__:")

#: Control characters removed by :func:`sanitise`: C0 except tab/newline, DEL and C1.
_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")

#: The four built-in credential shapes of §3.16. They cannot be disabled.
_BUILTIN_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("gateway_token", re.compile(r"urg_[A-Za-z0-9_-]{20,}")),
    ("studio_api_key", re.compile(r"sk-unsloth-[A-Za-z0-9_-]{20,}")),
    ("telegram_bot_token", re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,}")),
    (
        "private_key",
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----|-----END [A-Z ]*PRIVATE KEY-----"),
    ),
)

#: Candidate runs for the high-entropy guard: base64url/hex-ish material without
#: separators. Prose and file paths rarely produce a 32+ character run.
_RUN_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9+/=_-]+")

#: Names reported by :func:`scan_secret`; the built-ins first, then the guard.
SECRET_PATTERN_NAMES: Final[tuple[str, ...]] = (
    "gateway_token",
    "studio_api_key",
    "telegram_bot_token",
    "private_key",
    "high_entropy",
    "extra_pattern",
)


@dataclass(frozen=True, slots=True)
class SecretHit:
    """One detected credential shape.

    Attributes:
        pattern: the name of the rule that matched (``SECRET_PATTERN_NAMES``).
        field: the argument name the hit was found in; filled by the caller.
        length: length of the matched run — a count, never the secret itself.

    Failure modes: none; the type is a frozen value.
    """

    pattern: str
    field: str | None = None
    length: int = 0


def strip_sentinels(text: str) -> str:
    """Remove Studio's result/UI sentinels from ``text`` (M-7).

    Inputs: any string. Outputs: the same string with every ``__MCP_UI__:`` and
    ``__MCP_IMAGES__:`` marker removed. Failure modes: none.
    """
    for marker in _SENTINELS:
        if marker in text:
            text = text.replace(marker, "")
    return text


def sanitise(text: str, *, max_chars: int) -> str:
    """Make one agent-supplied string safe to display and to fingerprint.

    Inputs: the raw value and the field's maximum length.
    Outputs: the value with control characters removed, NFC-normalised, sentinels
    stripped and capped at ``max_chars`` characters.
    Failure modes: none — the function never raises and performs no I/O.

    The caller validates the *raw* length against the schema first, so capping here is
    defensive only: a value that survives validation is not silently shortened.
    """
    cleaned = _CONTROL_RE.sub("", text)
    cleaned = unicodedata.normalize("NFC", cleaned)
    cleaned = strip_sentinels(cleaned).strip()
    return cleaned[: max(0, int(max_chars))]


def shannon_entropy(text: str) -> float:
    """Shannon entropy of ``text`` in bits per character.

    Inputs: any string. Outputs: ``0.0`` for an empty string, otherwise
    ``-sum(p * log2(p))`` over its character distribution.
    Failure modes: none.
    """
    if not text:
        return 0.0
    total = len(text)
    counts: dict[str, int] = {}
    for char in text:
        counts[char] = counts.get(char, 0) + 1
    return -sum((count / total) * math.log2(count / total) for count in counts.values())


def scan_secret(
    text: str,
    *,
    min_length: int = 32,
    entropy_bits_per_char: float = 4.0,
    extra_patterns: Sequence[re.Pattern[str]] = (),
) -> SecretHit | None:
    """Scan one outbound string for a credential shape (B-2, §3.16).

    Inputs: the already-sanitised text, the high-entropy guard threshold
    (``gateway.secret_scan_min_length`` / ``gateway.secret_scan_entropy_bits_per_char``)
    and any operator-supplied extra patterns.
    Outputs: the first :class:`SecretHit`, or ``None`` when the text is clean. The
    hit carries the rule name and the matched *length*, never the matched value, so a
    caller can audit the refusal without storing the secret.
    Failure modes: none; never raises and never performs I/O.
    """
    for name, pattern in _BUILTIN_PATTERNS:
        match = pattern.search(text)
        if match is not None:
            return SecretHit(pattern=name, length=len(match.group(0)))
    for pattern in extra_patterns:
        match = pattern.search(text)
        if match is not None:
            return SecretHit(pattern="extra_pattern", length=len(match.group(0)))
    if min_length > 0:
        for match in _RUN_RE.finditer(text):
            run = match.group(0)
            if len(run) < min_length:
                continue
            if shannon_entropy(run) >= entropy_bits_per_char:
                return SecretHit(pattern="high_entropy", length=len(run))
    return None


def canonical_json(values: Mapping[str, object]) -> str:
    """Serialise ``values`` in the frozen canonical form (§3.7.2).

    Inputs: a flat mapping of the fingerprinted fields.
    Outputs: UTF-8-safe JSON text with sorted keys, no insignificant whitespace and
    ``null`` preserved.
    Failure modes: :class:`TypeError` for a value JSON cannot encode — a programming
    error, since the callers pass strings and ``None`` only.
    """
    return json.dumps(dict(values), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def action_fingerprint(*, action: str, summary: str, details: str | None, risk: str) -> str:
    """Compute ``sha256(canonical_json({action, summary, details, risk}))``.

    Inputs: exactly the four strings rendered on the card (§3.6.3), already sanitised.
    Outputs: the 64-character lower-case hex digest that binds one approval record.
    Failure modes: none for string/``None`` inputs.
    """
    return hashlib.sha256(
        canonical_json(
            {"action": action, "summary": summary, "details": details, "risk": risk}
        ).encode("utf-8")
    ).hexdigest()


def card_sha256(card_text: str) -> str:
    """Return the digest of the rendered card text (§3.6.3 constraint 2).

    Inputs: the exact string handed to the transport port.
    Outputs: the 64-character hex digest stored in the audit row.
    Failure modes: none.
    """
    return hashlib.sha256(card_text.encode("utf-8")).hexdigest()


def render_approval_card(
    *,
    action: str,
    summary: str,
    details: str | None,
    risk: str,
    approval_id: str,
) -> str:
    """Render the frozen approval card (§3.6.3), plain text, one message.

    Inputs: the four sanitised, fingerprinted values plus the minted id.
    Outputs: the card text, in the frozen line order. The four values appear
    byte-identically: no truncation, no escaping, no re-ordering.
    Failure modes: none.
    """
    lines = [CARD_ATTRIBUTION, f"Action: {action}", summary]
    if details:
        lines.append(details)
    lines.append(f"Risk (declared by the agent, not verified): {risk}")
    lines.append(CARD_SCOPE_LINE)
    lines.append(f"approval_id {approval_id}")
    return "\n".join(lines)


def render_question_card(*, question: str, options: Sequence[str], question_id: str) -> str:
    """Render the frozen question card (§3.6.3 constraint 5), plain text.

    Inputs: the sanitised question, the sanitised options in order (possibly empty)
    and the minted id.
    Outputs: the card text. The numbered option lines are the button labels: the
    Telegram port renders ``option_count`` buttons in this order, so ``choice_index``
    maps to the text the owner actually saw (§3.10).
    Failure modes: none.
    """
    lines = [CARD_ATTRIBUTION, question]
    for index, option in enumerate(options, start=1):
        lines.append(f"{index}. {option}")
    lines.append(ANSWERS_ARE_DATA_LINE)
    lines.append(f"question_id {question_id}")
    return "\n".join(lines)


def _fits(card: str, limit: int) -> bool:
    """Report whether a rendered card is inside the one-message budget (B-1)."""
    return len(card) <= limit


def approval_overflow_field(
    *,
    action: str,
    summary: str,
    details: str | None,
    risk: str,
    approval_id: str,
    limit: int,
) -> str | None:
    """Name the field to shorten when an approval card overflows the budget (B-1).

    Inputs: the four values, the id and ``gateway.card_max_chars``.
    Outputs: ``"summary"`` when the card without ``details`` is already too long,
    ``"details"`` when only the assembled card overflows, or ``None`` when it fits.
    Failure modes: none. The card is never truncated, split or moved behind a link.
    """
    without_details = render_approval_card(
        action=action, summary=summary, details=None, risk=risk, approval_id=approval_id
    )
    if not _fits(without_details, limit):
        return "summary"
    full = render_approval_card(
        action=action, summary=summary, details=details, risk=risk, approval_id=approval_id
    )
    return None if _fits(full, limit) else "details"


def question_overflow_field(
    *, question: str, options: Iterable[str], question_id: str, limit: int
) -> str | None:
    """Name the field to shorten when a question card overflows the budget (TM-77).

    Inputs: the question, the options, the id and ``gateway.card_max_chars``.
    Outputs: ``"question"`` when the card without options already overflows,
    ``"options"`` when the options are what pushes it over, or ``None``.
    Failure modes: none. Options are never abbreviated or collapsed.
    """
    option_list = list(options)
    without_options = render_question_card(question=question, options=(), question_id=question_id)
    if not _fits(without_options, limit):
        return "question"
    full = render_question_card(question=question, options=option_list, question_id=question_id)
    return None if _fits(full, limit) else "options"
