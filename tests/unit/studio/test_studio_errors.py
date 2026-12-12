"""The §4.4.2 mapping of Studio failures, and its redaction guarantees (task P4-1).

These tests pin the two things a reviewer must be able to check without a Studio: which
frozen code each status becomes (no invented code is allowed to appear), and that
nothing from Studio's error body, headers or a raw exception can reach an error's
fields.
"""

from __future__ import annotations

import json

import pytest
from studio_support import STUDIO_KEY

from unsloth_remote.errors import ERROR_SPECS
from unsloth_remote.studio.errors import (
    AUTH_REJECTED,
    BUSY,
    CONFLICT,
    INTERNAL,
    MAX_RETRY_AFTER_S,
    ROUTE_MISSING,
    STREAM_ERROR,
    STUDIO_ERROR_CODES,
    TIMEOUT,
    UNAVAILABLE,
    VALIDATION,
    StudioError,
    UpstreamError,
    classify_status,
    error_for_status,
    parse_upstream_error,
)

pytestmark = pytest.mark.unit


def test_every_studio_code_is_a_frozen_row_of_the_taxonomy() -> None:
    """A code that §4.4.2 does not define cannot be raised (§4.4.1)."""
    assert STUDIO_ERROR_CODES <= set(ERROR_SPECS)
    assert {
        AUTH_REJECTED,
        BUSY,
        CONFLICT,
        INTERNAL,
        ROUTE_MISSING,
        STREAM_ERROR,
        TIMEOUT,
        UNAVAILABLE,
        VALIDATION,
    } == STUDIO_ERROR_CODES


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, VALIDATION),
        (401, AUTH_REJECTED),
        (403, AUTH_REJECTED),
        (404, ROUTE_MISSING),
        (405, ROUTE_MISSING),
        (409, CONFLICT),
        (413, VALIDATION),
        (415, VALIDATION),
        (422, VALIDATION),
        (429, BUSY),
        (500, UNAVAILABLE),
        (501, UNAVAILABLE),
        (502, UNAVAILABLE),
        (503, BUSY),
        (504, UNAVAILABLE),
        (302, INTERNAL),
        (207, INTERNAL),
        (0, INTERNAL),
    ],
)
def test_classify_status_matches_the_documented_matrix(status: int, expected: str) -> None:
    """Every status of ``docs/STUDIO_API.md`` §2.2 lands on the documented code."""
    assert classify_status(status) == expected


def test_retryability_comes_from_the_frozen_row() -> None:
    """The client does not re-classify: it inherits §4.4.2's "Retryable" column."""
    cases = {
        AUTH_REJECTED: False,
        ROUTE_MISSING: False,
        VALIDATION: False,
        CONFLICT: True,
        BUSY: True,
        UNAVAILABLE: True,
        TIMEOUT: True,
        STREAM_ERROR: False,
        INTERNAL: True,
    }
    for code, expected in cases.items():
        assert ERROR_SPECS[code].retryable is expected


def test_an_openai_envelope_is_reduced_to_identifiers() -> None:
    """``/v1`` shape: type/code/param survive, the human message does not."""
    body = json.dumps(
        {
            "error": {
                "message": "The model 'x' does not exist",
                "type": "not_found_error",
                "param": "id",
                "code": "model_not_found",
            }
        }
    ).encode()
    parsed = parse_upstream_error(body)
    assert parsed == UpstreamError(kind="not_found_error", code="model_not_found", param="id")


def test_an_app_detail_envelope_yields_no_identifiers() -> None:
    """``/api`` shape: a ``detail`` string carries no identifier, so nothing is kept."""
    assert parse_upstream_error(b'{"detail":"Not authenticated"}') == UpstreamError()


def test_a_validation_detail_array_yields_its_first_location_entry() -> None:
    """A FastAPI ``detail`` array names the offending field, which is safe to keep."""
    body = b'{"detail":[{"type":"missing","loc":["query","threadId"],"msg":"Field required"}]}'
    assert parse_upstream_error(body) == UpstreamError(param="query")


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"   ",
        b"not json at all",
        b'["a", "list"]',
        b'{"error": "a string, not an object"}',
        b'{"detail": []}',
        b'{"detail": [{"loc": []}]}',
        b'{"error": {"type": 42, "code": ["x"], "param": {"a": 1}}}',
        b"\xff\xfe\x00binary",
    ],
)
def test_a_hostile_or_unknown_body_yields_an_empty_view(body: bytes) -> None:
    """Malformed input never raises and never keeps a field."""
    assert parse_upstream_error(body) == UpstreamError()


