"""Behaviour of the single Studio HTTP transport (task P4-1).

Every test here is offline: responses come from an ``httpx.MockTransport`` script, the
clock is a :class:`~unsloth_remote.monitoring.clock.ManualClock` that teleports instead
of sleeping, and the credential is a documented-shape placeholder.

The brief's required cases are all present: success, 401, 403, 404, 409, 429 with
``Retry-After``, a retried gateway error then success, timeout, malformed JSON, "no
retry on 401", "token absent from logs and errors", correlation, ``aclose`` and
streaming close. Two deliberate decisions are asserted rather than hidden: a ``500``
is not retried (the brief's normative retry list is 429/502/503/504), and a body over
the client cap is refused before it is buffered.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator

import httpx
import pytest
from studio_support import (
    BASE_URL,
    MONITOR_ID,
    START_MONO,
    STUDIO_KEY,
    BodyStream,
    BrokenStream,
    capture_logs,
    json_response,
    make_client,
    opened,
    records,
    sse_response,
    studio_settings,
)

from unsloth_remote.config import SECRET_STUDIO_API_KEY, ConfigError
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.studio import StudioClient, StudioError, StudioStream, UpstreamError

pytestmark = pytest.mark.unit

_CORR = re.compile(r"^corr_[0-9a-f]{16}$")
_OPENAI_401 = {
    "error": {
        "message": "Not authenticated",
        "type": "authentication_error",
        "param": None,
        "code": None,
    }
}


# --------------------------------------------------------------------------- #
# Success
# --------------------------------------------------------------------------- #


async def test_a_successful_get_returns_parsed_json_and_the_monitor_id() -> None:
    """One 200 GET: parsed document, headers, monitor id, one attempt, real corr id."""
    response = json_response(
        200,
        {"object": "list", "data": [{"id": "unsloth/Qwen3.6-27B"}]},
        headers={"x-unsloth-monitor-id": MONITOR_ID},
    )
    async with opened(response) as (client, requests):
        result = await client.get("/v1/models")

    assert result.ok is True
    assert result.status == 200
    assert result.data["object"] == "list"
    assert result.data["data"] == [{"id": "unsloth/Qwen3.6-27B"}]
    assert result.monitor_id == MONITOR_ID
    assert result.attempts == 1
    assert result.method == "GET"
    assert result.route == "/v1/models"
    assert result.latency_ms >= 0
    assert _CORR.fullmatch(result.corr_id) is not None
    assert result.header("X-Unsloth-Monitor-Id") == MONITOR_ID
    assert result.header("x-absent") is None
    assert len(requests) == 1
    assert str(requests[0].url) == f"{BASE_URL}/v1/models"


async def test_the_credential_travels_only_in_the_authorization_header() -> None:
    """Bearer from ``SecretStr``; no ``X-API-Key``, no credential in the URL."""
    async with opened(json_response(200, {})) as (client, requests):
        await client.get("/v1/status")

    request = requests[0]
    assert request.headers["authorization"] == f"Bearer {STUDIO_KEY}"
    assert "x-api-key" not in request.headers
    assert STUDIO_KEY not in str(request.url)
    assert request.headers["accept"] == "application/json"


async def test_a_post_sends_the_json_body_and_stringifies_the_query() -> None:
    """The request document reaches Studio as JSON; query values are strings."""
    async with opened(json_response(200, {"ok": True})) as (client, requests):
        result = await client.post(
            "/v1/chat/count_tokens",
            json={"messages": [{"role": "user", "content": "hi"}]},
            params={"limit": 5, "cursor": None},
        )

    assert result.data == {"ok": True}
    assert json.loads(requests[0].content) == {"messages": [{"role": "user", "content": "hi"}]}
    assert requests[0].url.params["limit"] == "5"
    assert "cursor" not in requests[0].url.params


async def test_an_empty_body_and_a_bytes_body_are_both_supported() -> None:
    """An empty 2xx body is ``None``; ``expect_json=False`` returns the capped bytes."""
    async with opened(
        httpx.Response(204),
        httpx.Response(200, content=b"\x00\x01binary", headers={"content-type": "text/plain"}),
    ) as (client, _requests):
        empty = await client.get("/api/inference/loaded-models")
        raw = await client.get("/v1/models/artifact", expect_json=False)

    assert empty.data is None
    assert raw.data == b"\x00\x01binary"


async def test_a_read_timeout_can_be_overridden_per_call() -> None:
    """The catalog and first-chat budgets are per request, not client-wide (§5.3)."""
    async with opened(json_response(200, {})) as (client, _requests):
        result = await client.get("/v1/models", read_timeout_s=600)
        assert result.status == 200
        with pytest.raises(ValueError):
            await client.get("/v1/models", read_timeout_s=0)


# --------------------------------------------------------------------------- #
# Typed errors, and the retry decision that goes with each
# --------------------------------------------------------------------------- #


async def test_a_401_is_studio_auth_rejected_and_never_retried() -> None:
    """401 is terminal: one attempt, even though a second response is scripted."""
    async with opened(json_response(401, _OPENAI_401), json_response(200, {})) as (
        client,
        requests,
    ):
        with pytest.raises(StudioError) as caught:
            await client.get("/v1/models")

    error = caught.value
    assert error.code == "studio_auth_rejected"
    assert error.retryable is False
    assert error.status == 401
    assert error.attempts == 1
    assert len(requests) == 1
    assert error.upstream.kind == "authentication_error"
    # §4.4.2: the sentence tells the owner to mint a new key, and never echoes one.
    assert "Settings" in error.user_message
    assert STUDIO_KEY not in error.user_message


async def test_a_403_is_studio_auth_rejected_and_never_retried() -> None:
    """403 shares the auth code: §4.4.2 has one row for "Studio rejected the key"."""
    async with opened(json_response(403, {"detail": "forbidden"}), json_response(200, {})) as (
        client,
        requests,
    ):
        with pytest.raises(StudioError) as caught:
            await client.get("/v1/models")

    assert caught.value.code == "studio_auth_rejected"
    assert caught.value.retryable is False
    assert len(requests) == 1


async def test_a_404_names_the_route_as_studio_route_missing() -> None:
    """404 is route drift, terminal, and the sentence names the route (§4.4.2)."""
    async with opened(json_response(404, {"detail": "API endpoint not found"})) as (
        client,
        requests,
    ):
        with pytest.raises(StudioError) as caught:
            await client.get("/api/does-not-exist")

    error = caught.value
    assert error.code == "studio_route_missing"
    assert error.retryable is False
    assert error.route == "/api/does-not-exist"
    assert "/api/does-not-exist" in error.user_message
    assert len(requests) == 1


async def test_a_404_keeps_the_model_not_found_marker_for_p4_3() -> None:
    """The envelope's ``code`` survives as an identifier, so P4-3 can map studio_no_model."""
    body = {
        "error": {
            "message": "The model 'x' is not downloaded on this server.",
            "type": "not_found_error",
            "param": "model",
            "code": "model_not_found",
        }
    }
    async with opened(json_response(404, body)) as (client, _requests):
        with pytest.raises(StudioError) as caught:
            await client.get("/v1/models/x")

    assert caught.value.upstream.code == "model_not_found"
    assert caught.value.upstream.param == "model"
    # The upstream *message* is deliberately discarded, never carried in the error.
    assert "is not downloaded" not in str(caught.value)


