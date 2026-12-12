"""Transport, guards and authentication on the real listener (§3.1-§3.4, §3.14.1).

Every test here talks to a real ``uvicorn`` listener bound to an ephemeral loopback
port, exactly as Studio will. The two exceptions are the **peer** guard and the
**absent-``Host``** case: a listener bound to ``127.0.0.1`` can never observe a
non-loopback peer, so those two are driven through the very same application object at
the ASGI boundary (documented in each test).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

import httpx2
import pytest
from gateway_support import (
    RETIRED_TOKEN,
    ROTATED_TOKEN,
    TOKEN,
    asgi_request,
    auth_headers,
    call_body,
    capture_logs,
    initialize_body,
    json_headers,
    make_settings,
    open_http,
    record_text,
    running_gateway,
)

from unsloth_remote.config import GatewaySettings
from unsloth_remote.mcp.gateway_auth import GatewayTokenAuthority

pytestmark = pytest.mark.e2e

#: A syntactically valid but wrong generation (47 chars, ``urg_`` prefix).
WRONG_TOKEN = TOKEN[:-1] + "z"


def _token_shaped(seed: str) -> str:
    """Build another wrong token of the frozen shape without a literal secret."""
    return TOKEN[:4] + (seed * 47)[:43]


# --------------------------------------------------------------------------- #
# /healthz (§3.2.3)
# --------------------------------------------------------------------------- #


async def test_healthz_needs_no_token_and_discloses_nothing_but_liveness() -> None:
    async with running_gateway() as gateway:
        async with open_http(gateway, token=None) as client:
            response = await client.get("/healthz")

    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"status", "gateway_version", "uptime_s", "tools"}
    assert payload["status"] == "ok"
    assert payload["tools"] == 6
    assert TOKEN not in response.text
    assert response.headers["cache-control"] == "no-store"


async def test_healthz_reports_storage_unavailability_without_a_body_or_a_secret() -> None:
    async with running_gateway(readiness=lambda: False) as gateway:
        async with open_http(gateway, token=None) as client:
            response = await client.get("/healthz")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "reason": "storage"}


async def test_a_readiness_probe_that_raises_is_a_503_not_a_500() -> None:
    def probe() -> bool:
        raise RuntimeError("storage exploded")

    async with running_gateway(readiness=probe) as gateway:
        async with open_http(gateway, token=None) as client:
            response = await client.get("/healthz")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "reason": "storage"}
    assert "exploded" not in response.text


async def test_healthz_rejects_a_method_other_than_get() -> None:
    async with running_gateway() as gateway:
        async with open_http(gateway, token=None) as client:
            response = await client.post("/healthz")

    assert response.status_code == 405
    assert response.headers["allow"] == "GET"


# --------------------------------------------------------------------------- #
# Authentication (§3.4.1)
# --------------------------------------------------------------------------- #


async def test_missing_malformed_wrong_and_retired_tokens_share_one_401_body() -> None:
    """§3.4.1: byte-identical for every failure — never a detail oracle."""
    headers_sets: dict[str, dict[str, str]] = {
        "missing": {},
        "no-value": {"Authorization": "Bearer"},
        "wrong-scheme": {"Authorization": f"Basic {TOKEN}"},
        "wrong-token": {"Authorization": f"Bearer {WRONG_TOKEN}"},
        "other-shape": {"Authorization": f"Bearer {_token_shaped('q')}"},
    }
    settings = make_settings_with_retired_token()
    async with running_gateway(settings=settings, with_authority=True) as gateway:
        gateway.authority.revoke()
        headers_sets["retired"] = {"Authorization": f"Bearer {RETIRED_TOKEN}"}
        bodies: dict[str, bytes] = {}
        statuses: dict[str, int] = {}
        async with open_http(gateway, token=None) as client:
            for label, headers in headers_sets.items():
                response = await client.post(
                    "/mcp",
                    content=json.dumps(initialize_body()),
                    headers={"Content-Type": "application/json", **headers},
                )
                statuses[label] = response.status_code
                bodies[label] = response.content
                assert response.headers["www-authenticate"] == "Bearer"

    assert set(statuses.values()) == {401}
    assert set(bodies.values()) == {b'{"error":"unauthorized"}'}
    for body in bodies.values():
        assert b"missing" not in body
        assert b"mismatch" not in body
        assert b"malformed" not in body
        assert TOKEN.encode() not in body
        assert WRONG_TOKEN.encode() not in body


async def test_the_current_token_is_accepted_and_rotates_with_a_grace_window() -> None:
    settings = make_settings_with_retired_token()
    async with running_gateway(settings=settings, with_authority=True) as gateway:
        async with open_http(gateway, token=None) as client:
            current = await client.post(
                "/mcp",
                content=json.dumps(initialize_body()),
                headers=json_headers(TOKEN),
            )
            previous = await client.post(
                "/mcp",
                content=json.dumps(initialize_body(2)),
                headers=json_headers(RETIRED_TOKEN),
            )
            gateway.authority.revoke()
            revoked = await client.post(
                "/mcp",
                content=json.dumps(initialize_body(3)),
                headers=json_headers(RETIRED_TOKEN),
            )
            still_current = await client.post(
                "/mcp",
                content=json.dumps(initialize_body(4)),
                headers=json_headers(TOKEN),
            )

    assert current.status_code == 200
    assert previous.status_code == 200
    assert revoked.status_code == 401
    assert revoked.content == b'{"error":"unauthorized"}'
    # Revocation drops the old generation only; the current one keeps working.
    assert still_current.status_code == 200


async def test_a_hot_rotation_accepts_both_generations_then_drops_the_old_one() -> None:
    """§3.4.3 A: a planned rotation keeps the old token valid inside the grace window."""
    async with running_gateway(with_authority=True) as gateway:
        gateway.authority.rotate(current=ROTATED_TOKEN, previous=TOKEN, rotation_grace_s=600)
        async with open_http(gateway, token=None) as client:
            new = await client.post(
                "/mcp",
                content=json.dumps(initialize_body()),
                headers=json_headers(ROTATED_TOKEN),
            )
            old_inside_grace = await client.post(
                "/mcp",
                content=json.dumps(initialize_body(2)),
                headers=json_headers(TOKEN),
            )
            gateway.authority.revoke()
            old_after_revocation = await client.post(
                "/mcp",
                content=json.dumps(initialize_body(3)),
                headers=json_headers(TOKEN),
            )
            new_after_revocation = await client.post(
                "/mcp",
                content=json.dumps(initialize_body(4)),
                headers=json_headers(ROTATED_TOKEN),
            )

    assert new.status_code == 200
    assert old_inside_grace.status_code == 200
    assert old_after_revocation.status_code == 401
    assert old_after_revocation.content == b'{"error":"unauthorized"}'
    assert new_after_revocation.status_code == 200


async def test_authentication_runs_before_the_method_and_the_body() -> None:
    """§3.4.2: an unauthenticated probe never reaches the method or form check."""
    async with running_gateway() as gateway:
        async with open_http(gateway, token=None) as client:
            get_without_token = await client.get("/mcp")
            post_without_token = await client.post(
                "/mcp", content=b"not json", headers={"Content-Type": "text/plain"}
            )

    assert get_without_token.status_code == 401
    assert post_without_token.status_code == 401


def make_settings_with_retired_token() -> GatewaySettings:
    """Build settings carrying both generations (current + retiring)."""
    return make_settings(token_previous=RETIRED_TOKEN, rotation_grace_s=600)


# --------------------------------------------------------------------------- #
# Request-origin guards (§3.4.2)
# --------------------------------------------------------------------------- #


async def test_a_non_loopback_peer_is_refused_even_with_a_valid_token() -> None:
    """Peer guard (ASGI boundary: a loopback listener cannot have such a peer)."""
    async with running_gateway() as gateway:
        body = json.dumps(initialize_body()).encode()
        loopback = await asgi_request(
            gateway.server.app,
            headers=json_headers(TOKEN),
            body=body,
            client=("127.0.0.1", 40_000),
            server=("127.0.0.1", gateway.port),
        )
        remote = await asgi_request(
            gateway.server.app,
            headers=json_headers(TOKEN),
            body=body,
            client=("10.1.2.3", 40_000),
            server=("127.0.0.1", gateway.port),
        )
        mapped_remote = await asgi_request(
            gateway.server.app,
            headers=json_headers(TOKEN),
            body=body,
            client=("::ffff:10.1.2.3", 40_000),
            server=("127.0.0.1", gateway.port),
        )

    assert loopback[0] == 200
    assert remote[0] == 403
    assert json.loads(remote[2]) == {"error": "forbidden_peer"}
    assert mapped_remote[0] == 403


async def test_the_peer_guard_accepts_both_loopback_forms_after_normalisation() -> None:
    """M-4: ``::1`` and the IPv4-mapped form are loopback; a mapped public host is not."""
    async with running_gateway() as gateway:
        body = json.dumps(initialize_body()).encode()
        ipv6 = await asgi_request(
            gateway.server.app,
            headers=json_headers(TOKEN),
            body=body,
            client=("::1", 40_000),
            server=("127.0.0.1", gateway.port),
        )
        mapped_loopback = await asgi_request(
            gateway.server.app,
            headers=json_headers(TOKEN),
            body=body,
            client=("::ffff:127.0.0.1", 40_000),
            server=("127.0.0.1", gateway.port),
        )
        unmapped = await asgi_request(
            gateway.server.app,
            headers=json_headers(TOKEN),
            body=body,
            client=("2001:db8::1", 40_000),
            server=("127.0.0.1", gateway.port),
        )

    assert ipv6[0] == 200
    assert mapped_loopback[0] == 200
    assert unmapped[0] == 403


async def test_the_host_guard_allows_only_the_loopback_pair() -> None:
    async with running_gateway() as gateway:
        body = json.dumps(initialize_body()).encode()
        port = gateway.port
        cases = {
            "literal": (f"127.0.0.1:{port}", 200),
            "localhost": (f"localhost:{port}", 200),
            "wrong-port": ("127.0.0.1:1", 403),
            "dns-rebinding": (f"evil.example:{port}", 403),
            "bare-host": ("127.0.0.1", 403),
        }
        results = {
            label: await asgi_request(
                gateway.server.app,
                headers=json_headers(TOKEN, Host=host),
                body=body,
                client=("127.0.0.1", 40_000),
                server=("127.0.0.1", port),
            )
            for label, (host, _expected) in cases.items()
        }
        absent_host = await asgi_request(
            gateway.server.app,
            headers=json_headers(TOKEN),
            body=body,
            client=("127.0.0.1", 40_000),
            server=("127.0.0.1", port),
            include_host=False,
        )

    for label, (_host, expected) in cases.items():
        assert results[label][0] == expected, label
    for label in ("wrong-port", "dns-rebinding", "bare-host"):
        assert json.loads(results[label][2]) == {"error": "forbidden_host"}
    assert absent_host[0] == 403
    assert json.loads(absent_host[2]) == {"error": "forbidden_host"}


async def test_any_origin_header_is_rejected_even_from_loopback() -> None:
    """§3.4.2 rule 4: Studio's client is not a browser and sends no ``Origin``."""
    async with running_gateway() as gateway:
        async with open_http(gateway) as client:
            remote = await client.post(
                "/mcp",
                content=json.dumps(initialize_body()),
                headers={"Origin": "http://evil.example"},
            )
            loopback = await client.post(
                "/mcp",
                content=json.dumps(initialize_body(2)),
                headers={"Origin": gateway.base_url},
            )

    assert remote.status_code == 403
    assert remote.json() == {"error": "forbidden_origin"}
    assert loopback.status_code == 403
    assert loopback.json() == {"error": "forbidden_origin"}