def test_a_token_shaped_or_oversized_identifier_is_dropped() -> None:
    """Only short identifiers pass: a credential or free text in ``param`` is discarded."""
    verbatim = STUDIO_KEY
    body = json.dumps(
        {
            "error": {
                "message": "boom",
                "type": "x" * 200,
                "param": verbatim,
                "code": "line\nbreak",
            }
        }
    ).encode()
    parsed = parse_upstream_error(body)
    assert parsed.kind is None
    assert parsed.param is None
    assert parsed.code is None


def test_studio_error_refuses_a_code_that_the_taxonomy_does_not_define() -> None:
    """The four brief-only names have no §4.4.2 row and must not be constructible."""
    for invented in (
        "studio_not_found",
        "studio_rate_limited",
        "studio_error",
        "studio_payload_invalid",
    ):
        with pytest.raises(ValueError):
            StudioError(invented, method="GET", route="/v1/models")


def test_studio_error_refuses_a_zero_attempt_count() -> None:
    """A failure always happened at least once."""
    with pytest.raises(ValueError):
        StudioError(UNAVAILABLE, method="GET", route="/v1/models", attempts=0)


def test_error_for_status_sets_the_field_only_for_a_validation_failure() -> None:
    """``field`` is a request-shape concept; a 404 must not borrow it."""
    body = b'{"error":{"type":"invalid_request_error","param":"messages","code":null}}'
    validation = error_for_status(400, body, method="POST", route="/v1/chat/completions")
    assert validation.code == VALIDATION
    assert validation.field == "messages"
    assert "messages" in validation.user_message

    missing = error_for_status(404, body, method="GET", route="/v1/models")
    assert missing.code == ROUTE_MISSING
    assert missing.field is None


def test_the_error_carries_the_route_the_status_and_the_attempt_count() -> None:
    """Operator-facing attributes are present and free of any body."""
    error = error_for_status(
        429,
        b'{"error":{"code":"rate_limited","message":"slow down"}}',
        method="get",
        route="/v1/models",
        corr_id="corr_0123456789abcdef",
        attempts=2,
        retry_after_s=7,
    )
    assert error.code == BUSY
    assert error.method == "GET"
    assert error.route == "/v1/models"
    assert error.status == 429
    assert error.attempts == 2
    assert error.retry_after_s == 7
    assert error.corr_id == "corr_0123456789abcdef"
    assert error.upstream.code == "rate_limited"
    assert error.context["route"] == "/v1/models"
    assert error.context["status"] == "429"
    # §4.4.2 renders {retry_after} into the ``studio_busy`` sentence.
    assert "7s" in error.user_message


def test_a_conflict_renders_the_identifier_studio_reported() -> None:
    """``studio_conflict``'s frozen sentence names the machine-readable status code."""
    error = error_for_status(
        409,
        b'{"detail":"iso_9001_busy"}',
        method="POST",
        route="/api/train/start",
    )
    assert error.code == CONFLICT
    assert error.upstream.code is None  # a ``detail`` string carries no identifier
    assert "Studio is busy" in error.user_message


def test_a_retry_after_is_clamped_to_a_sane_maximum() -> None:
    """A hostile hint cannot become a week-long sentence or an unbounded wait."""
    error = StudioError(BUSY, method="GET", route="/v1/models", retry_after_s=10_000_000)
    assert error.retry_after_s == MAX_RETRY_AFTER_S


def test_the_error_never_contains_the_body_a_token_or_an_exception() -> None:
    """The last line of defence: nothing from the wire is echoed."""
    body = json.dumps(
        {"error": {"message": f"key {STUDIO_KEY} is invalid", "type": "auth", "code": None}}
    ).encode()
    error = error_for_status(401, body, method="GET", route="/v1/models")
    rendered = " ".join(
        [str(error), repr(error), error.user_message, json.dumps(error.context), error.message]
    )
    assert STUDIO_KEY not in rendered
    assert "is invalid" not in rendered
    # The taxonomy sentence is fixed vocabulary, <= 300 chars (§4.4.1).
    assert len(error.user_message) <= 300


def test_the_user_message_is_always_rendered_even_without_a_status() -> None:
    """A transport failure has no status but still gets a complete sentence."""
    for code in sorted(STUDIO_ERROR_CODES):
        error = StudioError(code, method="GET", route="/v1/models")
        assert error.user_message
        assert len(error.user_message) <= 300
        assert error.status is None