async def test_a_409_is_retryable_but_not_retried_by_the_client() -> None:
    """409 → ``studio_conflict`` (a retryable hint), one attempt: not a GET retry."""
    async with opened(json_response(409, {"detail": "training already running"})) as (
        client,
        requests,
    ):
        with pytest.raises(StudioError) as caught:
            await client.get("/api/train/status")

    assert caught.value.code == "studio_conflict"
    assert caught.value.retryable is True
    assert len(requests) == 1


async def test_a_400_names_the_field_from_the_envelope() -> None:
    """§2.2: a ``/v1`` schema violation is 400; the ``param`` becomes the field."""
    body = {
        "error": {
            "message": "messages: Field required",
            "type": "invalid_request_error",
            "param": "messages",
            "code": None,
        }
    }
    async with opened(json_response(400, body)) as (client, _requests):
        with pytest.raises(StudioError) as caught:
            await client.post("/v1/chat/completions", json={})

    assert caught.value.code == "studio_validation"
    assert caught.value.field == "messages"
    assert caught.value.retryable is False
    assert "messages" in caught.value.user_message


async def test_a_422_detail_array_yields_the_offending_query_field() -> None:
    """The FastAPI ``detail`` array is read for its first ``loc`` entry only."""
    body = {"detail": [{"type": "missing", "loc": ["query", "threadId"], "msg": "Field required"}]}
    async with opened(json_response(422, body)) as (client, _requests):
        with pytest.raises(StudioError) as caught:
            await client.get("/api/inference/chat-runs/active")

    assert caught.value.code == "studio_validation"
    assert caught.value.field == "query"