async def test_the_guards_run_before_the_token_and_before_the_body() -> None:
    """A refused probe must not spend parse time or disclose the auth state."""
    async with running_gateway(settings=_large_body_settings()) as gateway:
        async with open_http(gateway, token=None) as client:
            no_token_bad_host = await client.post(
                "/mcp",
                content=json.dumps(initialize_body()),
                headers={"Content-Type": "application/json", "Host": "evil.example:1"},
            )
            no_token_with_origin = await client.post(
                "/mcp",
                content=json.dumps(initialize_body(2)),
                headers={"Content-Type": "application/json", "Origin": "http://evil.example"},
            )
            no_token_huge_body = await client.post(
                "/mcp",
                content=b"x" * 300_000,
                headers={"Content-Type": "application/json", "Host": "evil.example:1"},
            )

    for response in (no_token_bad_host, no_token_with_origin, no_token_huge_body):
        assert response.status_code == 403
        assert "unauthorized" not in response.text
    assert no_token_bad_host.json() == {"error": "forbidden_host"}
    assert no_token_with_origin.json() == {"error": "forbidden_origin"}


async def test_proxy_headers_are_ignored_entirely() -> None:
    """§3.4.2 rule 5: ``X-Forwarded-For``/``Forwarded`` may not influence a decision."""
    async with running_gateway() as gateway:
        async with open_http(gateway, token=None) as client:
            spoofed = await client.post(
                "/mcp",
                content=json.dumps(initialize_body()),
                headers={
                    **json_headers(TOKEN),
                    "X-Forwarded-For": "203.0.113.9",
                    "X-Real-IP": "203.0.113.9",
                    "Forwarded": "for=203.0.113.9",
                    "X-Forwarded-Proto": "https",
                },
            )
            via_proxy_unauthenticated = await client.post(
                "/mcp",
                content=json.dumps(initialize_body(2)),
                headers={
                    "Content-Type": "application/json",
                    "X-Forwarded-For": "127.0.0.1",
                    "X-Real-IP": "127.0.0.1",
                },
            )

    assert spoofed.status_code == 200
    # A spoofed loopback proxy header must not authenticate anything.
    assert via_proxy_unauthenticated.status_code == 401


