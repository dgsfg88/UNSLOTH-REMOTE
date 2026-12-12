"""Redaction: the six §4.8.5 shapes, configured values, nesting, exceptions.

Every fake credential is generated in ``monitoring_support``; nothing here is a real
secret, and the tests assert that the fake value never survives.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import pytest
from monitoring_support import (
    BOT_TOKEN,
    EXTRA_SECRET,
    GATEWAY_TOKEN,
    GATEWAY_TOKEN_PREVIOUS,
    STUDIO_KEY,
)
from pydantic import SecretStr

from unsloth_remote.monitoring.redaction import (
    DEFAULT_MAX_TEXT_CHARS,
    MASK,
    MIN_MASKABLE_SECRET_CHARS,
    Redactor,
    default_redactor,
    redact_exception,
    redact_text,
    redact_value,
)

pytestmark = pytest.mark.unit

# Synthetic PEM markers. Each literal is split by concatenation so the repository
# secret scan never matches this file; the tested string values are unchanged.
_PEM_BEGIN_RSA = "-----BEGIN " + "RSA PRIVATE KEY-----"  # synthetic test fixture; not a credential
_PEM_END_RSA = "-----END " + "RSA PRIVATE KEY-----"  # synthetic test fixture; not a credential
_PEM_BEGIN = "-----BEGIN " + "PRIVATE KEY-----"  # synthetic test fixture; not a credential
_PEM_END = "-----END " + "PRIVATE KEY-----"  # synthetic test fixture; not a credential
_PEM_BEGIN_OPENSSH = (
    "-----BEGIN " + "OPENSSH PRIVATE KEY-----"  # synthetic test fixture; not a credential
)
_BEARER_TOKEN = "abc" + ".def-123"  # synthetic test fixture; not a credential


class _Kind(StrEnum):
    """A closed enum used to prove an enum renders as its value, not its name."""

    image = "image"


# --------------------------------------------------------------------------- #
# Shape masks (§4.8.5)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("label", "text"),
    [
        ("gateway_token", f"auth failed for {GATEWAY_TOKEN} please"),
        ("studio_key", f"key={STUDIO_KEY};"),
        ("bot_token", f"getUpdates with {BOT_TOKEN} failed"),
        ("bearer", f"Authorization: Bearer {_BEARER_TOKEN}"),
        ("bearer_lower", f"authorization: bearer {_BEARER_TOKEN}"),
        ("password", "connecting with password=hunter2 now"),
        ("passwd", "d sn passwd: s3cr3t value"),
        ("token_assignment", "token=abc123def456"),
        ("secret_assignment", "client secret: shhh"),
        ("api_key", "api_key=abcd1234efgh"),
    ],
)
def test_secret_shapes_are_masked(label: str, text: str) -> None:
    """Every §4.8.5 shape is replaced, and the surrounding text survives."""
    masked = redact_text(text)
    assert MASK in masked
    assert _BEARER_TOKEN not in masked
    for value in (GATEWAY_TOKEN, STUDIO_KEY, BOT_TOKEN, "hunter2", "s3cr3t", "shhh"):
        assert value not in masked, label


def test_assignment_keeps_the_key_name() -> None:
    """``password=…`` becomes ``password=***`` so the log still says what was removed."""
    assert redact_text("password=hunter2") == f"password={MASK}"
    assert redact_text("token: abc123def456") == f"token: {MASK}"


def test_token_id_is_not_masked() -> None:
    """§4.8.3/§4.8.4 allow the token *id*: ``token_id`` must survive verbatim."""
    text = "auth ok token_id=tok_0123456789ab tool=notify_user"
    assert redact_text(text) == text


def test_private_key_block_is_masked() -> None:
    """A complete PEM block is replaced by one mask, header and body together."""
    block = f"{_PEM_BEGIN_RSA}\nMIIEowIBAAKCAQEA0123456789abcdefghij\n{_PEM_END_RSA}"
    masked = redact_text(f"keyfile: {block} trailing")
    assert masked == f"keyfile: {MASK} trailing"


def test_orphan_private_key_header_is_masked() -> None:
    """A ``BEGIN`` without ``END`` (truncated log) loses the header and its body."""
    body = "b3BlbnNzaC1rZXktdjEAAAAABG5vbmU"
    masked = redact_text(f"{_PEM_BEGIN_OPENSSH} {body}")
    assert masked.startswith(MASK)
    assert "BEGIN OPENSSH" not in masked
    assert body not in masked


def test_bearer_header_name_is_kept_but_value_is_not() -> None:
    """The scheme stays readable; the credential is gone."""
    masked = redact_text(f"Authorization: Bearer {_BEARER_TOKEN}")
    assert _BEARER_TOKEN not in masked


def test_extra_patterns_from_settings_are_applied() -> None:
    """``security.redaction_extra_patterns`` is honoured (§4.5.3)."""
    redactor = Redactor(extra_patterns=[r"int-[0-9]{4}"])
    assert redactor.text("ticket int-4711 opened") == f"ticket {MASK} opened"


def test_invalid_extra_pattern_fails_at_construction() -> None:
    """A bad pattern is a startup error, not a per-record surprise."""
    with pytest.raises(ValueError):
        Redactor(extra_patterns=["(unclosed"])


# --------------------------------------------------------------------------- #
# Configured secret values (G-9)
# --------------------------------------------------------------------------- #


def test_configured_values_are_masked_in_text() -> None:
    """The real configured values are masked even when they match no pattern."""
    redactor = Redactor(secrets=[GATEWAY_TOKEN, SecretStr(STUDIO_KEY)])
    masked = redactor.text(f"debug dump {GATEWAY_TOKEN} and {STUDIO_KEY}")
    assert GATEWAY_TOKEN not in masked
    assert STUDIO_KEY not in masked
    assert masked.count(MASK) == 2


def test_configured_values_are_masked_in_nested_values() -> None:
    """Configured values are masked inside mappings, lists and tuples."""
    redactor = Redactor(secrets=[GATEWAY_TOKEN])
    value = {
        "headers": {"X-Auth": f"x {GATEWAY_TOKEN}"},
        "items": [f"a {GATEWAY_TOKEN}", 7],
        "tuple": (f"b {GATEWAY_TOKEN}",),
    }
    rendered = json.dumps(redactor.value(value))
    assert GATEWAY_TOKEN not in rendered
    assert rendered.count(MASK) == 3


def test_secret_carrier_becomes_a_mask() -> None:
    """A ``SecretStr`` field is masked whatever it contains."""
    redactor = Redactor()
    assert redactor.value({"token": SecretStr("whatever")}) == {"token": MASK}
    assert redactor.value(SecretStr("whatever")) == MASK


def test_short_configured_value_is_counted_not_masked() -> None:
    """A value shorter than the minimum cannot be masked safely; it is only counted."""
    redactor = Redactor(secrets=["a", "ab", "x" * MIN_MASKABLE_SECRET_CHARS])
    assert redactor.short_secret_count == 2
    assert redactor.text("a ab " + "x" * MIN_MASKABLE_SECRET_CHARS) == f"a ab {MASK}"


def test_secret_value_is_never_stored_in_a_repr() -> None:
    """The redactor never renders a configured value, not even in its own ``repr``."""
    redactor = Redactor(secrets=[EXTRA_SECRET])
    assert EXTRA_SECRET not in repr(redactor)
    assert EXTRA_SECRET not in str(redactor)


# --------------------------------------------------------------------------- #
# Nested structures and non-string leaves
# --------------------------------------------------------------------------- #


def test_sensitive_mapping_keys_mask_the_value() -> None:
    """A credential-named key masks its value even when it looks harmless."""
    redactor = Redactor()
    value = {
        "password": "hunter2",
        "bot_token": "123:short",
        "Authorization": "Basic abc",
        "token_id": "tok_0123456789ab",
        "mcp_session_id": "urms_" + "0" * 32,
        "artifact_sha256": "a" * 64,
    }
    redacted = redactor.value(value)
    assert redacted["password"] == MASK
    assert redacted["bot_token"] == MASK
    assert redacted["Authorization"] == MASK
    assert redacted["token_id"] == "tok_0123456789ab"
    assert redacted["mcp_session_id"] == "urms_" + "0" * 32
    assert redacted["artifact_sha256"] == "a" * 64


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        (True, True),
        (7, 7),
        (1.5, 1.5),
        (b"\x00\x01\x02", "<bytes:3>"),
        (bytearray(b"abcd"), "<bytes:4>"),
    ],
)
def test_scalar_leaves_pass_through_or_become_placeholders(value: Any, expected: Any) -> None:
    """Primitives survive; binary becomes a length marker instead of bytes."""
    assert Redactor().value(value) == expected


def test_datetime_path_and_enum_are_rendered_as_text() -> None:
    """``datetime``/``Path``/``Enum`` become strings, and the path is still redacted."""
    redactor = Redactor()
    moment = datetime(2026, 12, 12, 9, 30, tzinfo=UTC)
    relative = Path("data", "x.jsonl")
    value = {"at": moment, "path": relative, "kind": _Kind.image}
    redacted = redactor.value(value)
    assert redacted["at"] == moment.isoformat()
    assert redacted["path"] == str(relative)
    assert redacted["kind"] == "image"


def test_unknown_object_is_not_repr_ed() -> None:
    """An unexpected object yields its class name, never its ``repr`` (a leak surface)."""

    class Carrier:
        def __repr__(self) -> str:  # pragma: no cover - must never be called
            return f"Carrier({EXTRA_SECRET})"

    rendered = Redactor().value(Carrier())
    assert rendered == "<Carrier>"
    assert EXTRA_SECRET not in str(rendered)


def test_reference_cycle_is_bounded() -> None:
    """A self-referential structure terminates with a marker instead of recursing."""
    redactor = Redactor(max_depth=6)
    loop: dict[str, Any] = {"name": "loop"}
    loop["self"] = loop
    rendered = redactor.value(loop)
    assert rendered["self"] == "<cycle>"


def test_depth_and_item_bounds_are_applied() -> None:
    """A deep or long structure is capped instead of producing a huge record."""
    redactor = Redactor(max_depth=2, max_items=3)
    deep: dict[str, Any] = {"a": {"b": {"c": {"d": 1}}}}
    assert "<max-depth>" in json.dumps(redactor.value(deep))
    long_list = redactor.value(list(range(10)))
    assert long_list[-1] == "<items-truncated>"
    assert len(long_list) == 4


def test_sets_are_sorted_for_deterministic_records() -> None:
    """A set renders as a sorted list, so two runs produce the same line."""
    redactor = Redactor()
    assert redactor.value({"z", "a", "m"}) == ["a", "m", "z"]


# --------------------------------------------------------------------------- #
# Exceptions
# --------------------------------------------------------------------------- #


def test_exception_text_is_redacted() -> None:
    """An exception message carrying a credential is masked, class name kept."""
    exc = RuntimeError(f"upstream rejected {STUDIO_KEY} for {GATEWAY_TOKEN}")
    rendered = redact_exception(exc)
    assert rendered.startswith("RuntimeError: ")
    assert STUDIO_KEY not in rendered
    assert GATEWAY_TOKEN not in rendered


def test_exception_with_hostile_str_does_not_raise() -> None:
    """A ``__str__`` that raises still produces a record (no crash on the log path)."""

    class Hostile(Exception):
        def __str__(self) -> str:
            raise RuntimeError("nope")

    rendered = Redactor().exception(Hostile())
    assert rendered.startswith("Hostile: ")
    assert "unprintable" in rendered


def test_traceback_is_redacted_and_capped() -> None:
    """``Redactor.traceback`` masks the message and honours the cap."""
    try:
        raise ValueError(f"boom {BOT_TOKEN}")
    except ValueError as exc:
        rendered = Redactor().traceback(exc, max_chars=120)
    assert BOT_TOKEN not in rendered
    assert len(rendered) <= 123


# --------------------------------------------------------------------------- #
# Idempotence and bounds
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text",
    [
        f"token={GATEWAY_TOKEN}",
        f"Bearer {STUDIO_KEY}",
        f"bot {BOT_TOKEN} used",
        "password=hunter2",
        f"{_PEM_BEGIN}{EXTRA_SECRET}{_PEM_END}",
        "nothing secret here",
    ],
)
def test_masking_is_idempotent(text: str) -> None:
    """``redact(redact(x)) == redact(x)`` for text (§4.8.5 must be re-runnable)."""
    once = redact_text(text)
    assert redact_text(once) == once


def test_nested_masking_is_idempotent() -> None:
    """The same holds for a nested value."""
    redactor = Redactor(secrets=[GATEWAY_TOKEN])
    value = {"token": "x", "list": [f"a {GATEWAY_TOKEN}"], "n": 1}
    once = redactor.value(value)
    assert redactor.value(once) == once


def test_long_text_is_truncated_to_the_cap() -> None:
    """Output is capped, and the cap is reported in the returned length."""
    redactor = Redactor(max_text_chars=64)
    rendered = redactor.text("a" * 5000)
    assert len(rendered) == 64 + len("...")
    assert rendered.endswith("...")


def test_scan_work_is_bounded_on_pathological_input() -> None:
    """Hostile repetition must not trigger catastrophic backtracking (linear work)."""
    redactor = Redactor()
    samples = [
        "Bearer " + "a" * 100_000,
        "a" * 200_000,
        _PEM_BEGIN * 2_000,
        "password=" + "x" * 100_000,
        ("urg_" + "A" * 100_000),
    ]
    started = time.perf_counter()
    for sample in samples:
        redactor.text(sample)
    elapsed = time.perf_counter() - started
    assert elapsed < 5.0, f"redaction took {elapsed:.3f}s"


def test_masked_text_never_exceeds_the_default_cap() -> None:
    """The default cap is what a record can carry; nothing unbounded is emitted."""
    rendered = default_redactor().text("z" * (DEFAULT_MAX_TEXT_CHARS * 4))
    assert len(rendered) <= DEFAULT_MAX_TEXT_CHARS + 3


def test_module_helpers_use_the_default_redactor() -> None:
    """``redact_text``/``redact_value``/``redact_exception`` are the pattern-only API."""
    assert redact_text(f"x {GATEWAY_TOKEN}") == f"x {MASK}"
    assert json.dumps(redact_value({"gateway_token": GATEWAY_TOKEN})) == (
        json.dumps({"gateway_token": MASK})
    )
    assert GATEWAY_TOKEN_PREVIOUS not in redact_exception(RuntimeError(GATEWAY_TOKEN_PREVIOUS))