async def test_a_502_is_retried_and_then_succeeds() -> None:
    """A gateway error is idempotent-safe: exactly one retry, exact jittered backoff."""
    clock = ManualClock(monotonic=START_MONO)
    async with opened(
        json_response(502, {"detail": "bad gateway"}),
        json_response(200, {"status": "alive"}),
        clock=clock,
    ) as (client, requests):
        result = await client.get("/api/liveness")

    assert result.data == {"status": "alive"}
    assert result.attempts == 2
    assert len(requests) == 2
    # rand() == 1.0 → the nominal backoff: 0.25 s * 2**0.
    assert clock.monotonic() == pytest.approx(START_MONO + 0.25)


async def test_a_500_is_not_retried() -> None:
    """Deliberate: the brief's normative retry list is 429/502/503/504 only."""
    async with opened(json_response(500, {"detail": "boom"}), json_response(200, {})) as (
        client,
        requests,
    ):
        with pytest.raises(StudioError) as caught:
            await client.get("/v1/status")

    assert caught.value.code == "studio_unavailable"
    assert caught.value.retryable is True
    assert caught.value.attempts == 1
    assert len(requests) == 1


async def test_a_503_is_studio_busy_and_retried_within_the_budget() -> None:
    """503 → ``studio_busy`` (§4.2.4), retried once, honouring ``Retry-After``."""
    clock = ManualClock(monotonic=START_MONO)
    async with opened(
        json_response(503, {"detail": "overloaded"}, headers={"retry-after": "3"}),
        json_response(200, {}),
        clock=clock,
    ) as (client, requests):
        result = await client.get("/v1/status")

    assert result.attempts == 2
    assert len(requests) == 2
    assert clock.monotonic() == pytest.approx(START_MONO + 3)


async def test_a_429_honours_retry_after_then_succeeds() -> None:
    """The delay comes from ``Retry-After``, not from the backoff curve."""
    clock = ManualClock(monotonic=START_MONO)
    async with opened(
        json_response(429, {"error": {"code": "rate_limited"}}, headers={"retry-after": "2"}),
        json_response(200, {"ok": True}),
        clock=clock,
    ) as (client, _requests):
        result = await client.get("/v1/models")

    assert result.attempts == 2
    assert clock.monotonic() == pytest.approx(START_MONO + 2)


async def test_a_retry_after_of_zero_retries_immediately() -> None:
    """A hostile ``Retry-After: 0`` must not stall the caller."""
    clock = ManualClock(monotonic=START_MONO)
    async with opened(
        json_response(429, {}, headers={"retry-after": "0"}),
        json_response(200, {}),
        clock=clock,
    ) as (client, _requests):
        result = await client.get("/v1/models")

    assert result.attempts == 2
    assert clock.monotonic() == pytest.approx(START_MONO)


async def test_a_long_retry_after_is_not_slept_beyond_the_budget() -> None:
    """A 600 s ``Retry-After`` is reported, never slept: the call fails at once."""
    clock = ManualClock(monotonic=START_MONO)
    async with opened(
        json_response(429, {}, headers={"retry-after": "600"}),
        json_response(200, {}),
        clock=clock,
    ) as (client, requests):
        with pytest.raises(StudioError) as caught:
            await client.get("/v1/models")

    assert caught.value.code == "studio_busy"
    assert caught.value.retry_after_s == 600
    assert caught.value.attempts == 1
    assert len(requests) == 1
    assert clock.monotonic() == pytest.approx(START_MONO)


async def test_the_retry_budget_stops_the_second_retry() -> None:
    """With ``max_retries=3`` a 20 s + 20 s sequence overruns a 30 s budget at attempt 2."""
    clock = ManualClock(monotonic=START_MONO)
    async with opened(
        json_response(429, {}, headers={"retry-after": "20"}),
        json_response(429, {}, headers={"retry-after": "20"}),
        json_response(200, {}),
        clock=clock,
        settings=studio_settings(max_retries=3),
        retry_budget_s=30.0,
    ) as (client, requests):
        with pytest.raises(StudioError) as caught:
            await client.get("/v1/models")

    assert caught.value.attempts == 2
    assert len(requests) == 2
    assert clock.monotonic() == pytest.approx(START_MONO + 20)