def _large_body_settings() -> GatewaySettings:
    return make_settings(max_body_bytes=262_144)


# --------------------------------------------------------------------------- #
# Methods, paths and body limits (§3.3.1, §3.3.2, H-2)
# --------------------------------------------------------------------------- #


async def test_get_mcp_is_405_with_allow_and_delete_is_204_for_any_session() -> None:
    async with running_gateway() as gateway:
        async with open_http(gateway) as client:
            get_stream = await client.get("/mcp")
            delete_unknown = await client.request(
                "DELETE", "/mcp", headers={"Mcp-Session-Id": "urms_" + "0" * 32}
            )
            delete_malformed = await client.request(
                "DELETE", "/mcp", headers={"Mcp-Session-Id": "not-a-session"}
            )
            delete_no_header = await client.request("DELETE", "/mcp")
            put_mcp = await client.request("PUT", "/mcp")

    assert get_stream.status_code == 405
    assert get_stream.headers["allow"] == "POST, DELETE"
    assert delete_unknown.status_code == 204
    assert delete_unknown.content == b""
    assert delete_malformed.status_code == 204
    assert delete_no_header.status_code == 204
    assert put_mcp.status_code == 405


async def test_the_mcp_path_never_answers_404() -> None:
    """H-2: a ``404`` on ``/mcp`` makes Studio replay the call; no path may produce one."""
    async with running_gateway() as gateway:
        async with open_http(gateway) as client:
            unknown_session = await client.post(
                "/mcp",
                content=json.dumps(initialize_body()),
                headers={**json_headers(), "Mcp-Session-Id": "urms_" + "f" * 32},
            )
            trailing_slash = await client.post(
                "/mcp/",
                content=json.dumps(initialize_body(2)),
                headers=json_headers(),
            )
            unknown_method = await client.post(
                "/mcp",
                content=json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/nope"}),
                headers=json_headers(),
            )
            expired_shape_session = await client.post(
                "/mcp",
                content=json.dumps(call_body("get_status", {})),
                headers={**json_headers(), "Mcp-Session-Id": "urms_" + "a" * 32},
            )
            unknown_path = await client.post("/not-mcp", content=b"{}")

    for response in (unknown_session, trailing_slash, unknown_method, expired_shape_session):
        assert response.status_code == 200
    # `/mcp/` must behave identically, with no 307 either.
    assert trailing_slash.status_code == 200
    assert unknown_session.json()["result"]["serverInfo"]["name"] == "unsloth-remote-gateway"
    assert unknown_method.json()["error"]["code"] == -32601
    # An unknown *path* is the only 404 left, and it leaks nothing.
    assert unknown_path.status_code == 404
    assert unknown_path.json() == {"error": "not_found"}


