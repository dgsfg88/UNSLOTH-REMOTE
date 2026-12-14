"""P7-6 token rotation/revocation closure on the real loopback listener (§3.4.3).

Covers the server-level gaps left after the P4-10 authority unit tests: the previous
generation is accepted inside ``rotation_grace_s`` and rejected after it with the
byte-identical ``401``; ``rotation_grace_s = 0`` never accepts the previous
generation; audit events carry token ids and never token values; two listeners built
from different snapshots do not hot-reload each other.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from gateway_support import (
    RETIRED_TOKEN,
    ROTATED_TOKEN,
    TOKEN,
    capture_logs,
    initialize_body,
    json_headers,
    make_clock,
    make_settings,
    open_http,
    record_text,
    running_gateway,
)
from pydantic import SecretStr

from unsloth_remote.mcp.gateway_auth import GatewayTokenAuthority, token_id

pytestmark = pytest.mark.e2e

WRONG_TOKEN = TOKEN[:-1] + "z"
UNAUTHORIZED = b'{"error":"unauthorized"}'


async def _initialize(client: Any, token: str | None, request_id: int = 1) -> Any:
    """POST one ``initialize`` with the given bearer token (or none at all)."""
    headers = json_headers(token)
    return await client.post(
        "/mcp",
        content=json.dumps(initialize_body(request_id)),
        headers=headers,
    )


def _assert_uniform_401(response: Any) -> None:
    """Assert the frozen no-oracle refusal: byte-identical body and headers."""
    assert response.status_code == 401
    assert response.content == UNAUTHORIZED
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.headers["cache-control"] == "no-store"


async def test_previous_token_is_accepted_inside_grace_and_rejected_after_it(
    capfd: pytest.CaptureFixture[str],
) -> None:
    clock = make_clock()
    audit_events: list[tuple[str, dict[str, Any]]] = []

    def audit(event: str, fields: dict[str, Any]) -> None:
        audit_events.append((event, dict(fields)))

    authority = GatewayTokenAuthority(
        TOKEN,
        previous=RETIRED_TOKEN,
        rotation_grace_s=600,
        audit=audit,
        mono=clock.monotonic,
    )
    settings = make_settings(token_previous=RETIRED_TOKEN, rotation_grace_s=600)
    with capture_logs() as records:
        async with running_gateway(settings=settings, authority=authority, clock=clock) as gateway:
            async with open_http(gateway, token=None) as client:
                current_inside = await _initialize(client, TOKEN, 1)
                previous_inside = await _initialize(client, RETIRED_TOKEN, 2)
                clock.advance(599)
                previous_still_inside = await _initialize(client, RETIRED_TOKEN, 3)
                clock.advance(1)
                previous_after = await _initialize(client, RETIRED_TOKEN, 4)
                current_after = await _initialize(client, TOKEN, 5)
                wrong = await _initialize(client, WRONG_TOKEN, 6)
                missing = await client.post(
                    "/mcp",
                    content=json.dumps(initialize_body(7)),
                    headers={"Content-Type": "application/json"},
                )
    output = capfd.readouterr()

    assert current_inside.status_code == 200
    assert previous_inside.status_code == 200
    assert previous_still_inside.status_code == 200
    assert current_after.status_code == 200
    for refused in (previous_after, wrong, missing):
        _assert_uniform_401(refused)
    assert previous_after.content == wrong.content == missing.content

    failed = [
        fields
        for event, fields in audit_events
        if event == "gateway.auth_failed" and fields.get("token_id") == token_id(RETIRED_TOKEN)
    ]
    assert failed
    assert failed[-1]["reason"] == "mismatch"
    assert failed[-1]["peer"] == "127.0.0.1"
    accepted = [
        fields
        for event, fields in audit_events
        if event == "gateway.auth_ok" and fields.get("token_id") == token_id(TOKEN)
    ]
    assert accepted
    assert accepted[-1]["reason"] == "ok"

    everything = "\n".join(
        [
            repr(audit_events),
            *(record_text(record) for record in records),
            output.out,
            output.err,
        ]
    )
    for secret in (TOKEN, RETIRED_TOKEN, WRONG_TOKEN):
        assert secret not in everything
    assert token_id(TOKEN) in everything
    assert token_id(RETIRED_TOKEN) in everything


async def test_zero_grace_never_accepts_the_previous_generation() -> None:
    settings = make_settings(
        token=SecretStr(ROTATED_TOKEN),
        token_previous=TOKEN,
        rotation_grace_s=0,
    )
    async with running_gateway(settings=settings) as gateway:
        async with open_http(gateway, token=None) as client:
            old = await _initialize(client, TOKEN, 1)
            new = await _initialize(client, ROTATED_TOKEN, 2)
            wrong = await _initialize(client, WRONG_TOKEN, 3)

    _assert_uniform_401(old)
    _assert_uniform_401(wrong)
    assert old.content == wrong.content
    assert new.status_code == 200


async def test_two_listener_snapshots_do_not_hot_reload_each_other() -> None:
    first_settings = make_settings(rotation_grace_s=0)
    second_settings = make_settings(token=SecretStr(ROTATED_TOKEN), rotation_grace_s=0)
    async with running_gateway(settings=first_settings) as first:
        async with open_http(first, token=None) as first_client:
            before_second = await _initialize(first_client, TOKEN, 1)
        async with running_gateway(settings=second_settings) as second:
            async with open_http(second, token=None) as second_client:
                old_on_second = await _initialize(second_client, TOKEN, 2)
                new_on_second = await _initialize(second_client, ROTATED_TOKEN, 3)
            async with open_http(first, token=None) as first_client_again:
                old_on_first = await _initialize(first_client_again, TOKEN, 4)
                new_on_first = await _initialize(first_client_again, ROTATED_TOKEN, 5)

    assert before_second.status_code == 200
    _assert_uniform_401(old_on_second)
    assert new_on_second.status_code == 200
    assert old_on_first.status_code == 200
    _assert_uniform_401(new_on_first)