async def test_max_retries_zero_never_retries() -> None:
    """``studio.max_retries = 0`` disables the retry loop entirely."""
    async with opened(
        json_response(503, {}),
        json_response(200, {}),
        settings=studio_settings(max_retries=0),
    ) as (client, requests):
        with pytest.raises(StudioError) as caught:
            await client.get("/v1/status")

    assert caught.value.attempts == 1
    assert len(requests) == 1


async def test_a_post_is_never_retried() -> None:
    """A non-idempotent request gets one attempt; a 503 is not retried."""
    async with opened(json_response(503, {}), json_response(200, {})) as (client, requests):
        with pytest.raises(StudioError) as caught:
            await client.post("/v1/chat/completions", json={"messages": []})

    assert caught.value.code == "studio_busy"
    assert len(requests) == 1


async def test_a_timeout_is_studio_timeout_and_is_not_retried() -> None:
    """Connect/read timeouts are P4-6's reconnect concern, not a per-call retry."""
    async with opened(
        httpx.ReadTimeout("read timed out"),
        json_response(200, {}),
    ) as (client, requests):
        with pytest.raises(StudioError) as caught:
            await client.get("/v1/models")

    error = caught.value
    assert error.code == "studio_timeout"
    assert error.retryable is True
    assert error.status is None
    assert error.reason == "timeout_read"
    assert len(requests) == 1


async def test_a_connect_timeout_is_named_separately_from_a_read_timeout() -> None:
    """The ``reason`` token distinguishes the timeout phase for the operator."""
    async with opened(httpx.ConnectTimeout("connect timed out")) as (client, _requests):
        with pytest.raises(StudioError) as caught:
            await client.get("/api/health")

    assert caught.value.code == "studio_timeout"
    assert caught.value.reason == "timeout_connect"


async def test_a_connect_error_is_studio_unavailable() -> None:
    """Studio down is retryable and distinct from an auth failure (§4.2.4)."""
    async with opened(httpx.ConnectError("connection refused")) as (client, requests):
        with pytest.raises(StudioError) as caught:
            await client.get("/api/health")

    error = caught.value
    assert error.code == "studio_unavailable"
    assert error.retryable is True
    assert error.reason == "connect_failed"
    assert len(requests) == 1


async def test_malformed_json_is_a_payload_failure() -> None:
    """A 2xx body that is not JSON cannot be parsed: the caller must not see a crash."""
    async with opened(httpx.Response(200, content=b"{not json")) as (client, _requests):
        with pytest.raises(StudioError) as caught:
            await client.get("/v1/status")

    assert caught.value.code == "internal"
    assert caught.value.reason == "payload_invalid"
    assert caught.value.status == 200


async def test_an_oversized_body_is_refused_before_it_is_buffered() -> None:
    """The cap is enforced on ``Content-Length`` and again on every chunk."""
    async with opened(
        json_response(200, {"pad": "x" * 200}),
        max_response_bytes=32,
    ) as (client, _requests):
        with pytest.raises(StudioError) as caught:
            await client.get("/api/inference/status")

    assert caught.value.code == "internal"
    assert caught.value.reason == "payload_oversize"


async def test_an_unannounced_oversized_body_is_refused_by_the_chunk_check() -> None:
    """With no ``Content-Length`` the cap is still enforced while streaming the body."""
    body = b"{" + b'"pad":"' + b"y" * 200 + b'"}'
    async with opened(
        httpx.Response(200, stream=BodyStream(body)),
        max_response_bytes=64,
    ) as (client, _requests):
        with pytest.raises(StudioError) as caught:
            await client.get("/api/inference/status")

    assert caught.value.reason == "payload_oversize"


async def test_an_oversized_error_body_is_truncated_not_raised() -> None:
    """Only identifiers are parsed from an error body, so a huge one is discarded."""
    async with opened(
        httpx.Response(500, content=b'{"detail":"' + b"y" * 200_000 + b'"}'),
    ) as (client, _requests):
        with pytest.raises(StudioError) as caught:
            await client.get("/v1/status")

    assert caught.value.code == "studio_unavailable"
    assert caught.value.upstream == UpstreamError()


async def test_a_broken_normal_body_is_studio_unavailable() -> None:
    """A connection reset while a non-stream body arrives is a transport failure."""
    async with opened(httpx.Response(200, stream=BrokenStream(b'{"partial":'))) as (
        client,
        _requests,
    ):
        with pytest.raises(StudioError) as caught:
            await client.get("/v1/status")

    assert caught.value.code == "studio_unavailable"
    assert caught.value.reason == "transport_error"