async def test_a_body_over_the_cap_is_413_not_a_socket_reset() -> None:
    async with running_gateway(settings=_small_body_settings()) as gateway:
        async with open_http(gateway) as client:
            oversized = await client.post(
                "/mcp",
                content=b"x" * 5_000,
                headers=json_headers(),
            )
            chunked = await client.post(
                "/mcp",
                content=_chunks(6, 1_024),
                headers=json_headers(),
            )

    assert oversized.status_code == 413
    assert oversized.json() == {"error": "request_too_large"}
    assert chunked.status_code == 413


async def test_a_non_json_content_type_is_415() -> None:
    async with running_gateway() as gateway:
        async with open_http(gateway) as client:
            text_plain = await client.post(
                "/mcp",
                content=b"{}",
                headers={"Content-Type": "text/plain", **auth_headers()},
            )
            charset_ok = await client.post(
                "/mcp",
                content=json.dumps(initialize_body()).encode(),
                headers={"Content-Type": "application/json; charset=utf-8", **auth_headers()},
            )

    assert text_plain.status_code == 415
    assert text_plain.json() == {"error": "unsupported_media_type"}
    assert charset_ok.status_code == 200


async def test_a_malformed_body_is_a_jsonrpc_parse_error_not_a_transport_error() -> None:
    async with running_gateway() as gateway:
        async with open_http(gateway) as client:
            response = await client.post("/mcp", content=b"{not json", headers=json_headers())

    assert response.status_code == 400
    assert response.json()["error"]["code"] == -32700
    assert "unauthorized" not in response.text