# --------------------------------------------------------------------------- #
# Correlation, redaction and the structured record
# --------------------------------------------------------------------------- #


async def test_a_caller_correlation_id_reaches_the_record_and_the_error() -> None:
    """§4.4.3: the trigger's corr_id is propagated, not re-minted."""
    cid = "corr_0123456789abcdef"
    with capture_logs("DEBUG") as stream:
        async with opened(json_response(404, {"detail": "nope"})) as (client, _requests):
            with pytest.raises(StudioError) as caught:
                await client.get("/v1/nope", corr_id=cid)

    assert caught.value.corr_id == cid
    assert caught.value.correlation_id == cid
    [record] = [item for item in records(stream) if item.get("event") == "studio.request"]
    assert record["corr_id"] == cid
    assert record["logger"].startswith("unsloth_remote.studio")


async def test_one_record_per_attempt_carries_the_contract_fields() -> None:
    """Success is DEBUG, a retried attempt is WARNING, and both share the corr_id."""
    with capture_logs("DEBUG") as stream:
        async with opened(
            json_response(503, {}, headers={"retry-after": "1"}),
            json_response(200, {"ok": True}, headers={"x-unsloth-monitor-id": MONITOR_ID}),
        ) as (client, _requests):
            result = await client.get("/v1/models")

    attempts = [item for item in records(stream) if item.get("event") == "studio.request"]
    assert len(attempts) == 2

    retried, succeeded = attempts
    assert retried["level"] == "WARNING"
    assert retried["outcome"] == "retry"
    assert retried["error_code"] == "studio_busy"
    assert retried["status"] == 503
    assert retried["attempt"] == 1
    assert retried["method"] == "GET"
    assert retried["route"] == "/v1/models"
    assert isinstance(retried["latency_ms"], int)
    assert retried["retry_after_s"] == 1

    assert succeeded["level"] == "DEBUG"
    assert succeeded["outcome"] == "ok"
    assert succeeded["attempt"] == 2
    assert succeeded["studio_monitor_id"] == MONITOR_ID
    assert "error_code" not in succeeded
    assert succeeded["corr_id"] == retried["corr_id"] == result.corr_id


async def test_a_successful_call_is_silent_at_the_default_level() -> None:
    """A successful attempt is DEBUG, so an INFO log stays quiet on the happy path."""
    with capture_logs("INFO") as stream:
        async with opened(json_response(200, {})) as (client, _requests):
            await client.get("/v1/models")

    assert [item for item in records(stream) if item.get("event") == "studio.request"] == []


async def test_a_final_failure_is_one_error_record() -> None:
    """The attempt that ends the request is logged once, at ERROR, with its code."""
    with capture_logs("INFO") as stream:
        async with opened(json_response(401, _OPENAI_401)) as (client, _requests):
            with pytest.raises(StudioError):
                await client.get("/v1/models")

    [record] = [item for item in records(stream) if item.get("event") == "studio.request"]
    assert record["level"] == "ERROR"
    assert record["outcome"] == "error"
    assert record["error_code"] == "studio_auth_rejected"
    assert record["status"] == 401
    assert record["attempt"] == 1


async def test_the_api_key_never_reaches_a_record_an_error_or_a_repr() -> None:
    """SR-34: no header, body or token in a log line, an error or a ``repr``."""
    leaked = f'{{"detail":"key {STUDIO_KEY} leaked"}}'.encode()
    with capture_logs("DEBUG") as stream:
        async with opened(
            httpx.Response(500, content=leaked),
            json_response(401, _OPENAI_401),
        ) as (client, _requests):
            with pytest.raises(StudioError) as unavailable:
                await client.get("/v1/models")
            with pytest.raises(StudioError) as rejected:
                await client.get("/v1/models")
            rendered = repr(client) + str(client)

    raw = stream.getvalue()
    assert STUDIO_KEY not in raw
    assert "authorization" not in raw.lower()
    assert "bearer" not in raw.lower()
    for error in (unavailable.value, rejected.value):
        assert STUDIO_KEY not in str(error)
        assert STUDIO_KEY not in repr(error)
        assert STUDIO_KEY not in error.user_message
        assert STUDIO_KEY not in json.dumps(error.context)
    assert STUDIO_KEY not in rendered
    assert "max_retries" in rendered  # the repr is still useful


async def test_the_logged_route_drops_the_query_string() -> None:
    """A query value is not part of the logged route (§4.8.3: no free text)."""
    with capture_logs("DEBUG") as stream:
        async with opened(json_response(200, {})) as (client, _requests):
            await client.get("/v1/status?model=secret-ish-value")

    [record] = [item for item in records(stream) if item.get("event") == "studio.request"]
    assert record["route"] == "/v1/status"
    assert "secret-ish-value" not in json.dumps(record)


# --------------------------------------------------------------------------- #
# Guards: absolute URLs, forged headers, a closed client, a missing key
# --------------------------------------------------------------------------- #


async def test_an_absolute_url_is_refused_and_nothing_is_sent() -> None:
    """The credential may only travel to ``studio.base_url`` (ADR-001 §5)."""
    async with opened(json_response(200, {})) as (client, requests):
        with pytest.raises(ValueError):
            await client.get("http://10.0.0.5:8888/v1/models")
        with pytest.raises(ValueError):
            await client.get("//10.0.0.5/v1/models")
        with pytest.raises(ValueError):
            await client.get("v1/models")

    assert requests == []


async def test_a_caller_cannot_override_the_credential_or_a_framing_header() -> None:
    """One credential source: a caller header may not replace or duplicate it."""
    async with opened(json_response(200, {})) as (client, requests):
        for forbidden in ("Authorization", "x-api-key", "Cookie", "Host", "Content-Length"):
            with pytest.raises(ValueError):
                await client.get("/v1/models", headers={forbidden: "x"})
        allowed = await client.get("/v1/models", headers={"X-Unsloth-Events": "1"})

    assert allowed.status == 200
    assert len(requests) == 1
    assert requests[0].headers["x-unsloth-events"] == "1"


async def test_an_unknown_method_is_refused() -> None:
    """The bridge uses six methods; anything else is a programming error."""
    async with opened(json_response(200, {})) as (client, requests):
        with pytest.raises(ValueError):
            await client.request("TRACE", "/v1/models")
    assert requests == []


async def test_aclose_is_idempotent_and_a_closed_client_refuses_work() -> None:
    """Shutdown may call ``aclose`` twice; a later request is a programming error."""
    client, requests = make_client(json_response(200, {}))
    assert client.closed is False
    await client.aclose()
    await client.aclose()
    assert client.closed is True
    with pytest.raises(ValueError):
        await client.get("/v1/models")
    assert requests == []


async def test_the_client_is_an_async_context_manager() -> None:
    """``async with`` closes the underlying httpx client on the way out."""
    client, _requests = make_client(json_response(200, {}))
    async with client as entered:
        assert entered is client
        await entered.get("/v1/models")
    assert client.closed is True


def test_a_missing_api_key_is_refused_at_construction() -> None:
    """A client that would send an unauthenticated request must fail at startup."""
    with pytest.raises(ConfigError) as caught:
        StudioClient(studio_settings(api_key=None))
    assert caught.value.code == "config_secret_missing"
    assert caught.value.field == SECRET_STUDIO_API_KEY
    assert STUDIO_KEY not in str(caught.value)


def test_an_out_of_range_cap_is_refused() -> None:
    """A cap of zero would refuse every body: that is a programming error."""
    with pytest.raises(ValueError):
        StudioClient(studio_settings(), max_response_bytes=0)


# --------------------------------------------------------------------------- #
# Streaming seam
# --------------------------------------------------------------------------- #


async def test_a_stream_handle_yields_sse_lines_and_closes() -> None:
    """The handle frames nothing (P4-3 owns SSE) but preserves blank-line boundaries."""
    async with opened(sse_response(headers={"x-unsloth-monitor-id": MONITOR_ID})) as (
        client,
        requests,
    ):
        handle = await client.stream(
            "POST",
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}], "stream": True},
            headers={"Accept": "text/event-stream"},
            read_timeout_s=600,
        )
        assert isinstance(handle, StudioStream)
        assert handle.closed is False
        lines = [line async for line in handle.aiter_lines()]

    assert lines == [
        'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"role":"assistant"}}]}',
        "",
        'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"content":"OK"}}]}',
        "",
        'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}',
        "",
        "data: [DONE]",
        "",
    ]
    assert handle.status == 200
    assert handle.monitor_id == MONITOR_ID
    assert _CORR.fullmatch(handle.corr_id) is not None
    assert handle.bytes_received > 0
    assert handle.closed is True
    assert requests[0].headers["accept"] == "text/event-stream"
    assert len(requests) == 1