def _small_body_settings() -> GatewaySettings:
    return make_settings(max_body_bytes=4_096)


async def _chunks(count: int, size: int) -> AsyncIterator[bytes]:
    """Yield ``count`` chunks of ``size`` bytes for a chunked upload."""
    for _ in range(count):
        yield b"x" * size


# --------------------------------------------------------------------------- #
# Rotation/revocation audit identity (§3.4.1)
# --------------------------------------------------------------------------- #


async def test_a_401_is_audited_by_token_id_and_never_by_value(
    capfd: pytest.CaptureFixture[str],
) -> None:
    """§3.16: the audit row carries ``token_id`` and the peer, never the token."""
    with capture_logs() as records:
        async with running_gateway() as gateway:
            async with open_http(gateway, token=WRONG_TOKEN) as client:
                response = await client.post(
                    "/mcp",
                    content=json.dumps(initialize_body()),
                    headers=json_headers(WRONG_TOKEN),
                )
    output = capfd.readouterr()
    text = "\n".join(record_text(record) for record in records) + output.out + output.err
    assert response.status_code == 401
    assert "gateway.auth_failed" in text
    assert WRONG_TOKEN not in text
    assert TOKEN not in text
    # token_id is the audited identity: "tok_" + 12 hex, never the value.
    assert "tok_" in text


def test_the_gateway_authority_refuses_a_short_or_foreign_token() -> None:
    """§3.17/§3.4.1: a hand-built authority cannot accept a weak value."""
    with pytest.raises(ValueError):
        GatewayTokenAuthority("too-short")
    with pytest.raises(ValueError):
        GatewayTokenAuthority("sk-" + "unsloth-" + "a" * 40)


async def test_a_wrong_scheme_on_the_real_listener_is_a_byte_identical_401() -> None:
    async with running_gateway() as gateway:
        async with httpx2.AsyncClient(base_url=gateway.base_url, timeout=10.0) as client:
            response = await client.post(
                "/mcp",
                content=json.dumps(initialize_body()),
                headers={"Content-Type": "application/json", "Authorization": TOKEN},
            )
    assert response.status_code == 401
    assert response.content == b'{"error":"unauthorized"}'
    assert response.headers["cache-control"] == "no-store"