async def test_a_stream_handle_can_be_used_as_a_context_manager() -> None:
    """Leaving the block closes the connection, which is the documented cancel."""
    async with opened(sse_response()) as (client, _requests):
        async with await client.stream("POST", "/v1/chat/completions", json={}) as handle:
            first = await handle.aiter_lines().__anext__()
            assert first.startswith("data: ")
            assert handle.closed is False
        assert handle.closed is True


async def test_a_stream_that_breaks_is_a_stream_error() -> None:
    """A dropped connection mid-answer is terminal for the turn, never auto-retried."""
    async with opened(httpx.Response(200, stream=BrokenStream())) as (client, requests):
        handle = await client.stream("POST", "/v1/chat/completions", json={})
        with pytest.raises(StudioError) as caught:
            async for _chunk in handle.aiter_bytes():
                pass

    assert caught.value.code == "studio_stream_error"
    assert caught.value.retryable is False
    assert caught.value.reason == "stream_interrupted"
    assert handle.closed is True
    assert len(requests) == 1


async def test_a_stream_line_over_the_cap_is_refused() -> None:
    """A hostile single line cannot grow the pending buffer without bound."""
    async with opened(
        httpx.Response(200, stream=BodyStream(b"x" * 100 + b"\n")),
        max_stream_line_bytes=16,
    ) as (client, _requests):
        handle = await client.stream("POST", "/v1/chat/completions", json={})
        with pytest.raises(StudioError) as caught:
            async for _line in handle.aiter_lines():
                pass

    assert caught.value.code == "studio_stream_error"
    assert caught.value.reason == "stream_too_large"


async def test_a_stream_over_the_total_cap_is_refused() -> None:
    """The whole stream is bounded too, not only one line."""
    async with opened(
        httpx.Response(200, stream=BodyStream(b"data: 1\n\ndata: 2\n\ndata: 3\n\n")),
        max_stream_bytes=8,
    ) as (client, _requests):
        handle = await client.stream("POST", "/v1/chat/completions", json={})
        with pytest.raises(StudioError) as caught:
            async for _chunk in handle.aiter_bytes():
                pass

    assert caught.value.reason == "stream_too_large"


async def test_a_stream_error_status_is_raised_before_a_handle_is_returned() -> None:
    """A 429 on the stream route is classified like any other error, with no retry."""
    async with opened(
        json_response(429, {}, headers={"retry-after": "5"}),
        sse_response(),
    ) as (client, requests):
        with pytest.raises(StudioError) as caught:
            await client.stream("POST", "/v1/chat/completions", json={})

    assert caught.value.code == "studio_busy"
    assert caught.value.retry_after_s == 5
    assert len(requests) == 1


async def test_a_stream_that_is_closed_early_stops_reading() -> None:
    """An abandoned handle closes immediately; iterating a closed one raises the typed error."""
    async with opened(sse_response()) as (client, _requests):
        handle = await client.stream("POST", "/v1/chat/completions", json={})
        await handle.aclose()
        await handle.aclose()
        assert handle.closed is True
        with pytest.raises(StudioError) as caught:
            async for _line in handle.aiter_lines():
                pass

    assert caught.value.code == "studio_stream_error"


# --------------------------------------------------------------------------- #
# Remaining edge cases: header parsing, framing, close robustness, guards
# --------------------------------------------------------------------------- #


async def test_an_http_date_retry_after_is_ignored_in_favour_of_the_backoff() -> None:
    """Only a whole number of seconds is honoured; the date form decides nothing."""
    clock = ManualClock(monotonic=START_MONO)
    async with opened(
        json_response(
            429,
            {},
            headers={"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"},
        ),
        json_response(200, {}),
        clock=clock,
    ) as (client, _requests):
        result = await client.get("/v1/models")

    assert result.attempts == 2
    # Fallen back to the nominal jittered backoff: 0.25 s * 2**0 with rand() == 1.0.
    assert clock.monotonic() == pytest.approx(START_MONO + 0.25)


async def test_an_unusable_monitor_id_is_dropped() -> None:
    """A value that is not a short identifier is never surfaced or logged."""
    async with opened(json_response(200, {}, headers={"x-unsloth-monitor-id": "bad value!"})) as (
        client,
        _requests,
    ):
        result = await client.get("/v1/status")

    assert result.monitor_id is None


async def test_a_stream_exposes_its_headers_route_and_status() -> None:
    """P4-3 reads ``content-type`` and the monitor id from the handle itself."""
    async with opened(sse_response()) as (client, _requests):
        async with await client.stream("POST", "/v1/chat/completions", json={}) as handle:
            assert handle.status == 200
            assert handle.route == "/v1/chat/completions"
            assert handle.header("Content-Type").startswith("text/event-stream")
            assert handle.headers["cache-control"] == "no-cache"
            assert handle.bytes_received == 0


async def test_crlf_endings_and_a_final_unterminated_line_are_handled() -> None:
    """A frame separated by ``\\r\\n`` and a last line without a terminator both work."""
    async with opened(
        httpx.Response(200, stream=BodyStream(b'data: {"a":1}\r\n\r\ndata: [DONE]')),
    ) as (client, _requests):
        handle = await client.stream("POST", "/v1/chat/completions", json={})
        lines = [line async for line in handle.aiter_lines()]

    assert lines == ['data: {"a":1}', "", "data: [DONE]"]


async def test_an_unterminated_line_over_the_cap_is_refused() -> None:
    """A stream with no newline at all cannot grow the pending buffer without bound."""
    async with opened(
        httpx.Response(200, stream=BodyStream(b"x" * 64)),
        max_stream_line_bytes=16,
    ) as (client, _requests):
        handle = await client.stream("POST", "/v1/chat/completions", json={})
        with pytest.raises(StudioError) as caught:
            async for _line in handle.aiter_lines():
                pass

    assert caught.value.reason == "stream_too_large"


async def test_a_close_failure_does_not_mask_the_reason() -> None:
    """Closing a broken stream never raises: the failure that stopped it is what counts."""

    class FailingClose(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:  # type: ignore[override]
            yield b"data: one\n\n"

        async def aclose(self) -> None:
            raise RuntimeError("close failed")

    async with opened(httpx.Response(200, stream=FailingClose())) as (client, _requests):
        handle = await client.stream("POST", "/v1/chat/completions", json={})
        await handle.aclose()
        assert handle.closed is True


async def test_a_broken_error_body_still_classifies_by_status() -> None:
    """An error body that resets mid-read cannot hide the status Studio already sent."""
    async with opened(httpx.Response(500, stream=BrokenStream(b'{"detail":"pa'))) as (
        client,
        _requests,
    ):
        with pytest.raises(StudioError) as caught:
            await client.get("/v1/status")

    assert caught.value.code == "studio_unavailable"
    assert caught.value.status == 500


async def test_a_non_numeric_content_length_is_ignored() -> None:
    """A malformed header must not break the size check; the chunk count still applies."""
    async with opened(
        httpx.Response(200, stream=BodyStream(b"{}"), headers={"content-length": "abc"}),
    ) as (client, _requests):
        result = await client.get("/v1/status")

    assert result.data == {}


async def test_a_negative_retry_budget_or_timeout_is_refused() -> None:
    """A zerod budget would silently disable the retry loop: refuse it at construction."""
    with pytest.raises(ValueError):
        StudioClient(studio_settings(), retry_budget_s=-1)
    with pytest.raises(ValueError):
        StudioClient(studio_settings(), write_timeout_s=0)


async def test_an_empty_path_and_a_blank_header_name_are_refused() -> None:
    """Both are programming errors (§4.2.1), never sent to Studio."""
    async with opened(json_response(200, {})) as (client, requests):
        with pytest.raises(ValueError):
            await client.get("   ")
        with pytest.raises(ValueError):
            await client.get("/v1/models", headers={"  ": "x"})
        with pytest.raises(ValueError):
            await client.get("/v1/models\r\nX-Injected: 1")
    assert requests == []


async def test_a_write_and_a_pool_timeout_are_named_separately() -> None:
    """The three timeout phases an operator may need to tell apart are distinct."""
    async with opened(httpx.WriteTimeout("write"), httpx.PoolTimeout("pool")) as (
        client,
        _requests,
    ):
        with pytest.raises(StudioError) as write:
            await client.post("/v1/chat/completions", json={})
        with pytest.raises(StudioError) as pool:
            await client.get("/v1/models")

    assert write.value.reason == "timeout_write"
    assert pool.value.reason == "timeout_pool"
    assert write.value.code == pool.value.code == "studio_timeout"


def test_the_default_jitter_source_is_a_probability() -> None:
    """The production jitter is a uniform draw in ``[0, 1)``, never a constant."""
    from unsloth_remote.studio.api_client import _default_rand

    draws = [_default_rand() for _ in range(50)]
    assert all(0.0 <= value < 1.0 for value in draws)
    assert len(set(draws)) > 1
